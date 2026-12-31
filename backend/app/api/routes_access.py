"""Temporary access: people ask for a department they can't read, a manager of it (or an admin) decides.

An approved request is a *grant*: one department, up to one classification, until ``expires_at``. Grants are
loaded with the user on every request (``AuthService.verify``), so they reach the vector-store filter and the
per-chunk check at once, and stop working the moment they expire or are revoked. Restricted data is never
opened this way (``MAX_GRANT_LEVEL``), and nobody can grant more than they hold themselves (``can_approve``).
"""

from __future__ import annotations

import sqlite3
import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import get_principal, get_services
from app.guardrails import pii
from app.security.rbac import (
    COMPANY_WIDE,
    DEPARTMENTS,
    MAX_GRANT_LEVEL,
    Classification,
    Permission,
    Principal,
    can_approve,
    can_read,
)
from app.services import Services

router = APIRouter(prefix="/api/access", tags=["access requests"])

MAX_PENDING_PER_USER = 5
GrantLevel = Literal["public", "internal", "confidential"]  # never restricted


class AccessRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    department: str
    classification: GrantLevel = "internal"
    reason: str = Field(min_length=10, max_length=500)
    days: int | None = Field(None, ge=1, le=365)


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str | None = Field(None, max_length=500)
    classification: GrantLevel | None = None  # an approver may grant less than was asked for
    days: int | None = Field(None, ge=1, le=365)


def _enabled(services: Services = Depends(get_services)) -> Services:
    if not services.settings.access_requests:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Access requests are turned off")
    _expire(services)
    return services


def _expire(services: Services) -> None:
    """Record grants that ran out. They already stopped working at expires_at; this writes the audit trail."""
    for row in services.db.expire_access_grants():
        services.db.audit("access_expired", user_id=row["user_id"], user_email=row.get("user_email"),
                          details={"request_id": row["id"], "department": row["department"],
                                   "classification": Classification(row["granted_level"]).label})


def _audit(services: Services, request: Request, principal: Principal, event: str, row: dict, **extra) -> None:
    services.db.audit(event, user_id=principal.user_id, user_email=principal.email,
                      request_id=getattr(request.state, "request_id", None),
                      details={"request_id": row["id"], "requester": row.get("user_email"),
                               "department": row["department"], **extra})


def _status(row: dict, now: float) -> str:
    if row["status"] == "approved" and row["expires_at"] is not None and row["expires_at"] <= now:
        return "expired"
    return row["status"]


def _out(row: dict, viewer: Principal | None = None) -> dict:
    now = time.time()
    st = _status(row, now)
    out = {
        "id": row["id"],
        "user": {"email": row.get("user_email"), "name": row.get("user_name")},
        "department": row["department"],
        "classification": Classification(row["level"]).label,
        "reason": row["reason"],
        "days": row["days"],
        "status": st,
        "created_at": row["created_at"],
        "decided_by": row.get("decided_by_email"),
        "decided_at": row["decided_at"],
        "decision_note": row["decision_note"],
        "granted_classification": (Classification(row["granted_level"]).label
                                   if row["granted_level"] is not None else None),
        "expires_at": row["expires_at"],
        "ended_by": row.get("ended_by_email"),
        "ended_at": row["ended_at"],
    }
    if viewer is not None:
        own = row["user_id"] == viewer.user_id
        out["can_decide"] = st == "pending" and not own and can_approve(viewer, row["department"], row["level"])
        out["can_revoke"] = st == "approved" and (own or can_approve(viewer, row["department"],
                                                                      row["granted_level"]))
    return out


def _reviewable_departments(principal: Principal) -> list[str] | None:
    """Departments whose requests the principal reviews; None means all."""
    if not principal.has(Permission.APPROVE_ACCESS):
        return []
    if principal.has(Permission.MANAGE_ALL_DEPARTMENTS):
        return None
    return sorted(d for d in principal.departments if d != COMPANY_WIDE)


def _get(services: Services, request_id: str) -> dict:
    row = services.db.get_access_request(request_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    return row


def _pending_reviews(services: Services, principal: Principal) -> int:
    depts = _reviewable_departments(principal)
    if depts == []:
        return 0
    rows = services.db.list_access_requests(statuses=["pending"], departments=depts, limit=500)
    return sum(1 for r in rows if r["user_id"] != principal.user_id and can_approve(principal, r["department"],
                                                                                    r["level"]))


@router.get("")
def overview(principal: Principal = Depends(get_principal), services: Services = Depends(_enabled)) -> dict:
    """The caller's access: what they hold, their grants and requests, and what they could ask for."""
    mine = services.db.list_access_requests(user_id=principal.user_id, limit=50)
    levels = [Classification(level) for level in range(MAX_GRANT_LEVEL + 1)]
    requestable = []
    for dept in DEPARTMENTS:
        if dept == COMPANY_WIDE:
            continue
        open_levels = [lvl.label for lvl in levels if not can_read(principal, dept, lvl)]
        if open_levels:
            requestable.append({"department": dept, "classifications": open_levels})
    s = services.settings
    return {
        "role": principal.role.value,
        "departments": sorted(principal.readable_departments),
        "clearance": principal.clearance.label,
        "grants": [_out(r, principal) for r in mine if _status(r, time.time()) == "approved"],
        "requests": [_out(r, principal) for r in mine],
        "requestable": requestable,
        "default_days": min(s.access_grant_default_days, s.access_grant_max_days),
        "max_days": s.access_grant_max_days,
        "can_review": principal.has(Permission.APPROVE_ACCESS),
        "pending_reviews": _pending_reviews(services, principal),
    }


@router.post("/requests", status_code=201)
def create_request(body: AccessRequestIn, request: Request, principal: Principal = Depends(get_principal),
                   services: Services = Depends(_enabled)) -> dict:
    s = services.settings
    dept = body.department.strip().lower()
    if dept not in DEPARTMENTS or dept == COMPANY_WIDE:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Unknown department: {body.department!r}")
    level = Classification.parse(body.classification)
    if can_read(principal, dept, level):
        raise HTTPException(status.HTTP_409_CONFLICT, f"You can already read {dept} documents at that level")
    days = body.days or s.access_grant_default_days
    if days > s.access_grant_max_days:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"Access can be granted for at most {s.access_grant_max_days} days")
    reason = body.reason.strip()
    if len(reason) < 10:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Say briefly why you need access")
    if services.db.count_pending_access_requests(principal.user_id) >= MAX_PENDING_PER_USER:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            f"You have {MAX_PENDING_PER_USER} open requests. Wait for a decision or cancel one.")
    try:  # the reason is shown to approvers: no PII or secrets in it
        row = services.db.create_access_request(principal.user_id, dept, int(level), pii.redact(reason)[0], days)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"You already have an open request for {dept}. Cancel it to ask again.") from exc
    _audit(services, request, principal, "access_requested", row, classification=level.label, days=days)
    return _out(row, principal)


@router.post("/requests/{request_id}/cancel")
def cancel_request(request_id: str, request: Request, principal: Principal = Depends(get_principal),
                   services: Services = Depends(_enabled)) -> dict:
    row = _get(services, request_id)
    if row["user_id"] != principal.user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if not services.db.cancel_access_request(request_id, principal.user_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "Only an open request can be cancelled")
    _audit(services, request, principal, "access_cancelled", row)
    return _out(_get(services, request_id), principal)


@router.get("/review")
def review_list(status_: Literal["pending", "decided", "all"] = Query("pending", alias="status"),
                principal: Principal = Depends(get_principal), services: Services = Depends(_enabled)) -> dict:
    if not principal.has(Permission.APPROVE_ACCESS):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"Missing permission: {Permission.APPROVE_ACCESS.value}")
    statuses = {"pending": ["pending"], "decided": ["approved", "denied", "revoked", "expired"],
                "all": None}[status_]
    rows = services.db.list_access_requests(statuses=statuses, departments=_reviewable_departments(principal),
                                            limit=200)
    # a manager sees requests for their departments, up to their own clearance, and never their own
    rows = [r for r in rows if r["user_id"] != principal.user_id
            and can_approve(principal, r["department"], r["level"])]
    return {"items": [_out(r, principal) for r in rows], "max_days": services.settings.access_grant_max_days}


def _decidable(services: Services, principal: Principal, request_id: str) -> dict:
    row = _get(services, request_id)
    if row["user_id"] == principal.user_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can't decide your own request")
    if not can_approve(principal, row["department"], row["level"]):
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            f"You can't grant access to {row['department']} at that level")
    return row


@router.post("/requests/{request_id}/approve")
def approve(request_id: str, body: DecisionIn, request: Request, principal: Principal = Depends(get_principal),
            services: Services = Depends(_enabled)) -> dict:
    row = _decidable(services, principal, request_id)
    level = Classification.parse(body.classification) if body.classification else Classification(row["level"])
    if level > row["level"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "You can grant less than was asked for, not more")
    days = body.days or row["days"]
    if days > services.settings.access_grant_max_days:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"Access can be granted for at most {services.settings.access_grant_max_days} days")
    note = (body.note or "").strip() or None
    if not services.db.decide_access_request(request_id, principal.user_id, approve=True, note=note,
                                             level=int(level), days=days):
        raise HTTPException(status.HTTP_409_CONFLICT, "This request was already decided or cancelled")
    out = _get(services, request_id)
    _audit(services, request, principal, "access_approved", out, classification=level.label, days=days,
           expires_at=out["expires_at"])
    return _out(out, principal)


@router.post("/requests/{request_id}/deny")
def deny(request_id: str, body: DecisionIn, request: Request, principal: Principal = Depends(get_principal),
         services: Services = Depends(_enabled)) -> dict:
    _decidable(services, principal, request_id)
    note = (body.note or "").strip() or None
    if not services.db.decide_access_request(request_id, principal.user_id, approve=False, note=note):
        raise HTTPException(status.HTTP_409_CONFLICT, "This request was already decided or cancelled")
    out = _get(services, request_id)
    _audit(services, request, principal, "access_denied", out)
    return _out(out, principal)


@router.post("/requests/{request_id}/revoke")
def revoke(request_id: str, body: DecisionIn, request: Request, principal: Principal = Depends(get_principal),
           services: Services = Depends(_enabled)) -> dict:
    """End a grant early: the person who holds it, or anyone who could have approved it."""
    row = _get(services, request_id)
    own = row["user_id"] == principal.user_id
    if not own and (row["granted_level"] is None
                    or not can_approve(principal, row["department"], row["granted_level"])):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"You can't revoke access to {row['department']}")
    note = (body.note or "").strip() or None
    if not services.db.revoke_access_grant(request_id, principal.user_id, note):
        raise HTTPException(status.HTTP_409_CONFLICT, "This grant is not active")
    out = _get(services, request_id)
    _audit(services, request, principal, "access_revoked", out, by_holder=own)
    return _out(out, principal)
