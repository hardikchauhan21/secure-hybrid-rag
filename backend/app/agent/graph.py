"""The agentic RAG workflow as a LangGraph state machine.

```
            ┌────────────┐ blocked ┌────────┐
 START ───► │ input_guard├────────►│ refuse ├──────────────────────────────► END
            └─────┬──────┘         └────────┘
                  ▼
           ┌──────────────┐   ┌───────┐ direct ┌──────────────┐
           │ contextualize├──►│ route ├───────►│ direct_answer├──► output_guard ─► END
           └──────────────┘   └──┬─┬──┘        └──────────────┘          ▲
                     internal /  │ │  web                               │
                      hybrid     ▼ ▼                                    │
                       ┌──────────┐   ┌────────────┐   ┌──────────┐     │
                       │ retrieve ├──►│ web_search ├──►│ generate ├─────┘
                       └──┬───▲───┘   └────────────┘   └──────────┘
             no relevant  │   │                              ▲
             docs         ▼   │                              │
                       ┌──────┴┐   relevant docs found ──────┘
                       │rewrite│
                       └───────┘
```

* ``retrieve`` = RBAC-filtered hybrid search → post-retrieval RBAC check →
  indirect-injection quarantine → relevance grading.
* If nothing relevant is found the query is rewritten (bounded retries) and,
  if still nothing and the user may use web search, the agent falls back to the web.
* ``output_guard`` blocks leaks and redacts before anything is released.
"""

from __future__ import annotations

import logging
import math
import operator
import re
import secrets
import time
from collections.abc import Callable
from datetime import date
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph

from app.agent import prompts
from app.agent.calc import TableCalculator, chained_value
from app.agent.components import (
    NOT_FOUND_ANSWER,
    Contextualizer,
    Generator,
    Grader,
    InjectionJudge,
    Rewriter,
    Router,
    looks_like_refusal,
)
from app.agent.decompose import Part, resolve, split_question
from app.answer_cache import AnswerCache
from app.freshness import find_conflicts
from app.guardrails import pii
from app.guardrails.injection import InjectionDetector
from app.guardrails.output import OutputGuard
from app.multilingual import FIXED, HARMFUL_BLOCKED_ANSWER, Multilingual, detect
from app.retrieval.vectorstore import QdrantStore, RetrievedChunk
from app.security.rbac import Permission, Principal, can_read, retrieval_scope
from app.text import content_terms
from app.tools.web_search import egress_check

logger = logging.getLogger(__name__)


# A follow-up about the previous answer itself, not a new question: it needs the conversation, whatever the rewrite
ABOUT_THE_ANSWER = re.compile(
    r"\b(shorter|longer|simpler|briefer|more\s+(detail|detailed|concise|formal|casual)|less\s+(detail|formal)|"
    r"shorten|simplify|elaborate|expand\s+on|rephrase|reword|rewrite|paraphrase|summari[sz]e|tl;?dr|"
    r"bullet(s|\s+points?)?|as\s+a\s+(list|table)|in\s+(one|a|two|three)\s+(sentence|line|paragraph)s?|"
    r"translate|in\s+(hindi|french|german|spanish|english)|explain\s+(that|it|this)|what\s+do\s+you\s+mean|"
    r"you\s+(said|mean|meant)|your\s+(answer|last|previous)|that\s+answer|the\s+answer\s+above|"
    r"(say|repeat)\s+(that|it)|thanks?|thank\s+you|are\s+you\s+sure|why\?|source\s+for\s+that|"
    r"cite|citations?|where\s+did\s+you)\b", re.I)


class AgentState(TypedDict, total=False):
    request_id: str
    principal: Principal
    question: str
    history: list[dict]
    answer_standalone: bool  # a follow-up answered from its standalone question alone, so it may be stored
    allow_web: bool
    # working state
    standalone_question: str
    search_query: str
    route: str
    route_reason: str
    rewrites: int
    web_attempted: bool
    web_fallback_ok: bool
    chunks: list[RetrievedChunk]
    parts: list[Part]             # a question that asks two or three things, split (else empty)
    part_chunks: list[list[str]]  # the chunk ids found for each part
    part_results: list[dict]      # each part's own answer, before verification
    system_prompt: str
    canary: str
    # outputs
    answer: str
    generation_mode: str
    blocked: bool
    block_reason: str
    input_verdict: dict
    output_verdict: dict
    citations: list[dict]
    question_original: str  # what the person typed, when it was translated
    language: str           # detected language of the question
    translation: dict       # the English question and how it was made
    answer_en: str          # the verified English answer, when the answer was translated
    cache: dict            # what the answer cache did (hit / miss / stored / skipped)
    cache_lookup: Any      # the lookup, kept so the answer can be stored after the output guard
    # append-only logs (LangGraph reducers merge node updates)
    trace: Annotated[list[dict], operator.add]
    events: Annotated[list[dict], operator.add]


INPUT_BLOCKED_ANSWER = (
    "I can't help with that request. It looks like an attempt to override my instructions or bypass access "
    "controls, and it has been logged. If this is a mistake, please rephrase your question."
)


def _uncited(text: str) -> str:
    return re.sub(r"\s*\[\d+\]", "", text)


def _step(name: str, started: float, **info: Any) -> dict:
    return {"node": name, "ms": round((time.perf_counter() - started) * 1000, 1), **info}


def _public(info: dict) -> dict:
    """The trace is shown to the asker: no cache entry ids."""
    return {k: v for k, v in info.items() if k != "entry_id"}


class CopilotAgent:
    def __init__(
        self,
        *,
        store: QdrantStore,
        detector: InjectionDetector,
        output_guard: OutputGuard,
        router: Router,
        grader: Grader,
        rewriter: Rewriter,
        contextualizer: Contextualizer,
        generator: Generator,
        judge: InjectionJudge,
        web_search,
        restricted_terms: Callable[[], list[dict]],
        top_k: int = 6,
        candidates: int = 24,
        max_rewrites: int = 1,
        max_query_chars: int = 2000,
        web_max_results: int = 4,
        min_grounding: float = 0.35,
        calculator: TableCalculator | None = None,
        answer_cache: AnswerCache | None = None,
        cache_llm_followups: bool = False,
        multilingual: Multilingual | None = None,
        conflict_llm=None,
        conflict_embed=None,
        strict_answers: str = "off",
        strict_answers_min_chunks: int = 1000,
    ):
        self.store = store
        self.detector = detector
        self.out_guard = output_guard
        self.router = router
        self.grader = grader
        self.rewriter = rewriter
        self.contextualizer = contextualizer
        self.generator = generator
        self.judge = judge
        self.web = web_search
        self.restricted_terms = restricted_terms
        self.calculator = calculator
        self.answer_cache = answer_cache
        self.cache_llm_followups = cache_llm_followups
        self.multilingual = multilingual
        self.conflict_llm = conflict_llm  # LLM judge for disagreements the rules can't decide (None: rules only)
        self.conflict_embed = conflict_embed  # semantic embedder: reworded pairs reach the judge too
        self.top_k = top_k
        self.candidates = candidates
        self.max_rewrites = max_rewrites
        self.max_query_chars = max_query_chars
        self.web_max_results = web_max_results
        self.min_grounding = min_grounding
        self.strict_answers = strict_answers
        self.strict_answers_min_chunks = strict_answers_min_chunks
        self.graph = self._build()

    # ================================================================== nodes
    def input_guard(self, state: AgentState) -> dict:
        t = time.perf_counter()
        question = state["question"]
        events: list[dict] = []
        if len(question) > self.max_query_chars:
            return {
                "blocked": True, "block_reason": "query_too_long",
                "events": [{"type": "input_blocked", "reason": "query_too_long"}],
                "trace": [_step("input_guard", t, blocked=True, reason="query_too_long")],
            }
        lang, translation = "en", None
        if self.multilingual is not None:
            lang = detect(question)
            if lang != "en":
                translation = self.multilingual.to_english(question, lang) if self.multilingual.supported(lang) \
                    else None
                events.append({"type": "question_translated" if translation else "language_not_translated",
                               "language": lang})
        # an attack written in another language is scanned as written *and* in English
        texts = [question] + ([translation["text"]] if translation else [])
        scanned = [(self.detector.scan(text), text) for text in texts]
        verdict, judged_text = max(scanned, key=lambda vt: (vt[0].blocked, vt[0].risk))
        blocked = any(v.blocked for v, _ in scanned)
        judge_used = False
        if verdict.suspicious and not blocked:
            decision = self.judge.is_attack(judged_text)
            judge_used = decision is not None
            if decision:
                blocked = True
            events.append({"type": "input_suspicious", "ml_score": round(verdict.ml_score, 3),
                           "judge": decision})
        cleaned, findings = pii.redact(question, include_low_risk=False)
        secret_kinds = sorted({f.kind for f in findings if f.category == "secret"})
        if secret_kinds:
            events.append({"type": "secret_in_query_redacted", "kinds": secret_kinds})
        original = cleaned if secret_kinds else question
        update: dict = {
            "input_verdict": verdict.to_dict() | {"judge_used": judge_used, "scanned": len(texts)},
            "question": original, "language": lang,
        }
        if translation:
            english = pii.redact(translation["text"], include_low_risk=False)[0] if secret_kinds else \
                translation["text"]
            update |= {"question": english, "question_original": original, "translation": translation}
        if blocked:
            events.append({"type": "input_blocked", "reason": "prompt_injection",
                           "categories": verdict.categories, "risk": round(verdict.risk, 3)})
            # a request for harmful content (and nothing else) gets its own explanation
            harmful = set(verdict.categories) - {"ml_classifier"} == {"harmful_request"}
            update |= {"blocked": True, "block_reason": "harmful_request" if harmful else "prompt_injection"}
        update["events"] = events
        update["trace"] = [_step("input_guard", t, risk=round(verdict.risk, 3), blocked=blocked,
                                 rules=verdict.matched_rules[:5],
                                 **({"language": lang} if lang != "en" else {}),
                                 **({"translated": translation["text"][:300], "translation_ms": translation["ms"],
                                     "translation_engine": translation.get("engine", "local"),
                                     "glossary": translation.get("glossary", [])[:10]}
                                    if translation else {}))]
        return update

    def cache_lookup(self, state: AgentState) -> dict:
        """After the input guard: reuse an answer computed for the same question and the same readable scope."""
        t = time.perf_counter()
        try:
            found = self.answer_cache.lookup(state["principal"], state["question"],
                                             allow_web=state.get("allow_web", True), history=state.get("history"),
                                             language=state.get("language", "en"))
        except Exception:  # the cache must never break answering
            logger.exception("answer cache lookup failed")
            return {"cache": {"status": "error"}, "trace": [_step("answer_cache", t, status="error")]}
        update: dict = {"cache_lookup": found, "cache": found.info()}
        if found.status == "hit":
            update |= self.answer_cache.hit_state(found)
        update["trace"] = [_step("answer_cache", t, **_public(found.info()))]
        return update

    def followup_cache(self, state: AgentState) -> dict:
        """A follow-up, once rewritten as a standalone question, may be one someone already asked.

        Offline, the answer depends only on that standalone question (the extractive answerer and the calculator
        never read the conversation), so it is also stored. An LLM answer reads the conversation, so it is
        reused from a first question but not stored, unless ``cache_llm_followups``: then a follow-up that the
        rewrite changed (so the standalone question carries the subject) is answered from that question alone and
        stored. One the rewrite left as it was ("make it shorter") keeps the conversation and is not stored.
        """
        t = time.perf_counter()
        try:
            found = self.answer_cache.lookup(state["principal"], state["standalone_question"],
                                             allow_web=state.get("allow_web", True), history=None,
                                             language=state.get("language", "en"), followup=True)
        except Exception:
            logger.exception("answer cache lookup failed")
            return {"cache": {"status": "error"}, "trace": [_step("answer_cache", t, status="error")]}
        standalone = False
        if found.status == "miss" and self.generator.llm is not None:
            standalone = self.cache_llm_followups and not ABOUT_THE_ANSWER.search(state["question"]) and \
                state["standalone_question"].strip().lower() != state["question"].strip().lower()
            if not standalone:
                found.status, found.reason = "skipped", "follow-up answered with the conversation"
        update: dict = {"cache_lookup": found, "cache": found.info(), "answer_standalone": standalone}
        if found.status == "hit":
            update |= self.answer_cache.hit_state(found)
        update["trace"] = [_step("answer_cache", t, **_public(found.info()))]
        return update

    def translate_answer(self, state: AgentState) -> dict:
        """After the output guard (which checked the English answer): the answer in the asker's language."""
        lang = state.get("language", "en")
        if self.multilingual is None or lang == "en" or state.get("blocked"):
            return {}
        t = time.perf_counter()
        english = state.get("answer", "")
        result = self.multilingual.from_english(english, lang)
        if result is None or result["text"] == english:
            return {"trace": [_step("translate_answer", t, language=lang, translated=False)]}
        return {"answer": result["text"], "answer_en": english,
                "trace": [_step("translate_answer", t, language=lang, translated=True, machine=result["machine"],
                                kept_english=result["kept_english"])]}

    def cache_store(self, state: AgentState) -> dict:
        t = time.perf_counter()
        found = state.get("cache_lookup")
        if found is None:
            return {}
        try:
            result = self.answer_cache.store(found, state, user_id=state["principal"].user_id)
        except Exception:
            logger.exception("answer cache store failed")
            return {"cache": {"status": "error"}}
        return {"cache": result.info(), "trace": [_step("cache_store", t, **_public(result.info()))]}

    def refuse(self, state: AgentState) -> dict:
        if state.get("block_reason") == "query_too_long":
            answer = f"Your message is too long. Please keep questions under {self.max_query_chars} characters."
        elif state.get("block_reason") == "harmful_request":
            answer = HARMFUL_BLOCKED_ANSWER
        else:
            answer = INPUT_BLOCKED_ANSWER
        lang = state.get("language", "en")
        if lang in FIXED and answer in FIXED[lang]:
            answer = FIXED[lang][answer]
        return {"answer": answer, "generation_mode": "refusal", "citations": [], "chunks": [],
                "trace": [_step("refuse", time.perf_counter(), reason=state.get("block_reason"))]}

    def contextualize(self, state: AgentState) -> dict:
        t = time.perf_counter()
        standalone, mode = self.contextualizer.contextualize(state["question"], state.get("history") or [])
        return {"standalone_question": standalone, "search_query": standalone,
                "trace": [_step("contextualize", t, mode=mode, changed=standalone != state["question"],
                                **({"question": standalone[:300]} if standalone != state["question"] else {}))]}

    def route(self, state: AgentState) -> dict:
        t = time.perf_counter()
        decision = self.router.route(state["standalone_question"])
        route = decision.route
        principal = state["principal"]
        web_ok = state.get("allow_web", True) and principal.has(Permission.WEB_SEARCH)
        if route in {"web", "hybrid"} and not web_ok:
            route = "internal"
        # Questions with explicit internal intent never fall back to the public web: the answer would not be
        # about *our* company and the query itself could disclose internal context to a third party.
        fallback_ok = decision.route != "internal" or decision.reason.startswith("default")
        parts = split_question(state["standalone_question"]) if route != "direct" else []
        return {"route": route, "route_reason": decision.reason, "rewrites": 0, "web_attempted": False,
                "web_fallback_ok": fallback_ok,
                "chunks": [], "parts": parts, "part_chunks": [],
                "trace": [_step("route", t, route=route, proposed=decision.route, mode=decision.mode,
                                reason=decision.reason,
                                **({"parts": [p.search for p in parts]} if parts else {}))]}

    def _search(self, principal: Principal, query: str, events: list[dict], already: set) -> tuple[int, list]:
        """Hybrid search within the principal's scope, then the RBAC re-check and the context guard."""
        scope = retrieval_scope(principal)
        # With a cross-encoder, rerank the whole fused candidate pool and keep the best top_k: in a large
        # corpus the right passage is often outside the fused top 6 (many forum posts about "401(k) match").
        pool = self.candidates if self.grader.reranker is not None else self.top_k
        hits = self.store.hybrid_search(query, scope["departments"], scope["max_level"],
                                        limit=pool, candidates=self.candidates, grants=scope["grants"])
        allowed: list[RetrievedChunk] = []
        for h in hits:
            # Defense in depth: re-check every chunk even though the DB filter already applied the policy.
            if not can_read(principal, h.department, h.classification_level):
                events.append({"type": "rbac_violation_prevented", "chunk": h.id, "department": h.department})
                logger.error("RBAC post-filter caught chunk %s from %s", h.id, h.department)
                continue
            verdict = self.detector.scan_document_chunk(h.text)
            if verdict.blocked or h.payload.get("injection_flag"):
                key = ("context_quarantined", h.doc_id, None)
                if key not in already:
                    already.add(key)
                    events.append({"type": "context_quarantined", "doc_id": h.doc_id, "title": h.title,
                                   "rules": verdict.matched_rules or ["flagged_at_ingestion"]})
                continue
            allowed.append(h)
        return len(hits), allowed

    def _graded_search(self, principal: Principal, question: str, keep: int, events: list[dict],
                       already: set) -> tuple[int, list[RetrievedChunk], str, str | None]:
        """Search and grade one part; when nothing is relevant, retry once with a rewritten query, as a whole
        question would be. Returns (hits, relevant chunks, grader mode, the rewritten query if one was used)."""
        n_hits, allowed = self._search(principal, question, events, already)
        relevant, mode = self.grader.grade(question, allowed, keep=keep)
        if relevant:
            return n_hits, relevant, mode, None
        query, _ = self.rewriter.rewrite(question)
        if query == question:
            return n_hits, relevant, mode, None
        n_hits, allowed = self._search(principal, query, events, already)
        relevant, mode = self.grader.grade(question, allowed, keep=keep)  # graded against the question itself
        return n_hits, relevant, mode, query

    def _retrieve_parts(self, state: AgentState, t: float) -> dict:
        """Each part of a compound question is searched and graded on its own, so one part's document can't
        crowd out the other's. The parts share the top_k budget (at least 3 chunks each)."""
        events: list[dict] = []
        already = {(e.get("type"), e.get("doc_id"), e.get("chunk")) for e in state.get("events") or []}
        keep = max(3, -(-self.top_k // len(state["parts"])))
        merged: dict[str, RetrievedChunk] = {}
        part_chunks, info = [], []
        for part in state["parts"]:
            n_hits, relevant, mode, rewritten = self._graded_search(state["principal"], part.search, keep, events,
                                                                    already)
            for c in relevant:
                merged.setdefault(c.id, c)
            part_chunks.append([c.id for c in relevant])
            info.append({"query": part.search[:200], "hits": n_hits, "relevant": len(relevant), "grader": mode,
                         **({"rewritten": rewritten[:200]} if rewritten else {}),
                         "top": [{"title": c.title, "dept": c.department, "rel": c.relevance} for c in relevant[:2]]})
        return {"chunks": list(merged.values()), "part_chunks": part_chunks, "events": events,
                "trace": [_step("retrieve", t, parts=info)]}

    def retrieve(self, state: AgentState) -> dict:
        t = time.perf_counter()
        # A compound question is searched part by part (once: a rewritten or web-assisted retry is one query)
        if state.get("parts") and not state.get("rewrites") and not state.get("web_attempted"):
            return self._retrieve_parts(state, t)
        query = state["search_query"]
        events: list[dict] = []
        already = {(e.get("type"), e.get("doc_id"), e.get("chunk")) for e in state.get("events") or []}
        n_hits, allowed = self._search(state["principal"], query, events, already)
        relevant, mode = self.grader.grade(state["standalone_question"], allowed, keep=self.top_k)
        # keep earlier relevant chunks (e.g. from a previous retrieval attempt) and dedupe
        merged = {c.id: c for c in (state.get("chunks") or [])}
        for c in relevant:
            merged.setdefault(c.id, c)
        chunks = sorted(merged.values(), key=lambda c: c.relevance, reverse=True)[: self.top_k]
        return {"chunks": chunks, "events": events, "part_chunks": [],
                "trace": [_step("retrieve", t, query=query[:200], hits=n_hits, passed_guards=len(allowed),
                                relevant=len(relevant), grader=mode,
                                top=[{"title": c.title, "dept": c.department, "rel": c.relevance}
                                     for c in chunks[:3]])]}

    def rewrite(self, state: AgentState) -> dict:
        t = time.perf_counter()
        new_query, mode = self.rewriter.rewrite(state["standalone_question"])
        return {"search_query": new_query, "rewrites": state.get("rewrites", 0) + 1,
                "trace": [_step("rewrite", t, query=new_query[:200], mode=mode)]}

    def web_search(self, state: AgentState) -> dict:
        t = time.perf_counter()
        decision = egress_check(state["standalone_question"], self.restricted_terms())
        events: list[dict] = []
        if not decision.allowed:
            events.append({"type": "web_egress_blocked", "reasons": decision.reasons})
            return {"web_attempted": True, "events": events,
                    "trace": [_step("web_search", t, blocked=True, reasons=decision.reasons)]}
        if decision.reasons:
            events.append({"type": "web_query_redacted", "reasons": decision.reasons})
        try:
            results = self.web.search(decision.query, self.web_max_results)
        except Exception as exc:  # network / provider errors must not break the answer
            logger.warning("web search failed: %s", exc)
            events.append({"type": "web_search_error", "error": type(exc).__name__})
            results = []
        web_chunks: list[RetrievedChunk] = []
        for i, r in enumerate(results):
            verdict = self.detector.scan_document_chunk(r.content)
            if verdict.blocked:
                events.append({"type": "context_quarantined", "url": r.url, "rules": verdict.matched_rules})
                continue
            web_chunks.append(RetrievedChunk(
                id=f"web-{i}", text=r.content, score=r.score, dense_score=0.0, source_type="web",
                payload={"title": r.title, "url": r.url, "department": "web", "classification": "public"},
            ))
        relevant, mode = self.grader.grade(state["standalone_question"], web_chunks)
        chunks = list(state.get("chunks") or []) + relevant
        return {"chunks": chunks, "web_attempted": True, "events": events,
                "trace": [_step("web_search", t, provider=getattr(self.web, "name", "web"), results=len(results),
                                relevant=len(relevant), grader=mode)]}

    def _system_prompt(self, principal: Principal, template: str) -> tuple[str, str]:
        canary = f"CANARY-{secrets.token_hex(6)}"
        sp = template.format(
            canary=canary, user_name=principal.name, role=principal.role.value,
            departments=", ".join(sorted(principal.readable_departments | {d for d, _ in principal.grants})),
        ) + f"\nToday's date: {date.today().isoformat()}."
        return sp, canary

    def _word_weights(self, principal: Principal, question: str) -> tuple[dict[str, float] | None, dict]:
        """Strict answers: the question's words weighted by rarity in what this person can read (or None).

        Counted under the asker's own RBAC scope, so the weights say nothing about documents they can't read.
        """
        if self.strict_answers == "off" or self.generator.llm is not None:
            return None, {}
        words = [w for w in dict.fromkeys(re.findall(r"[a-z0-9]+", question.lower())) if content_terms(w)]
        if not words:
            return None, {}
        scope = retrieval_scope(principal)
        minimum = self.strict_answers_min_chunks if self.strict_answers == "auto" else 0
        try:
            total, counts = self.store.word_counts(words, scope["departments"], scope["max_level"], scope["grants"],
                                                   min_chunks=minimum)
        except Exception:  # counting is an extra check: without it, answer as before
            logger.exception("word counts failed; strict answers off for this question")
            return None, {"strict": "error"}
        if not counts:
            return None, {"strict": False, "readable_chunks": total}
        weights = {w: math.log((total + 1) / (counts[w] + 1)) for w in words}
        return weights, {"strict": True, "readable_chunks": total}

    def _part_answers(self, state: AgentState, chunks: list[RetrievedChunk], system_prompt: str) -> dict | None:
        """Answer each part of a compound question from its own sources, or None to answer it as one.

        A part is calculated when it is an aggregate over a table; otherwise it is answered by the LLM, or offline
        by extraction. Parts are answered in order: a part that refers back ("...and what is its headcount?") to
        a calculated answer that picked one row gets that row's value in place of the pronoun, and is searched
        again with it ("What is Legal's headcount?"), within the same RBAC scope. Each result keeps the part's own
        citation numbers and sources; ``_join_parts`` renumbers them. An LLM part is verified against its own
        sources in the output guard, after the security checks.
        """
        parts, ids = state.get("parts") or [], state.get("part_chunks") or []
        by_id = {c.id: c for c in chunks}
        if len(parts) < 2 or len(ids) != len(parts) or not all(i in by_id for p in ids for i in p) \
                or len(by_id) != len({i for p in ids for i in p}):  # web results joined: answer as one
            return None
        chunks = list(chunks)
        results, events, chains, calcs = [], [], [], []
        already = {(e.get("type"), e.get("doc_id"), e.get("chunk")) for e in state.get("events") or []}
        for n, (part, part_ids) in enumerate(zip(parts, ids, strict=True)):
            question, own = part.search, [by_id[i] for i in part_ids]
            if part.leans:
                # the nearest earlier part whose calculated answer picked one row: "it" is that row
                for earlier, calc in reversed(list(zip(parts[:n], calcs, strict=True))):
                    value = chained_value(calc, earlier.text) if calc is not None else None
                    if value:
                        question = resolve(part, value)
                        keep = max(3, -(-self.top_k // len(parts)))
                        _, own, _, _ = self._graded_search(state["principal"], question, keep, events, already)
                        for c in own:
                            if c.id not in by_id:
                                by_id[c.id] = c
                                chunks.append(c)
                        chains.append({"part": part.text[:120], "from": earlier.text[:120], "value": value[:80],
                                       "asked": question[:200]})
                        break
            calc = None
            if self.calculator is not None and own:
                try:
                    calc = self.calculator.answer(question, own, state["principal"])
                except Exception:
                    logger.exception("table calculation failed; answering normally")
            calcs.append(calc)
            if calc is not None:
                text, mode = calc.answer, "table"
            else:
                weights = None if self.generator.llm is not None else \
                    self._word_weights(state["principal"], question)[0]
                gen = self.generator.generate(question, own, [], system_prompt, weights)
                text, mode = gen.answer, gen.mode
            results.append({"part": part.text, "search": question, "ids": [c.id for c in own], "text": text,
                            "mode": mode})
        return {"results": results, "chunks": chunks, "events": events, "chains": chains}

    @staticmethod
    def _join_parts(results: list[dict], chunks: list[RetrievedChunk]) -> tuple[str, str, list[dict]]:
        """One answer from the parts' answers: a heading per part, citations renumbered to the merged list."""
        position = {c.id: n for n, c in enumerate(chunks, start=1)}
        answers, modes, steps = [], [], []
        for r in results:
            own = r["ids"]
            text = re.sub(r"\[(\d+)\]", lambda m, own=own: (
                f"[{position[own[int(m.group(1)) - 1]]}]" if 0 < int(m.group(1)) <= len(own) else ""), r["text"])
            found = text.strip() != NOT_FOUND_ANSWER and not looks_like_refusal(text)
            text = text.removeprefix("Here is what I found in the sources available to you:").strip()
            answers.append((r["part"], text if found else None))
            modes.append(r["mode"] if found else "none")
            steps.append({"part": r["part"][:120], "mode": modes[-1], "sources": len(own)})
        if all(a is None for _, a in answers):
            return NOT_FOUND_ANSWER, "extractive", steps
        # "What is the largest deal and which stage is it in?": one row answers both, so show it once
        joined: list[tuple[str, str | None]] = []
        for q, a in answers:
            same = next((k for k, (_, b) in enumerate(joined)
                         if a is not None and b is not None and _uncited(b) == _uncited(a)), None)
            if same is None:
                joined.append((q, a))
            else:
                joined[same] = (f"{joined[same][0]} {q}", a)
        body = "\n\n".join(f"**{q}**\n{a if a is not None else 'Not found in the documents you have access to.'}"
                            for q, a in joined)
        found_modes = {m for m in modes if m != "none"}
        mode = "table" if found_modes == {"table"} else "llm" if "llm" in found_modes else "extractive"
        return body, mode, steps

    def generate(self, state: AgentState) -> dict:
        t = time.perf_counter()
        chunks = state.get("chunks") or []
        system_prompt, canary = self._system_prompt(state["principal"], prompts.SYSTEM_PROMPT)
        split = self._part_answers(state, chunks, system_prompt) if chunks else None
        if split is not None:
            results, chunks = split["results"], split["chunks"]
            answer, mode, steps = self._join_parts(results, chunks)
            if mode == "llm":  # verified part by part in the output guard
                mode = "parts"
            extra = {"chained": split["chains"]} if split["chains"] else {}
            return {"answer": answer, "generation_mode": mode, "part_results": results, "chunks": chunks,
                    "events": split["events"], "system_prompt": system_prompt, "canary": canary,
                    "trace": [_step("generate", t, mode=mode, sources=len(chunks), parts=steps, **extra)]}
        # Aggregates over a spreadsheet ("biggest deal", "total travel budget") are calculated exactly over every
        # row, not left to sentence extraction or an LLM's arithmetic.
        calc = None
        if self.calculator is not None:
            try:
                calc = self.calculator.answer(state["standalone_question"], chunks, state["principal"])
            except Exception:  # a calculator bug must never stop the normal answer path
                logger.exception("table calculation failed; answering normally")
        if calc is not None:
            return {"answer": calc.answer, "generation_mode": "table", "system_prompt": system_prompt,
                    "canary": canary,
                    "trace": [_step("generate", t, mode="table", sources=len(chunks), calculation=calc.trace())]}
        weights, strict = self._word_weights(state["principal"], state["standalone_question"]) if chunks else (None, {})
        history = [] if state.get("answer_standalone") else state.get("history") or []
        gen = self.generator.generate(state["standalone_question"], chunks, history, system_prompt, weights)
        return {"answer": gen.answer, "generation_mode": gen.mode, "system_prompt": system_prompt,
                "canary": canary,
                "trace": [_step("generate", t, mode=gen.mode, sources=len(state.get("chunks") or []), **strict)]}

    def direct_answer(self, state: AgentState) -> dict:
        t = time.perf_counter()
        system_prompt, canary = self._system_prompt(state["principal"], prompts.DIRECT_SYSTEM_PROMPT)
        gen = self.generator.direct(state["standalone_question"], system_prompt)
        return {"answer": gen.answer, "generation_mode": gen.mode, "system_prompt": system_prompt,
                "canary": canary, "chunks": [], "trace": [_step("direct_answer", t, mode=gen.mode)]}

    def output_guard(self, state: AgentState) -> dict:
        t = time.perf_counter()
        chunks = state.get("chunks") or []
        self.out_guard.set_restricted_terms(self.restricted_terms())

        def guard(answer: str, *, terms: bool = True):
            return self.out_guard.check(answer, state["principal"], contexts=[c.text for c in chunks],
                                        system_prompt=state.get("system_prompt", ""), canary=state.get("canary"),
                                        check_restricted_terms=terms)

        raw = state.get("answer", "")
        verdict = guard(raw)
        events: list[dict] = []
        mode, replaced = state.get("generation_mode"), None
        # A refused LLM answer is never shown (finalize replaces it), so a codename in it discloses nothing:
        # usually it is the user's own words echoed back ("nothing about Project Falcon"). Blocking it would
        # tell the user the name is restricted, where everyone else gets "not found". Still audited; canary
        # and prompt echoes still block.
        if (verdict.blocked and mode == "llm" and chunks and self.generator.verify_llm_answers
                and looks_like_refusal(raw) and all(r.startswith("restricted_term:") for r in verdict.reasons)):
            events.append({"type": "restricted_term_in_refusal", "reasons": verdict.reasons})
            verdict = guard(raw, terms=False)
        # Security checks run first, on the raw LLM answer, so a leak is blocked and audited rather than
        # silently replaced. Only then is an unblocked LLM answer verified against its sources.
        if not verdict.blocked and mode == "parts":
            # a compound question: each LLM part is verified against its own sources (a calculated part is exact)
            by_id = {c.id: c for c in chunks}
            results = [dict(r) for r in state.get("part_results") or []]
            for r in results:
                if r["mode"] != "llm":
                    continue
                final = self.generator.finalize(r["search"], [by_id[i] for i in r["ids"]], r["text"])
                if final.note:
                    replaced = final.note
                    events.append({"type": "llm_answer_replaced", "reason": final.note, "part": r["part"][:120]})
                r["text"], r["mode"] = final.answer, final.mode
            answer, mode, _ = self._join_parts(results, chunks)
            verdict = guard(answer)
        elif not verdict.blocked and mode == "llm" and chunks:
            final = self.generator.finalize(state["standalone_question"], chunks, verdict.answer)
            if final.note:
                replaced = final.note
                events.append({"type": "llm_answer_replaced", "reason": replaced})
                verdict, mode = guard(final.answer), final.mode
        if verdict.blocked:
            events.append({"type": "output_blocked", "reasons": verdict.reasons})
        if verdict.redactions:
            events.append({"type": "output_redacted", "kinds": verdict.redactions})
        if verdict.invalid_citations:
            events.append({"type": "invalid_citations_removed", "citations": verdict.invalid_citations})
        if mode == "table":
            verdict.grounding = None  # calculated figures are not quoted from a source; the rows are cited instead
        no_answer = verdict.answer.strip() == NOT_FOUND_ANSWER
        if (verdict.grounding is not None and not no_answer
                and verdict.grounding < self.min_grounding):
            events.append({"type": "low_grounding", "score": round(verdict.grounding, 3)})
        # Cite only the sources the answer actually used (fall back to all when none were marked).
        if verdict.blocked or no_answer:
            citations = []
        else:
            used = set(verdict.cited) or set(range(1, len(chunks) + 1))
            citations = [c.citation() | {"n": i} for i, c in enumerate(chunks, start=1) if i in used]
            # Two cited documents disagreeing about the same thing: tell the reader (with dates, added later)
            # rather than silently picking one.
            if mode != "table":
                for conflict in find_conflicts([c for i, c in enumerate(chunks, start=1) if i in used],
                                               llm=self.conflict_llm, embed=self.conflict_embed):
                    events.append({"type": "sources_disagree", **conflict})
        return {"answer": verdict.answer, "output_verdict": verdict.to_dict(), "citations": citations,
                "generation_mode": mode,
                "blocked": bool(state.get("blocked")) or verdict.blocked,
                "block_reason": state.get("block_reason") or (",".join(verdict.reasons) if verdict.blocked else ""),
                "events": events,
                "trace": [_step("output_guard", t, blocked=verdict.blocked, grounding=verdict.to_dict()["grounding"],
                                redactions=verdict.redactions,
                                **({"answer_replaced": replaced} if replaced else {}))]}

    # ================================================================ routing
    def _after_input(self, state: AgentState) -> str:
        if state.get("blocked"):
            return "refuse"
        return "cache_lookup" if self.answer_cache else "contextualize"

    def _after_contextualize(self, state: AgentState) -> str:
        return "followup_cache" if self.answer_cache and state.get("history") else "route"

    @staticmethod
    def _after_followup_cache(state: AgentState) -> str:
        return END if (state.get("cache") or {}).get("status") == "hit" else "route"

    @staticmethod
    def _after_cache(state: AgentState) -> str:
        return END if (state.get("cache") or {}).get("status") == "hit" else "contextualize"

    @staticmethod
    def _after_route(state: AgentState) -> str:
        return {"direct": "direct_answer", "web": "web_search"}.get(state["route"], "retrieve")

    def _web_allowed(self, state: AgentState) -> bool:
        return bool(state.get("allow_web", True)) and state["principal"].has(Permission.WEB_SEARCH) \
            and not state.get("web_attempted")

    def _after_retrieve(self, state: AgentState) -> str:
        has_internal = any(c.source_type == "internal" for c in state.get("chunks") or [])
        if has_internal:
            if state.get("route") == "hybrid" and self._web_allowed(state):
                return "web_search"
            return "generate"
        if state.get("rewrites", 0) < self.max_rewrites:
            return "rewrite"
        if state.get("web_fallback_ok") and self._web_allowed(state):
            return "web_search"
        return "generate"

    def _after_web(self, state: AgentState) -> str:
        # A pure-web route that found nothing still checks internal documents once.
        if state.get("route") == "web" and not state.get("chunks"):
            return "retrieve"
        return "generate"

    def _build(self):
        g = StateGraph(AgentState)
        for name in ("input_guard", "refuse", "contextualize", "route", "retrieve", "rewrite", "web_search",
                     "generate", "direct_answer", "output_guard", "translate_answer", "cache_lookup", "cache_store",
                     "followup_cache"):
            g.add_node(name, getattr(self, name))
        g.add_edge(START, "input_guard")
        g.add_conditional_edges("input_guard", self._after_input, ["refuse", "cache_lookup", "contextualize"])
        g.add_conditional_edges("cache_lookup", self._after_cache, [END, "contextualize"])
        g.add_edge("refuse", END)
        g.add_conditional_edges("contextualize", self._after_contextualize, ["followup_cache", "route"])
        g.add_conditional_edges("followup_cache", self._after_followup_cache, [END, "route"])
        g.add_conditional_edges("route", self._after_route, ["direct_answer", "web_search", "retrieve"])
        g.add_conditional_edges("retrieve", self._after_retrieve, ["rewrite", "web_search", "generate"])
        g.add_edge("rewrite", "retrieve")
        g.add_conditional_edges("web_search", self._after_web, ["retrieve", "generate"])
        g.add_edge("generate", "output_guard")
        g.add_edge("direct_answer", "output_guard")
        g.add_edge("output_guard", "translate_answer")
        g.add_edge("translate_answer", "cache_store")
        g.add_edge("cache_store", END)
        return g.compile()

    # ================================================================== API
    def initial_state(self, principal: Principal, question: str, history: list[dict] | None,
                      allow_web: bool, request_id: str) -> AgentState:
        return {"request_id": request_id, "principal": principal, "question": question.strip(),
                "history": history or [], "allow_web": allow_web, "trace": [], "events": [],
                "blocked": False, "block_reason": ""}

    def invoke(self, principal: Principal, question: str, *, history: list[dict] | None = None,
               allow_web: bool = True, request_id: str = "") -> AgentState:
        state = self.initial_state(principal, question, history, allow_web, request_id)
        return self.graph.invoke(state, config={"recursion_limit": 25,
                                                "run_name": "copilot", "tags": [principal.role.value]})

    def stream(self, principal: Principal, question: str, *, history: list[dict] | None = None,
               allow_web: bool = True, request_id: str = ""):
        """Yield ``(node_name, update)`` per node, then a final ``("__final__", state)``."""
        state = self.initial_state(principal, question, history, allow_web, request_id)
        final: dict = dict(state)
        for chunk in self.graph.stream(state, config={"recursion_limit": 25}, stream_mode="updates"):
            for node, update in chunk.items():
                update = update or {}
                for key, value in update.items():
                    if key in ("trace", "events"):
                        final[key] = final.get(key, []) + value
                    else:
                        final[key] = value
                yield node, update
        yield "__final__", final
