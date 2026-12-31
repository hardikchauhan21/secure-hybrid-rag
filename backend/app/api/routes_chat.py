"""Chat, streaming, conversations and feedback endpoints."""

from __future__ import annotations

import dataclasses
import json
import logging
import time
from collections.abc import Iterator

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from app import freshness
from app.agent.components import NOT_FOUND_ANSWER
from app.analytics import chat_outcome
from app.api.deps import get_services, require
from app.api.ratelimit import RateLimiter
from app.api.schemas import ChatRequest, ChatResponse, FeedbackRequest
from app.guardrails import pii
from app.observability.metrics import observe_agent_run
from app.security.rbac import Permission, Principal, can_read
from app.services import Services

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["chat"])


def _limiter(request: Request) -> RateLimiter:
    return request.app.state.chat_limiter


def _check_rate(request: Request, principal: Principal) -> None:
    allowed, retry = _limiter(request).check(principal.user_id)
    if not allowed:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Rate limit exceeded",
                            headers={"Retry-After": str(int(retry) + 1)})


def _prepare(services: Services, principal: Principal, body: ChatRequest) -> tuple[str, list[dict]]:
    if body.conversation_id:
        conv = services.db.get_conversation(body.conversation_id, principal.user_id)
        if conv is None:  # also covers other users' conversations (no IDOR, no existence oracle)
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
        conv_id = conv["id"]
    else:
        title, _ = pii.redact(body.question, include_low_risk=True)
        conv_id = services.db.create_conversation(principal.user_id, title[:80])
    n = services.settings.history_turns * 2
    history = [  # in English: what the pipeline worked with when a turn was translated
        {"role": m["role"], "content": m["metadata"].get("question_en") or m["metadata"].get("answer_en")
         or m["content"]}
        for m in services.db.get_messages(conv_id, limit=n)
        if not m["metadata"].get("blocked")  # never feed refused turns back into the model
        and _still_readable(principal, m["metadata"])
    ]
    return conv_id, history


def _still_readable(principal: Principal, metadata: dict) -> bool:
    """An earlier answer goes back to the model only if the user can still read all its sources.

    Access shrinks: a temporary grant ends, or the IdP moves someone out of a group. The answer stays in their
    conversation (they saw it), but it must not let the model keep answering from data they've lost.
    """
    return all(
        can_read(principal, c["department"], c.get("classification") or "restricted")
        for c in metadata.get("citations") or []
        if c.get("source_type", "internal") == "internal" and c.get("department")
    )


def _mark_granted(principal: Principal, citations: list[dict]) -> list[str]:
    """Flag sources the user could read only through a temporary grant; returns their doc IDs (for the audit)."""
    if not principal.grants:
        return []
    base = dataclasses.replace(principal, grants=frozenset())
    used = []
    for c in citations:
        if c.get("source_type") == "internal" and c.get("department") and not can_read(
                base, c["department"], c.get("classification") or "restricted"):
            c["via_grant"] = True
            used.append(c.get("doc_id"))
    return sorted({d for d in used if d})


def _add_freshness(services: Services, state: dict) -> None:
    """Version and dates on each internal source; dates on disagreeing sources; an event for stale ones."""
    citations = state.get("citations") or []
    events = state.get("events") or []
    ids = [c["doc_id"] for c in citations if c.get("doc_id") and c.get("source_type") == "internal"]
    ids += [e[side]["doc_id"] for e in events if e.get("type") == "sources_disagree" for side in ("a", "b")]
    docs = services.db.documents_by_ids(ids)
    stale_after = services.settings.document_stale_days
    stale = {}
    for c in citations:
        d = docs.get(c.get("doc_id") or "")
        if d is None or c.get("source_type") != "internal":
            continue
        c.update(version=d.get("version") or 1, updated_at=d["created_at"],
                 effective_date=freshness.iso_date(d.get("effective_at")),
                 stale=freshness.staleness(d, stale_after))
        if c["stale"]:
            stale[d["id"]] = {"doc_id": d["id"], "title": d["title"], "reason": c["stale"]}
    for e in events:
        if e.get("type") != "sources_disagree":
            continue
        for side in ("a", "b"):
            d = docs.get(e[side]["doc_id"])
            if d:
                e[side]["date"] = freshness.iso_date(d.get("effective_at") or d["created_at"])
        da, db_ = (docs.get(e[s]["doc_id"]) for s in ("a", "b"))
        if da and db_:
            ta, tb = (x.get("effective_at") or x["created_at"] for x in (da, db_))
            if abs(ta - tb) >= 86400:  # same day: no "newer" to point to
                e["newer"] = "a" if ta > tb else "b"
            for side, this, other in (("a", da, db_), ("b", db_, da)):
                if this.get("suggested_replaces") == other["id"]:
                    e["says_replaces"] = side  # "Ethics Memo says it replaces the Gifts Policy"
    if stale:
        events.append({"type": "stale_source", "sources": list(stale.values())})
    state["events"] = events


SECURITY_EVENTS = frozenset({"input_blocked", "output_blocked", "rbac_violation_prevented", "context_quarantined",
                             "web_egress_blocked"})


def record_chat(services: Services, principal: Principal, state: dict, latency_ms: float, *,
                request_id: str | None = None, via_grant: list[str] | None = None, ts: float | None = None) -> None:
    """The audit trail of one chat turn: a ``chat`` row (which the analytics read) and one per security event."""
    blocked = bool(state.get("blocked"))
    services.db.audit(
        "chat", severity="warning" if blocked else "info", request_id=request_id, user_id=principal.user_id,
        user_email=principal.email, query=pii.redact(state.get("question_original") or state.get("question", ""))[0],
        route=state.get("route") or ("blocked" if blocked else None),
        blocked=blocked, reasons=[e["type"] for e in state.get("events", [])],
        doc_ids=sorted({c["doc_id"] for c in state.get("citations", []) if c.get("doc_id")}),
        latency_ms=latency_ms, ts=ts,
        details={"input": state.get("input_verdict"), "output": state.get("output_verdict") or {},
                 "mode": state.get("generation_mode"), "outcome": chat_outcome(state, NOT_FOUND_ANSWER),
                 "departments": sorted(principal.departments), **({"via_grant": via_grant} if via_grant else {}),
                 **({"cache": state["cache"]["status"]} if state.get("cache") else {}),
                 **({"language": state["language"]} if state.get("language", "en") != "en" else {}),
                 **({"question_en": pii.redact(state.get("question", ""))[0]} if state.get("question_original")
                    else {})},
    )
    for event in state.get("events", []):
        if event["type"] in SECURITY_EVENTS:
            services.db.audit(f"security.{event['type']}", severity="warning", request_id=request_id,
                              user_id=principal.user_id, user_email=principal.email, blocked=True, details=event,
                              ts=ts)


def _finalize(services: Services, request: Request, principal: Principal, conv_id: str, state: dict,
              started: float) -> ChatResponse:
    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    _add_freshness(services, state)
    via_grant = _mark_granted(principal, state.get("citations", []))
    verdict = state.get("output_verdict") or {}
    blocked = bool(state.get("blocked"))
    meta = {
        "citations": state.get("citations", []), "route": state.get("route"), "blocked": blocked,
        "events": state.get("events", []), "trace": state.get("trace", []), "grounding": verdict.get("grounding"),
        "generation_mode": state.get("generation_mode"), "cache": state.get("cache"),
        **_language_fields(state),
    }
    translated = bool(state.get("question_original"))
    stored_question = state.get("question_original") or state.get("question", "")
    services.db.add_message(conv_id, "user", stored_question,
                            {"blocked": blocked, **({"question_en": state["question"]} if translated else {})})
    message_id = services.db.add_message(conv_id, "assistant", state.get("answer", ""), meta)
    record_chat(services, principal, state, latency_ms, request_id=getattr(request.state, "request_id", None),
                via_grant=via_grant)
    observe_agent_run(state, latency_ms / 1000)
    return ChatResponse(
        conversation_id=conv_id, message_id=message_id, answer=state.get("answer", ""),
        citations=state.get("citations", []), route=state.get("route"), route_reason=state.get("route_reason"),
        blocked=blocked, block_reason=state.get("block_reason") or None,
        generation_mode=state.get("generation_mode"), grounding=verdict.get("grounding"),
        events=state.get("events", []), trace=state.get("trace", []), input_verdict=state.get("input_verdict"),
        latency_ms=latency_ms, cache=_public_cache(state.get("cache")), **_language_fields(state),
    )


def _language_fields(state: dict) -> dict:
    """For a question in another language: the language, and the English question and answer."""
    lang = state.get("language") or "en"
    if lang == "en":
        return {}
    out: dict = {"language": lang}
    if state.get("question_original"):
        out["question_en"] = state.get("question", "")
    if state.get("answer_en"):
        out["answer_en"] = state["answer_en"]
    return out


def _public_cache(info: dict | None) -> dict | None:
    """What the asker sees: whether the answer was reused and how it matched (never who asked before, or when)."""
    if not info:
        return None
    return {k: info[k] for k in ("status", "match", "similarity") if k in info}


@router.post("/chat", response_model=ChatResponse)
def chat(body: ChatRequest, request: Request, principal: Principal = Depends(require(Permission.CHAT)),
         services: Services = Depends(get_services)) -> ChatResponse:
    _check_rate(request, principal)
    started = time.perf_counter()
    conv_id, history = _prepare(services, principal, body)
    state = services.agent.invoke(principal, body.question, history=history, allow_web=body.allow_web,
                                  request_id=getattr(request.state, "request_id", ""))
    return _finalize(services, request, principal, conv_id, state, started)


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


@router.post("/chat/stream")
def chat_stream(body: ChatRequest, request: Request, principal: Principal = Depends(require(Permission.CHAT)),
                services: Services = Depends(get_services)) -> StreamingResponse:
    """Server-Sent Events: ``step`` per agent node, then ``token`` chunks, then ``final``.

    The answer is only released *after* the output guardrails ran, so a partially
    streamed answer can never leak something the guard would have blocked.
    """
    _check_rate(request, principal)
    started = time.perf_counter()
    conv_id, history = _prepare(services, principal, body)

    def events() -> Iterator[str]:
        final_state: dict = {}
        try:
            yield _sse("start", {"conversation_id": conv_id})
            for node, update in services.agent.stream(principal, body.question, history=history,
                                                      allow_web=body.allow_web,
                                                      request_id=getattr(request.state, "request_id", "")):
                if node == "__final__":
                    final_state = update
                    continue
                for step in update.get("trace", []):
                    yield _sse("step", step)
            response = _finalize(services, request, principal, conv_id, final_state, started)
            answer = response.answer
            for i in range(0, len(answer), 24):
                yield _sse("token", {"text": answer[i:i + 24]})
            yield _sse("final", response.model_dump())
        except Exception:
            logger.exception("streaming chat failed")
            yield _sse("error", {"detail": "Internal error while answering"})

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/conversations")
def list_conversations(principal: Principal = Depends(require(Permission.CHAT)),
                       services: Services = Depends(get_services)) -> list[dict]:
    return services.db.list_conversations(principal.user_id)


@router.get("/conversations/{conversation_id}")
def get_conversation(conversation_id: str, principal: Principal = Depends(require(Permission.CHAT)),
                     services: Services = Depends(get_services)) -> dict:
    conv = services.db.get_conversation(conversation_id, principal.user_id)
    if conv is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
    ratings = services.db.ratings_for_conversation(conversation_id, principal.user_id)
    messages = [m | ({"feedback": ratings[m["id"]]} if m["id"] in ratings else {})
                for m in services.db.get_messages(conversation_id)]
    return {**conv, "messages": messages}


@router.delete("/conversations/{conversation_id}", status_code=204)
def delete_conversation(conversation_id: str, principal: Principal = Depends(require(Permission.CHAT)),
                        services: Services = Depends(get_services)) -> None:
    if not services.db.delete_conversation(conversation_id, principal.user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")


@router.post("/feedback", status_code=204)
def feedback(body: FeedbackRequest, principal: Principal = Depends(require(Permission.CHAT)),
             services: Services = Depends(get_services)) -> None:
    if services.db.message_owner(body.message_id) != principal.user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Message not found")
    if body.rating > 0 and (body.reason or body.comment):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "A reason is only for unhelpful answers")
    services.db.upsert_feedback(body.message_id, principal.user_id, body.rating, body.comment, body.reason)
    entry = (services.db.message_metadata(body.message_id).get("cache") or {}).get("entry_id")
    if body.rating < 0 and entry:  # an answer someone found unhelpful is not handed to anyone else
        services.db.cache_delete(ids=[entry])
