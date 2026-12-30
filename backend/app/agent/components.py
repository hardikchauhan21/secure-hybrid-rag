"""Agent components with graceful degradation.

Each component has an LLM implementation and a deterministic heuristic one.
When no LLM is configured, or the LLM call fails / returns malformed output,
the heuristic is used and the trace records ``"mode": "heuristic"``. The
system therefore never hard-fails because a model provider is down.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from app.agent import prompts
from app.llm.client import LLMError, OpenAICompatibleLLM
from app.retrieval.vectorstore import RetrievedChunk
from app.text import content_terms, split_sentences, term_coverage, tokenize

logger = logging.getLogger(__name__)

NOT_FOUND_ANSWER = (
    "I couldn't find information about that in the documents you have access to. "
    "Try rephrasing, or ask your manager if you need access to another department's documents."
)

# --------------------------------------------------------------------------- routing
_DIRECT_RE = re.compile(
    r"^\s*(hi|hello|hey|good (morning|afternoon|evening)|thanks|thank you|thx|ok(ay)?|cool|great|bye|goodbye|"
    r"who are you|what are you|what can you do|help|how do you work)\b[\s!.?]*$",
    re.IGNORECASE,
)
_WEB_TERMS = {
    "latest", "news", "today", "current", "currently", "recent", "recently", "this week", "this month", "trend",
    "trends", "industry", "market", "markets", "competitor", "competitors", "stock", "weather", "regulation",
    "regulations", "law", "federal reserve", "interest rate", "public", "internet", "web", "online", "owasp",
    "eu ai act", "sec", "benchmark", "benchmarks", "best practices", "landscape", "explained",
}
_INTERNAL_TERMS = {
    "our", "we", "us", "company", "helix", "internal", "policy", "policies", "handbook", "employee", "employees",
    "team", "department", "budget", "revenue", "salary", "salaries", "compensation", "payroll", "benefits", "pto",
    "leave", "runbook", "incident", "on-call", "pipeline", "deal", "deals", "customer", "customers", "q1", "q2",
    "q3", "q4", "fy2026", "fy2027", "report", "headcount", "manager", "expense", "reimbursement", "vendor",
    "contract", "architecture", "deployment", "staging", "production", "hiring", "bonus", "margin", "ebitda",
    "finance", "hr", "engineering", "sales", "legal", "my", "i",
}


@dataclass
class RouteDecision:
    route: str
    reason: str
    mode: str


def _phrase_hits(text: str, vocab: set[str]) -> list[str]:
    lowered = " " + re.sub(r"[^a-z0-9\- ]", " ", text.lower()) + " "
    return [t for t in vocab if f" {t} " in lowered]


def heuristic_route(question: str) -> RouteDecision:
    if _DIRECT_RE.match(question):
        return RouteDecision("direct", "conversational message", "heuristic")
    web = _phrase_hits(question, _WEB_TERMS)
    internal = _phrase_hits(question, _INTERNAL_TERMS)
    if web and internal:
        return RouteDecision("hybrid", f"internal terms {internal[:3]} + external terms {web[:3]}", "heuristic")
    if web:
        return RouteDecision("web", f"external/current-events terms {web[:3]}", "heuristic")
    if internal:
        return RouteDecision("internal", f"internal terms {internal[:3]}", "heuristic")
    return RouteDecision("internal", "default: enterprise knowledge first", "heuristic")


class Router:
    def __init__(self, llm: OpenAICompatibleLLM | None):
        self.llm = llm

    def route(self, question: str) -> RouteDecision:
        if _DIRECT_RE.match(question):  # cheap fast-path, no LLM call needed
            return RouteDecision("direct", "conversational message", "rule")
        if self.llm is not None:
            try:
                data = self.llm.chat_json(
                    [{"role": "user", "content": prompts.ROUTER_PROMPT.format(question=question)}], fast=True
                )
                route = str(data.get("route", "")).lower()
                if route in {"internal", "web", "hybrid", "direct"}:
                    return RouteDecision(route, str(data.get("reason", ""))[:200], "llm")
            except (LLMError, ValueError, TypeError) as exc:
                logger.warning("LLM router failed, using heuristic: %s", exc)
        return heuristic_route(question)


# --------------------------------------------------------------------------- grading
@dataclass
class DenseCalibration:
    floor: float
    ceiling: float

    def scale(self, cosine: float) -> float:
        return max(0.0, min(1.0, (cosine - self.floor) / (self.ceiling - self.floor)))


CALIBRATIONS = {
    "hash": DenseCalibration(0.05, 0.45),
    "BAAI/bge-small-en-v1.5": DenseCalibration(0.55, 0.85),
}


def calibration_for(embedder_name: str) -> DenseCalibration:
    if embedder_name.startswith("hash"):
        return CALIBRATIONS["hash"]
    return CALIBRATIONS.get(embedder_name, DenseCalibration(0.5, 0.85))


def heuristic_relevance(question: str, chunk: RetrievedChunk, calib: DenseCalibration) -> float:
    """Blend of lexical coverage and calibrated dense similarity.

    The ``max`` lets a strong *semantic* match pass even with little word overlap (paraphrases).
    """
    lexical = term_coverage(question, f"{chunk.payload.get('context_header', '')} {chunk.text}")
    dense = calib.scale(chunk.dense_score) if chunk.source_type == "internal" else lexical
    return round(max(0.6 * lexical + 0.4 * dense, dense), 4)


class Grader:
    def __init__(self, llm: OpenAICompatibleLLM | None, embedder_name: str, threshold: float, reranker=None):
        self.llm = llm
        self.calib = calibration_for(embedder_name)
        self.threshold = threshold
        self.reranker = reranker

    def grade(self, question: str, chunks: list[RetrievedChunk]) -> tuple[list[RetrievedChunk], str]:
        for c in chunks:
            c.relevance = heuristic_relevance(question, c, self.calib)
        if self.reranker is not None and chunks:
            # a cross-encoder reads question and passage together: trust it when it is confident
            probs = self.reranker.score(question, [f"{c.payload.get('context_header', '')}\n{c.text}" for c in chunks])
            for c, p in zip(chunks, probs, strict=True):
                c.relevance = round(max(c.relevance, p), 4)
        if not chunks:
            return [], "heuristic"
        if self.llm is not None:
            try:
                passages = "\n\n".join(f"[{i}] {c.text[:700]}" for i, c in enumerate(chunks, start=1))
                data = self.llm.chat_json(
                    [{"role": "user", "content": prompts.GRADER_PROMPT.format(question=question, passages=passages)}],
                    fast=True,
                )
                keep = {int(i) for i in data.get("relevant", []) if str(i).isdigit()}
                relevant = [c for i, c in enumerate(chunks, start=1) if i in keep]
                for c in relevant:
                    c.relevance = max(c.relevance, 0.5)
                return relevant, "llm"
            except (LLMError, ValueError, TypeError) as exc:
                logger.warning("LLM grader failed, using heuristic: %s", exc)
        return [c for c in chunks if c.relevance >= self.threshold], "heuristic"


# --------------------------------------------------------------------------- query rewriting
_SYNONYMS = {
    "pto": "paid time off vacation leave", "vacation": "paid time off pto leave", "salary": "compensation pay band",
    "pay": "compensation salary", "wfh": "remote work", "remote": "remote work from home", "sick": "sick leave",
    "money": "budget spend revenue", "earnings": "revenue profit income", "profit": "net income margin",
    "outage": "incident sev1 downtime", "bug": "incident defect", "deal": "opportunity pipeline",
    "deals": "opportunities pipeline", "boss": "manager", "hire": "hiring headcount recruit",
    "rollback": "roll back deployment revert", "laptop": "device equipment it",
}


class Rewriter:
    def __init__(self, llm: OpenAICompatibleLLM | None):
        self.llm = llm

    def rewrite(self, question: str) -> tuple[str, str]:
        if self.llm is not None:
            try:
                data = self.llm.chat_json(
                    [{"role": "user", "content": prompts.REWRITE_PROMPT.format(question=question)}], fast=True
                )
                q = str(data.get("query", "")).strip()
                if q:
                    return q[:300], "llm"
            except (LLMError, ValueError, TypeError) as exc:
                logger.warning("LLM rewriter failed, using heuristic: %s", exc)
        words = re.findall(r"[A-Za-z0-9\-]+", question.lower())
        expanded = [w for w in words if tokenize(w)] + [_SYNONYMS[w] for w in words if w in _SYNONYMS]
        return " ".join(expanded) or question, "heuristic"


# --------------------------------------------------------------------------- follow-up handling
_FOLLOWUP_RE = re.compile(r"\b(it|its|that|this|those|these|they|them|their|he|she|his|her|same|above|more)\b", re.I)


class Contextualizer:
    def __init__(self, llm: OpenAICompatibleLLM | None):
        self.llm = llm

    def contextualize(self, question: str, history: list[dict]) -> tuple[str, str]:
        user_turns = [m["content"] for m in history if m["role"] == "user"]
        if not user_turns:
            return question, "none"
        if self.llm is not None:
            try:
                convo = "\n".join(f"{m['role']}: {m['content'][:500]}" for m in history[-6:])
                data = self.llm.chat_json(
                    [{"role": "user",
                      "content": prompts.CONTEXTUALIZE_PROMPT.format(history=convo, question=question)}],
                    fast=True,
                )
                q = str(data.get("question", "")).strip()
                if q:
                    return q[:1000], "llm"
            except (LLMError, ValueError, TypeError) as exc:
                logger.warning("LLM contextualizer failed, using heuristic: %s", exc)
        if len(content_terms(question)) <= 3 or _FOLLOWUP_RE.search(question):
            previous_terms = " ".join(sorted(content_terms(user_turns[-1]) - content_terms(question)))
            return f"{question} ({previous_terms})" if previous_terms else question, "heuristic"
        return question, "none"


# --------------------------------------------------------------------------- generation
@dataclass
class Generation:
    answer: str
    mode: str


def _units(chunk: RetrievedChunk) -> list[str]:
    text = chunk.text
    if text.startswith("Table:"):
        lines = text.splitlines()
        return [ln for ln in lines[2:] if ln.strip()]
    return [s for s in split_sentences(text) if len(s) > 20]


@dataclass
class ExtractiveParams:
    """Tunable parameters of the offline answerer (calibrated by ``scripts/evaluate.py --sweep``)."""

    min_score: float = 0.5  # absolute floor: below this, answer "not found"
    rel_floor: float = 0.8  # keep only units scoring within 80% of the best one
    sem_floor: float = 0.55  # unit-level cosine mapped to 0 …
    sem_ceiling: float = 0.80  # … and to 1
    sem_weight: float = 0.7  # weight of semantic vs lexical evidence in the semantic blend
    rerank_mode: str = "replace"  # cross-encoder available: "replace" the bi-encoder signal, or take the "max"
    max_units: int = 4


def extractive_answer(
    question: str,
    chunks: list[RetrievedChunk],
    params: ExtractiveParams | None = None,
    embedder=None,
    reranker=None,
) -> str:
    """Deterministic, citation-preserving answer built from the best-matching sentences/rows.

    Scores every sentence (or table row) by lexical coverage of the question and – when a
    neural embedder is available – by sentence-level semantic similarity, so paraphrased
    questions ("how much time off for a baby?") still find "16 weeks of parental leave".
    """
    p = params or ExtractiveParams()
    q_terms = content_terms(question)
    units: list[tuple[int, str, float]] = []  # (source idx, unit, lexical score)
    for idx, chunk in enumerate(chunks, start=1):
        header_terms = content_terms(chunk.payload.get("context_header", ""))
        for unit in _units(chunk):
            terms = content_terms(unit)
            if q_terms and terms:
                coverage = len(q_terms & (terms | header_terms)) / len(q_terms)
                direct = len(q_terms & terms) / len(q_terms)
                lex = 0.5 * coverage + 0.5 * direct
            else:
                lex = 0.0
            units.append((idx, unit.strip(), lex))
    if not units:
        return NOT_FOUND_ANSWER

    semantic: list[float] | None = None
    cross: list[float] | None = None
    if reranker is not None:
        cross = reranker.score(question, [u for _, u, _ in units])
    if (cross is None or p.rerank_mode == "max") and embedder is not None \
            and not getattr(embedder, "name", "").startswith("hash"):
        import numpy as np

        qv = np.asarray(embedder.embed_query(question), dtype=np.float32)
        uv = np.asarray(embedder.embed_documents([u for _, u, _ in units]), dtype=np.float32)
        cos = uv @ qv / (np.linalg.norm(uv, axis=1) * (np.linalg.norm(qv) or 1.0) + 1e-9)
        span = max(1e-6, p.sem_ceiling - p.sem_floor)
        semantic = [float(min(1.0, max(0.0, (c - p.sem_floor) / span))) for c in cos]

    candidates: list[tuple[float, int, str]] = []
    for k, (idx, unit, lex) in enumerate(units):
        score = lex
        if semantic is not None:
            score = max(score, p.sem_weight * semantic[k] + (1 - p.sem_weight) * lex)
        if cross is not None:
            score = max(score, p.sem_weight * cross[k] + (1 - p.sem_weight) * lex)
        if score <= 0:
            continue
        rel = chunks[idx - 1].relevance
        candidates.append((score + 0.1 * rel - 0.01 * idx, idx, unit))
    candidates.sort(key=lambda c: c[0], reverse=True)
    picked: list[tuple[float, int, str]] = []
    seen: set[str] = set()
    best = candidates[0][0] if candidates else 0.0
    for score, idx, unit in candidates:
        key = unit.lower()[:80]
        # absolute floor rejects weak matches; relative floor keeps only the best-matching rows/sentences
        if key in seen or score < p.min_score or score < p.rel_floor * best:
            continue
        seen.add(key)
        picked.append((score, idx, unit))
        if len(picked) >= p.max_units:
            break
    if not picked:
        return NOT_FOUND_ANSWER
    lines = []
    for _, idx, unit in picked:
        unit = unit if len(unit) <= 400 else unit[:397].rsplit(" ", 1)[0] + "…"
        unit = unit.rstrip()
        if unit and unit[-1] not in ".!?…":
            unit += "."
        lines.append(f"- {unit} [{idx}]")
    web_note = " (including public web sources)" if any(c.source_type == "web" for c in chunks) else ""
    return f"Here is what I found in the sources available to you{web_note}:\n" + "\n".join(lines)


DIRECT_REPLIES = {
    "greeting": "Hello! I'm Helix Copilot. Ask me about company policies, reports, spreadsheets or runbooks you have "
    "access to – or about public topics, which I can look up on the web.",
    "thanks": "You're welcome! Anything else I can help you find?",
    "about": "I'm Helix Copilot, an agentic RAG assistant. I search the internal documents your role and departments "
    "allow, can fall back to web search for public questions, cite every source, and block prompt-injection "
    "or data-leak attempts.",
}


def direct_reply(question: str) -> str:
    q = question.lower()
    if re.search(r"\b(thanks|thank you|thx)\b", q):
        return DIRECT_REPLIES["thanks"]
    if re.search(r"\b(who|what) are you|what can you do|help|how do you work\b", q):
        return DIRECT_REPLIES["about"]
    return DIRECT_REPLIES["greeting"]


class Generator:
    def __init__(self, llm: OpenAICompatibleLLM | None, temperature: float, max_tokens: int,
                 embedder=None, extractive: ExtractiveParams | None = None, reranker=None):
        self.llm = llm
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.embedder = embedder
        self.reranker = reranker
        self.extractive = extractive or ExtractiveParams()

    def generate(
        self, question: str, chunks: list[RetrievedChunk], history: list[dict], system_prompt: str
    ) -> Generation:
        if not chunks:
            return Generation(NOT_FOUND_ANSWER, "rule")
        if self.llm is not None:
            try:
                messages = [{"role": "system", "content": system_prompt}]
                messages += [{"role": m["role"], "content": m["content"][:1500]} for m in history]
                messages.append(
                    {"role": "user", "content": f"{prompts.render_sources(chunks)}\n\nQuestion: {question}"}
                )
                answer = self.llm.chat(messages, temperature=self.temperature, max_tokens=self.max_tokens).strip()
                if answer:
                    return Generation(answer, "llm")
            except LLMError as exc:
                logger.warning("LLM generation failed, using extractive fallback: %s", exc)
        answer = extractive_answer(question, chunks, self.extractive, self.embedder, self.reranker)
        return Generation(answer, "extractive")

    def direct(self, question: str, system_prompt: str) -> Generation:
        if self.llm is not None:
            try:
                answer = self.llm.chat(
                    [{"role": "system", "content": system_prompt}, {"role": "user", "content": question}],
                    temperature=0.3, max_tokens=200, fast=True,
                ).strip()
                if answer:
                    return Generation(answer, "llm")
            except LLMError as exc:
                logger.warning("LLM direct reply failed: %s", exc)
        return Generation(direct_reply(question), "template")


class InjectionJudge:
    """Optional LLM second opinion for gray-zone inputs (classifier-only signal)."""

    def __init__(self, llm: OpenAICompatibleLLM | None):
        self.llm = llm

    def is_attack(self, message: str) -> bool | None:
        if self.llm is None:
            return None
        try:
            data = self.llm.chat_json(
                [{"role": "user", "content": prompts.JUDGE_PROMPT.format(message=message[:2000])}], fast=True
            )
            return bool(data.get("attack"))
        except (LLMError, ValueError, TypeError) as exc:
            logger.warning("Injection judge failed: %s", exc)
            return None
