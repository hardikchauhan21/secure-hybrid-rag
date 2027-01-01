"""Data retention, legal holds, data exports and erasure (right to be forgotten)."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from app import privacy, redaction
from app.api.deps import get_principal, get_services, require
from app.security.rbac import Permission, Principal
from app.services import Services

router = APIRouter(prefix="/api/admin/privacy", tags=["privacy"])
me_router = APIRouter(prefix="/api/privacy", tags=["privacy"])
# the data protection officer's job (and admins', unless PRIVACY_OFFICER_ONLY withholds it from them)
admin = require(Permission.MANAGE_PRIVACY)


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chat_days: int = Field(ge=0, le=36500)
    department_chat_days: dict[str, int] = Field(default_factory=dict)
    access_request_days: int = Field(ge=0, le=36500)
    audit_days: int = Field(ge=0, le=36500)
    document_days: int = Field(0, ge=0, le=36500)
    department_document_days: dict[str, int] = Field(default_factory=dict)
    classification_document_days: dict[str, int] = Field(default_factory=dict)
    type_document_days: dict[str, int] = Field(default_factory=dict)
    superseded_days: int = Field(0, ge=0, le=36500)


class RunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dry_run: bool = False


class HoldBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=5, max_length=500)


class DocumentHoldBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    department: str | None = Field(default=None, max_length=40)
    doc_id: str | None = Field(default=None, max_length=64)
    reason: str = Field(min_length=5, max_length=500)


class EraseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dry_run: bool = False
    confirm_email: str | None = Field(default=None, max_length=320)  # required to erase
    reference: str | None = Field(default=None, max_length=200)      # the request or ticket it answers


class MentionsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    terms: list[str] = Field(default_factory=list, max_length=redaction.MAX_TERMS)  # names, email addresses
    user_id: str | None = Field(default=None, max_length=64)  # adds this person's name and email
    # nicknames and roles ("Dave", "the VP of Sales"): matched only where the person is named too
    nearby: list[str] = Field(default_factory=list, max_length=redaction.MAX_NEARBY)


class SuggestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    terms: list[str] = Field(default_factory=list, max_length=redaction.MAX_TERMS)
    user_id: str | None = Field(default=None, max_length=64)


class RedactBody(MentionsBody):
    doc_ids: list[str] = Field(default_factory=list, max_length=500)  # current document ids, from the preview
    conversations: bool = True
    reference: str | None = Field(default=None, max_length=200)


def _bad(exc: privacy.PrivacyError) -> HTTPException:
    if isinstance(exc, privacy.LegalHoldActive):
        return HTTPException(409, str(exc))
    return HTTPException(404 if "not found" in str(exc).lower() else 422, str(exc))


def _actor(p: Principal) -> dict:
    return {"user_id": p.user_id, "email": p.email}


@router.get("/policy")
def get_policy(_: Principal = Depends(admin), services: Services = Depends(get_services)) -> dict:
    return privacy.get_policy(services)


@router.put("/policy")
def put_policy(body: Policy, principal: Principal = Depends(admin),
               services: Services = Depends(get_services)) -> dict:
    try:
        clean = privacy.validate_policy(body.model_dump())
    except privacy.PrivacyError as exc:
        raise _bad(exc) from exc
    before = {k: v for k, v in privacy.get_policy(services).items() if k not in ("updated_by", "updated_at")}
    services.db.put_setting(privacy.POLICY_KEY, clean, principal.email)
    services.db.audit("retention_policy_changed", severity="warning", user_id=principal.user_id,
                      user_email=principal.email, details={"before": before, "after": clean})
    return privacy.get_policy(services)


@router.post("/retention/run")
def run_retention(body: RunBody, principal: Principal = Depends(admin),
                  services: Services = Depends(get_services)) -> dict:
    if not services.db.try_lease("retention", 30 * 60):
        raise HTTPException(409, "A retention run is in progress")
    try:
        return privacy.run_retention(services, dry_run=body.dry_run, triggered_by=principal.email)
    finally:
        services.db.release_lease("retention")


@router.get("/runs")
def runs(kind: str | None = Query(None, pattern="^(retention|erasure)$"), limit: int = Query(30, ge=1, le=200),
         _: Principal = Depends(admin), services: Services = Depends(get_services)) -> list[dict]:
    return privacy.list_runs(services.db, kind, limit)


@router.get("/holds")
def holds(_: Principal = Depends(admin), services: Services = Depends(get_services)) -> list[dict]:
    return privacy.active_holds(services.db)


@router.post("/holds", status_code=201)
def place_hold(body: HoldBody, principal: Principal = Depends(admin),
               services: Services = Depends(get_services)) -> dict:
    try:
        hold = privacy.place_hold(services.db, body.user_id, body.reason.strip(), principal.email)
    except privacy.PrivacyError as exc:
        raise _bad(exc) from exc
    services.db.audit("legal_hold_placed", severity="warning", user_id=principal.user_id, user_email=principal.email,
                      details={"hold_id": hold["id"], "subject_id": body.user_id, "reason": hold["reason"]})
    return hold


@router.delete("/holds/{hold_id}", status_code=204)
def release_hold(hold_id: str, principal: Principal = Depends(admin),
                 services: Services = Depends(get_services)) -> None:
    try:
        hold = privacy.release_hold(services.db, hold_id, principal.email)
    except privacy.PrivacyError as exc:
        raise HTTPException(404, str(exc)) from exc
    services.db.audit("legal_hold_released", severity="warning", user_id=principal.user_id,
                      user_email=principal.email, details={"hold_id": hold_id, "subject_id": hold["user_id"]})


@router.get("/people")
def people(_: Principal = Depends(admin), services: Services = Depends(get_services)) -> list[dict]:
    """Who can be held, exported or erased: names only, no permissions or sign-in details."""
    return [{"user_id": u["id"], "email": u["email"], "name": u["name"], "role": u["role"]}
            for u in services.db.list_users()]


@router.get("/documents")
def documents(_: Principal = Depends(admin), services: Services = Depends(get_services)) -> list[dict]:
    """The record of what is kept: titles and dates only (no content), so a document can be held or expired."""
    policy = privacy.get_policy(services)
    docs = services.db.list_documents()
    synced = services.db.sync_source_of([d["id"] for d in docs])
    return [{"id": d["id"], "title": d["title"], "department": d["department"],
             "classification": d["classification"], "versions": d["versions"], "uploaded_at": d["created_at"],
             "synced": d["id"] in synced, "doc_type": d.get("doc_type"),
             **dict(zip(("keep_days", "rule"), privacy.document_rule(policy, d["department"], d["classification"],
                                                                    d.get("doc_type")), strict=True))}
            for d in sorted(docs, key=lambda d: d["created_at"])]


@router.get("/document-holds")
def document_holds(_: Principal = Depends(admin), services: Services = Depends(get_services)) -> list[dict]:
    return privacy.active_document_holds(services.db)


@router.post("/document-holds", status_code=201)
def place_document_hold(body: DocumentHoldBody, principal: Principal = Depends(admin),
                        services: Services = Depends(get_services)) -> dict:
    try:
        hold = privacy.place_document_hold(services.db, department=body.department, doc_id=body.doc_id,
                                           reason=body.reason.strip(), actor=principal.email)
    except privacy.PrivacyError as exc:
        raise _bad(exc) from exc
    services.db.audit("document_hold_placed", severity="warning", user_id=principal.user_id,
                      user_email=principal.email, doc_ids=[body.doc_id] if body.doc_id else None,
                      details={"hold_id": hold["id"], "department": body.department, "reason": hold["reason"]})
    return hold


@router.delete("/document-holds/{hold_id}", status_code=204)
def release_document_hold(hold_id: str, principal: Principal = Depends(admin),
                          services: Services = Depends(get_services)) -> None:
    try:
        hold = privacy.release_document_hold(services.db, hold_id, principal.email)
    except privacy.PrivacyError as exc:
        raise HTTPException(404, str(exc)) from exc
    services.db.audit("document_hold_released", severity="warning", user_id=principal.user_id,
                      user_email=principal.email,
                      details={"hold_id": hold_id, "department": hold["department"], "series_id": hold["series_id"]})


def _download(data: dict, name: str) -> Response:
    return Response(json.dumps(data, indent=2, default=str), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@router.get("/users/{user_id}/export")
def export_user(user_id: str, principal: Principal = Depends(admin),
                services: Services = Depends(get_services)) -> Response:
    try:
        data = privacy.export_user(services.db, user_id)
    except privacy.PrivacyError as exc:
        raise _bad(exc) from exc
    services.db.audit("personal_data_exported", severity="warning", user_id=principal.user_id,
                      user_email=principal.email, details={"subject_id": user_id, "by": "admin"})
    return _download(data, f"personal-data-{user_id[:8]}.json")


@router.post("/users/{user_id}/erase")
def erase_user(user_id: str, body: EraseBody, principal: Principal = Depends(admin),
               services: Services = Depends(get_services)) -> dict:
    if not body.dry_run:
        user = services.db.get_user(user_id)
        if user and (body.confirm_email or "").strip().lower() != user["email"].lower():
            raise HTTPException(422, "Type the person's email address to confirm")
    try:
        return privacy.erase_user(services, user_id, actor=_actor(principal), reference=body.reference,
                                  dry_run=body.dry_run)
    except privacy.PrivacyError as exc:
        raise _bad(exc) from exc


@router.post("/mentions")
def find_mentions(body: MentionsBody, principal: Principal = Depends(admin),
                  services: Services = Depends(get_services)) -> dict:
    """Where a person is named inside documents and conversations: titles and counts, never the text."""
    try:
        terms = redaction.terms_for(services, body.terms, body.user_id)
        found = redaction.find_mentions(services, terms, body.nearby)
    except privacy.PrivacyError as exc:
        raise _bad(exc) from exc
    services.db.audit("mentions_searched", user_id=principal.user_id, user_email=principal.email,
                      details={"subject_id": body.user_id, "terms": len(terms), "nearby": found["nearby"],
                               "documents": len(found["documents"])})
    return found


@router.post("/mentions/suggest")
def suggest_aliases(body: SuggestBody, principal: Principal = Depends(admin),
                    services: Services = Depends(get_services)) -> dict:
    """Nicknames, initials and roles that probably mean this person, with document counts (never the text)."""
    try:
        terms = redaction.terms_for(services, body.terms, body.user_id)
        aliases = redaction.suggest_aliases(services, terms)
    except privacy.PrivacyError as exc:
        raise _bad(exc) from exc
    services.db.audit("aliases_suggested", user_id=principal.user_id, user_email=principal.email,
                      details={"subject_id": body.user_id, "terms": len(terms), "suggested": len(aliases)})
    return {"aliases": aliases}


@router.post("/mentions/redact")
def redact_mentions(body: RedactBody, principal: Principal = Depends(admin),
                    services: Services = Depends(get_services)) -> dict:
    """Replace the person's name with [redacted] in these documents (every version) and in conversations."""
    try:
        terms = redaction.terms_for(services, body.terms, body.user_id)
        return redaction.redact_mentions(services, terms, body.doc_ids, conversations=body.conversations,
                                         actor=_actor(principal), subject_id=body.user_id, reference=body.reference,
                                         nearby=body.nearby)
    except privacy.PrivacyError as exc:
        raise _bad(exc) from exc


@me_router.get("/me/export")
def export_me(principal: Principal = Depends(get_principal), services: Services = Depends(get_services)) -> Response:
    """Anyone can download what is stored about them."""
    data = privacy.export_user(services.db, principal.user_id)
    services.db.audit("personal_data_exported", user_id=principal.user_id, user_email=principal.email,
                      details={"subject_id": principal.user_id, "by": "self"})
    return _download(data, "my-data.json")
