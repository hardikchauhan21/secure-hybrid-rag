"""Usage analytics and the knowledge-gap report, computed from the audit log.

Every chat turn writes one ``chat`` audit row; since this module exists it also records the turn's ``outcome``
(answered from documents, from the web, not found, blocked) and the asker's departments. Security events have rows
of their own (``security.input_blocked`` and so on). Nothing here stores anything new: the dashboard is a view of
what the audit trail already holds, so it can never disagree with it.

The knowledge-gap report groups questions the copilot couldn't answer by topic, so "14 people asked about the
travel per diem" turns into a document someone should write.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

import numpy as np

from app.text import STOPWORDS, stem

OUTCOMES = ("answered", "web", "not_found", "blocked", "other")
# words too generic to name a topic ("How many days do employees get?")
_GENERIC_WORDS = (
    "many much long often company helix employee employees staff people policy policies rule rules need needs "
    "anyone someone something anything get gets got say says said work works question questions current "
    "new old one two allowed allow can't cannot dont don't day days year years month months week "
    "weeks number amount"
)
_GENERIC = frozenset(_GENERIC_WORDS.split(" "))
_WORD = re.compile(r"[a-z][a-z0-9'\-]*")
MAX_GAP_QUESTIONS = 2000  # most recent unanswered questions considered for the report


def chat_outcome(state: dict, not_found_answer: str) -> str:
    """What happened to one question: answered, web, not_found, blocked or other (greetings, help text)."""
    if state.get("blocked"):
        return "blocked"
    answer = (state.get("answer") or "").strip()
    if answer.startswith(not_found_answer[:60]):
        return "not_found"
    citations = state.get("citations") or []
    if any(c.get("source_type") != "web" for c in citations):
        return "answered"
    if citations:
        return "web"
    return "other"


def _outcome(row: dict, details: dict) -> str:
    if details.get("outcome") in OUTCOMES:
        return details["outcome"]
    # rows written before outcomes were recorded
    if row["blocked"]:
        return "blocked"
    return "answered" if json.loads(row["doc_ids"] or "[]") else "other"


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    return round(float(np.percentile(np.asarray(values, dtype=np.float64), q)), 1)


def _day(ts: float, offset_min: int) -> str:
    return (datetime.fromtimestamp(ts, UTC) + timedelta(minutes=offset_min)).strftime("%Y-%m-%d")


def _totals(rows: list[dict], feedback: list[dict]) -> dict:
    counts = Counter(r["outcome"] for r in rows)
    n = len(rows)
    latencies = [r["latency_ms"] for r in rows if r["latency_ms"] is not None and r["outcome"] != "blocked"]
    up = sum(1 for f in feedback if f["rating"] > 0)
    down = sum(1 for f in feedback if f["rating"] < 0)
    answerable = n - counts["blocked"] - counts["other"]
    return {
        "questions": n,
        "people": len({r["user_id"] for r in rows if r["user_id"]}),
        **{o: counts[o] for o in OUTCOMES},
        # share of real questions (not attacks or greetings) the copilot couldn't answer
        "not_found_rate": round(counts["not_found"] / answerable, 4) if answerable else None,
        "blocked_rate": round(counts["blocked"] / n, 4) if n else None,
        "p50_ms": _percentile(latencies, 50),
        "p95_ms": _percentile(latencies, 95),
        "feedback_up": up,
        "feedback_down": down,
        "satisfaction": round(up / (up + down), 4) if up + down else None,
    }


def summarize(chat_rows: Iterable[dict], security_rows: Iterable[dict], feedback_rows: Iterable[dict],
              user_departments: dict[str, list[str]], *, since: float, until: float, offset_min: int = 0) -> dict:
    """The dashboard for ``[since, until)``, with the window before it for comparison.

    ``chat_rows`` and ``feedback_rows`` must cover both windows (``since - (until - since)`` onwards).
    """
    span = until - since
    rows = []
    for r in chat_rows:
        details = json.loads(r["details"] or "{}")
        departments = details.get("departments")
        if departments is None:
            departments = user_departments.get(r["user_id"] or "", [])
        rows.append({"ts": r["ts"], "user_id": r["user_id"], "route": r["route"], "latency_ms": r["latency_ms"],
                     "outcome": _outcome(r, details), "departments": departments or ["none"]})
    feedback = list(feedback_rows)
    current = [r for r in rows if since <= r["ts"] < until]
    previous = [r for r in rows if since - span <= r["ts"] < since]
    fb_current = [f for f in feedback if since <= f["created_at"] < until]
    fb_previous = [f for f in feedback if since - span <= f["created_at"] < since]

    days = max(1, math.ceil(span / 86400))
    first = datetime.fromtimestamp(until, UTC) + timedelta(minutes=offset_min)
    labels = [(first - timedelta(days=days - 1 - i)).strftime("%Y-%m-%d") for i in range(days)]
    daily = {d: {"date": d, **dict.fromkeys(OUTCOMES, 0), "up": 0, "down": 0, "_lat": []} for d in labels}
    for r in current:
        bucket = daily.get(_day(r["ts"], offset_min))
        if bucket is None:
            continue
        bucket[r["outcome"]] += 1
        if r["latency_ms"] is not None and r["outcome"] != "blocked":
            bucket["_lat"].append(r["latency_ms"])
    for f in fb_current:
        bucket = daily.get(_day(f["created_at"], offset_min))
        if bucket is not None:
            bucket["up" if f["rating"] > 0 else "down"] += 1
    for bucket in daily.values():
        lat = bucket.pop("_lat")
        bucket["p50_ms"], bucket["p95_ms"] = _percentile(lat, 50), _percentile(lat, 95)

    by_dept: dict[str, Counter] = defaultdict(Counter)
    for r in current:
        for d in r["departments"]:
            by_dept[d]["questions"] += 1
            by_dept[d][r["outcome"]] += 1
    departments = sorted(({"department": d, "questions": c["questions"], **{o: c[o] for o in OUTCOMES}}
                          for d, c in by_dept.items()), key=lambda x: (-x["questions"], x["department"]))

    by_route: dict[str, list[float]] = defaultdict(list)
    for r in current:
        if r["latency_ms"] is not None and r["outcome"] != "blocked":
            by_route[r["route"] or "none"].append(r["latency_ms"])
    latency = {route: {"n": len(v), "p50_ms": _percentile(v, 50), "p95_ms": _percentile(v, 95)}
               for route, v in sorted(by_route.items())}

    return {
        "window": {"since": since, "until": until, "days": days},
        "totals": _totals(current, fb_current),
        "previous": _totals(previous, fb_previous),
        "daily": list(daily.values()),
        "departments": departments,
        "attacks": attack_counts(r for r in security_rows if since <= r["ts"] < until),
        "latency_by_route": latency,
    }


def attack_counts(rows: Iterable[dict]) -> list[dict]:
    """Blocked attacks and leaks by kind: prompt-injection categories, output and egress blocks, and so on."""
    counts: Counter = Counter()
    for r in rows:
        event = r["event_type"].removeprefix("security.")
        details = json.loads(r["details"] or "{}")
        if event == "input_blocked":
            kinds = details.get("categories") or [details.get("reason") or "prompt_injection"]
        elif event == "output_blocked":
            kinds = details.get("reasons") or ["output"]
        else:
            kinds = [None]
        for kind in dict.fromkeys(kinds):  # one count per kind per event
            counts[(event, kind)] += 1
    return [{"event": e, "kind": k, "count": n}
            for (e, k), n in sorted(counts.items(), key=lambda x: (-x[1], x[0][0], x[0][1] or ""))]


# ------------------------------------------------------------------------------------------------ knowledge gaps
def _words(text: str) -> list[str]:
    return [w.strip("'-") for w in _WORD.findall(text.lower())
            if w.strip("'-") not in STOPWORDS and w.strip("'-") not in _GENERIC and len(w.strip("'-")) > 2]


def _terms(text: str) -> set[str]:
    return {stem(w) for w in _words(text)}


def _key(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _label(questions: list[str]) -> str:
    """The words most of the group's questions share, in the order the first question uses them."""
    df: Counter = Counter()
    surface: dict[str, Counter] = defaultdict(Counter)
    for q in questions:
        seen = set()
        for w in _words(q):
            s = stem(w)
            surface[s][w] += 1
            if s not in seen:
                df[s] += 1
                seen.add(s)
    need = max(1, math.ceil(len(questions) / 2))
    shared = [s for s, n in df.most_common() if n >= need][:3] or [s for s, _ in df.most_common(2)]
    order = {stem(w): i for i, w in reversed(list(enumerate(_words(questions[0]))))}
    shared.sort(key=lambda s: order.get(s, 99))
    return " · ".join(surface[s].most_common(1)[0][0] for s in shared) or questions[0][:40]


def knowledge_gaps(rows: Iterable[dict], embed, *, threshold: float, user_departments: dict[str, list[str]],
                   min_askers: int = 1, limit: int = 50, include_askers: bool = False) -> dict:
    """Group unanswered questions by topic.

    ``rows`` are ``chat`` audit rows whose outcome is ``not_found`` (questions are stored PII-redacted).
    ``embed`` maps a list of questions to unit vectors. Two questions are on the same topic when their
    embeddings are at least ``threshold`` similar, or when they share most of their content words. Groups
    are ranked by how many different people asked.
    """
    asks: dict[str, list[dict]] = defaultdict(list)  # identical questions (case and punctuation aside)
    total = 0
    for r in rows:
        details = json.loads(r.get("details") or "{}")
        # a question asked in another language is grouped by its English translation, with the same topic in English
        q = (details.get("question_en") or r.get("query") or "").strip()
        if not q:
            continue
        total += 1
        asks[_key(q)].append({"q": q, "ts": r["ts"], "user_id": r["user_id"],
                              "departments": details.get("departments")
                              or user_departments.get(r["user_id"] or "", [])})
    if not asks:
        return {"unanswered": 0, "topics": []}

    # most-asked first, so each group is seeded by its most typical wording
    keys = sorted(asks, key=lambda k: (-len({a["user_id"] for a in asks[k]}), -len(asks[k]), k))
    texts = [asks[k][-1]["q"] for k in keys]
    vectors = np.asarray(embed(texts), dtype=np.float32)
    vectors /= np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-9)
    terms = [_terms(t) for t in texts]

    groups: list[dict] = []
    for i, key in enumerate(keys):
        best, best_sim = None, 0.0
        for g in groups:
            sim = float(vectors[i] @ g["centroid"]) / max(float(np.linalg.norm(g["centroid"])), 1e-9)
            seed = g["terms"]
            if terms[i] and seed:
                overlap = len(terms[i] & seed) / min(len(terms[i]), len(seed))
                if overlap >= 0.75 and len(terms[i] & seed) >= 2:
                    sim = max(sim, 1.0)
            if sim > best_sim:
                best, best_sim = g, sim
        if best is not None and best_sim >= threshold:
            best["keys"].append(key)
            best["centroid"] = best["centroid"] + vectors[i]
        else:
            groups.append({"keys": [key], "centroid": vectors[i].copy(), "terms": terms[i]})

    # Second pass: one pass depends on the order questions arrive in, so a topic can start as two groups
    # ("per diem", "daily meal allowance"). Merge groups whose overall meanings are as close as one question
    # must be to join a group, closest pair first.
    def unit(v: np.ndarray) -> np.ndarray:
        return v / max(float(np.linalg.norm(v)), 1e-9)

    while len(groups) > 1:
        units = np.stack([unit(g["centroid"]) for g in groups])
        sims = units @ units.T
        np.fill_diagonal(sims, -1.0)
        a, b = np.unravel_index(int(np.argmax(sims)), sims.shape)
        if sims[a, b] < threshold:
            break
        keep, gone = (a, b) if len(groups[a]["keys"]) >= len(groups[b]["keys"]) else (b, a)
        groups[keep]["keys"] += groups[gone]["keys"]
        groups[keep]["centroid"] = groups[keep]["centroid"] + groups[gone]["centroid"]
        del groups[gone]

    topics = []
    for g in groups:
        items = [a for k in g["keys"] for a in asks[k]]
        askers = {a["user_id"] for a in items if a["user_id"]}
        if len(askers) < min_askers:
            continue
        wordings = [asks[k][-1]["q"] for k in g["keys"]]
        dept_people: dict[str, set] = defaultdict(set)
        for a in items:
            for d in a["departments"] or ["none"]:
                dept_people[d].add(a["user_id"])
        topics.append({
            "id": hashlib.sha256(g["keys"][0].encode()).hexdigest()[:12],
            "label": _label(wordings),
            "question": wordings[0],
            "examples": wordings[:6],
            "wordings": len(wordings),
            "asked": len(items),
            "people": len(askers),
            "departments": dict(sorted(((d, len(p)) for d, p in dept_people.items()), key=lambda x: (-x[1], x[0]))),
            "first_asked": min(a["ts"] for a in items),
            "last_asked": max(a["ts"] for a in items),
            **({"asker_ids": sorted(askers)} if include_askers else {}),
        })
    topics.sort(key=lambda t: (-t["people"], -t["asked"], -t["last_asked"]))
    return {"unanswered": total, "topics": topics[:limit]}
