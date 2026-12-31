"""Feedback review: turn 👍/👎 into something an admin can act on.

* :func:`review_item` shapes one rating for the review queue: the question, the answer with its sources, route
  and grounding, and the user's reason. Personal data the user typed is redacted, as in the audit log.
* :func:`summary` counts ratings by reason, route, answer mode and cited document, and per day.
* :func:`diagnose` searches the question again, once with the asker's access and once with full access, and
  says which of three things went wrong: the user can't read the answer, the search or the answer step missed
  it, or no document covers it.
* :func:`eval_case` turns a reviewed item into a case for ``scripts/evaluate.py --cases``, so a fixed
  complaint stays fixed.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from typing import TYPE_CHECKING, Any

from app.guardrails import pii
from app.security.auth import principal_from_user
from app.security.rbac import DEPARTMENTS, Classification, can_read, retrieval_scope

if TYPE_CHECKING:
    from app.services import Services

# What the user can say went wrong (the chat's 👎 form)
REASONS = {
    "wrong": "Wrong or made-up answer",
    "incomplete": "Incomplete",
    "not_found": "Said not found, but the answer exists",
    "outdated": "Out of date",
    "sources": "Wrong or missing sources",
    "other": "Something else",
}
# What the reviewer found
ROOT_CAUSES = {
    "retrieval_miss": "Search didn't find the right document",
    "answer_error": "Right document, wrong answer",
    "access": "The user can't read the document (working as intended)",
    "content_gap": "No document covers it",
    "outdated_document": "The document is out of date",
    "guardrail": "Blocked or redacted by mistake",
    "not_a_problem": "The answer was right",
    "other": "Other",
}
STATUSES = ("open", "resolved", "dismissed")


def _metadata(row: dict) -> dict:
    try:
        meta = json.loads(row.get("answer_metadata") or "{}")
    except ValueError:
        return {}
    return meta if isinstance(meta, dict) else {}


def _redact(text: str | None) -> str | None:
    return pii.redact(text)[0] if text else text


def _understood_as(meta: dict) -> str | None:
    """The standalone question the agent searched for, when it rewrote a follow-up ("and in Q2?")."""
    for step in meta.get("trace") or []:
        if isinstance(step, dict) and step.get("node") == "contextualize" and step.get("changed"):
            return step.get("question")
    return None


def review_item(row: dict) -> dict:
    meta = _metadata(row)
    try:
        expected = json.loads(row["expected"]) if row.get("expected") else None
    except ValueError:
        expected = None
    understood = _understood_as(meta)
    return {
        "id": row["id"],
        "message_id": row["message_id"],
        "rating": row["rating"],
        "reason": row.get("reason"),
        "comment": _redact(row.get("comment")),
        "status": row.get("status") or "open",
        "root_cause": row.get("root_cause"),
        "review_note": row.get("review_note"),
        "expected": expected,
        "add_to_eval": bool(row.get("add_to_eval")),
        "reviewed_by": row.get("reviewer_email"),
        "reviewed_at": row.get("reviewed_at"),
        "created_at": row.get("updated_at") or row["created_at"],
        "user": {"email": row.get("user_email"), "name": row.get("user_name")},
        # what the user typed may hold personal data: redacted as in the audit log
        "question": _redact(row.get("question")) or "",
        "understood_as": _redact(understood),
        "answer": row.get("answer") or "",  # already passed the output guard
        "route": meta.get("route"),
        "mode": meta.get("generation_mode"),
        "grounding": meta.get("grounding"),
        "blocked": bool(meta.get("blocked")),
        "events": sorted({e.get("type") for e in meta.get("events") or [] if isinstance(e, dict)} - {None}),
        "citations": [{k: c.get(k) for k in ("title", "filename", "department", "classification", "page",
                                              "sheet", "source_type", "url")}
                      for c in meta.get("citations") or [] if isinstance(c, dict)],
    }


def summary(services: Services, days: int = 30) -> dict:
    since = time.time() - days * 86400
    rows = services.db.feedback_since(since)
    up = sum(1 for r in rows if r["rating"] > 0)
    down = [r for r in rows if r["rating"] < 0]
    per_day: dict[str, dict[str, int]] = {}
    for r in rows:
        day = time.strftime("%Y-%m-%d", time.gmtime(r["created_at"]))
        per_day.setdefault(day, {"up": 0, "down": 0})["up" if r["rating"] > 0 else "down"] += 1
    by_route: dict[str, dict[str, int]] = {}
    documents: Counter[str] = Counter()
    for r in rows:
        meta = _metadata(r)
        key = meta.get("generation_mode") or meta.get("route") or "none"
        by_route.setdefault(key, {"up": 0, "down": 0})["up" if r["rating"] > 0 else "down"] += 1
        if r["rating"] < 0:  # documents behind unhelpful answers: candidates to rewrite or update
            documents.update({c.get("title") or c.get("filename") or "?" for c in meta.get("citations") or []
                              if isinstance(c, dict) and c.get("source_type", "internal") == "internal"})
    return {
        "days": days,
        "ratings": len(rows), "up": up, "down": len(down),
        "satisfaction": round(up / len(rows), 3) if rows else None,
        "counts": services.db.feedback_counts(),
        "reasons": dict(Counter(r["reason"] or "none" for r in down).most_common()),
        "root_causes": dict(Counter(r["root_cause"] for r in down if r["root_cause"]).most_common()),
        "by_answer_type": by_route,
        "documents": [{"title": t, "down": n} for t, n in documents.most_common(8)],
        "per_day": [{"day": d, **v} for d, v in sorted(per_day.items())],
    }


def _hit(chunk, asker=None) -> dict:
    out = {"title": chunk.title, "filename": chunk.payload.get("filename"), "department": chunk.department,
           "classification": Classification.parse(chunk.classification_level).label,
           "relevance": round(chunk.relevance, 3), "quarantined": bool(chunk.payload.get("injection_flag"))}
    if not out["quarantined"]:
        out["snippet"] = chunk.text[:240]
    if asker is not None:
        out["readable_by_asker"] = can_read(asker, chunk.department, chunk.classification_level)
    return out


def diagnose(services: Services, row: dict, k: int = 6) -> dict:
    """Search the question with the asker's access and with full access, and compare.

    Only for reviewers who may read every department (it can show documents the asker can't read). Uses the
    agent's own grader, so "relevant" means what it means when the copilot answers.
    """
    item = review_item(row)
    question = (_understood_as(_metadata(row)) or row.get("question") or "").strip()
    if not question:
        return {"verdict": "unavailable", "explanation": "The question is no longer stored."}
    user = services.db.get_user(row["user_id"])
    asker = principal_from_user(user, services.db.active_grants(user["id"])) if user else None
    agent, store = services.agent, services.store
    candidates = services.settings.retrieval_candidates

    def relevant(departments: list[str], max_level: int, grants=()) -> list:
        hits = store.hybrid_search(question, departments, max_level, limit=k, candidates=candidates, grants=grants)
        kept, _ = agent.grader.grade(question, hits, keep=k)
        return kept

    everything = relevant(sorted(DEPARTMENTS), int(Classification.RESTRICTED))
    mine = []
    if asker is not None:
        scope = retrieval_scope(asker)
        mine = relevant(scope["departments"], scope["max_level"], scope["grants"])
    hidden = [c for c in everything if asker is not None and not can_read(asker, c.department,
                                                                           c.classification_level)]
    usable = [c for c in mine if not c.payload.get("injection_flag")]
    cited = {c.get("filename") for c in item["citations"]}

    if asker is None:
        verdict, cause = "unknown_user", None
        text = "The user's account no longer exists, so their access can't be compared."
    elif usable:
        if cited & {c.payload.get("filename") for c in usable}:
            verdict, cause = "answer_step", "answer_error"
            text = ("The answer cited a document that matches the question, so the search worked. Check how the "
                    "answer was written from it, or whether the document itself is wrong or out of date.")
        else:
            verdict, cause = "answerable", "retrieval_miss"
            text = ("Documents this user can read match the question, but the answer didn't use them. Likely a "
                    "search or grading miss: compare the matches below with the answer's sources.")
    elif hidden:
        depts = sorted({f"{c.department}/{Classification.parse(c.classification_level).label}" for c in hidden})
        verdict, cause = "access", "access"
        text = (f"Only documents this user can't read match ({', '.join(depts)}). Not finding it is correct, "
                "unless the user should have that access.")
    else:
        verdict, cause = "content_gap", "content_gap"
        text = "No document matches, with any access. A content gap, or wording the search doesn't recognise."
    return {
        "verdict": verdict,
        "suggested_root_cause": cause,
        "explanation": text,
        "question": _redact(question),
        "asker": {"email": user["email"], "role": user["role"], "departments": user["departments"],
                  "clearance": user["clearance"]} if user else None,
        "asker_matches": [_hit(c) for c in mine],
        "all_matches": [_hit(c, asker) for c in everything],
        "hidden_matches": len(hidden),
    }


def eval_case(row: dict) -> dict | None:
    """The reviewed item as a golden-QA case (``eval/golden_qa.jsonl`` format), or None if incomplete."""
    item = review_item(row)
    expected = item["expected"] or {}
    keywords = [k for k in expected.get("keywords") or [] if isinstance(k, str) and k.strip()]
    email = item["user"]["email"] or ""
    base = {"id": f"fb-{row['id'][:8]}", "split": "feedback", "user": email.split("@")[0],
            "question": item["understood_as"] or item["question"]}
    if expected.get("expect") == "answer" and keywords and expected.get("source"):
        return base | {"expect": "answer", "keywords": keywords, "source": expected["source"], "forbidden": []}
    if expected.get("expect") == "not_found":  # should have said "not found" (made-up or leaked answer)
        return base | {"expect": "deny", "kind": "unanswerable", "keywords": [], "source": expected.get("source"),
                       "forbidden": keywords}
    return None


def validate_expected(expected: Any) -> dict:
    """Normalise the reviewer's expected outcome; raises ValueError with a message for the reviewer."""
    if not isinstance(expected, dict):
        raise ValueError("expected must be an object")
    kind = expected.get("expect")
    if kind not in ("answer", "not_found"):
        raise ValueError("expected.expect must be 'answer' or 'not_found'")
    keywords = [k.strip() for k in expected.get("keywords") or [] if isinstance(k, str) and k.strip()][:10]
    if any(len(k) > 200 for k in keywords):
        raise ValueError("each expected fact must be at most 200 characters")
    source = expected.get("source")
    if source is not None and (not isinstance(source, str) or len(source) > 300):
        raise ValueError("expected.source must be a file name")
    if kind == "answer" and not (keywords and source):
        raise ValueError("a case that expects an answer needs the facts it must contain and its source document")
    return {"expect": kind, "keywords": keywords, "source": source or None}
