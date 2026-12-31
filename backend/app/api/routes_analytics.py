"""Usage analytics and the knowledge-gap report (admins)."""

from __future__ import annotations

import csv
import io
import time
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response

from app import analytics
from app.agent.components import NOT_FOUND_ANSWER
from app.api.deps import get_services, require
from app.security.auth import principal_from_user
from app.security.rbac import DEPARTMENTS, Classification, Permission, Principal, can_read
from app.services import Services

router = APIRouter(prefix="/api/admin/analytics", tags=["analytics"])
# aggregate counts: anyone who may read the audit log
viewer = require(Permission.VIEW_AUDIT)
# the gap report quotes other people's questions (redacted), like the feedback review queue
gap_reviewer = require(Permission.REVIEW_FEEDBACK)
MAX_CHECKED = 25  # topics checked for coverage per report

Days = Query(30, ge=1, le=365)
TzOffset = Query(0, ge=-840, le=840, description="minutes east of UTC, for daily buckets in the viewer's time zone")


@router.get("")
def dashboard(days: int = Days, tz_offset: int = TzOffset, _: Principal = Depends(viewer),
              services: Services = Depends(get_services)) -> dict:
    db = services.db
    until = time.time()
    since = until - days * 86400
    before = since - days * 86400  # the previous window, for "vs. previous period"
    return analytics.summarize(
        db.chat_audit_rows(before), db.security_audit_rows(since), db.feedback_ratings(before),
        db.user_departments(), since=since, until=until, offset_min=tz_offset,
    )


def _gaps(services: Services, days: int, min_people: int, *, include_askers: bool = False) -> dict:
    db = services.db
    rows = db.chat_audit_rows(time.time() - days * 86400, outcome="not_found", limit=analytics.MAX_GAP_QUESTIONS,
                              exclude_erased=True)
    embedder = services.store.embedder
    return analytics.knowledge_gaps(
        rows, embedder.embed_documents, threshold=services.settings.knowledge_gap_similarity,
        user_departments=db.user_departments(), min_askers=min_people, include_askers=include_askers,
    ) | {"days": days}


@router.get("/gaps")
def knowledge_gaps(days: int = Query(90, ge=1, le=365), min_people: int = Query(1, ge=1, le=100),
                   principal: Principal = Depends(gap_reviewer), services: Services = Depends(get_services)) -> dict:
    """Unanswered questions grouped by topic. For reviewers who may read every department, each of the top
    topics is also checked: is a document missing, or do the askers lack access to one that exists?"""
    return _report(services, principal, days, min_people)


@router.get("/gaps.csv")
def export_gaps(days: int = Query(90, ge=1, le=365), min_people: int = Query(1, ge=1, le=100),
                principal: Principal = Depends(gap_reviewer), services: Services = Depends(get_services)) -> Response:
    report = _report(services, principal, days, min_people)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["topic", "people", "times_asked", "finding", "example_question", "other_wordings",
                     "departments", "first_asked", "last_asked"])
    day = lambda ts: datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")  # noqa: E731
    for t in report["topics"]:
        # a leading = + - @ would make spreadsheet apps run the cell as a formula
        safe = lambda s: "'" + s if s[:1] in "=+-@\t\r" else s  # noqa: E731
        finding = {"missing": "no document", "access": "askers lack access", "covered": "now covered"}.get(
            t.get("coverage", {}).get("verdict"), "")
        writer.writerow([safe(t["label"]), t["people"], t["asked"], finding, safe(t["question"]),
                         " | ".join(safe(e) for e in t["examples"][1:]),
                         "; ".join(f"{d}: {n}" for d, n in t["departments"].items()),
                         day(t["first_asked"]), day(t["last_asked"])])
    services.db.audit("knowledge_gaps_exported", user_id=principal.user_id, user_email=principal.email,
                      details={"days": days, "topics": len(report["topics"])})
    return Response(out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="knowledge_gaps_{days}d.csv"'})


def _coverage(services: Services, topic: dict, askers: dict[str, Principal]) -> dict:
    """Is the topic a missing document, or do documents exist that the people asking can't read?

    Searches every department with the agent's own grader, so only for reviewers who may read everything.
    """
    question = topic["question"]
    people = [askers[u] for u in topic.pop("asker_ids") if u in askers]
    # Covered: the copilot now answers it for someone who asked (a document was added, or access granted).
    # Try a few askers with different access, not all of them.
    tried: set[tuple] = set()
    for p in people:
        access = (p.departments, p.clearance, p.grants)
        if access in tried or len(tried) >= 3:
            continue
        tried.add(access)
        state = services.agent.invoke(p, question, allow_web=False)
        if analytics.chat_outcome(state, NOT_FOUND_ANSWER) == "answered":
            sources = {c["doc_id"]: {"doc_id": c["doc_id"], "title": c["title"], "department": c.get("department"),
                                     "classification": c.get("classification")}
                       for c in state.get("citations", []) if c.get("doc_id")}
            return {"verdict": "covered", "answer": state.get("answer", "")[:400], "matches": list(sources.values())}
    hits = services.store.hybrid_search(question, sorted(DEPARTMENTS), int(Classification.RESTRICTED), limit=6,
                                        candidates=services.settings.retrieval_candidates)
    kept, _ = services.agent.grader.grade(question, hits, keep=6)
    matches: dict[str, dict] = {}
    for c in kept:
        if c.payload.get("injection_flag") or c.doc_id in matches:
            continue
        matches[c.doc_id] = {"doc_id": c.doc_id, "title": c.title, "department": c.department,
                             "classification": Classification.parse(c.classification_level).label,
                             "askers_who_can_read": sum(can_read(p, c.department, c.classification_level)
                                                        for p in people)}
    found = list(matches.values())
    if found and not any(m["askers_who_can_read"] for m in found):
        # not answering was right; they may need access, or a version of the document for a wider audience
        return {"verdict": "access", "matches": found}
    # nothing matches, or only related documents they can read that don't answer it
    return {"verdict": "missing", "matches": found}


def _report(services: Services, principal: Principal, days: int, min_people: int) -> dict:
    check = principal.has(Permission.MANAGE_ALL_DEPARTMENTS)
    report = _gaps(services, days, min_people, include_askers=check)
    if check:
        users = services.db.list_users()
        askers = {u["id"]: principal_from_user(u, services.db.active_grants(u["id"])) for u in users}
        for topic in report["topics"][:MAX_CHECKED]:
            topic["coverage"] = _coverage(services, topic, askers)
        for topic in report["topics"]:
            topic.pop("asker_ids", None)
        services.db.audit("knowledge_gaps_checked", user_id=principal.user_id, user_email=principal.email,
                          details={"days": days, "topics": min(len(report["topics"]), MAX_CHECKED)})
    return report
