"""Shared text utilities: normalisation, tokenisation and light stemming.

Used by the BM25 sparse encoder, the hashing embedder, the offline relevance
grader and the grounding checker, so all lexical signals agree on what a
"term" is.
"""

from __future__ import annotations

import re
import unicodedata
import zlib

STOPWORDS = frozenset(
    ["a", "about", "above", "after", "again", "against", "all", "am", "an", "and", "any", "are", "as", "at", "be", "because", "been", "before", "being", "below", "between", "both", "but", "by", "can", "could", "did", "do", "does", "doing", "down", "during", "each", "few", "for", "from", "further", "had", "has", "have", "having", "he", "her", "here", "hers", "herself", "him", "himself", "his", "how", "i", "if", "in", "into", "is", "it", "its", "itself", "just", "me", "more", "most", "my", "myself", "no", "nor", "not", "now", "of", "off", "on", "once", "only", "or", "other", "our", "ours", "ourselves", "out", "over", "own", "same", "she", "should", "so", "some", "such", "than", "that", "the", "their", "theirs", "them", "themselves", "then", "there", "these", "they", "this", "those", "through", "to", "too", "under", "until", "up", "very", "was", "we", "were", "what", "when", "where", "which", "while", "who", "whom", "why", "will", "with", "would", "you", "your", "yours", "yourself", "yourselves", "tell", "please", "show", "give", "list", "find", "get", "know", "us", "also", "may", "might", "shall", "must", "let", "ok", "okay", "hi", "hello", "thanks"]
)

_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)
_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[.'][a-z0-9]+)*")
_NUM_COMMA_RE = re.compile(r"(?<=\d),(?=\d{3}\b)")


def normalize(text: str) -> str:
    """NFKC-normalise, strip zero-width characters and collapse whitespace."""
    text = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH)
    return re.sub(r"\s+", " ", text).strip()


def stem(token: str) -> str:
    """A tiny, predictable suffix stripper that maps inflections to one key.

    employee/employees → employe, approve/approved/approves → approv, policy/policies → policy.
    """
    if token.isdigit() or len(token) <= 3:
        return token
    t = token
    if t.endswith("ies") and len(t) > 4:
        t = t[:-3] + "y"
    elif t.endswith("sses") or (t.endswith("es") and t[:-2].endswith(("s", "x", "z", "ch", "sh"))):
        t = t[:-2]
    elif t.endswith("s") and not t.endswith(("ss", "us", "is")):
        t = t[:-1]
    for suffix in ("ing", "ed"):
        if t.endswith(suffix) and len(t) - len(suffix) >= 3:
            t = t[: -len(suffix)]
            break
    if t.endswith("e") and len(t) > 4:
        t = t[:-1]
    return t


def tokenize(text: str, *, keep_stopwords: bool = False) -> list[str]:
    text = _NUM_COMMA_RE.sub("", normalize(text).lower())
    tokens = _TOKEN_RE.findall(text)
    out = []
    for tok in tokens:
        tok = tok.strip(".'")
        if tok.endswith("'s"):  # possessive: "rossi's" → "rossi"
            tok = tok[:-2]
        tok = tok.replace("'", "")
        if not tok or (not keep_stopwords and tok in STOPWORDS):
            continue
        out.append(stem(tok))
    return out


def stable_hash(token: str, mod: int = 2**31 - 1) -> int:
    return zlib.crc32(token.encode()) % mod


def content_terms(text: str) -> set[str]:
    return set(tokenize(text))


def term_coverage(query: str, passage: str) -> float:
    """Fraction of the query's content terms that occur in the passage."""
    q = content_terms(query)
    if not q:
        return 0.0
    return len(q & content_terms(passage)) / len(q)


_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[$])|\n\s*\n|\n(?=\s*(?:[-*\u2022]|\d+[.)])\s)")


def split_sentences(text: str) -> list[str]:
    """Split on sentence ends, blank lines and list items (not on soft line wraps)."""
    parts = _SENT_SPLIT_RE.split(text)
    return [re.sub(r"\s+", " ", p).strip() for p in parts if p and len(p.strip()) > 2]
