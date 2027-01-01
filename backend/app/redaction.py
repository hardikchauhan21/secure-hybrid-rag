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

**Nicknames and roles.** A person is also written as "Dave", "D. Sales" or "the VP of Sales". ``suggest_aliases``
proposes such terms, from a table of common nicknames and from role phrases written next to the person's name
("Dave Sales, VP of Sales"), with counts only. These go in as *nearby* terms: they are replaced only in a document
(any of its versions), a conversation, a feedback comment or a cached answer that also names the person, because
"the CFO" elsewhere may be someone else, and "Dave" another Dave.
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
MAX_NEARBY = 10


def compile_terms(terms: list[str], limit: int = MAX_TERMS) -> re.Pattern:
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
    if len(clean) > limit:
        raise PrivacyError(f"At most {limit} names or addresses at a time")
    forms = set()
    for t in clean:
        words = t.split(" ")
        forms.add(r"\s+".join(map(re.escape, words)))
        if len(words) == 2 and "@" not in t:
            forms.add(re.escape(words[1]) + r",\s*" + re.escape(words[0]))
    alternatives = "|".join(sorted(forms, key=len, reverse=True))
    return re.compile(rf"(?<![\w@.])(?:{alternatives})(?:'s)?(?![\w@])", re.IGNORECASE)


class Terms:
    """The person's names (``main``) and, optionally, nearby terms that count only where a main term appears too."""

    def __init__(self, terms: list[str], nearby: list[str] | None = None):
        self.main = compile_terms(terms)
        nearby = [t for t in (nearby or []) if t and t.strip()]
        self.both = compile_terms(list(terms) + nearby, limit=MAX_TERMS + MAX_NEARBY) if nearby else self.main
        self.nearby = len(nearby)

    def within(self, *texts) -> re.Pattern:
        """The pattern for one unit (a document's versions, a conversation): the nearby terms too, if it names
        the person."""
        if self.both is self.main:
            return self.main
        named = any(self.main.search(t) for t in texts if isinstance(t, str) and t)
        return self.both if named else self.main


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
    def find(self, terms: Terms) -> dict:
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
            pattern = terms.within(*self._series_texts(versions))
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
            scope = self._conversation_patterns(c, terms)
            messages = sum(1 for r in c.execute("SELECT conversation_id, content, metadata FROM messages")
                           if (p := scope.get(r["conversation_id"], terms.main)).search(r["content"])
                           or p.search(r["metadata"]))
            titles = sum(1 for r in c.execute("SELECT id, title FROM conversations")
                         if scope.get(r["id"], terms.main).search(r["title"]))
            comments = sum(1 for r in c.execute("SELECT comment FROM feedback WHERE comment IS NOT NULL")
                           if terms.within(r["comment"]).search(r["comment"]))
            cached = sum(1 for r in c.execute("SELECT question, payload FROM answer_cache")
                         if (p := terms.within(r["question"], r["payload"])).search(r["question"])
                         or p.search(r["payload"]))
        documents.sort(key=lambda d: (d["blocked"] is not None, -d["mentions"]))
        return {"documents": documents,
                "conversations": {"messages": messages, "titles": titles, "feedback_comments": comments,
                                  "cached_answers": cached}}

    def _series_texts(self, versions: list[dict]) -> list[str]:
        """Everything a document's versions hold, to decide whether it names the person."""
        out = []
        for v in versions:
            out += [self._version_text(v), v["title"] or "", v.get("changes") or ""]
            out += [t["header"] + t["rows"] for t in self._raw_tables(v["id"])]
        return out

    @staticmethod
    def _conversation_patterns(c, terms: Terms) -> dict[str, re.Pattern]:
        """For each conversation that names the person (in its title or any message), the pattern with the nearby
        terms; every other conversation uses the names alone."""
        if terms.both is terms.main:
            return {}
        named = {r["id"] for r in c.execute("SELECT id, title FROM conversations") if terms.main.search(r["title"])}
        named |= {r["conversation_id"] for r in c.execute("SELECT conversation_id, content, metadata FROM messages")
                  if terms.main.search(r["content"]) or terms.main.search(r["metadata"] or "")}
        return dict.fromkeys(named, terms.both)

    def _raw_tables(self, doc_id: str) -> list[dict]:
        with self.db.connect() as c:
            return [dict(r) for r in c.execute("SELECT sheet, header, rows FROM doc_tables WHERE doc_id=?",
                                               (doc_id,))]

    # ------------------------------------------------------------------ redact
    def redact(self, terms: Terms, doc_ids: list[str], *, conversations: bool) -> dict:
        found = {d["id"]: d for d in self.find(terms)["documents"]}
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
            versions, mentions = self._redact_series(terms, doc_id)
            counts["documents"] += 1
            counts["versions"] += versions
            counts["mentions"] += mentions
            departments.add(doc["department"])
        if conversations:
            counts.update(self._redact_conversations(terms))
        if departments or counts["cached_answers"]:
            self.db.bump_corpus(*(departments or {"*"}))
        return {"counts": counts, "skipped": skipped}

    def _redact_series(self, terms: Terms, doc_id: str) -> tuple[int, int]:
        versions_changed, total = 0, 0
        all_versions = self.db.document_versions(doc_id)
        pattern = terms.within(*self._series_texts(all_versions))  # decided before any version loses the name
        for v in all_versions:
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

    def _redact_conversations(self, terms: Terms) -> dict:
        counts = {"messages": 0, "conversation_titles": 0, "feedback_comments": 0, "cached_answers": 0}
        with self.db.connect() as c:
            scope = self._conversation_patterns(c, terms)  # decided before any message loses the name
            for r in c.execute("SELECT id, conversation_id, content, metadata FROM messages").fetchall():
                pattern = scope.get(r["conversation_id"], terms.main)
                content, k1 = _sub(pattern, r["content"])
                meta, k2 = _sub_json(pattern, json.loads(r["metadata"] or "{}"))
                if k1 + k2:
                    c.execute("UPDATE messages SET content=?, metadata=? WHERE id=?",
                              (content, json.dumps(meta), r["id"]))
                    counts["messages"] += 1
            for r in c.execute("SELECT id, title FROM conversations").fetchall():
                title, k = _sub(scope.get(r["id"], terms.main), r["title"])
                if k:
                    c.execute("UPDATE conversations SET title=? WHERE id=?", (title, r["id"]))
                    counts["conversation_titles"] += 1
            for r in c.execute("SELECT id, comment FROM feedback WHERE comment IS NOT NULL").fetchall():
                comment, k = _sub(terms.within(r["comment"]), r["comment"])
                if k:
                    c.execute("UPDATE feedback SET comment=? WHERE id=?", (comment, r["id"]))
                    counts["feedback_comments"] += 1
            doomed = [r["id"] for r in c.execute("SELECT id, question, payload FROM answer_cache").fetchall()
                      if (p := terms.within(r["question"], r["payload"])).search(r["question"])
                      or p.search(r["payload"])]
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


def find_mentions(services, terms: list[str], nearby: list[str] | None = None) -> dict:
    found = Redactor(services).find(Terms(terms, nearby))
    return found | {"terms": len(terms), "nearby": len([t for t in nearby or [] if t and t.strip()])}


def redact_mentions(services, terms: list[str], doc_ids: list[str], *, conversations: bool, actor: dict,
                    subject_id: str | None = None, reference: str | None = None,
                    nearby: list[str] | None = None) -> dict:
    """Redact the terms in these documents (current ids) and, if asked, in every conversation; nearby terms only
    where the person is named too. Audited without the terms themselves: the audit log must not bring the name
    back."""
    pattern = Terms(terms, nearby)
    if subject_id:
        from app.privacy import active_holds  # a person under legal hold: their mentions are evidence too
        if any(h["user_id"] == subject_id for h in active_holds(services.db)):
            from app.privacy import LegalHoldActive
            raise LegalHoldActive("This person is under a legal hold: release it before redacting")
    rid = _start(services.db, "redaction", dry_run=False, triggered_by=actor["email"], subject_id=subject_id,
                 reference=reference)
    started = time.time()
    result = Redactor(services).redact(pattern, doc_ids, conversations=conversations)
    details = {"skipped": result["skipped"], "terms": len(terms), "nearby": pattern.nearby,
               "seconds": round(time.time() - started, 2)}
    _finish(services.db, rid, "ok", result["counts"], details)
    services.db.audit("mentions_redacted", severity="warning", user_id=actor["user_id"], user_email=actor["email"],
                      doc_ids=list(doc_ids)[:200],
                      details={"run_id": rid, "subject_id": subject_id, "reference": reference,
                               "counts": result["counts"], "skipped": len(result["skipped"])})
    return {"id": rid, "status": "ok", "counts": result["counts"], "details": details}


# ---------------------------------------------------------------------------------------------- aliases
# Common English short forms, both ways ("David" -> "Dave", "Bob" -> "Robert"). Not exhaustive: the person in
# charge can always type a nickname; this only saves them from having to think of the usual ones.
_NICKNAMES = {
    "alexander": ["alex", "xander"], "alexandra": ["alex", "sandra", "lexi"], "andrew": ["andy", "drew"],
    "anthony": ["tony"], "benjamin": ["ben", "benny"], "catherine": ["cathy", "kate", "katie"],
    "charles": ["charlie", "chuck"], "christopher": ["chris"], "christina": ["chris", "tina"],
    "daniel": ["dan", "danny"],
    "david": ["dave", "davey"], "deborah": ["debbie", "deb"], "donald": ["don"], "edward": ["ed", "eddie", "ted"],
    "elizabeth": ["liz", "beth", "lizzie", "betty"], "emily": ["em"], "frederick": ["fred", "freddie"],
    "gregory": ["greg"], "jacob": ["jake"], "james": ["jim", "jimmy", "jamie"], "jennifer": ["jen", "jenny"],
    "jessica": ["jess"], "jonathan": ["jon"], "john": ["johnny", "jack"], "joseph": ["joe", "joey"],
    "joshua": ["josh"], "katherine": ["kate", "kathy", "katie"], "kenneth": ["ken", "kenny"],
    "margaret": ["maggie", "meg", "peggy"], "matthew": ["matt"], "michael": ["mike", "mikey"],
    "nicholas": ["nick", "nicky"], "patricia": ["pat", "patty", "trish"], "patrick": ["pat", "paddy"],
    "peter": ["pete"], "rebecca": ["becky", "becca"], "richard": ["rick", "rich", "dick"],
    "robert": ["rob", "bob", "bobby"],
    "ronald": ["ron", "ronnie"], "samuel": ["sam", "sammy"], "samantha": ["sam", "sammy"], "stephen": ["steve"],
    "steven": ["steve"], "susan": ["sue", "susie"], "thomas": ["tom", "tommy"], "timothy": ["tim"],
    "victoria": ["vicky", "tori"], "william": ["will", "bill", "billy", "liam"], "zachary": ["zach"],
    # names common in the demo's market
    "abhishek": ["abhi"], "aditya": ["adi"], "priyanka": ["priya"], "rajesh": ["raj"], "suresh": ["suri"],
    "venkatesh": ["venky"], "krishna": ["kris"],
}
_FULL = {}
for _full, _shorts in _NICKNAMES.items():
    for _short in _shorts:
        _FULL.setdefault(_short, []).append(_full)

# A role written next to a name: "Dave Sales, VP of Sales," / "VP of Sales Dave Sales" / "Dave Sales (Head of
# Sales)" / "Dave Sales, our new CFO". The role must hold one of these words, so "Dave Sales, Sam Ortiz" isn't one.
_ROLE_WORD = (r"(?:CEO|CFO|CTO|COO|CIO|CISO|CHRO|CMO|CRO|DPO|GC|VP|SVP|EVP|AVP|Vice\s+President|President|Director|"
              r"Head|Chief|Officer|Manager|Lead|Controller|Treasurer|Counsel|Partner|Administrator|Coordinator|"
              r"Supervisor|Principal|Chair(?:man|woman|person)?|Founder|Owner|Secretary|Auditor|Recruiter)")
_ROLE_PHRASE = (rf"(?:[A-Z][\w&-]*\s+){{0,3}}{_ROLE_WORD}(?:\s+(?:of|for|and|&)\s+(?:the\s+)?[A-Z][\w&.-]*"
                rf"(?:\s+[A-Z][\w&.-]*){{0,2}})?")


def _role_patterns(name: str) -> list[re.Pattern]:
    n = r"\s+".join(map(re.escape, name.split()))
    return [
        re.compile(rf"\b{n}\s*(?:,|\(|-|–|—)\s*(?:the\s+|our\s+|(?:the\s+|our\s+)?new\s+|acting\s+|interim\s+)?"
                   rf"(?P<role>{_ROLE_PHRASE})"),
        re.compile(rf"(?<![\w])(?P<role>{_ROLE_PHRASE})\s*,?\s+{n}\b"),
    ]


def _name_forms(name: str) -> list[tuple[str, str]]:
    """(term, kind) for the usual other ways of writing a name: nicknames, first name alone, initial + last name."""
    words = name.split()
    if len(words) < 2 or "@" in name:
        return []
    first, last = words[0], words[-1]
    forms: list[tuple[str, str]] = []
    for alt in _NICKNAMES.get(first.lower(), []) + _FULL.get(first.lower(), []):
        alt = alt.capitalize()
        forms += [(f"{alt} {last}", "nickname"), (alt, "nickname")]
    forms += [(first, "first name"), (f"{first[0]}. {last}", "initial")]
    return [(t, k) for t, k in dict.fromkeys(forms) if len(t) >= 3]


def suggest_aliases(services, terms: list[str]) -> list[dict]:
    """Other terms that probably mean this person, each with the number of documents that contain it *and* name
    the person (where a nearby term would be replaced) and the number that contain it at all. Only the term is
    shown, never the text around it."""
    compile_terms(terms)  # same validation as a search
    names = [t for t in terms if "@" not in t and len(t.split()) >= 2]
    red = Redactor(services)
    series = red._series()
    texts = {}
    for sid, versions in series.items():
        texts[sid] = "\n".join([red._version_text(v) + "\n" + (v["title"] or "") for v in versions]
                               + [t["header"] + t["rows"] for v in versions for t in red._raw_tables(v["id"])])
    main = compile_terms(terms)
    named = {sid for sid, t in texts.items() if main.search(t)}
    candidates: dict[str, str] = {}
    for name in names:
        for term, kind in _name_forms(name):
            candidates.setdefault(term, kind)
        for pattern in _role_patterns(name):
            for sid in named:
                for m in pattern.finditer(texts[sid]):
                    role = " ".join(m["role"].split()).strip(" ,.;:()")
                    if 3 <= len(role) <= 60 and not main.fullmatch(role):
                        candidates.setdefault(role, "role")
    given = {t.lower() for t in terms}
    out = []
    for term, kind in candidates.items():
        if term.lower() in given:
            continue
        try:
            pattern = compile_terms([term])
        except PrivacyError:
            continue
        anywhere = [sid for sid, t in texts.items() if pattern.search(main.sub("", t))]
        together = [sid for sid in anywhere if sid in named]
        if together or kind == "role":
            out.append({"term": term, "kind": kind, "documents": len(together), "documents_anywhere": len(anywhere)})
    order = {"role": 0, "nickname": 1, "initial": 2, "first name": 3}
    out.sort(key=lambda a: (-a["documents"], order[a["kind"]], a["term"]))
    return out[:MAX_NEARBY]
