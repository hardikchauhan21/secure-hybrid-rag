"""Document versions and freshness: what changed between versions, which sources are stale, which disagree.

* ``version_changes`` compares two versions sentence by sentence and pairs a removed sentence with an added one
  when they say the same thing with different words or figures ("20 days" -> "25 days").
* ``staleness`` says why a source may be out of date: its review date has passed, or it is older than the
  configured age.
* ``find_conflicts`` looks at the sources an answer used and reports sentences from *different* documents that
  are about the same thing but give different figures. It is a hint for the reader, not a verdict: the answer
  shows both sources with their dates.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable
from datetime import UTC, date, datetime
from difflib import SequenceMatcher

from app.guardrails import pii

_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_WORD = re.compile(r"[a-z][a-z'\-]+")
_STOP_WORDS = (
    "the a an and or of to in on for at by with from as is are was were be been this that these those it its "
    "our we you your their they he she his her per any all each than then also not no can may will shall "
    "should must has have had do does did into over under up out about after before"
)
_STOP = frozenset(_STOP_WORDS.split(" "))
MAX_ITEMS = 20


def sentences(text: str) -> list[str]:
    """Sentences (or table rows) in order, without repeats: chunks overlap, so text can appear twice."""
    seen, out = set(), []
    for part in _SPLIT.split(text or ""):
        s = " ".join(part.split())
        if len(s) >= 12 and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _words(s: str) -> set[str]:
    return {w for w in _WORD.findall(s.lower()) if w not in _STOP and len(w) > 2}


def _numbers(s: str) -> set[str]:
    return {n.replace(",", "").rstrip(".") for n in _NUMBER.findall(s)}


def _similar(a: str, b: str) -> float:
    wa, wb = _words(a), _words(b)
    if not wa or not wb:
        return 0.0
    jaccard = len(wa & wb) / len(wa | wb)
    return max(jaccard, SequenceMatcher(None, _NUMBER.sub("#", a.lower()), _NUMBER.sub("#", b.lower())).ratio())


def _clean(s: str) -> str:
    return pii.redact(s)[0]  # change summaries are shown in the UI: same redaction as answers


def version_changes(old_text: str, new_text: str) -> dict:
    """Sentences changed, added and removed between two versions (at most ``MAX_ITEMS`` of each)."""
    old_s, new_s = sentences(old_text), sentences(new_text)
    old_set, new_set = set(old_s), set(new_s)
    removed = [s for s in old_s if s not in new_set]
    added = [s for s in new_s if s not in old_set]
    changed = []
    for before in list(removed):
        best, score = None, 0.0
        for after in added:
            sim = _similar(before, after)
            if sim > score:
                best, score = after, sim
        if best is not None and score >= 0.6:
            changed.append({"before": _clean(before), "after": _clean(best)})
            removed.remove(before)
            added.remove(best)
    return {
        "changed": changed[:MAX_ITEMS],
        "added": [_clean(s) for s in added[:MAX_ITEMS]],
        "removed": [_clean(s) for s in removed[:MAX_ITEMS]],
        "counts": {"changed": len(changed), "added": len(added), "removed": len(removed)},
    }


def parse_date(value: str | None) -> float | None:
    """``YYYY-MM-DD`` (UTC midnight) to a timestamp; None for empty. Raises ValueError otherwise."""
    if value is None or not str(value).strip():
        return None
    d = date.fromisoformat(str(value).strip())
    return datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()


def iso_date(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, tz=UTC).date().isoformat() if ts else None


def staleness(doc: dict, stale_after_days: int, now: float | None = None) -> str | None:
    """Why a document may be out of date, or None."""
    now = now or time.time()
    if doc.get("review_by") and doc["review_by"] < now:
        return f"review was due {iso_date(doc['review_by'])}"
    dated = doc.get("effective_at") or doc.get("created_at")
    if stale_after_days and dated and now - dated > stale_after_days * 86400:
        return f"dated {iso_date(dated)}, over {stale_after_days} days old"
    return None


def find_conflicts(chunks: Iterable, limit: int = 3) -> list[dict]:
    """Sentences from different documents about the same thing with different figures.

    ``chunks``: the retrieved chunks an answer cites (``RetrievedChunk``). Same-document pairs are ignored
    (a report lists many figures for similar things); only internal sources are compared.
    """
    by_doc: dict[str, dict] = {}
    for c in chunks:
        if getattr(c, "source_type", "internal") != "internal" or not c.doc_id:
            continue
        entry = by_doc.setdefault(c.doc_id, {"title": c.title, "sentences": []})
        entry["sentences"] += [s for s in sentences(c.text) if _numbers(s)]
    docs = list(by_doc.items())
    out: list[dict] = []
    for i, (doc_a, a) in enumerate(docs):
        for doc_b, b in docs[i + 1:]:
            for sa in a["sentences"]:
                wa, na = _words(sa), _numbers(sa)
                for sb in b["sentences"]:
                    wb, nb = _words(sb), _numbers(sb)
                    shared = wa & wb
                    if len(shared) < 3 or len(shared) / len(wa | wb) < 0.5 or na == nb:
                        continue
                    if not (na - nb) or not (nb - na):  # one only adds a figure: not a contradiction
                        continue
                    out.append({"a": {"doc_id": doc_a, "title": a["title"], "sentence": _clean(sa)},
                                "b": {"doc_id": doc_b, "title": b["title"], "sentence": _clean(sb)}})
                    if len(out) >= limit:
                        return out
    return out
