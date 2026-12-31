"""A permission-safe answer cache: repeated and reworded questions skip retrieval and generation.

Safety rules (each one is tested in ``tests/test_answer_cache.py``):

* **Keyed by what the asker can read, never by the question alone.** The key is the retrieval scope (readable
  departments, clearance, temporary grants), whether web search is on, and the answer settings. Two people share an
  entry only if retrieval would have searched exactly the same documents for both. A grant, a clearance or a
  department change gives a new key. ``ANSWER_CACHE_SHARING=user`` keeps entries per person instead.
* **Every request still passes the input guard first**: an injection attempt is blocked and audited before the
  cache is consulted, and blocked answers are never stored.
* **Invalidated by document changes.** Each department has a change counter, bumped *after* the index changed
  (upload, new version, restore, reclassify, delete, sync). An entry records the counters of every department its
  scope reads, read at the *start* of the request that computed it, so an answer computed while a document was
  changing is never served. Changing the restricted terms bumps the global counter.
* **Checked again on every hit**: each cited document must still exist, be the current version and be readable by
  this person, or the entry is dropped.
* **Only safe answers are stored**: first turns of a conversation (follow-ups depend on history), internal or
  direct routes (web results are live), no security event, no personal data in the question.
* **Rewordings are matched strictly** (``cache_match``): same numbers, names, negation and content words, and close
  embeddings. A thumbs-down on an answer evicts its entry. Entries expire (``ANSWER_CACHE_TTL_HOURS``) and an
  erased person's entries go with them.
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
from dataclasses import dataclass, field

import numpy as np

from app.cache_match import exact_key, same_question, signature
from app.guardrails import pii
from app.security.rbac import Permission, Principal, can_read, retrieval_scope

CACHE_FORMAT = 1
GLOBAL = "*"
# an answer is reused only if nothing about it needed a security decision
UNCACHEABLE_EVENTS = frozenset({
    "input_blocked", "input_suspicious", "secret_in_query_redacted", "output_blocked", "rbac_violation_prevented",
    "context_quarantined", "web_egress_blocked",
})
CACHEABLE_ROUTES = frozenset({"internal", "direct"})
STORED_FIELDS = ("answer", "answer_en", "citations", "route", "route_reason", "generation_mode", "output_verdict",
                 "standalone_question")


@dataclass
class Lookup:
    """What one request found, and what it needs to store its own answer afterwards."""
    status: str                     # hit | miss | skipped
    reason: str = ""
    scope_key: str = ""
    generations: dict = field(default_factory=dict)
    exact: str = ""
    sig: dict | None = None
    vector: np.ndarray | None = None
    entry: dict | None = None
    match: str = ""
    similarity: float = 0.0
    started: float = 0.0
    question: str = ""              # the text matched and stored (a follow-up's standalone question)
    followup: bool = False

    def info(self) -> dict:
        out = {"status": self.status}
        if self.reason:
            out["reason"] = self.reason
        if self.entry:
            out["entry_id"] = self.entry["id"]
        if self.status == "hit":
            out |= {"match": self.match, "similarity": round(self.similarity, 3)}
        if self.followup:
            out["followup"] = True
        return out


def _sig_json(sig: dict) -> dict:
    return {"content": sorted(sig["content"]), "hard": sorted(sig["hard"]), "negated": sig["negated"]}


def _sig_from_json(data: dict) -> dict:
    return {"content": frozenset(data["content"]), "hard": frozenset(data["hard"]), "negated": data["negated"]}


class AnswerCache:
    def __init__(self, db, embedder, *, fingerprint: dict, ttl_hours: float = 24, min_similarity: float = 0.8,
                 sharing: str = "scope", max_candidates: int = 500, max_entries: int = 20000):
        self.db = db
        self.embedder = embedder
        self.ttl = ttl_hours * 3600
        self.min_similarity = min_similarity
        self.sharing = sharing
        self.max_candidates = max_candidates
        self.max_entries = max_entries
        self.fingerprint = hashlib.sha256(json.dumps({"v": CACHE_FORMAT, **fingerprint}, sort_keys=True,
                                                     default=str).encode()).hexdigest()[:16]

    # --------------------------------------------------------------- keys
    def scope(self, principal: Principal, allow_web: bool, language: str = "en") -> tuple[str, list[str]]:
        scope = retrieval_scope(principal)
        web = bool(allow_web) and principal.has(Permission.WEB_SEARCH)
        key = {"scope": scope, "web": web, "settings": self.fingerprint}
        if language != "en":  # the question is matched in English; the answer is in the asker's language
            key["language"] = language
        if self.sharing == "user":
            key["user"] = principal.user_id
        departments = sorted({*scope["departments"], *(d for d, _ in scope["grants"]), GLOBAL})
        return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest(), departments

    # ------------------------------------------------------------- lookup
    def lookup(self, principal: Principal, question: str, *, allow_web: bool, history: list | None,
               language: str = "en", followup: bool = False) -> Lookup:
        """Find an answer to reuse. A follow-up is looked up only as the standalone question it was rewritten
        into (``followup=True``); its history then no longer matters, because that question stands alone."""
        started = time.perf_counter()
        if history and not followup:
            return Lookup("skipped", "follow-up question", started=started)
        if pii.redact(question, include_low_risk=True)[1]:
            return Lookup("skipped", "personal data in the question", started=started, followup=followup)
        scope_key, departments = self.scope(principal, allow_web, language)
        found = Lookup("miss", scope_key=scope_key, generations=self.db.corpus_generations(departments),
                       exact=exact_key(question), sig=signature(question), started=started,
                       question=question, followup=followup)
        now = time.time()
        candidates = self.db.cache_candidates(scope_key, now, self.max_candidates)
        stale = [c["id"] for c in candidates if json.loads(c["generations"]) != found.generations]
        live = [c for c in candidates if c["id"] not in set(stale)]
        if stale:
            self.db.cache_delete(ids=stale)
        best = next((c for c in live if c["exact_key"] == found.exact), None)
        if best is not None:
            found.match, found.similarity = "exact", 1.0
        else:
            found.vector = self._embed(question)
            if live:
                matrix = np.stack([np.frombuffer(c["vector"], dtype=np.float32) for c in live])
                sims = matrix @ found.vector
                for i in np.argsort(-sims):
                    if sims[i] < self.min_similarity:
                        break
                    ok, _ = same_question(_sig_from_json(json.loads(live[i]["signature"])), found.sig,
                                          float(sims[i]), min_similarity=self.min_similarity)
                    if ok:
                        best, found.match, found.similarity = live[i], "reworded", float(sims[i])
                        break
        if best is None:
            return found
        payload = json.loads(best["payload"])
        if not self._still_valid(principal, payload):
            self.db.cache_delete(ids=[best["id"]])
            found.reason = "a cited document changed or is no longer readable"
            return found
        self.db.cache_hit(best["id"], now)
        found.status, found.entry = "hit", best | {"payload": payload}
        return found

    def _embed(self, text: str) -> np.ndarray:
        v = np.asarray(self.embedder.embed_query(text), dtype=np.float32)
        n = float(np.linalg.norm(v))
        return v / n if n else v

    def _still_valid(self, principal: Principal, payload: dict) -> bool:
        cited = [c for c in payload.get("citations") or [] if c.get("source_type") == "internal"]
        docs = self.db.documents_by_ids([c["doc_id"] for c in cited if c.get("doc_id")])
        for c in cited:
            d = docs.get(c.get("doc_id") or "")
            if d is None or d.get("status", "current") != "current" or not can_read(
                    principal, d["department"], d["classification"]):
                return False
        return True

    def hit_state(self, found: Lookup) -> dict:
        """The agent-state fields of a cached answer (a deep copy: callers add freshness to citations)."""
        payload = copy.deepcopy(found.entry["payload"])
        state = {k: payload[k] for k in STORED_FIELDS if k in payload}
        state["events"] = payload.get("events") or []
        state["cache"] = found.info() | {"computed_ms": payload.get("computed_ms")}
        return state

    # -------------------------------------------------------------- store
    @staticmethod
    def cacheable(state: dict) -> str:
        """Why this answer can't be stored, or "" if it can."""
        if state.get("blocked"):
            return "blocked"
        if state.get("route") not in CACHEABLE_ROUTES:
            return f"route {state.get('route')}"
        if any(e.get("type") in UNCACHEABLE_EVENTS for e in state.get("events") or []):
            return "security event"
        if any(c.get("source_type") != "internal" for c in state.get("citations") or []):
            return "web sources"
        if not (state.get("answer") or "").strip():
            return "empty answer"
        return ""

    def store(self, found: Lookup, state: dict, *, user_id: str) -> Lookup:
        if found.status != "miss":
            return found
        why = self.cacheable(state)
        if why:
            return Lookup("miss", f"not stored: {why}")
        payload = {k: state.get(k) for k in STORED_FIELDS}
        payload["events"] = [e for e in state.get("events") or [] if e.get("type") == "sources_disagree"]
        payload["computed_ms"] = round(sum(s.get("ms", 0) for s in state.get("trace") or []), 1)
        question = found.question or state.get("question", "")
        vector = found.vector if found.vector is not None else self._embed(question)
        now = time.time()
        entry_id = self.db.cache_put(
            scope_key=found.scope_key, exact_key=found.exact, question=question[:2000],
            signature=_sig_json(found.sig), vector=vector.astype(np.float32).tobytes(),
            generations=found.generations, payload=payload, user_id=user_id, created_at=now,
            expires_at=now + self.ttl)
        return Lookup("stored", entry={"id": entry_id}, followup=found.followup)

    # -------------------------------------------------------- maintenance
    def purge(self) -> int:
        return self.db.cache_delete(expired_before=time.time()) + self.db.cache_trim(self.max_entries)

    def stats(self) -> dict:
        return self.db.cache_stats(time.time()) | {"ttl_hours": self.ttl / 3600, "sharing": self.sharing,
                                                   "min_similarity": self.min_similarity}
