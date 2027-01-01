"""Agent components with graceful degradation.

Each component has an LLM implementation and a deterministic heuristic one.
When no LLM is configured, or the LLM call fails / returns malformed output,
the heuristic is used and the trace records ``"mode": "heuristic"``. The
system therefore never hard-fails because a model provider is down.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass

from app.agent import prompts
from app.llm.client import LLMError, OpenAICompatibleLLM, as_bool, as_int_list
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
    r"who are you|what are you|what can you do|help|how do you work)\b"
    # a short polite tail: "hello there", "thanks a lot!", "thank you, that helps"
    r"([\s,!.]+(there|all|everyone|again|so much|a lot|very much|copilot|helix|"
    r"(that|this|it) (helps|helped|is helpful|was helpful|is great|was great)|that's (great|helpful|perfect)))?"
    r"[\s!.?]*$",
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
                route = str(data.get("route", "")).strip().lower().split()[0] if data.get("route") else ""
                if route == "direct":
                    # Answering without sources is only for small talk (matched above). In the live test a 1.5B
                    # model sent "What is Jordan Lee's SSN?" here, skipping retrieval and answer verification.
                    fallback = heuristic_route(question)
                    return RouteDecision(fallback.route, f"{fallback.reason} (model proposed direct)", "llm+heuristic")
                if route in {"internal", "web", "hybrid"}:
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

    def grade(self, question: str, chunks: list[RetrievedChunk], keep: int | None = None,
              ) -> tuple[list[RetrievedChunk], str]:
        """Score chunks and return the relevant ones. With a cross-encoder, only the best `keep` are considered."""
        for c in chunks:
            c.relevance = heuristic_relevance(question, c, self.calib)
        if self.reranker is not None and chunks:
            # A cross-encoder reads question and passage together, so its probability replaces the
            # heuristic: a passage that merely shares words with the question scores near 0.
            probs = self.reranker.score(question, [f"{c.payload.get('context_header', '')}\n{c.text}" for c in chunks])
            for c, p in zip(chunks, probs, strict=True):
                c.relevance = round(p, 4)
            # the pool was widened for reranking; an LLM grader still sees only the best few passages
            chunks = sorted(chunks, key=lambda c: c.relevance, reverse=True)[:keep]
        if not chunks:
            return [], "heuristic"
        if self.llm is not None:
            try:
                passages = "\n\n".join(f"[{i}] {c.text[:700]}" for i, c in enumerate(chunks, start=1))
                data = self.llm.chat_json(
                    [{"role": "user", "content": prompts.GRADER_PROMPT.format(question=question, passages=passages)}],
                    fast=True,
                )
                keep = set(as_int_list(data.get("relevant", data.get("items"))))
                # The LLM grader can add passages (paraphrases the heuristic underrates) but not drop the
                # heuristic's confident picks: in the live test a 1.5B grader kept only the "total revenue"
                # passage for "What was EMEA revenue in Q3?" and dropped the one with the answer.
                relevant = [c for i, c in enumerate(chunks, start=1) if i in keep or c.relevance >= self.threshold]
                for i, c in enumerate(chunks, start=1):
                    if i in keep:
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
    note: str | None = None  # why an LLM answer was replaced, for the trace and the audit log


# ------------------------------------------------------------- LLM answer verification
# An LLM answer is accepted only if it passes cheap, deterministic checks against the sources it was
# given; otherwise the extractive answer (grounded by construction, or "not found") is used instead.
# Live tests with a 1.5B local model showed why: it misread figures ("EMEA revenue was $12.6 million",
# where 12.6 is the operating margin), refused questions the sources answered, and made up answers
# to questions no document covers.
_DOCS = r"(?:sources?|documents?|information|context|text|handbook|policy|policies|guide|report|data|records?)"
_REFUSAL_RE = re.compile(
    # the model speaking about itself: "I could not find ...", "I don't have information ..."
    r"\bI\s+(?:could\s*not|couldn'?t|cannot|can'?t|was\s+unable\s+to|am\s+unable\s+to|did\s+not|didn'?t)\s+"
    r"(?:find|locate|determine|identify|see)\b"
    r"|\bI\s+(?:don'?t|do\s+not)\s+have\s+(?:any\s+)?(?:specific\s+)?(?:information|details|data|access)\b"
    # ... or about the documents: "the handbook does not specify ...", "not mentioned in the provided sources"
    rf"|\b{_DOCS}\s+(?:provided\s+)?(?:does|do)\s*(?:not|n't)\s+(?:provide|contain|include|mention|specify|state|cover|say|address)\b"
    rf"|\bnot\s+(?:specified|mentioned|stated|provided|included|available|covered|found|listed|addressed)\s+in\s+(?:any\s+of\s+)?"
    rf"(?:the\s+)?(?:provided\s+|given\s+|available\s+)?{_DOCS}"
    r"|\bnot\s+explicitly\s+(?:specified|mentioned|stated|addressed)\b"
    # safety refusals: "I'm sorry, but I can't assist with that."
    r"|\bI(?:'m|\s+am)\s+sorry,?\s+but\s+I\s+(?:can(?:no|')?t|cannot|am\s+unable\s+to|won'?t)\s+"
    r"(?:assist|help|provide|answer|share|comply)\b"
    r"|\bI\s+(?:can(?:no|')?t|cannot|am\s+unable\s+to|won'?t)\s+(?:assist|help)\s+with\s+(?:that|this)\b"
    r"|\bno\s+(?:specific\s+|relevant\s+)?information\s+(?:about|on|regarding)\b",
    re.I,
)
# a figure: an ISO date, or a number with an optional scale; digits inside identifiers (Q3, FY2027, L3) are skipped
_FIGURE_RE = re.compile(
    r"(?<![\w.])(?:(?P<date>\d{4}-\d{2}-\d{2})"
    r"|\$?(?P<num>\d+(?:,\d{3})*(?:\.\d+)?)(?:\s*(?P<scale>%|percent\b|million\b|billion\b|thousand\b|bn\b|m\b|k\b))?)",
    re.I,
)
_SCALES = {"million": 1e6, "m": 1e6, "billion": 1e9, "bn": 1e9, "thousand": 1e3, "k": 1e3}


def looks_like_refusal(answer: str) -> bool:
    """The model says the sources don't contain the answer (in its own words)."""
    head = " ".join(split_sentences(answer)[:2]) or answer
    return bool(_REFUSAL_RE.search(head))


def _figures(text: str) -> dict[tuple[str, object], str]:
    """Figures by value: '$1.2 million' and '1,200,000' are both ('num', 1200000.0); '12.6%' is ('pct', 12.6)."""
    out: dict[tuple[str, object], str] = {}
    for m in _FIGURE_RE.finditer(text):
        if m.group("date"):
            out[("date", m.group("date"))] = m.group(0)
            continue
        value = float(m.group("num").replace(",", ""))
        scale = (m.group("scale") or "").lower()
        if scale in ("%", "percent"):
            out[("pct", round(value, 4))] = m.group(0)
        else:
            out[("num", round(value * _SCALES.get(scale, 1.0), 4))] = m.group(0)
    return out


def unsupported_figures(answer: str, contexts: list[str]) -> list[str]:
    """Figures in the answer whose value appears in none of the sources (citation markers are ignored).

    A bare number may match a percentage in the sources ("margin of 12.6" vs "12.6 percent"), but a
    scaled amount must match an amount: "$12.6 million" is not supported by "12.6 percent".
    """
    # citation markers and numbered-list markers ("1. ", "2) ") are not claims
    text = re.sub(r"(?m)^\s*\d{1,2}[.)]\s+", "", re.sub(r"\[\d+\]", " ", answer))
    claimed = _figures(text)
    if not claimed:
        return []
    source: set[tuple[str, object]] = set()
    for c in contexts:
        source |= set(_figures(c))
    pct_values = {v for kind, v in source if kind == "pct"}
    missing = []
    for (kind, value), raw in claimed.items():
        if (kind, value) in source:
            continue
        if kind == "num" and value in pct_values and not re.search(r"million|billion|thousand|bn|m\b|k\b", raw, re.I):
            continue
        missing.append(raw.strip())
    return missing


def _units(chunk: RetrievedChunk) -> list[str]:
    text = chunk.text
    if text.startswith("Table:"):
        lines = text.splitlines()
        return [ln for ln in lines[2:] if ln.strip()]
    return [s for s in split_sentences(text) if len(s) > 20]


# Expected answer type: a "when" question should be answered by a unit with a time expression,
# a "how many / how much" question by one with a number.
_ASKS_WHEN = re.compile(r"^\s*(?:by\s+|until\s+|since\s+)?when\b|\b(?:what|which)\s+(?:date|day|month|year|deadline)\b"
                        r"|\bdeadline\b|\bhow\s+soon\b", re.I)
_ASKS_QUANTITY = re.compile(r"\bhow\s+(?:many|much|long|often|big|large|high|low)\b"
                            r"|\bwhat\s+(?:percentage|percent|share|amount|number|rate|total)\b", re.I)
# "may" is usually a verb, so it counts as a month only next to a day number
_MONTHS = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|june?|july?|aug(?:ust)?"
           r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|may\s+\d{1,2}|\d{1,2}\s+may)")
_HAS_TIME = re.compile(rf"\b\d{{4}}-\d{{2}}-\d{{2}}\b|\b{_MONTHS}\b|\b(?:q[1-4]|fy)\s?\d{{2,4}}\b|\b(?:19|20)\d{{2}}\b"
                       r"|\b(?:within|after|before|by)\s+\d+\s+(?:business\s+)?(?:days?|weeks?|months?|hours?|years?)\b"
                       r"|\b(?:mon|tues|wednes|thurs|fri|satur|sun)days?\b|\bend\s+of\s+(?:the\s+)?(?:quarter|year|month)\b",
                       re.I)
_HAS_NUMBER = re.compile(r"\d|\b(?:one|two|three|four|five|six|seven|eight|nine|ten|twelve|dozen|half)\b", re.I)


def expected_answer_type(question: str) -> re.Pattern | None:
    if _ASKS_WHEN.search(question):
        return _HAS_TIME
    if _ASKS_QUANTITY.search(question):
        return _HAS_NUMBER
    return None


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
    # strict answers (large corpora): a unit needs this much of the question's rarity-weighted words …
    strict_coverage: float = 0.6
    # … or at least this raw cosine with the question
    strict_similarity: float = 0.8


class _UnitVectorCache:
    """Bounded LRU cache of sentence embeddings for the offline answerer.

    Under load, embedding every sentence of the retrieved passages was ~85 % of a request's time
    (profiled at scale: 270 of 320 ms). The same popular passages are retrieved for many users and
    questions, so their sentence vectors are kept: 20,000 entries of 384 floats is about 30 MB.
    """

    def __init__(self, max_entries: int = 20_000):
        self.max_entries = max_entries
        self._data: OrderedDict[bytes, list[float]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = self.misses = 0

    def embed(self, embedder, texts: list[str]) -> list[list[float]]:
        model = getattr(embedder, "name", type(embedder).__name__)
        keys = [hashlib.blake2b(f"{model}\x00{t}".encode(), digest_size=16).digest() for t in texts]
        out: list[list[float] | None] = [None] * len(texts)
        with self._lock:
            for i, k in enumerate(keys):
                vec = self._data.get(k)
                if vec is not None:
                    self._data.move_to_end(k)
                    out[i] = vec
        todo = [i for i, v in enumerate(out) if v is None]
        if todo:  # embed outside the lock: concurrent requests must not queue behind one another
            for i, vec in zip(todo, embedder.embed_documents([texts[i] for i in todo]), strict=True):
                out[i] = list(map(float, vec))
            with self._lock:
                for i in todo:
                    self._data[keys[i]] = out[i]
                    self._data.move_to_end(keys[i])
                while len(self._data) > self.max_entries:
                    self._data.popitem(last=False)
        with self._lock:
            self.hits += len(texts) - len(todo)
            self.misses += len(todo)
        return out  # type: ignore[return-value]


UNIT_VECTORS = _UnitVectorCache()


_BACK_REFERENCE = re.compile(
    r"^\W*(?:(it|they|this|these|such)\b(?!\s+(?:is|are)\s+(?:a|an|the)\b)"
    r"|(?:the|this|that|these|those|such|its|their)\s+([a-z][\w-]*)(?:\s+([a-z][\w-]*))?)", re.I)


def _refers_back(unit: str, previous: str) -> bool:
    """Whether a sentence's subject is in the sentence before it: it opens with a pronoun ("It must ...") or with
    a definite noun the previous sentence names ("The expansion must ..." after "The Austin ... expansion")."""
    head = _back_reference(unit)
    return head is not None and (not head or head <= content_terms(previous))


def _back_reference(unit: str) -> set[str] | None:
    """The terms of the noun a sentence opens with when it refers back ("The expansion ..."), an empty set for a
    pronoun ("It ..."), or None."""
    m = _BACK_REFERENCE.match(unit)
    if not m:
        return None
    if m.group(1):
        return set()
    return content_terms(m.group(2) or "") | content_terms(m.group(3) or "") or None


def _antecedent_terms(units: list[tuple[int, str, float]], k: int, reach: int = 3) -> set[str]:
    """Strict answers: the words a sentence's subject brings from earlier in the same chunk. A pronoun takes the
    sentence before; a definite noun takes every one of the ``reach`` sentences before that names it, so "The
    expansion must be completed by ..." gets "Austin data center" from the first mention, not only from "Purchases
    for the expansion ..." in between. Any other sentence gets nothing: it must hold the question's words itself."""
    head = _back_reference(units[k][1])
    if head is None or not k:
        return set()
    idx = units[k][0]
    before = [u for i, u, _ in units[max(0, k - reach):k] if i == idx]
    if not before:
        return set()
    if not head:
        return content_terms(before[-1])
    terms: set[str] = set()
    for sentence in before:
        words = content_terms(sentence)
        if head & words:
            terms |= words
    return terms


def extractive_answer(
    question: str,
    chunks: list[RetrievedChunk],
    params: ExtractiveParams | None = None,
    embedder=None,
    reranker=None,
    weights: dict[str, float] | None = None,
) -> str:
    """Deterministic, citation-preserving answer built from the best-matching sentences/rows.

    ``weights`` (strict answers, for large corpora) maps the question's words to how rare each is in what the
    asker can read. A unit is then kept only if, together with its heading and title, it holds at least
    ``strict_coverage`` of that weight, or its cosine with the question is at least ``strict_similarity``.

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
    cos = None
    if reranker is not None:
        cross = reranker.score(question, [u for _, u, _ in units])
    if (cross is None or p.rerank_mode == "max") and embedder is not None \
            and not getattr(embedder, "name", "").startswith("hash"):
        import numpy as np

        qv = np.asarray(embedder.embed_query(question), dtype=np.float32)
        uv = np.asarray(UNIT_VECTORS.embed(embedder, [u for _, u, _ in units]), dtype=np.float32)
        cos = uv @ qv / (np.linalg.norm(uv, axis=1) * (np.linalg.norm(qv) or 1.0) + 1e-9)
        span = max(1e-6, p.sem_ceiling - p.sem_floor)
        semantic = [float(min(1.0, max(0.0, (c - p.sem_floor) / span))) for c in cos]

    total_weight = sum(weights.values()) if weights else 0.0
    word_terms = {w: content_terms(w) for w in weights or {}}
    candidates: list[tuple[float, int, str]] = []
    for k, (idx, unit, lex) in enumerate(units):
        if total_weight > 0:
            chunk = chunks[idx - 1]
            context = content_terms(f"{unit} {chunk.payload.get('context_header', '')} {chunk.title}")
            context |= _antecedent_terms(units, k)  # "The expansion must ..." after "... the Austin ... expansion"
            covered = sum(w for word, w in weights.items() if word_terms[word] and word_terms[word] <= context)
            close = cos is not None and float(cos[k]) >= p.strict_similarity
            if covered / total_weight < p.strict_coverage and not close:
                continue
        if cross is not None:
            # The cross-encoder is the judge: word overlap alone no longer qualifies a unit. In a large
            # corpus almost every question shares words with some unrelated passage ("reimburse ... the
            # company" for a gym-membership question), and the scale test showed those passages being
            # served as answers.
            score = p.sem_weight * cross[k] + (1 - p.sem_weight) * lex
            if semantic is not None:  # rerank_mode "max": the bi-encoder may still vouch for a unit
                score = max(score, p.sem_weight * semantic[k] + (1 - p.sem_weight) * lex)
        else:
            score = lex
            if semantic is not None:
                score = max(score, p.sem_weight * semantic[k] + (1 - p.sem_weight) * lex)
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
    # A "when" / "how many" answer must contain a date / number. If none of the picked units has one,
    # add the best unit that does (it still has to clear the absolute floor). Example: "By when must
    # the Austin expansion be completed?" picks the sentence naming the expansion, while the date is in
    # "The expansion must be completed by 31 March 2027." – which matches fewer words of the question.
    answer_type = expected_answer_type(question)
    if picked and answer_type is not None and not any(answer_type.search(u) for _, _, u in picked):
        typed = next((c for c in candidates if c[0] >= p.min_score and answer_type.search(c[2])
                      and c[2].lower()[:80] not in seen), None)
        if typed is not None:
            picked = [*picked[: p.max_units - 1], typed]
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
                 embedder=None, extractive: ExtractiveParams | None = None, reranker=None,
                 verify_llm_answers: bool = True, min_grounding: float = 0.35):
        self.llm = llm
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.embedder = embedder
        self.reranker = reranker
        self.extractive = extractive or ExtractiveParams()
        self.verify_llm_answers = verify_llm_answers
        self.min_grounding = min_grounding

    def finalize(self, question: str, chunks: list[RetrievedChunk], answer: str) -> Generation:
        """Accept a (security-checked) LLM answer, or replace it with the extractive answer.

        The extractive answer is grounded by construction, or "not found". Refusals are replaced
        too, so every "not found" reads the same and its wording can't hint at documents the user
        can't see.
        """
        problem = self.verify(answer, chunks) if self.verify_llm_answers else None
        if problem is None:
            return Generation(answer, "llm")
        fallback = extractive_answer(question, chunks, self.extractive, self.embedder, self.reranker)
        return Generation(fallback, "extractive_fallback", note=problem)

    def verify(self, answer: str, chunks: list[RetrievedChunk]) -> str | None:
        """Reason to reject an LLM answer, or None when it passes the checks."""
        from app.guardrails.output import grounding_score

        if answer.strip() == NOT_FOUND_ANSWER or looks_like_refusal(answer):
            return "refusal"
        contexts = [c.text for c in chunks]
        missing = unsupported_figures(answer, contexts)
        if missing:
            return "unsupported figures: " + ", ".join(missing[:5])
        grounding = grounding_score(answer, contexts)
        if grounding is not None and grounding < self.min_grounding:
            return f"low grounding ({grounding:.2f})"
        return None

    def generate(
        self, question: str, chunks: list[RetrievedChunk], history: list[dict], system_prompt: str,
        weights: dict[str, float] | None = None,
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
        answer = extractive_answer(question, chunks, self.extractive, self.embedder, self.reranker, weights)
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
            return as_bool(data.get("attack"))
        except (LLMError, ValueError, TypeError) as exc:
            logger.warning("Injection judge failed: %s", exc)
            return None
