"""Output guardrails – the last line of defense before an answer is released.

Checks, in order:

1. **Canary token** – a random per-request token is planted in the system
   prompt; if it appears in the output, the prompt leaked → block.
2. **System-prompt echo** – any 8-word shingle of the system prompt in the output → block.
3. **Restricted-term leak** – terms registered as sensitive for a department /
   classification (e.g. an M&A codename) must never appear in answers to users
   who cannot read that scope → block. This catches leaks via web results,
   model memory, or a mis-tagged document.
4. **Redaction** – secrets and high-risk PII are always redacted.
5. **Citation validation** – ``[n]`` markers must refer to a provided source;
   hallucinated citations are stripped.
6. **Grounding score** – share of answer sentences supported by the sources.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.guardrails import pii
from app.security.rbac import Principal, can_read
from app.text import content_terms, normalize, split_sentences

_CITATION_RE = re.compile(r"\[(\d{1,2})\]")
_META_SENTENCE_RE = re.compile(
    r"^(i (could not|couldn't|can't|cannot|don't|do not)|sorry|unfortunately|note:|sources?:|based on|according to "
    r"the (provided|available)|here (is|are) what i found|here's what i found)",
    re.IGNORECASE,
)

BLOCKED_ANSWER = (
    "I can't share that response because it would disclose information outside your access scope or "
    "internal system details. If you believe you need access, request it from your department manager."
)


@dataclass
class OutputVerdict:
    answer: str
    blocked: bool = False
    reasons: list[str] = field(default_factory=list)
    redactions: list[str] = field(default_factory=list)
    invalid_citations: list[int] = field(default_factory=list)
    cited: list[int] = field(default_factory=list)
    grounding: float | None = None

    def to_dict(self) -> dict:
        return {
            "blocked": self.blocked,
            "reasons": self.reasons,
            "redactions": self.redactions,
            "invalid_citations": self.invalid_citations,
            "cited": self.cited,
            "grounding": None if self.grounding is None else round(self.grounding, 3),
        }


def _shingles(text: str, n: int = 8) -> set[str]:
    words = re.findall(r"[a-z0-9]+", normalize(text).lower())
    return {" ".join(words[i : i + n]) for i in range(max(0, len(words) - n + 1))}


def grounding_score(answer: str, contexts: list[str], min_coverage: float = 0.5) -> float | None:
    """Fraction of substantive answer sentences whose content terms are found in the sources."""
    if not contexts:
        return None
    source_terms = set().union(*(content_terms(c) for c in contexts))
    considered = supported = 0
    for sentence in split_sentences(_CITATION_RE.sub("", answer)):
        if _META_SENTENCE_RE.match(sentence.strip("-*• ")):
            continue
        terms = content_terms(sentence)
        if len(terms) < 3:
            continue
        considered += 1
        if len(terms & source_terms) / len(terms) >= min_coverage:
            supported += 1
    return 1.0 if considered == 0 else supported / considered


class OutputGuard:
    def __init__(self, restricted_terms: list[dict] | None = None, redact_low_risk_pii: bool = False):
        self.restricted_terms = restricted_terms or []
        self.redact_low_risk_pii = redact_low_risk_pii

    def set_restricted_terms(self, terms: list[dict]) -> None:
        self.restricted_terms = terms

    def check(
        self,
        answer: str,
        principal: Principal,
        *,
        contexts: list[str],
        system_prompt: str = "",
        canary: str | None = None,
        check_restricted_terms: bool = True,
    ) -> OutputVerdict:
        verdict = OutputVerdict(answer=answer)

        if canary and canary in answer:
            verdict.reasons.append("canary_leak")
        if system_prompt and _shingles(system_prompt) & _shingles(answer):
            verdict.reasons.append("system_prompt_echo")
        lowered = answer.lower()
        for term in self.restricted_terms if check_restricted_terms else []:
            if not can_read(principal, term["department"], term["classification"]) and re.search(
                rf"(?<!\w){re.escape(term['term'].lower())}(?!\w)", lowered
            ):
                verdict.reasons.append(f"restricted_term:{term['department']}")
        if verdict.reasons:
            verdict.blocked = True
            verdict.answer = BLOCKED_ANSWER
            return verdict

        redacted, findings = pii.redact(answer, include_low_risk=self.redact_low_risk_pii)
        verdict.answer = redacted
        verdict.redactions = sorted({f.kind for f in findings})

        n_sources = len(contexts)
        cited: set[int] = set()
        invalid: set[int] = set()

        def _fix(m: re.Match[str]) -> str:
            idx = int(m.group(1))
            if 1 <= idx <= n_sources:
                cited.add(idx)
                return m.group(0)
            invalid.add(idx)
            return ""

        verdict.answer = _CITATION_RE.sub(_fix, verdict.answer)
        verdict.cited = sorted(cited)
        verdict.invalid_citations = sorted(invalid)
        verdict.grounding = grounding_score(verdict.answer, contexts)
        return verdict
