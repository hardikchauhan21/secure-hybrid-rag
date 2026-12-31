"""Data retention and the right to be forgotten.

* **Retention policy.** Conversations inactive for longer than their owner's retention period are deleted, with
  their messages and the feedback on them. Each department can have its own period; someone in several
  departments gets the strictest. Closed access requests and (optionally) old audit entries have periods too.
* **Documents.** A document not re-uploaded for its retention period is deleted with every version; old
  (superseded) versions can go sooner, counted from when they were replaced. The period is the most specific rule
  that applies: the document's **type** (contract, policy, financial record…), else its **classification**, else
  its **department**, else the default; 0 at any level means "keep" and overrides the less specific rules. Synced
  documents are left to their source. A **document hold** (a whole department, or one document) keeps them.
* **Legal hold.** A person under hold is skipped by retention and can't be erased, until the hold is released.
* **Erasure.** Everything about one person goes: account, single sign-on links, conversations, messages, feedback
  (theirs and on their answers), access requests. Their name on documents and sync sources is replaced.
* **The audit log stays intact.** It is the record of who accessed what, kept under the legal-obligation exception
  (GDPR Art. 17(3)(b)); its rows are hash-chained and are never edited. An erased person's entries are masked in
  every view and left out of analytics; they leave when audit retention prunes them, from the start of the chain,
  with an anchor so the rest still verifies.

Every retention run and erasure writes a **report** (``privacy_runs``) and an audit event.
"""

from __future__ import annotations

import json
import time
import uuid

from app.security.rbac import DEPARTMENTS, Classification

DAY = 86400
POLICY_KEY = "retention_policy"
ERASED = "[erased user]"
CLOSED_REQUESTS = ("denied", "cancelled", "revoked", "expired")
# What a document is, for retention schedules ("contracts: 7 years after the last change"). Set at upload, guessed
# from the title when not given, and editable.
DOCUMENT_TYPES = ("policy", "contract", "financial", "hr_record", "report", "minutes", "guide", "other")
CLASSIFICATIONS = tuple(c.label for c in Classification)
_TYPE_HINTS = (
    ("contract", ("contract", "agreement", "nda", "msa", "sow", "statement of work", "terms")),
    ("minutes", ("minutes", "resolution", "board")),
    ("financial", ("budget", "financial", "invoice", "forecast", "revenue", "expense", "p&l", "ledger")),
    ("hr_record", ("employee records", "personnel", "payroll", "compensation", "salary", "performance review")),
    ("policy", ("policy", "policies", "code of conduct", "handbook", "standard", "procedure")),
    ("report", ("report", "review", "analysis", "audit", "assessment")),
    ("guide", ("guide", "runbook", "playbook", "manual", "how to", "notes", "overview", "faq")),
)


class PrivacyError(ValueError):
    pass


class LegalHoldActive(PrivacyError):
    pass


# ------------------------------------------------------------------------------------------------ policy
def default_policy(settings) -> dict:
    return {"chat_days": settings.retention_chat_days, "department_chat_days": {},
            "access_request_days": settings.retention_access_request_days,
            "audit_days": settings.retention_audit_days,
            "document_days": settings.retention_document_days, "department_document_days": {},
            "classification_document_days": {}, "type_document_days": {},
            "superseded_days": settings.retention_superseded_days}


def get_policy(services) -> dict:
    stored = services.db.get_setting(POLICY_KEY)
    policy = default_policy(services.settings) | (stored["value"] if stored else {})
    return policy | {"updated_by": stored["updated_by"] if stored else None,
                     "updated_at": stored["updated_at"] if stored else None}


def validate_policy(policy: dict) -> dict:
    clean = {}
    for key in ("chat_days", "access_request_days", "audit_days", "document_days", "superseded_days"):
        value = policy.get(key, 0 if key in ("document_days", "superseded_days") else None)
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 36500:
            raise PrivacyError(f"{key} must be a whole number of days from 0 (keep) to 36500")
        clean[key] = value
    if 0 < clean["audit_days"] < 30:
        raise PrivacyError("Audit entries must be kept at least 30 days")
    for key, allowed, what in (("department_chat_days", DEPARTMENTS, "department"),
                               ("department_document_days", DEPARTMENTS, "department"),
                               ("classification_document_days", CLASSIFICATIONS, "classification"),
                               ("type_document_days", DOCUMENT_TYPES, "document type")):
        depts = {}
        for dept, days in (policy.get(key) or {}).items():
            if dept not in allowed:
                raise PrivacyError(f"Unknown {what} {dept!r}")
            if not isinstance(days, int) or isinstance(days, bool) or not 0 <= days <= 36500:
                raise PrivacyError(f"Days for {dept} must be from 0 (keep) to 36500")
            depts[dept] = days
        clean[key] = depts
    return clean


def guess_document_type(title: str, filename: str = "") -> str:
    """A first guess from the title or file name; the uploader can change it."""
    text = f" {title} {filename} ".lower().replace("_", " ").replace("-", " ")
    for kind, hints in _TYPE_HINTS:
        if any(f" {h}" in text for h in hints):
            return kind
    return "other"


def document_rule(policy: dict, department: str, classification: str | None = None,
                  doc_type: str | None = None) -> tuple[int, str]:
    """The retention period of a document (0 keeps) and the rule that set it: type, then classification, then
    department, then the default; the most specific rule that is set wins."""
    for key, value, label in (("type_document_days", doc_type, "type"),
                              ("classification_document_days", classification, "classification"),
                              ("department_document_days", department, "department")):
        rules = policy.get(key) or {}
        if value and value in rules:
            return rules[value], f"{label} {value.replace('_', ' ')}"
    return policy.get("document_days", 0), "default"


def document_days_for(policy: dict, department: str, classification: str | None = None,
                      doc_type: str | None = None) -> int:
    """How long a document is kept after its last upload (0 keeps)."""
    return document_rule(policy, department, classification, doc_type)[0]


def chat_days_for(policy: dict, departments: list[str]) -> int:
    """The retention period of someone's conversations: the strictest of their departments' (0 keeps)."""
    overrides = policy.get("department_chat_days") or {}
    applicable = [overrides.get(d, policy["chat_days"]) for d in departments] or [policy["chat_days"]]
    positive = [d for d in applicable if d > 0]
    return min(positive) if positive else 0


# ------------------------------------------------------------------------------------------------ holds
def active_holds(db) -> list[dict]:
    with db.connect() as c:
        rows = c.execute("SELECT h.*, u.email AS user_email, u.name AS user_name FROM legal_holds h"
                         " LEFT JOIN users u ON u.id = h.user_id WHERE h.released_at IS NULL"
                         " ORDER BY h.created_at DESC").fetchall()
    return [dict(r) for r in rows]


def held_user_ids(db) -> set[str]:
    with db.connect() as c:
        return {r[0] for r in c.execute("SELECT DISTINCT user_id FROM legal_holds WHERE released_at IS NULL")}


def place_hold(db, user_id: str, reason: str, actor: str) -> dict:
    if db.get_user(user_id) is None:
        raise PrivacyError("User not found")
    if user_id in held_user_ids(db):
        raise PrivacyError("This person is already under a legal hold")
    hid = uuid.uuid4().hex
    with db.connect() as c:
        c.execute("INSERT INTO legal_holds(id,user_id,reason,created_by,created_at) VALUES (?,?,?,?,?)",
                  (hid, user_id, reason, actor, time.time()))
    return next(h for h in active_holds(db) if h["id"] == hid)


def release_hold(db, hold_id: str, actor: str) -> dict:
    with db.connect() as c:
        row = c.execute("SELECT * FROM legal_holds WHERE id=? AND released_at IS NULL", (hold_id,)).fetchone()
        if row is None:
            raise PrivacyError("No active hold with that id")
        c.execute("UPDATE legal_holds SET released_by=?, released_at=? WHERE id=?", (actor, time.time(), hold_id))
    return dict(row)


def active_document_holds(db) -> list[dict]:
    with db.connect() as c:
        rows = c.execute("SELECT h.*, d.title AS document_title FROM document_holds h LEFT JOIN documents d"
                         " ON d.id = (SELECT id FROM documents WHERE COALESCE(series_id, id) = h.series_id"
                         " ORDER BY version DESC LIMIT 1) WHERE h.released_at IS NULL"
                         " ORDER BY h.created_at DESC").fetchall()
    return [dict(r) for r in rows]


def place_document_hold(db, *, department: str | None, doc_id: str | None, reason: str, actor: str) -> dict:
    """Hold a whole department's documents, or one document with all its versions."""
    if bool(department) == bool(doc_id):
        raise PrivacyError("Hold either a department or one document")
    series = None
    if department and department not in DEPARTMENTS:
        raise PrivacyError(f"Unknown department {department!r}")
    if doc_id:
        versions = db.document_versions(doc_id)
        if not versions:
            raise PrivacyError("Document not found")
        series = versions[0]["series_id"] or versions[0]["id"]
    for h in active_document_holds(db):
        if (department and h["department"] == department) or (series and h["series_id"] == series):
            raise PrivacyError("Already under a hold")
    hid = uuid.uuid4().hex
    with db.connect() as c:
        c.execute("INSERT INTO document_holds(id,department,series_id,reason,created_by,created_at)"
                  " VALUES (?,?,?,?,?,?)", (hid, department, series, reason, actor, time.time()))
    return next(h for h in active_document_holds(db) if h["id"] == hid)


def release_document_hold(db, hold_id: str, actor: str) -> dict:
    with db.connect() as c:
        row = c.execute("SELECT * FROM document_holds WHERE id=? AND released_at IS NULL", (hold_id,)).fetchone()
        if row is None:
            raise PrivacyError("No active hold with that id")
        c.execute("UPDATE document_holds SET released_by=?, released_at=? WHERE id=?",
                  (actor, time.time(), hold_id))
    return dict(row)


def _document_retention(services, policy: dict, now: float, *, dry_run: bool) -> tuple[dict, dict]:
    """Expired documents (every version) and old superseded versions; held and synced ones are kept."""
    db = services.db
    holds = active_document_holds(db)
    held_depts = {h["department"] for h in holds if h["department"]}
    held_series = {h["series_id"] for h in holds if h["series_id"]}
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT id, COALESCE(series_id, id) AS series, title, department, classification, doc_type, status,"
            " version, created_at, superseded_at FROM documents")]
    synced = db.sync_source_of([r["id"] for r in rows if r["status"] == "current"])
    counts = {"documents": 0, "document_versions": 0}
    details: dict = {"documents": [], "kept_for_hold": 0, "kept_synced": 0}
    series: dict[str, list[dict]] = {}
    for r in rows:
        series.setdefault(r["series"], []).append(r)
    doomed_series, doomed_versions = [], []
    for sid, versions in series.items():
        current = next((v for v in versions if v["status"] == "current"), max(versions, key=lambda v: v["version"]))
        dept = current["department"]
        held = dept in held_depts or sid in held_series or any(v["department"] in held_depts for v in versions)
        days, rule = document_rule(policy, dept, current["classification"], current["doc_type"])
        if days and current["created_at"] < now - days * DAY:
            if held:
                details["kept_for_hold"] += 1
            elif current["id"] in synced:
                details["kept_synced"] += 1
            else:
                doomed_series.append(current)
                counts["documents"] += 1
                counts["document_versions"] += len(versions)
                details["documents"].append({"title": current["title"], "department": dept, "versions": len(versions),
                                             "why": f"not updated for {days} days ({rule} rule)",
                                             "age_days": int((now - current["created_at"]) // DAY)})
                continue
        if policy.get("superseded_days") and not held:
            cutoff = now - policy["superseded_days"] * DAY
            old = [v for v in versions if v["status"] == "superseded" and (v["superseded_at"] or now) < cutoff]
            doomed_versions += old
            counts["document_versions"] += len(old)
            for v in old:
                details["documents"].append({"title": v["title"], "department": v["department"], "versions": 1,
                                             "why": f"version {v['version']} replaced over "
                                                    f"{policy['superseded_days']} days ago",
                                             "age_days": int((now - (v["superseded_at"] or now)) // DAY)})
    details["documents"] = details["documents"][:100]
    if not dry_run:
        deleted = []
        for doc in doomed_series:
            ids = [v["id"] for v in db.document_versions(doc["id"])]
            services.ingestion.delete(doc["id"])
            deleted.append(ids)
            db.audit("document_retention_delete", severity="warning", doc_ids=ids,
                     details={"title": doc["title"], "department": doc["department"], "versions": len(ids)})
        for v in doomed_versions:
            services.ingestion.delete_version(v)
            db.audit("document_retention_delete", severity="warning", doc_ids=[v["id"]],
                     details={"title": v["title"], "department": v["department"], "version": v["version"]})
    return counts, details


# ------------------------------------------------------------------------------------------------ reports
def _start(db, kind: str, *, dry_run: bool, triggered_by: str, subject_id: str | None = None,
           reference: str | None = None) -> str:
    rid = uuid.uuid4().hex
    with db.connect() as c:
        c.execute("INSERT INTO privacy_runs(id,kind,started_at,dry_run,triggered_by,subject_id,reference,status)"
                  " VALUES (?,?,?,?,?,?,?,?)", (rid, kind, time.time(), int(dry_run), triggered_by, subject_id,
                                                reference, "running"))
    return rid


def _finish(db, rid: str, status: str, counts: dict, details: dict) -> None:
    with db.connect() as c:
        c.execute("UPDATE privacy_runs SET finished_at=?, status=?, counts=?, details=? WHERE id=?",
                  (time.time(), status, json.dumps(counts), json.dumps(details), rid))


def list_runs(db, kind: str | None = None, limit: int = 30) -> list[dict]:
    sql, args = "SELECT * FROM privacy_runs", []
    if kind:
        sql, args = sql + " WHERE kind=?", [kind]
    with db.connect() as c:
        rows = c.execute(sql + " ORDER BY started_at DESC LIMIT ?", (*args, limit)).fetchall()
    return [dict(r) | {"counts": json.loads(r["counts"]), "details": json.loads(r["details"]),
                       "dry_run": bool(r["dry_run"])} for r in rows]


# ------------------------------------------------------------------------------------------------ retention
def run_retention(services, *, dry_run: bool = False, triggered_by: str = "schedule", now: float | None = None) -> dict:
    db, now = services.db, now or time.time()
    policy = get_policy(services)
    held = held_user_ids(db)
    rid = _start(db, "retention", dry_run=dry_run, triggered_by=triggered_by)
    counts = {"conversations": 0, "messages": 0, "feedback": 0, "access_requests": 0, "audit_rows": 0}
    details: dict = {"policy": {k: policy[k] for k in ("chat_days", "department_chat_days", "access_request_days",
                                                       "audit_days", "document_days", "department_document_days",
                                                       "superseded_days")},
                     "by_department": {}, "held_people": len(held), "skipped_for_hold": 0}
    users = {u["id"]: u for u in db.list_users()}
    with db.connect() as c:
        # conversations: each owner's period, the strictest of their departments'
        convs = c.execute("SELECT c.id, c.user_id, c.updated_at, (SELECT COUNT(*) FROM messages m"
                          " WHERE m.conversation_id=c.id) AS n FROM conversations c").fetchall()
        doomed: list[str] = []
        for conv in convs:
            owner = users.get(conv["user_id"])
            depts = json.loads(owner["departments"]) if owner and isinstance(owner["departments"], str) \
                else (owner["departments"] if owner else [])
            days = chat_days_for(policy, list(depts))
            if not days or conv["updated_at"] >= now - days * DAY:
                continue
            if conv["user_id"] in held:
                details["skipped_for_hold"] += 1
                continue
            doomed.append(conv["id"])
            bucket = details["by_department"].setdefault(", ".join(sorted(depts)) or "no department",
                                                         {"conversations": 0, "messages": 0, "days": days})
            bucket["conversations"] += 1
            bucket["messages"] += conv["n"]
            counts["messages"] += conv["n"]
        counts["conversations"] = len(doomed)
        for i in range(0, len(doomed), 500):
            chunk = doomed[i:i + 500]
            marks = ",".join("?" * len(chunk))
            message_filter = f"SELECT id FROM messages WHERE conversation_id IN ({marks})"
            counts["feedback"] += c.execute(f"SELECT COUNT(*) FROM feedback WHERE message_id IN ({message_filter})",
                                            chunk).fetchone()[0]
            if not dry_run:
                c.execute(f"DELETE FROM feedback WHERE message_id IN ({message_filter})", chunk)
                c.execute(f"DELETE FROM messages WHERE conversation_id IN ({marks})", chunk)
                c.execute(f"DELETE FROM conversations WHERE id IN ({marks})", chunk)

        # closed access requests
        if policy["access_request_days"]:
            cutoff = now - policy["access_request_days"] * DAY
            marks = ",".join("?" * len(CLOSED_REQUESTS))
            hold_marks = ",".join("?" * len(held)) or "''"
            where = (f"((status IN ({marks}) AND COALESCE(ended_at, decided_at, created_at) < ?)"
                     f" OR (status='approved' AND expires_at < ?)) AND user_id NOT IN ({hold_marks})")
            args = (*CLOSED_REQUESTS, cutoff, cutoff, *held)
            counts["access_requests"] = c.execute(f"SELECT COUNT(*) FROM access_requests WHERE {where}",
                                                  args).fetchone()[0]
            if not dry_run:
                c.execute(f"DELETE FROM access_requests WHERE {where}", args)

    doc_counts, doc_details = _document_retention(services, policy, now, dry_run=dry_run)
    counts |= doc_counts
    details |= doc_details
    if policy["audit_days"]:
        pruned = prune_audit(db, now - policy["audit_days"] * DAY, held, dry_run=dry_run)
        counts["audit_rows"] = pruned["rows"]
        details["audit"] = pruned
    status = "ok" if not details.get("audit", {}).get("refused") else "partial"
    _finish(db, rid, status, counts, details)
    if not dry_run:
        db.audit("retention_run", severity="info", user_email=triggered_by if "@" in triggered_by else None,
                 details={"run_id": rid, "counts": counts, "status": status})
    return {"id": rid, "dry_run": dry_run, "status": status, "counts": counts, "details": details}


def prune_audit(db, cutoff: float, held: set[str], *, dry_run: bool) -> dict:
    """Delete audit rows older than ``cutoff`` from the start of the chain, never past a held person's first row.

    The chain is verified first: pruning a tampered log would destroy the evidence. The hash of the last pruned row
    is kept as the anchor that verification starts from.
    """
    check = db.verify_audit_chain()
    if not check["valid"]:
        return {"rows": 0, "refused": f"the audit chain is broken at row {check['first_invalid_id']}; nothing pruned"}
    with db.connect() as c:
        stop = c.execute("SELECT MIN(id) FROM audit_log WHERE ts >= ?", (cutoff,)).fetchone()[0]
        if held:
            marks = ",".join("?" * len(held))
            first_held = c.execute(f"SELECT MIN(id) FROM audit_log WHERE user_id IN ({marks})",
                                   tuple(held)).fetchone()[0]
            if first_held is not None and (stop is None or first_held < stop):
                stop = first_held
        if stop is None:  # every row is old: keep the newest one so the chain has a head
            stop = c.execute("SELECT MAX(id) FROM audit_log").fetchone()[0]
        if stop is None:
            return {"rows": 0}
        n = c.execute("SELECT COUNT(*) FROM audit_log WHERE id < ?", (stop,)).fetchone()[0]
        if n == 0 or dry_run:
            return {"rows": n}
        last = c.execute("SELECT id, row_hash FROM audit_log WHERE id < ? AND row_hash IS NOT NULL"
                         " ORDER BY id DESC LIMIT 1", (stop,)).fetchone()
        anchor = c.execute("SELECT pruned_rows, last_hash FROM audit_anchor WHERE id=1").fetchone()
        c.execute("DELETE FROM audit_log WHERE id < ?", (stop,))
        c.execute("INSERT INTO audit_anchor(id,through_id,last_hash,pruned_rows,updated_at) VALUES (1,?,?,?,?)"
                  " ON CONFLICT(id) DO UPDATE SET through_id=excluded.through_id, last_hash=excluded.last_hash,"
                  " pruned_rows=excluded.pruned_rows, updated_at=excluded.updated_at",
                  (stop - 1, last["row_hash"] if last else (anchor["last_hash"] if anchor else "0" * 64),
                   (anchor["pruned_rows"] if anchor else 0) + n, time.time()))
    return {"rows": n, "through_id": stop - 1}


def retention_due(db, now: float | None = None) -> bool:
    runs = [r for r in list_runs(db, "retention", limit=10) if not r["dry_run"] and r["triggered_by"] == "schedule"]
    return not runs or (now or time.time()) - runs[0]["started_at"] >= DAY


# ------------------------------------------------------------------------------------------------ the person
def _personal(db, user_id: str) -> dict:
    """Everything stored about one person, outside the audit log."""
    with db.connect() as c:
        convs = [dict(r) for r in c.execute("SELECT * FROM conversations WHERE user_id=? ORDER BY created_at",
                                            (user_id,))]
        msgs = [dict(r) for r in c.execute(
            "SELECT m.* FROM messages m JOIN conversations c ON c.id=m.conversation_id WHERE c.user_id=?"
            " ORDER BY m.created_at", (user_id,))]
        given = [dict(r) for r in c.execute("SELECT * FROM feedback WHERE user_id=?", (user_id,))]
        on_answers = c.execute(
            "SELECT COUNT(*) FROM feedback WHERE user_id<>? AND message_id IN (SELECT m.id FROM messages m JOIN"
            " conversations c ON c.id=m.conversation_id WHERE c.user_id=?)", (user_id, user_id)).fetchone()[0]
        requests = [dict(r) for r in c.execute("SELECT * FROM access_requests WHERE user_id=? ORDER BY created_at",
                                               (user_id,))]
        identities = [dict(r) for r in c.execute("SELECT issuer, subject, groups, created_at, last_login_at"
                                                 " FROM user_identities WHERE user_id=?", (user_id,))]
    return {"conversations": convs, "messages": msgs, "feedback": given, "feedback_on_answers": on_answers,
            "access_requests": requests, "identities": identities}


def _audit_rows_about(db, user: dict) -> list[dict]:
    with db.connect() as c:
        rows = c.execute("SELECT id, ts, event_type, user_email, query, route, blocked, doc_ids, details"
                         " FROM audit_log WHERE user_id=? OR lower(user_email)=lower(?) ORDER BY id",
                         (user["id"], user["email"])).fetchall()
    return [dict(r) | {"doc_ids": json.loads(r["doc_ids"]), "details": json.loads(r["details"])} for r in rows]


def export_user(db, user_id: str) -> dict:
    """A copy of everything stored about one person (GDPR Art. 15 and 20), audit entries included."""
    user = db.get_user(user_id)
    if user is None:
        raise PrivacyError("User not found")
    data = _personal(db, user_id)
    by_conv: dict[str, list] = {}
    for m in data["messages"]:
        by_conv.setdefault(m["conversation_id"], []).append(
            {"role": m["role"], "content": m["content"], "created_at": m["created_at"]})
    account = {k: user[k] for k in ("id", "email", "name", "role", "clearance", "created_at", "is_active")}
    account["departments"] = json.loads(user["departments"]) if isinstance(user["departments"], str) \
        else user["departments"]
    return {
        "exported_at": time.time(),
        "account": account,
        "single_sign_on": data["identities"],
        "conversations": [c | {"messages": by_conv.get(c["id"], [])} for c in data["conversations"]],
        "feedback": [{k: f.get(k) for k in ("message_id", "rating", "reason", "comment", "created_at")}
                     for f in data["feedback"]],
        "access_requests": [{k: r.get(k) for k in ("department", "level", "reason", "days", "status", "created_at",
                                                    "decided_at", "decision_note", "expires_at")}
                            for r in data["access_requests"]],
        "legal_holds": len([h for h in active_holds(db) if h["user_id"] == user_id]),
        "audit_log": _audit_rows_about(db, user),
    }


def erase_user(services, user_id: str, *, actor: dict, reference: str | None = None,
               dry_run: bool = False) -> dict:
    """Delete everything about one person except the audit log, which is masked. Refused under legal hold."""
    db = services.db
    user = db.get_user(user_id)
    if user is None:
        raise PrivacyError("User not found")
    if user_id == actor["user_id"]:
        raise PrivacyError("You can't erase your own account")
    holds = [h for h in active_holds(db) if h["user_id"] == user_id]
    data = _personal(db, user_id)
    with db.connect() as c:
        refs = {
            "documents": c.execute("SELECT COUNT(*) FROM documents WHERE lower(uploaded_by)=lower(?)",
                                   (user["email"],)).fetchone()[0],
            "sync_sources": c.execute("SELECT COUNT(*) FROM sync_sources WHERE lower(created_by)=lower(?)",
                                      (user["email"],)).fetchone()[0],
            "sync_runs": c.execute("SELECT COUNT(*) FROM sync_runs WHERE lower(triggered_by)=lower(?)",
                                   (user["email"],)).fetchone()[0],
            "cached": c.execute("SELECT COUNT(*) FROM answer_cache WHERE user_id=?", (user_id,)).fetchone()[0],
            "decisions": c.execute("SELECT COUNT(*) FROM access_requests WHERE (decided_by=? OR ended_by=?)"
                                   " AND user_id<>?", (user_id, user_id, user_id)).fetchone()[0],
        }
    audit_rows = len(_audit_rows_about(db, user))
    counts = {"conversations": len(data["conversations"]), "messages": len(data["messages"]),
              "feedback": len(data["feedback"]), "feedback_on_their_answers": data["feedback_on_answers"],
              "access_requests": len(data["access_requests"]), "sso_links": len(data["identities"]),
              "account": 1, "names_replaced": refs["documents"] + refs["sync_sources"] + refs["sync_runs"],
              "cached_answers": refs["cached"], "audit_rows_masked": audit_rows}
    preview = {"dry_run": True, "status": "held" if holds else "ready", "counts": counts,
               "subject": {"id": user_id, "email": user["email"], "name": user["name"]},
               "holds": [{"reason": h["reason"], "created_by": h["created_by"], "created_at": h["created_at"]}
                         for h in holds],
               "kept": {"audit_rows": audit_rows, "approver_decisions": refs["decisions"]}}
    if dry_run:
        return preview
    if holds:
        raise LegalHoldActive(f"{user['email']} is under a legal hold: release it before erasing")

    rid = _start(db, "erasure", dry_run=False, triggered_by=actor["email"], subject_id=user_id, reference=reference)
    with db.connect() as c:
        conv_ids = [cv["id"] for cv in data["conversations"]]
        for i in range(0, len(conv_ids), 500):
            chunk = conv_ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            c.execute(f"DELETE FROM feedback WHERE message_id IN (SELECT id FROM messages WHERE conversation_id IN"
                      f" ({marks}))", chunk)
            c.execute(f"DELETE FROM messages WHERE conversation_id IN ({marks})", chunk)
            c.execute(f"DELETE FROM conversations WHERE id IN ({marks})", chunk)
        c.execute("DELETE FROM feedback WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM access_requests WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM user_identities WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM answer_cache WHERE user_id=?", (user_id,))  # the questions they asked
        c.execute("DELETE FROM legal_holds WHERE user_id=?", (user_id,))  # released ones only (active refused)
        c.execute("UPDATE documents SET uploaded_by=? WHERE lower(uploaded_by)=lower(?)", (ERASED, user["email"]))
        c.execute("UPDATE sync_sources SET created_by=? WHERE lower(created_by)=lower(?)", (ERASED, user["email"]))
        c.execute("UPDATE sync_runs SET triggered_by=? WHERE lower(triggered_by)=lower(?)", (ERASED, user["email"]))
        c.execute("UPDATE privacy_runs SET triggered_by=? WHERE lower(triggered_by)=lower(?)",
                  (ERASED, user["email"]))
        c.execute("INSERT OR REPLACE INTO erased_subjects(user_id,email_hash,erased_at,erased_by,reference)"
                  " VALUES (?,?,?,?,?)", (user_id, db.email_hash(user["email"]), time.time(), actor["email"],
                                          reference))
        c.execute("DELETE FROM users WHERE id=?", (user_id,))  # its sign-in tokens stop working at once
    report = {"subject_id": user_id, "kept": preview["kept"],
              "note": "Audit entries are kept under the legal-obligation exception, masked in every view and left "
                      "out of analytics; they leave with audit retention."}
    _finish(db, rid, "ok", counts, report)
    db.audit("user_erased", severity="warning", user_id=actor["user_id"], user_email=actor["email"],
             details={"run_id": rid, "subject_id": user_id, "reference": reference, "counts": counts})
    return {"id": rid, "dry_run": False, "status": "ok", "counts": counts, "details": report}
