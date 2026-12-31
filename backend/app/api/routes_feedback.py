"""Feedback review for admins: the queue of rated answers, the reviewer's verdict, diagnosis and export."""

from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import Response

from app import feedback as fb
from app.api.deps import get_services, require
from app.api.schemas import FeedbackReview
from app.security.rbac import Permission, Principal
from app.services import Services

router = APIRouter(prefix="/api/admin/feedback", tags=["feedback review"])
reviewer = require(Permission.REVIEW_FEEDBACK)


def _row(services: Services, feedback_id: str) -> dict:
    row = services.db.get_feedback(feedback_id)
    if row is None:  # also when the user has since deleted the conversation
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Feedback not found")
    return row


@router.get("")
def review_queue(status_: Literal["open", "resolved", "dismissed", "all"] = Query("open", alias="status"),
                 rating: Literal["down", "up", "all"] = "down", limit: int = 50, offset: int = 0,
                 _: Principal = Depends(reviewer), services: Services = Depends(get_services)) -> dict:
    rows = services.db.list_feedback(status=None if status_ == "all" else status_,
                                     rating={"down": -1, "up": 1}.get(rating),
                                     limit=max(1, min(limit, 200)), offset=max(0, offset))
    return {"items": [fb.review_item(r) for r in rows], "counts": services.db.feedback_counts(),
            "reasons": fb.REASONS, "root_causes": fb.ROOT_CAUSES}


@router.get("/summary")
def review_summary(days: int = 30, _: Principal = Depends(reviewer),
                   services: Services = Depends(get_services)) -> dict:
    return fb.summary(services, days=max(1, min(days, 365)))


@router.get("/export")
def export_cases(_: Principal = Depends(reviewer), services: Services = Depends(get_services)) -> Response:
    """Items marked "add to the regression set", as JSON lines for ``scripts/evaluate.py --cases``."""
    cases = []
    for status_ in fb.STATUSES:
        for row in services.db.list_feedback(status=status_, limit=10_000):
            if row.get("add_to_eval") and (case := fb.eval_case(row)) is not None:
                cases.append(case)
    body = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in sorted(cases, key=lambda c: c["id"]))
    return Response(body, media_type="application/x-ndjson",
                    headers={"Content-Disposition": 'attachment; filename="feedback_cases.jsonl"',
                             "Cache-Control": "no-store"})


@router.patch("/{feedback_id}")
def review(feedback_id: str, body: FeedbackReview, request: Request, principal: Principal = Depends(reviewer),
           services: Services = Depends(get_services)) -> dict:
    row = _row(services, feedback_id)
    fields = {k: getattr(body, k) for k in body.model_fields_set}
    if fields.get("status") is None:
        fields.pop("status", None)  # the status can't be cleared, only changed
    if "expected" in fields and fields["expected"] is not None:
        try:
            fields["expected"] = json.dumps(fb.validate_expected(fields["expected"]))
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    if "add_to_eval" in fields:
        fields["add_to_eval"] = int(bool(fields["add_to_eval"]))
    if not fields:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Nothing to change")
    services.db.review_feedback(feedback_id, principal.user_id, **fields)
    updated = services.db.get_feedback(feedback_id) or row
    if updated.get("add_to_eval") and fb.eval_case(updated) is None:
        services.db.review_feedback(feedback_id, principal.user_id, add_to_eval=0)
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "To add it to the regression set, first say what a correct answer contains")
    services.db.audit("feedback_reviewed", user_id=principal.user_id, user_email=principal.email,
                      request_id=getattr(request.state, "request_id", None),
                      details={"feedback_id": feedback_id, "status": updated.get("status"),
                               "root_cause": updated.get("root_cause"),
                               "add_to_eval": bool(updated.get("add_to_eval"))})
    return fb.review_item(updated)


@router.post("/{feedback_id}/diagnose")
def diagnose(feedback_id: str, request: Request, principal: Principal = Depends(reviewer),
             services: Services = Depends(get_services)) -> dict:
    """Search the question again as the asker and with full access. Shows documents the asker can't read, so
    it needs a reviewer who can read every department."""
    if not principal.has(Permission.MANAGE_ALL_DEPARTMENTS):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Diagnosis needs access to every department")
    row = _row(services, feedback_id)
    result = fb.diagnose(services, row)
    services.db.audit("feedback_diagnosed", user_id=principal.user_id, user_email=principal.email,
                      request_id=getattr(request.state, "request_id", None),
                      details={"feedback_id": feedback_id, "verdict": result["verdict"],
                               "hidden_matches": result.get("hidden_matches", 0)})
    return result
