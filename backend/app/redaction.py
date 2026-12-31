"""Remove a person's name from inside documents and conversations (right to be forgotten, beyond the records).

Erasure (``app.privacy.erase_user``) deletes a person's account and what they wrote, and replaces their name where
it is *recorded* (uploader, sync sources). Their name can also be *written* in documents ("approved by Dave Sales")
and in other people's questions and answers. This module finds those mentions and replaces them with
``[redacted]``:

* **Documents, every version.** The current version's indexed chunks are rewritten and re-embedded in place, its
  title and calculation tables too. Every version's stored original is replaced by its redacted text (so restoring
  an old version can't bring the name back), and the "what changed" records between versions are redacted.
* **Conversations.** Questions, answers, their cited snippets and conversation titles, feedback comments; cached
  answers that mention the person are dropped.
* **Not changed:** the audit log (kept intact under the legal-obligation exception, see ``app.privacy``), documents
  under a document hold (kept as evidence until released), and synced documents, whose text comes from their source
  and would come back at the next sync: the report names them so they are changed at the source.

The person in charge (``MANAGE_PRIVACY``) reads no extra documents: the preview lists titles, departments and
counts, never text. Matching is whole-word and case-insensitive; "First Last" also matches "Last, First".
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from app.ingestion.chunker import Chunk
from app.ingestion.parsers import parse_document
from app.privacy import PrivacyError, _finish, _start, active_document_holds

REDACTED = "[redacted]"
MAX_TERMS = 5


def compile_terms(terms: list[str]) -> re.Pattern:
    """One pattern for every way of writing the terms: whole words, any spacing, "Last, First" for two-word names."""
    clean = []
    for t in terms:
        t = " ".join((t or "").split())
        if not t:
            continue
        if len(t) < 3 or not re.search(r"[^\W\d_]", t):
            raise PrivacyError(f"{t!r} is too short to search for safely: use a full name or an email address")
        clean.append(t)
    if not clean:
        raise PrivacyError("Give a name or an email address to search for")
    if len(clean) > MAX_TERMS:
        raise PrivacyError(f"At most {MAX_TERMS} names or addresses at a time")
    forms = set()
    for t in clean:
        words = t.split(" ")
        forms.add(r"\s+".join(map(re.escape, words)))
        if len(words) == 2 and "@" not in t:
            forms.add(re.escape(words[1]) + r",\s*" + re.escape(words[0]))
    alternatives = "|".join(sorted(forms, key=len, reverse=True))
    return re.compile(rf"(?<![\w@.])(?:{alternatives})(?:'s)?(?![\w@])", re.IGNORECASE)


def _sub(pattern: re.Pattern, text: str | None) -> tuple[str | None, int]:
    if not text:
        return text, 0
    return pattern.subn(REDACTED, text)


def _sub_json(pattern: re.Pattern, value):
    """Redact every string inside a JSON value; returns (value, mentions)."""
    if isinstance(value, str):
        return _sub(pattern, value)
    if isinstance(value, list):
        out, n = [], 0
        for v in value:
            v, k = _sub_json(pattern, v)
            out.append(v)
            n += k
        return out, n
    if isinstance(value, dict):
        out, n = {}, 0
        for key, v in value.items():
            v, k = _sub_json(pattern, v)
            out[key] = v
            n += k
        return out, n
    return value, 0


class Redactor:
    def __init__(self, services):
        self.services = services
        self.db = services.db
        self.store = services.store
        self.ingestion = services.ingestion

    # ------------------------------------------------------------------ reading
    def _version_text(self, row: dict) -> str:
        """The text of a version: its index (current) or its stored file (superseded)."""
        if row["status"] == "current":
            text = self.store.document_text(row["id"])
            if text:
                return text
        path = self._stored_file(row["id"])
        if path is None:
            return ""
        name = path.name if path.name.endswith(".redacted.md") else row["filename"]
        try:
            parsed = parse_document(name, path.read_bytes(), pdf_strategy=self.ingestion.pdf_parser,
                                    llama_key=self.ingestion.llama_key, ocr=self.ingestion.ocr)
        except Exception:  # an unreadable file can't hold a mention we could remove; the report says so
            return ""
        return "\n".join("\n".join([s.text, *s.rows]) for s in parsed.sections)

    def _stored_file(self, doc_id: str) -> Path | None:
        files = sorted(self.ingestion.upload_dir.glob(f"{doc_id}.*"))
        return files[0] if files else None

    def _series(self) -> dict[str, list[dict]]:
        with self.db.connect() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM documents ORDER BY version DESC")]
        series: dict[str, list[dict]] = {}
        for r in rows:
            series.setdefault(r["series_id"] or r["id"], []).append(r)
        return series

    # ------------------------------------------------------------------ find
    def find(self, pattern: re.Pattern) -> dict:
        """Where the terms appear: documents (titles and counts only) and conversations (counts)."""
        holds = active_document_holds(self.db)
        held_depts = {h["department"] for h in holds if h["department"]}
        held_series = {h["series_id"] for h in holds if h["series_id"]}
        synced = self.db.sync_source_of([v["id"] for vs in self._series().values() for v in vs
                                         if v["status"] == "current"])
        documents = []
        for sid, versions in self._series().items():
            current = next((v for v in versions if v["status"] == "current"), versions[0])
            mentions, in_versions = 0, 0
            for v in versions:
                n = len(pattern.findall(self._version_text(v))) + len(pattern.findall(v["title"] or ""))
                n += len(pattern.findall(v.get("changes") or ""))
                n += sum(len(pattern.findall(t["header"] + t["rows"])) for t in self._raw_tables(v["id"]))
                mentions += n
                in_versions += 1 if n else 0
            if not mentions:
                continue
            blocked = None
            if current["department"] in held_depts or sid in held_series:
                blocked = "under a document hold: release it first"
            elif current["id"] in synced:
                blocked = f"synced from {synced[current['id']]['source']}: change it at the source"
            documents.append({"id": current["id"], "title": current["title"], "department": current["department"],
                              "classification": current["classification"], "mentions": mentions,
                              "versions": in_versions, "blocked": blocked})
        with self.db.connect() as c:
            messages = sum(1 for r in c.execute("SELECT content, metadata FROM messages")
                           if pattern.search(r["content"]) or pattern.search(r["metadata"]))
            titles = sum(1 for r in c.execute("SELECT title FROM conversations") if pattern.search(r["title"]))
            comments = sum(1 for r in c.execute("SELECT comment FROM feedback WHERE comment IS NOT NULL")
                           if pattern.search(r["comment"]))
            cached = sum(1 for r in c.execute("SELECT question, payload FROM answer_cache")
                         if pattern.search(r["question"]) or pattern.search(r["payload"]))
        documents.sort(key=lambda d: (d["blocked"] is not None, -d["mentions"]))
        return {"documents": documents,
                "conversations": {"messages": messages, "titles": titles, "feedback_comments": comments,
                                  "cached_answers": cached}}

    def _raw_tables(self, doc_id: str) -> list[dict]:
        with self.db.connect() as c:
            return [dict(r) for r in c.execute("SELECT sheet, header, rows FROM doc_tables WHERE doc_id=?",
                                               (doc_id,))]

    # ------------------------------------------------------------------ redact
    def redact(self, pattern: re.Pattern, doc_ids: list[str], *, conversations: bool) -> dict:
        found = {d["id"]: d for d in self.find(pattern)["documents"]}
        counts = {"documents": 0, "versions": 0, "mentions": 0, "messages": 0, "conversation_titles": 0,
                  "feedback_comments": 0, "cached_answers": 0}
        skipped = []
        departments = set()
        for doc_id in dict.fromkeys(doc_ids):
            doc = found.get(doc_id)
            if doc is None:
                skipped.append({"id": doc_id, "why": "no mention found (or not a current document)"})
                continue
            if doc["blocked"]:
                skipped.append({"id": doc_id, "title": doc["title"], "why": doc["blocked"]})
                continue
            versions, mentions = self._redact_series(pattern, doc_id)
            counts["documents"] += 1
            counts["versions"] += versions
            counts["mentions"] += mentions
            departments.add(doc["department"])
        if conversations:
            counts.update(self._redact_conversations(pattern))
        if departments or counts["cached_answers"]:
            self.db.bump_corpus(*(departments or {"*"}))
        return {"counts": counts, "skipped": skipped}

    def _redact_series(self, pattern: re.Pattern, doc_id: str) -> tuple[int, int]:
        versions_changed, total = 0, 0
        for v in self.db.document_versions(doc_id):
            n = 0
            text = self._version_text(v)
            redacted_text, k = _sub(pattern, text)
            n += k
            title, k = _sub(pattern, v["title"])
            n += k
            changes = v.get("changes")
            if changes:
                value, k = _sub_json(pattern, json.loads(changes))
                changes = json.dumps(value)
                n += k
            for t in self._raw_tables(v["id"]):
                header, k1 = _sub_json(pattern, json.loads(t["header"]))
                rows, k2 = _sub_json(pattern, json.loads(t["rows"]))
                if k1 + k2:
                    with self.db.connect() as c:
                        c.execute("UPDATE doc_tables SET header=?, rows=? WHERE doc_id=? AND sheet=?",
                                  (json.dumps(header), json.dumps(rows), v["id"], t["sheet"]))
                    n += k1 + k2
            if not n:
                continue
            with self.db.connect() as c:
                c.execute("UPDATE documents SET title=?, changes=? WHERE id=?", (title, changes, v["id"]))
            if v["status"] == "current":
                self._rewrite_index(pattern, v["id"], title)
            # the stored original still holds the name: keep only the redacted text, so a restore stays redacted
            for f in self.ingestion.upload_dir.glob(f"{v['id']}.*"):
                f.unlink(missing_ok=True)
            (self.ingestion.upload_dir / f"{v['id']}.redacted.md").write_text(f"# {title}\n\n{redacted_text}\n")
            versions_changed += 1
            total += n
        return versions_changed, total

    def _rewrite_index(self, pattern: re.Pattern, doc_id: str, title: str) -> None:
        payloads = self.store.document_payloads(doc_id)
        if not payloads:
            return
        meta_keys = ("doc_id", "title", "filename", "department", "classification", "classification_level")
        meta = {k: payloads[0].get(k) for k in meta_keys} | {"title": title}
        chunks = []
        for p in payloads:
            text, _ = _sub(pattern, p.get("text") or "")
            header, _ = _sub(pattern, p.get("context_header") or "")
            extra = {k: v for k, v in p.items() if k not in (*meta_keys, "text", "context_header", "chunk_index")}
            extra, _ = _sub_json(pattern, extra)
            chunks.append(Chunk(text=text, context_header=header, index=int(p.get("chunk_index", 0)),
                                metadata=extra))
        self.store.upsert_chunks(meta, chunks)  # same point ids: replaced in place, re-embedded

    def _redact_conversations(self, pattern: re.Pattern) -> dict:
        counts = {"messages": 0, "conversation_titles": 0, "feedback_comments": 0, "cached_answers": 0}
        with self.db.connect() as c:
            for r in c.execute("SELECT id, content, metadata FROM messages").fetchall():
                content, k1 = _sub(pattern, r["content"])
                meta, k2 = _sub_json(pattern, json.loads(r["metadata"] or "{}"))
                if k1 + k2:
                    c.execute("UPDATE messages SET content=?, metadata=? WHERE id=?",
                              (content, json.dumps(meta), r["id"]))
                    counts["messages"] += 1
            for r in c.execute("SELECT id, title FROM conversations").fetchall():
                title, k = _sub(pattern, r["title"])
                if k:
                    c.execute("UPDATE conversations SET title=? WHERE id=?", (title, r["id"]))
                    counts["conversation_titles"] += 1
            for r in c.execute("SELECT id, comment FROM feedback WHERE comment IS NOT NULL").fetchall():
                comment, k = _sub(pattern, r["comment"])
                if k:
                    c.execute("UPDATE feedback SET comment=? WHERE id=?", (comment, r["id"]))
                    counts["feedback_comments"] += 1
            doomed = [r["id"] for r in c.execute("SELECT id, question, payload FROM answer_cache").fetchall()
                      if pattern.search(r["question"]) or pattern.search(r["payload"])]
            c.executemany("DELETE FROM answer_cache WHERE id=?", [(i,) for i in doomed])
            counts["cached_answers"] = len(doomed)
        return counts


# ---------------------------------------------------------------------------------------------- entry points
def terms_for(services, terms: list[str] | None, user_id: str | None) -> list[str]:
    """The terms to search: those given, plus a known person's name and email."""
    out = [t for t in (terms or []) if t and t.strip()]
    if user_id:
        user = services.db.get_user(user_id)
        if user is None:
            raise PrivacyError("User not found")
        out += [user["name"], user["email"]]
    return list(dict.fromkeys(out))


def find_mentions(services, terms: list[str]) -> dict:
    return Redactor(services).find(compile_terms(terms)) | {"terms": len(terms)}


def redact_mentions(services, terms: list[str], doc_ids: list[str], *, conversations: bool, actor: dict,
                    subject_id: str | None = None, reference: str | None = None) -> dict:
    """Redact the terms in these documents (current ids) and, if asked, in every conversation. Audited without the
    terms themselves: the audit log must not bring the name back."""
    pattern = compile_terms(terms)
    if subject_id:
        from app.privacy import active_holds  # a person under legal hold: their mentions are evidence too
        if any(h["user_id"] == subject_id for h in active_holds(services.db)):
            from app.privacy import LegalHoldActive
            raise LegalHoldActive("This person is under a legal hold: release it before redacting")
    rid = _start(services.db, "redaction", dry_run=False, triggered_by=actor["email"], subject_id=subject_id,
                 reference=reference)
    started = time.time()
    result = Redactor(services).redact(pattern, doc_ids, conversations=conversations)
    details = {"skipped": result["skipped"], "terms": len(terms), "seconds": round(time.time() - started, 2)}
    _finish(services.db, rid, "ok", result["counts"], details)
    services.db.audit("mentions_redacted", severity="warning", user_id=actor["user_id"], user_email=actor["email"],
                      doc_ids=list(doc_ids)[:200],
                      details={"run_id": rid, "subject_id": subject_id, "reference": reference,
                               "counts": result["counts"], "skipped": len(result["skipped"])})
    return {"id": rid, "status": "ok", "counts": result["counts"], "details": details}
