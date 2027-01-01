"""Split a question that asks two or three things into its parts.

"Who approves a $50,000 purchase order and what was Q3 revenue?" asks about two documents. Searched as one
query, the purchasing policy wins and the revenue half goes unanswered. Each part is searched (and, without an
LLM, answered) on its own.

Only clear cases are split: every part must start like a question ("what", "who", "how many", "can I"...) and
carry its own subject. "What is the difference between PTO and sick leave?" stays whole, because "sick leave"
does not start a question. A later part that leans on an earlier one ("...and when does it vest?") gets the
earlier part's terms, the same way a follow-up question does.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.text import content_terms

_STARTS = (r"who|whom|whose|what|when|where|which|why|how|is|are|was|were|can|could|do|does|did|should|"
           r"shall|will|would|may|must|has|have|had")
# Where one question ends and the next begins: "?", ";" or "," (optionally followed by "and" / "also"), or
# a bare " and ", always followed by a question word.
_BOUNDARY = re.compile(rf"(?:\?\s*|[;,]\s*(?:and\s+|also\s+|and\s+also\s+)?|\s+and\s+(?:also\s+)?)(?=(?:{_STARTS})\b)",
                       re.I)
_STARTS_RE = re.compile(rf"^(?:{_STARTS})\b", re.I)
# "this quarter", "next month", "that year" name a time, not the earlier part's subject
_LEANS = re.compile(r"\b(it|its|(?:that|this|those|these)(?!\s+(?:quarter|month|year|week|fiscal|fy|h[12]|q[1-4]|"
                    r"period|morning|afternoon|evening|time|day|today)\b)|they|them|their|there|he|she|his|her|one)\b",
                    re.I)
MAX_PARTS = 3


@dataclass(frozen=True)
class Part:
    text: str    # as asked, for display ("what was Q3 total revenue?")
    search: str  # what is searched and answered: the text plus earlier terms it leans on
    leans: bool = False  # refers back with a pronoun ("...and what is its headcount?")


def split_question(question: str) -> list[Part]:
    """The question's parts, or an empty list when it asks one thing (or the split is unclear)."""
    q = " ".join(question.split())
    pieces = [p.strip(" ,;") for p in _BOUNDARY.split(q)]
    pieces = [p for p in pieces if p]
    if not 2 <= len(pieces) <= MAX_PARTS:
        return []
    # Every part after the first starts like a question (the boundary guarantees it); the first must too,
    # or open with a request ("Tell me what..." is not split at its first "what": the boundary needs a separator).
    if not (_STARTS_RE.match(pieces[0]) or re.match(r"^(tell|show|give|let)\b", pieces[0], re.I)):
        return []
    terms = [content_terms(p) for p in pieces]
    if any(not t for t in terms):  # "...and when?" has no subject of its own
        return []
    parts: list[Part] = []
    for i, (piece, own) in enumerate(zip(pieces, terms, strict=True)):
        text = piece.rstrip("?.! ") + "?"
        search = text
        leans = bool(i and _REFERS.search(piece))
        if i and (_LEANS.search(piece) or len(own) <= 1):
            borrowed = " ".join(dict.fromkeys(  # the earlier part's own words, in order (not stems)
                w for w in re.findall(r"[\w$%().'-]+", pieces[0]) if content_terms(w) and not content_terms(w) <= own))
            if borrowed:
                search = f"{text} ({borrowed})"
        parts.append(Part(text[0].upper() + text[1:], search, leans))
    return parts


# A pronoun for the thing the earlier part found ("its headcount", "do they own", "that department").
_REFERS = re.compile(r"\b(?:its|their|his|her|they|them|it|he|she|that\s+(?:one|person|department|team|account|"
                     r"deal|customer|client|employee|project|vendor))\b", re.I)
_AUX = {"do": "does", "are": "is", "have": "has", "were": "was"}


def resolve(part: Part, value: str) -> str:
    """The part with its pronoun replaced by what the earlier part found: "how many deals do they own?" →
    "how many deals does Sam Ortiz own?", "what is its headcount?" → "what is Legal's headcount?"."""
    m = _REFERS.search(part.text)
    if m is None:
        return part.text
    word = m.group(0).lower()
    new = f"{value}'s" if word in ("its", "their", "his", "her") else value
    before, after = part.text[:m.start()], part.text[m.end():]
    if word in ("they", "them"):  # "do they own" → "does Sam Ortiz own"
        before = re.sub(r"\b(do|are|have|were)(\s+)$", lambda a: _AUX[a.group(1).lower()] + a.group(2), before,
                        flags=re.I)
    text = before + new + after
    return text[0].upper() + text[1:]
