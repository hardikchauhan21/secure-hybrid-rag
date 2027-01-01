"""Lightweight SQLite persistence for users, documents, conversations, audit and feedback.

SQLite keeps the project self-contained; every query goes through this module so
swapping in Postgres later only touches one file. A new connection is opened per
operation (cheap for SQLite) which keeps the store safe to use from FastAPI's
thread pool.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL,
    departments TEXT NOT NULL,
    clearance TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    token_version INTEGER NOT NULL DEFAULT 0,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
-- Single sign-on accounts. Keyed by the IdP's (issuer, subject), which never changes or gets reused, and
-- never by email, which can (nOAuth).
CREATE TABLE IF NOT EXISTS user_identities (
    issuer TEXT NOT NULL,
    subject TEXT NOT NULL,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    groups TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    last_login_at REAL,
    PRIMARY KEY (issuer, subject)
);
CREATE INDEX IF NOT EXISTS idx_identities_user ON user_identities(user_id);
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    filename TEXT NOT NULL,
    department TEXT NOT NULL,
    classification TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    num_chunks INTEGER NOT NULL,
    parser TEXT NOT NULL,
    uploaded_by TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(sha256, department)
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    title TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conv_user ON conversations(user_id, updated_at);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conversation_id, created_at);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    request_id TEXT,
    user_id TEXT,
    user_email TEXT,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    query TEXT,
    route TEXT,
    blocked INTEGER NOT NULL DEFAULT 0,
    reasons TEXT NOT NULL DEFAULT '[]',
    doc_ids TEXT NOT NULL DEFAULT '[]',
    latency_ms REAL,
    details TEXT NOT NULL DEFAULT '{}',
    prev_hash TEXT,
    row_hash TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts);
CREATE INDEX IF NOT EXISTS idx_audit_type ON audit_log(event_type);
CREATE TABLE IF NOT EXISTS feedback (
    id TEXT PRIMARY KEY,
    message_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    rating INTEGER NOT NULL,
    comment TEXT,
    created_at REAL NOT NULL,
    UNIQUE(message_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_feedback_message ON feedback(message_id);
-- Spreadsheet tables as parsed cells, for exact calculations ("biggest deal"). A table is only
-- read for documents whose chunks the user was already allowed to retrieve.
CREATE TABLE IF NOT EXISTS doc_tables (
    doc_id TEXT NOT NULL,
    sheet TEXT NOT NULL,
    position INTEGER NOT NULL,
    header TEXT NOT NULL,
    rows TEXT NOT NULL,
    PRIMARY KEY(doc_id, sheet)
);
CREATE TABLE IF NOT EXISTS access_requests (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    department TEXT NOT NULL,
    level INTEGER NOT NULL,             -- requested classification
    reason TEXT NOT NULL,
    days INTEGER NOT NULL,              -- requested duration
    status TEXT NOT NULL DEFAULT 'pending',  -- pending, approved, denied, cancelled, revoked, expired
    created_at REAL NOT NULL,
    decided_by TEXT,
    decided_at REAL,
    decision_note TEXT,
    granted_level INTEGER,
    expires_at REAL,
    ended_by TEXT,
    ended_at REAL
);
CREATE INDEX IF NOT EXISTS idx_access_user ON access_requests(user_id, status);
CREATE INDEX IF NOT EXISTS idx_access_status ON access_requests(status, created_at);
-- one open request per person and department
CREATE UNIQUE INDEX IF NOT EXISTS idx_access_pending ON access_requests(user_id, department)
    WHERE status = 'pending';
-- Document sync: where documents come from (a folder, a Git repository, an S3 bucket), the rules that give them
-- a department and classification, and which file became which document. Credentials are never stored here.
CREATE TABLE IF NOT EXISTS sync_sources (
    id TEXT PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL,                 -- folder, git, s3
    location TEXT NOT NULL,             -- folder path, repository URL or bucket
    options TEXT NOT NULL DEFAULT '{}', -- branch, prefix, endpoint_url, region
    rules TEXT NOT NULL DEFAULT '[]',   -- [{"match", "department", "classification"}], first match wins
    interval_minutes INTEGER NOT NULL DEFAULT 0,  -- 0: only when run by hand
    enabled INTEGER NOT NULL DEFAULT 1,
    delete_missing INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_run_at REAL,
    last_status TEXT,
    lease_until REAL                    -- one replica syncs a source at a time
);
CREATE TABLE IF NOT EXISTS sync_files (
    source_id TEXT NOT NULL REFERENCES sync_sources(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    tag TEXT,                           -- size+mtime, Git blob id or S3 ETag: unchanged files aren't downloaded
    sha256 TEXT,
    doc_id TEXT,
    department TEXT,
    classification TEXT,
    status TEXT NOT NULL,               -- synced, skipped, failed, duplicate
    message TEXT,
    synced_at REAL NOT NULL,
    PRIMARY KEY (source_id, path)
);
CREATE TABLE IF NOT EXISTS sync_runs (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sync_sources(id) ON DELETE CASCADE,
    started_at REAL NOT NULL,
    finished_at REAL,
    dry_run INTEGER NOT NULL DEFAULT 0,
    triggered_by TEXT NOT NULL,         -- a user's email, or "schedule"
    status TEXT NOT NULL,               -- running, ok, partial, failed, held
    message TEXT,
    counts TEXT NOT NULL DEFAULT '{}',
    items TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_sync_runs_source ON sync_runs(source_id, started_at);
-- Privacy: the retention policy, legal holds, erased people and a report for every retention run and erasure.
CREATE TABLE IF NOT EXISTS kv_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_by TEXT,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS legal_holds (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at REAL NOT NULL,
    released_by TEXT,
    released_at REAL
);
CREATE INDEX IF NOT EXISTS idx_holds_user ON legal_holds(user_id, released_at);
-- Back-channel logout: logout tokens already used (replay), and IdP sessions that ended. Copilot sessions started
-- from an ended IdP session ("sid" in the session token) are refused until they expire.
CREATE TABLE IF NOT EXISTS sso_logout_jti (
    issuer TEXT NOT NULL,
    jti TEXT NOT NULL,
    expires_at REAL NOT NULL,
    PRIMARY KEY (issuer, jti)
);
CREATE TABLE IF NOT EXISTS sso_revoked_sessions (
    issuer TEXT NOT NULL,
    sid TEXT NOT NULL,
    expires_at REAL NOT NULL,
    PRIMARY KEY (issuer, sid)
);
-- SCIM: accounts the identity provider provisions, and its id for them.
CREATE TABLE IF NOT EXISTS scim_users (
    user_id TEXT PRIMARY KEY,
    external_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
-- Short-lived single-use SSO state shared by every server: SAML request ids and sign-in hand-offs.
CREATE TABLE IF NOT EXISTS sso_pending (
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    expires_at REAL NOT NULL,
    PRIMARY KEY (kind, key)
);
-- SCIM Groups pushed by the IdP; their names map to access through OIDC_GROUP_MAPPING (SCIM_GROUP_ACCESS).
CREATE TABLE IF NOT EXISTS scim_groups (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL UNIQUE,
    external_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS scim_group_members (
    group_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    PRIMARY KEY (group_id, user_id)
);
-- Holds on documents: a whole department's, or one document series (every version), kept from retention.
CREATE TABLE IF NOT EXISTS document_holds (
    id TEXT PRIMARY KEY,
    department TEXT,
    series_id TEXT,
    reason TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at REAL NOT NULL,
    released_by TEXT,
    released_at REAL
);
-- People erased under the right to be forgotten: their audit entries stay (the chain must verify) but are masked
-- in every view and left out of analytics. Only a keyed hash of the email is kept, to recognise it.
CREATE TABLE IF NOT EXISTS erased_subjects (
    user_id TEXT PRIMARY KEY,
    email_hash TEXT NOT NULL,
    erased_at REAL NOT NULL,
    erased_by TEXT NOT NULL,
    reference TEXT
);
CREATE TABLE IF NOT EXISTS privacy_runs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,                 -- retention, erasure
    started_at REAL NOT NULL,
    finished_at REAL,
    dry_run INTEGER NOT NULL DEFAULT 0,
    triggered_by TEXT NOT NULL,         -- an email, or "schedule"
    subject_id TEXT,                    -- erasure: the (now deleted) user id
    reference TEXT,                     -- erasure: the request or ticket it answers
    status TEXT NOT NULL,
    counts TEXT NOT NULL DEFAULT '{}',
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_privacy_runs ON privacy_runs(kind, started_at);
-- Where the audit chain starts after old rows were pruned: verification resumes from this hash.
CREATE TABLE IF NOT EXISTS audit_anchor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    through_id INTEGER NOT NULL,
    last_hash TEXT NOT NULL,
    pruned_rows INTEGER NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS corpus_generations (
    department TEXT PRIMARY KEY,
    generation INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS answer_cache (
    id TEXT PRIMARY KEY,
    scope_key TEXT NOT NULL,
    exact_key TEXT NOT NULL,
    question TEXT NOT NULL,
    signature TEXT NOT NULL,
    vector BLOB NOT NULL,
    generations TEXT NOT NULL,
    payload TEXT NOT NULL,
    user_id TEXT,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    hits INTEGER NOT NULL DEFAULT 0,
    last_hit_at REAL
);
CREATE INDEX IF NOT EXISTS idx_answer_cache_scope ON answer_cache(scope_key, created_at);
CREATE INDEX IF NOT EXISTS idx_answer_cache_user ON answer_cache(user_id);
CREATE TABLE IF NOT EXISTS job_leases (
    name TEXT PRIMARY KEY,
    lease_until REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS restricted_terms (
    term TEXT NOT NULL,
    department TEXT NOT NULL,
    classification TEXT NOT NULL,
    PRIMARY KEY(term, department)
);
"""


def _new_id() -> str:
    return uuid.uuid4().hex


# Added for document versions and freshness; ALTER TABLE adds them to older databases.
_DOCUMENT_VERSION_COLUMNS = (
    ("series_id", "TEXT"),            # the first version's id, shared by every version (NULL: the row's own id)
    ("version", "INTEGER NOT NULL DEFAULT 1"),
    ("status", "TEXT NOT NULL DEFAULT 'current'"),  # current, superseded
    ("superseded_by", "TEXT"),
    ("superseded_at", "REAL"),
    ("change_note", "TEXT"),
    ("changes", "TEXT"),              # JSON: what changed from the previous version
    ("effective_at", "REAL"),         # the date on the document, if given
    ("review_by", "REAL"),            # when it should be checked again
    ("suggested_replaces", "TEXT"),   # a current document this one says it replaces; confirmed or dismissed by hand
    ("doc_type", "TEXT"),             # policy, contract, financial…: for retention rules (app.privacy.DOCUMENT_TYPES)
)

# Added for feedback review; ALTER TABLE adds them to databases created before (see Database.__init__).
_FEEDBACK_REVIEW_COLUMNS = (
    ("reason", "TEXT"),  # the user's pick: wrong, incomplete, not_found, outdated, sources, other
    ("updated_at", "REAL"),
    ("status", "TEXT NOT NULL DEFAULT 'open'"),  # open | resolved | dismissed
    ("root_cause", "TEXT"),  # the reviewer's diagnosis
    ("review_note", "TEXT"),
    ("expected", "TEXT"),  # JSON: what a correct answer contains, for the regression set
    ("add_to_eval", "INTEGER NOT NULL DEFAULT 0"),
    ("reviewed_by", "TEXT"),
    ("reviewed_at", "REAL"),
)
# One review row: the feedback, the rated answer, the question just before it, and who gave it.
_FEEDBACK_SELECT = """
SELECT f.*, m.content AS answer, m.metadata AS answer_metadata, m.created_at AS answered_at,
       m.conversation_id AS conversation_id,
       (SELECT q.content FROM messages q WHERE q.conversation_id = m.conversation_id AND q.role = 'user'
          AND q.created_at <= m.created_at ORDER BY q.created_at DESC LIMIT 1) AS question,
       u.email AS user_email, u.name AS user_name, r.email AS reviewer_email
FROM feedback f
JOIN messages m ON m.id = f.message_id
LEFT JOIN users u ON u.id = f.user_id
LEFT JOIN users r ON r.id = f.reviewed_by
"""

_GENESIS = "0" * 64
_AUDIT_FIELDS = ("ts", "request_id", "user_id", "user_email", "event_type", "severity", "query", "route", "blocked",
                 "reasons", "doc_ids", "latency_ms", "details")


class Database:
    def __init__(self, path: Path | str, audit_key: bytes | None = None, *, pool_size: int = 10):
        # Audit rows form a hash chain: row_hash = HMAC(key, prev_hash ‖ row). Editing, deleting or
        # reordering any row breaks every later link (see verify_audit_chain). With a key held
        # outside the database, someone with write access to the DB alone cannot re-forge the chain.
        self.audit_key = audit_key or b"audit-chain"
        self.path = str(path)
        # postgresql://… : several API servers share one database (app/db_pg.py); anything else is a SQLite file
        self._pg = None
        if self.path.startswith(("postgresql://", "postgres://")):
            from app.db_pg import PgPool
            self._pg = PgPool(self.path, size=pool_size)
        elif self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # A shared connection is required for in-memory databases (each new
        # connection would otherwise get its own empty DB).
        self._shared: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        if self.path == ":memory:":
            self._shared = sqlite3.connect(":memory:", check_same_thread=False)
            self._shared.row_factory = sqlite3.Row
        with self.connect() as conn:
            if self._pg is not None:
                # one server creates or migrates the schema at a time
                conn.execute("SELECT pg_advisory_xact_lock(727171)")
            elif self.path != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            cols = self._columns(conn, "audit_log")
            for col in ("prev_hash", "row_hash"):  # migrate databases created before the hash chain
                if col not in cols:
                    conn.execute(f"ALTER TABLE audit_log ADD COLUMN {col} TEXT")
            cols = self._columns(conn, "feedback")
            for col, decl in _FEEDBACK_REVIEW_COLUMNS:  # migrate databases created before feedback review
                if col not in cols:
                    conn.execute(f"ALTER TABLE feedback ADD COLUMN {col} {self._decl(decl)}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_feedback_status ON feedback(status, rating)")
            cols = self._columns(conn, "documents")
            for col, decl in _DOCUMENT_VERSION_COLUMNS:  # migrate databases created before document versions
                if col not in cols:
                    conn.execute(f"ALTER TABLE documents ADD COLUMN {col} {self._decl(decl)}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_documents_series ON documents(series_id, version)")
            if self._pg is not None:
                self._pg.load_primary_keys(conn)

    @contextmanager
    def exclusive(self, name: str) -> Iterator[None]:
        """Run a block on one server at a time (first-start seeding). PostgreSQL: a session advisory lock held
        on its own connection; SQLite: a single process, nothing to do."""
        if self._pg is None:
            yield
            return
        key = int.from_bytes(hashlib.sha256(name.encode()).digest()[:7], "big")
        conn = self._pg.acquire()
        try:
            conn.raw.execute("SELECT pg_advisory_lock(%s)", (key,))
            conn.commit()
            try:
                yield
            finally:
                conn.raw.execute("SELECT pg_advisory_unlock(%s)", (key,))
                conn.commit()
        finally:
            self._pg.release(conn)

    @property
    def backend(self) -> str:
        return "postgresql" if self._pg is not None else "sqlite"

    def _columns(self, conn, table: str) -> set[str]:
        if self._pg is not None:
            return self._pg.columns(conn, table)
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    def _decl(self, decl: str) -> str:
        if self._pg is None:
            return decl
        from app.db_pg import translate_schema
        return translate_schema(f"x {decl}")[0][2:]

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        if self._pg is not None:
            conn = self._pg.acquire()
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                self._pg.release(conn)
            return
        with self._lock:
            if self._shared is not None:
                conn = self._shared
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                return
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------ users
    def create_user(
        self,
        email: str,
        name: str,
        password_hash: str,
        role: str,
        departments: list[str],
        clearance: str,
    ) -> str:
        uid = _new_id()
        with self.connect() as c:
            c.execute(
                "INSERT INTO users(id,email,name,password_hash,role,departments,clearance,created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (uid, email.lower(), name, password_hash, role, json.dumps(sorted(departments)), clearance,
                 time.time()),
            )
        return uid

    def get_user_by_email(self, email: str) -> dict | None:
        with self.connect() as c:
            row = c.execute("SELECT * FROM users WHERE email=?", (email.lower(),)).fetchone()
        return self._user(row)

    def get_user(self, user_id: str) -> dict | None:
        with self.connect() as c:
            row = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return self._user(row)

    def list_users(self) -> list[dict]:
        with self.connect() as c:
            rows = c.execute("SELECT * FROM users ORDER BY email").fetchall()
        return [u for u in (self._user(r) for r in rows) if u]

    @staticmethod
    def _user(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["departments"] = json.loads(d["departments"])
        d["is_active"] = bool(d["is_active"])
        return d

    def record_login_failure(self, user_id: str, max_attempts: int, lockout_seconds: int) -> None:
        with self.connect() as c:
            c.execute("UPDATE users SET failed_attempts = failed_attempts + 1 WHERE id=?", (user_id,))
            row = c.execute("SELECT failed_attempts FROM users WHERE id=?", (user_id,)).fetchone()
            if row and row["failed_attempts"] >= max_attempts:
                c.execute(
                    "UPDATE users SET locked_until=?, failed_attempts=0 WHERE id=?",
                    (time.time() + lockout_seconds, user_id),
                )

    def record_login_success(self, user_id: str) -> None:
        with self.connect() as c:
            c.execute("UPDATE users SET failed_attempts=0, locked_until=0 WHERE id=?", (user_id,))

    def bump_token_version(self, user_id: str) -> None:
        with self.connect() as c:
            c.execute("UPDATE users SET token_version = token_version + 1 WHERE id=?", (user_id,))

    def update_user_access(self, user_id: str, role: str, departments: list[str], clearance: str) -> bool:
        """Set role, departments and clearance; True if anything changed."""
        depts = json.dumps(sorted(departments))
        with self.connect() as c:
            cur = c.execute(
                "UPDATE users SET role=?, departments=?, clearance=? WHERE id=?"
                " AND (role IS NOT ? OR departments IS NOT ? OR clearance IS NOT ?)",
                (role, depts, clearance, user_id, role, depts, clearance),
            )
            return cur.rowcount > 0

    def update_user_profile(self, user_id: str, *, name: str | None = None, email: str | None = None) -> None:
        with self.connect() as c:
            if name:
                c.execute("UPDATE users SET name=? WHERE id=?", (name, user_id))
            if email:
                c.execute("UPDATE users SET email=? WHERE id=?", (email.lower(), user_id))

    # ----------------------------------------------------- single sign-on
    # ------------------------------------------------------------------ back-channel logout and SCIM
    def remember_logout_jti(self, issuer: str, jti: str, ttl: float) -> bool:
        """False if this logout token was seen before (a replay)."""
        now = time.time()
        with self.connect() as c:
            c.execute("DELETE FROM sso_logout_jti WHERE expires_at < ?", (now,))
            cur = c.execute("INSERT OR IGNORE INTO sso_logout_jti(issuer, jti, expires_at) VALUES (?,?,?)",
                            (issuer, jti, now + ttl))
            return cur.rowcount == 1

    def revoke_idp_session(self, issuer: str, sid: str, ttl: float) -> None:
        now = time.time()
        with self.connect() as c:
            c.execute("DELETE FROM sso_revoked_sessions WHERE expires_at < ?", (now,))
            c.execute("INSERT OR REPLACE INTO sso_revoked_sessions(issuer, sid, expires_at) VALUES (?,?,?)",
                      (issuer, sid, now + ttl))

    def idp_session_revoked(self, issuer: str, sid: str) -> bool:
        with self.connect() as c:
            return c.execute("SELECT 1 FROM sso_revoked_sessions WHERE issuer=? AND sid=? AND expires_at >= ?",
                             (issuer, sid, time.time())).fetchone() is not None

    def set_user_active(self, user_id: str, active: bool) -> bool:
        """Enable or disable an account; disabling ends every session. True if it changed."""
        with self.connect() as c:
            cur = c.execute("UPDATE users SET is_active=?, token_version = token_version + ?"
                            " WHERE id=? AND is_active<>?", (int(active), 0 if active else 1, user_id, int(active)))
            return cur.rowcount == 1

    def scim_link(self, user_id: str) -> dict | None:
        with self.connect() as c:
            row = c.execute("SELECT * FROM scim_users WHERE user_id=?", (user_id,)).fetchone()
        return dict(row) if row else None

    def scim_links(self) -> dict[str, dict]:
        with self.connect() as c:
            return {r["user_id"]: dict(r) for r in c.execute("SELECT * FROM scim_users")}

    def put_scim_link(self, user_id: str, external_id: str | None) -> None:
        now = time.time()
        with self.connect() as c:
            c.execute("INSERT INTO scim_users(user_id, external_id, created_at, updated_at) VALUES (?,?,?,?)"
                      " ON CONFLICT(user_id) DO UPDATE SET external_id=excluded.external_id,"
                      " updated_at=excluded.updated_at", (user_id, external_id, now, now))

    # single-use SSO state
    def put_pending(self, kind: str, key: str, value: dict, ttl: float) -> None:
        now = time.time()
        with self.connect() as c:
            c.execute("DELETE FROM sso_pending WHERE expires_at < ?", (now,))
            c.execute("INSERT INTO sso_pending(kind, key, value, expires_at) VALUES (?,?,?,?)",
                      (kind, key, json.dumps(value), now + ttl))

    def take_pending(self, kind: str, key: str) -> dict | None:
        """Read and delete in one step: of two servers taking the same key, only one gets it."""
        with self.connect() as c:
            row = c.execute("SELECT value, expires_at FROM sso_pending WHERE kind=? AND key=?", (kind, key)).fetchone()
            if row is None:
                return None
            if c.execute("DELETE FROM sso_pending WHERE kind=? AND key=?", (kind, key)).rowcount != 1:
                return None
        return json.loads(row["value"]) if row["expires_at"] >= time.time() else None

    # SCIM groups
    def scim_groups(self) -> list[dict]:
        with self.connect() as c:
            return [dict(r) for r in c.execute("SELECT * FROM scim_groups ORDER BY display_name")]

    def scim_group(self, group_id: str) -> dict | None:
        with self.connect() as c:
            row = c.execute("SELECT * FROM scim_groups WHERE id=?", (group_id,)).fetchone()
        return dict(row) if row else None

    def scim_group_by_name(self, name: str) -> dict | None:
        with self.connect() as c:
            row = c.execute("SELECT * FROM scim_groups WHERE display_name=?", (name,)).fetchone()
        return dict(row) if row else None

    def create_scim_group(self, name: str, external_id: str | None) -> str:
        gid, now = str(uuid.uuid4()), time.time()
        with self.connect() as c:
            c.execute("INSERT INTO scim_groups(id, display_name, external_id, created_at, updated_at)"
                      " VALUES (?,?,?,?,?)", (gid, name, external_id, now, now))
        return gid

    def update_scim_group(self, group_id: str, *, name: str | None = None, external_id: str | None = None,
                          set_external_id: bool = False) -> None:
        with self.connect() as c:
            if name:
                c.execute("UPDATE scim_groups SET display_name=? WHERE id=?", (name, group_id))
            if set_external_id:
                c.execute("UPDATE scim_groups SET external_id=? WHERE id=?", (external_id, group_id))
            c.execute("UPDATE scim_groups SET updated_at=? WHERE id=?", (time.time(), group_id))

    def delete_scim_group(self, group_id: str) -> list[str]:
        """Delete a group; returns its former members."""
        with self.connect() as c:
            members = [r["user_id"] for r in c.execute("SELECT user_id FROM scim_group_members WHERE group_id=?",
                                                       (group_id,))]
            c.execute("DELETE FROM scim_group_members WHERE group_id=?", (group_id,))
            c.execute("DELETE FROM scim_groups WHERE id=?", (group_id,))
        return members

    def scim_group_members(self, group_id: str) -> list[str]:
        with self.connect() as c:
            return [r["user_id"] for r in c.execute(
                "SELECT user_id FROM scim_group_members WHERE group_id=? ORDER BY user_id", (group_id,))]

    def set_scim_group_members(self, group_id: str, *, add: list[str] = (), remove: list[str] = (),
                               replace: list[str] | None = None) -> set[str]:
        """Change membership; returns the users whose membership changed."""
        changed: set[str] = set()
        with self.connect() as c:
            current = {r["user_id"] for r in c.execute("SELECT user_id FROM scim_group_members WHERE group_id=?",
                                                       (group_id,))}
            if replace is not None:
                add, remove = [u for u in replace if u not in current], [u for u in current if u not in replace]
            for uid in add:
                if uid not in current:
                    c.execute("INSERT OR IGNORE INTO scim_group_members(group_id, user_id) VALUES (?,?)",
                              (group_id, uid))
                    current.add(uid)
                    changed.add(uid)
            for uid in remove:
                if uid in current:
                    c.execute("DELETE FROM scim_group_members WHERE group_id=? AND user_id=?", (group_id, uid))
                    current.discard(uid)
                    changed.add(uid)
            if changed:
                c.execute("UPDATE scim_groups SET updated_at=? WHERE id=?", (time.time(), group_id))
        return changed

    def scim_user_groups(self, user_id: str) -> list[dict]:
        with self.connect() as c:
            return [dict(r) for r in c.execute(
                "SELECT g.id, g.display_name FROM scim_groups g JOIN scim_group_members m ON m.group_id=g.id"
                " WHERE m.user_id=? ORDER BY g.display_name", (user_id,))]

    def get_identity(self, issuer: str, subject: str) -> dict | None:
        with self.connect() as c:
            row = c.execute("SELECT * FROM user_identities WHERE issuer=? AND subject=?",
                            (issuer, subject)).fetchone()
        return dict(row) if row else None

    def identity_subject(self, user_id: str, issuer: str) -> str | None:
        with self.connect() as c:
            row = c.execute("SELECT subject FROM user_identities WHERE user_id=? AND issuer=?",
                            (user_id, issuer)).fetchone()
        return row["subject"] if row else None

    def has_identity(self, user_id: str, issuer: str) -> bool:
        with self.connect() as c:
            return c.execute("SELECT 1 FROM user_identities WHERE user_id=? AND issuer=?",
                             (user_id, issuer)).fetchone() is not None

    def create_sso_user(self, email: str, name: str, password_hash: str, role: str, departments: list[str],
                        clearance: str, issuer: str, subject: str) -> str:
        """Create a user and link its IdP identity in one transaction (no half-created accounts).

        Raises sqlite3.IntegrityError when a concurrent first sign-in already created it.
        """
        uid = _new_id()
        with self.connect() as c:
            c.execute(
                "INSERT INTO users(id,email,name,password_hash,role,departments,clearance,created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (uid, email.lower(), name, password_hash, role, json.dumps(sorted(departments)), clearance,
                 time.time()),
            )
            c.execute("INSERT INTO user_identities(issuer,subject,user_id,created_at) VALUES (?,?,?,?)",
                      (issuer, subject, uid, time.time()))
        return uid

    def add_identity(self, issuer: str, subject: str, user_id: str) -> None:
        """Raises sqlite3.IntegrityError if the identity is already linked (a concurrent first sign-in)."""
        with self.connect() as c:
            c.execute("INSERT INTO user_identities(issuer,subject,user_id,created_at) VALUES (?,?,?,?)",
                      (issuer, subject, user_id, time.time()))

    def touch_identity(self, issuer: str, subject: str, groups: list[str]) -> None:
        with self.connect() as c:
            c.execute("UPDATE user_identities SET last_login_at=?, groups=? WHERE issuer=? AND subject=?",
                      (time.time(), json.dumps(groups), issuer, subject))

    def identities_by_user(self) -> dict[str, dict]:
        """user_id -> its most recently used identity (issuer, groups, last_login_at)."""
        with self.connect() as c:
            rows = c.execute("SELECT * FROM user_identities ORDER BY COALESCE(last_login_at, 0)").fetchall()
        return {r["user_id"]: {"issuer": r["issuer"], "groups": json.loads(r["groups"]),
                               "last_login_at": r["last_login_at"]} for r in rows}

    # -------------------------------------------------------------- documents
    def add_document(self, **fields: Any) -> str:
        doc_id = fields.pop("id", None) or _new_id()
        fields.setdefault("created_at", time.time())
        fields.setdefault("series_id", doc_id)
        cols = ["id", *fields.keys()]
        with self.connect() as c:
            c.execute(
                f"INSERT INTO documents({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                (doc_id, *fields.values()),
            )
        return doc_id

    def find_document_by_hash(self, sha256: str, department: str) -> dict | None:
        with self.connect() as c:
            row = c.execute(
                "SELECT * FROM documents WHERE sha256=? AND department=?", (sha256, department)
            ).fetchone()
        return dict(row) if row else None

    def get_document(self, doc_id: str) -> dict | None:
        with self.connect() as c:
            row = c.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
        return dict(row) if row else None

    def list_documents(self) -> list[dict]:
        """Current versions only (superseded ones are in ``document_versions``)."""
        with self.connect() as c:
            # versions per series counted once (a subquery per row made this quadratic at 20,000 documents)
            rows = c.execute(
                "SELECT d.*, v.versions FROM documents d JOIN (SELECT COALESCE(series_id, id) AS series,"
                " COUNT(*) AS versions FROM documents GROUP BY COALESCE(series_id, id)) v"
                " ON v.series = COALESCE(d.series_id, d.id) WHERE d.status = 'current'"
                " ORDER BY d.department, d.title").fetchall()
        return [dict(r) for r in rows]

    def documents_by_ids(self, doc_ids: Sequence[str]) -> dict[str, dict]:
        if not doc_ids:
            return {}
        ids = list(dict.fromkeys(doc_ids))
        with self.connect() as c:
            rows = c.execute(f"SELECT * FROM documents WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
        return {r["id"]: dict(r) for r in rows}

    def document_versions(self, doc_id: str) -> list[dict]:
        """Every version of the document's series, newest first."""
        with self.connect() as c:
            row = c.execute("SELECT COALESCE(series_id, id) FROM documents WHERE id=?", (doc_id,)).fetchone()
            if row is None:
                return []
            rows = c.execute("SELECT * FROM documents WHERE COALESCE(series_id, id) = ? ORDER BY version DESC",
                             (row[0],)).fetchall()
        return [dict(r) for r in rows]

    def make_current(self, doc_id: str, previous_id: str | None) -> None:
        """``doc_id`` becomes the current version; ``previous_id`` (the old current one) is superseded by it."""
        now = time.time()
        with self.connect() as c:
            if previous_id:
                c.execute("UPDATE documents SET status='superseded', superseded_by=?, superseded_at=? WHERE id=?",
                          (doc_id, now, previous_id))
            c.execute("UPDATE documents SET status='current', superseded_by=NULL, superseded_at=NULL WHERE id=?",
                      (doc_id,))

    def join_series(self, doc_id: str, series_id: str, version: int, changes: str | None) -> None:
        """A document uploaded on its own becomes the next version of another series (see Ingestion.supersede)."""
        with self.connect() as c:
            c.execute("UPDATE documents SET series_id=?, version=?, changes=?, suggested_replaces=NULL WHERE id=?",
                      (series_id, version, changes, doc_id))

    def set_suggested_replaces(self, doc_id: str, replaces: str | None) -> None:
        with self.connect() as c:
            c.execute("UPDATE documents SET suggested_replaces=? WHERE id=?", (replaces, doc_id))

    def set_document_classification(self, doc_id: str, classification: str) -> None:
        with self.connect() as c:
            c.execute("UPDATE documents SET classification=? WHERE id=?", (classification, doc_id))

    def current_version(self, doc_id: str) -> dict | None:
        """The current version of the document's series (``doc_id`` may be any version)."""
        return next((v for v in self.document_versions(doc_id) if v["status"] == "current"), None)

    # ---------------------------------------------------------- document sync
    def create_sync_source(self, **fields) -> str:
        sid = _new_id()
        with self.connect() as c:
            c.execute(
                "INSERT INTO sync_sources(id,name,kind,location,options,rules,interval_minutes,enabled,delete_missing,"
                "created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (sid, fields["name"], fields["kind"], fields["location"], json.dumps(fields.get("options") or {}),
                 json.dumps(fields.get("rules") or []), fields.get("interval_minutes", 0),
                 int(fields.get("enabled", True)), int(fields.get("delete_missing", True)), fields["created_by"],
                 time.time()),
            )
        return sid

    @staticmethod
    def _sync_source(row) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        d["options"], d["rules"] = json.loads(d["options"]), json.loads(d["rules"])
        d["enabled"], d["delete_missing"] = bool(d["enabled"]), bool(d["delete_missing"])
        return d

    def get_sync_source(self, source_id: str) -> dict | None:
        with self.connect() as c:
            return self._sync_source(c.execute("SELECT * FROM sync_sources WHERE id=?", (source_id,)).fetchone())

    def list_sync_sources(self) -> list[dict]:
        with self.connect() as c:
            rows = c.execute("SELECT * FROM sync_sources ORDER BY name").fetchall()
            counts = {r[0]: r[1] for r in c.execute(
                "SELECT source_id, COUNT(*) FROM sync_files WHERE status='synced' GROUP BY source_id")}
        return [self._sync_source(r) | {"documents": counts.get(r["id"], 0)} for r in rows]

    def update_sync_source(self, source_id: str, **fields) -> None:
        allowed = {"name", "location", "options", "rules", "interval_minutes", "enabled", "delete_missing",
                   "last_run_at", "last_status"}
        values = {k: (json.dumps(v) if k in ("options", "rules") else int(v) if isinstance(v, bool) else v)
                  for k, v in fields.items() if k in allowed}
        if not values:
            return
        with self.connect() as c:
            c.execute(f"UPDATE sync_sources SET {', '.join(f'{k}=?' for k in values)} WHERE id=?",
                      (*values.values(), source_id))

    def delete_sync_source(self, source_id: str) -> None:
        with self.connect() as c:
            c.execute("DELETE FROM sync_files WHERE source_id=?", (source_id,))
            c.execute("DELETE FROM sync_runs WHERE source_id=?", (source_id,))
            c.execute("DELETE FROM sync_sources WHERE id=?", (source_id,))

    def lease_sync_source(self, source_id: str, seconds: float) -> bool:
        """Take the source for one sync; False when another run (on any replica) holds it."""
        now = time.time()
        with self.connect() as c:
            cur = c.execute("UPDATE sync_sources SET lease_until=? WHERE id=?"
                            " AND (lease_until IS NULL OR lease_until<?)", (now + seconds, source_id, now))
            return cur.rowcount == 1

    def release_sync_source(self, source_id: str) -> None:
        with self.connect() as c:
            c.execute("UPDATE sync_sources SET lease_until=NULL WHERE id=?", (source_id,))

    def sync_files(self, source_id: str) -> dict[str, dict]:
        with self.connect() as c:
            return {r["path"]: dict(r) for r in c.execute("SELECT * FROM sync_files WHERE source_id=?", (source_id,))}

    def put_sync_file(self, source_id: str, path: str, **fields) -> None:
        with self.connect() as c:
            c.execute(
                "INSERT INTO sync_files(source_id,path,tag,sha256,doc_id,department,classification,status,message,"
                "synced_at) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source_id,path) DO UPDATE SET tag=excluded.tag,"
                " sha256=excluded.sha256, doc_id=excluded.doc_id, department=excluded.department,"
                " classification=excluded.classification, status=excluded.status, message=excluded.message,"
                " synced_at=excluded.synced_at",
                (source_id, path, fields.get("tag"), fields.get("sha256"), fields.get("doc_id"),
                 fields.get("department"), fields.get("classification"), fields["status"], fields.get("message"),
                 time.time()),
            )

    def drop_sync_file(self, source_id: str, path: str) -> None:
        with self.connect() as c:
            c.execute("DELETE FROM sync_files WHERE source_id=? AND path=?", (source_id, path))

    def sync_source_of(self, doc_ids: list[str]) -> dict[str, dict]:
        """For each synced document (any version id), the source and path it comes from."""
        if not doc_ids:
            return {}
        with self.connect() as c:
            marks = ",".join("?" * len(doc_ids))
            rows = c.execute(
                f"SELECT f.doc_id, f.path, s.id AS source_id, s.name FROM sync_files f JOIN sync_sources s"
                f" ON s.id=f.source_id WHERE f.doc_id IN ({marks}) AND f.status='synced'", doc_ids).fetchall()
        return {r["doc_id"]: {"source_id": r["source_id"], "source": r["name"], "path": r["path"]} for r in rows}

    def start_sync_run(self, source_id: str, *, dry_run: bool, triggered_by: str) -> str:
        rid = _new_id()
        with self.connect() as c:
            c.execute("INSERT INTO sync_runs(id,source_id,started_at,dry_run,triggered_by,status) VALUES (?,?,?,?,?,?)",
                      (rid, source_id, time.time(), int(dry_run), triggered_by, "running"))
        return rid

    def finish_sync_run(self, run_id: str, *, status: str, message: str | None, counts: dict, items: list) -> None:
        with self.connect() as c:
            c.execute("UPDATE sync_runs SET finished_at=?, status=?, message=?, counts=?, items=? WHERE id=?",
                      (time.time(), status, message, json.dumps(counts), json.dumps(items[:500]), run_id))

    def list_sync_runs(self, source_id: str, limit: int = 20) -> list[dict]:
        with self.connect() as c:
            rows = c.execute("SELECT * FROM sync_runs WHERE source_id=? ORDER BY started_at DESC LIMIT ?",
                             (source_id, limit)).fetchall()
        return [dict(r) | {"counts": json.loads(r["counts"]), "items": json.loads(r["items"]),
                           "dry_run": bool(r["dry_run"])} for r in rows]

    # ------------------------------------------------------------ answer cache
    def corpus_generations(self, departments: Sequence[str]) -> dict[str, int]:
        """The change counter of each department (``*`` = every department). Missing ones are 0."""
        names = list(dict.fromkeys(departments))
        with self.connect() as c:
            rows = c.execute(f"SELECT department, generation FROM corpus_generations WHERE department IN"
                             f" ({','.join('?' * len(names))})", names).fetchall() if names else []
        found = {r["department"]: r["generation"] for r in rows}
        return {d: found.get(d, 0) for d in names}

    def bump_corpus(self, *departments: str) -> None:
        """Something in these departments changed: cached answers computed before are no longer served."""
        with self.connect() as c:
            c.executemany("INSERT INTO corpus_generations(department, generation) VALUES (?, 1) ON CONFLICT(department)"
                          " DO UPDATE SET generation = corpus_generations.generation + 1",
                          [(d,) for d in dict.fromkeys(departments)])

    def cache_put(self, **row) -> str:
        entry_id = _new_id()
        with self.connect() as c:
            c.execute("INSERT INTO answer_cache(id, scope_key, exact_key, question, signature, vector, generations,"
                      " payload, user_id, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (entry_id, row["scope_key"], row["exact_key"], row["question"], json.dumps(row["signature"]),
                       row["vector"], json.dumps(row["generations"]), json.dumps(row["payload"], default=str),
                       row.get("user_id"), row["created_at"], row["expires_at"]))
        return entry_id

    def cache_candidates(self, scope_key: str, now: float, limit: int) -> list[dict]:
        with self.connect() as c:
            rows = c.execute("SELECT * FROM answer_cache WHERE scope_key=? AND expires_at>? ORDER BY created_at DESC"
                             " LIMIT ?", (scope_key, now, limit)).fetchall()
        return [dict(r) for r in rows]

    def cache_hit(self, entry_id: str, now: float) -> None:
        with self.connect() as c:
            c.execute("UPDATE answer_cache SET hits = hits + 1, last_hit_at=? WHERE id=?", (now, entry_id))

    def cache_delete(self, *, ids: Sequence[str] = (), user_id: str | None = None, expired_before: float | None = None,
                     everything: bool = False) -> int:
        with self.connect() as c:
            if everything:
                return c.execute("DELETE FROM answer_cache").rowcount
            n = 0
            if ids:
                n += c.execute(f"DELETE FROM answer_cache WHERE id IN ({','.join('?' * len(ids))})", list(ids)).rowcount
            if user_id:
                n += c.execute("DELETE FROM answer_cache WHERE user_id=?", (user_id,)).rowcount
            if expired_before is not None:
                n += c.execute("DELETE FROM answer_cache WHERE expires_at<=?", (expired_before,)).rowcount
            return n

    def cache_stats(self, now: float) -> dict:
        with self.connect() as c:
            row = c.execute("SELECT COUNT(*) AS entries, COALESCE(SUM(hits), 0) AS hits, COUNT(DISTINCT scope_key)"
                            " AS scopes FROM answer_cache WHERE expires_at>?", (now,)).fetchone()
        return dict(row)

    def cache_trim(self, max_entries: int) -> int:
        """Keep the newest ``max_entries`` entries."""
        with self.connect() as c:
            return c.execute("DELETE FROM answer_cache WHERE id NOT IN (SELECT id FROM answer_cache ORDER BY"
                             " created_at DESC LIMIT ?)", (max_entries,)).rowcount

    def try_lease(self, name: str, seconds: float) -> bool:
        """A named job lease shared by every replica (SQLite: one writer at a time makes this atomic)."""
        now = time.time()
        with self.connect() as c:
            c.execute("INSERT OR IGNORE INTO job_leases(name, lease_until) VALUES (?, 0)", (name,))
            return c.execute("UPDATE job_leases SET lease_until=? WHERE name=? AND lease_until<?",
                             (now + seconds, name, now)).rowcount == 1

    def release_lease(self, name: str) -> None:
        with self.connect() as c:
            c.execute("UPDATE job_leases SET lease_until=0 WHERE name=?", (name,))

    def get_setting(self, key: str) -> dict | None:
        with self.connect() as c:
            row = c.execute("SELECT value, updated_by, updated_at FROM kv_settings WHERE key=?", (key,)).fetchone()
        return None if row is None else {"value": json.loads(row["value"]), "updated_by": row["updated_by"],
                                         "updated_at": row["updated_at"]}

    def put_setting(self, key: str, value, updated_by: str) -> None:
        with self.connect() as c:
            c.execute("INSERT INTO kv_settings(key,value,updated_by,updated_at) VALUES (?,?,?,?) ON CONFLICT(key)"
                      " DO UPDATE SET value=excluded.value, updated_by=excluded.updated_by,"
                      " updated_at=excluded.updated_at", (key, json.dumps(value), updated_by, time.time()))

    def update_document_dates(self, doc_id: str, **fields: float | str | None) -> None:
        allowed = {k: v for k, v in fields.items() if k in ("effective_at", "review_by", "doc_type")}
        if not allowed:
            return
        with self.connect() as c:
            c.execute(f"UPDATE documents SET {', '.join(f'{k}=?' for k in allowed)} WHERE id=?",
                      (*allowed.values(), doc_id))

    def delete_document(self, doc_id: str) -> None:
        with self.connect() as c:
            c.execute("DELETE FROM doc_tables WHERE doc_id=?", (doc_id,))
            c.execute("DELETE FROM documents WHERE id=?", (doc_id,))

    def add_tables(self, doc_id: str, tables: list[dict]) -> None:
        """Store a document's tables: ``[{"sheet": str, "header": [...], "rows": [[...], ...]}]``."""
        with self.connect() as c:
            c.executemany(
                "INSERT OR REPLACE INTO doc_tables(doc_id, sheet, position, header, rows) VALUES (?,?,?,?,?)",
                [(doc_id, t["sheet"], i, json.dumps(t["header"]), json.dumps(t["rows"]))
                 for i, t in enumerate(tables)],
            )

    def get_tables(self, doc_ids: list[str]) -> list[dict]:
        """Tables of these documents, with each document's title, filename and access labels."""
        if not doc_ids:
            return []
        marks = ",".join("?" * len(doc_ids))
        with self.connect() as c:
            rows = c.execute(
                f"SELECT t.doc_id, t.sheet, t.header, t.rows, d.title, d.filename, d.department, d.classification "
                f"FROM doc_tables t JOIN documents d ON d.id = t.doc_id WHERE t.doc_id IN ({marks}) "
                f"ORDER BY t.doc_id, t.position", list(dict.fromkeys(doc_ids)),
            ).fetchall()
        return [dict(r) | {"header": json.loads(r["header"]), "rows": json.loads(r["rows"])} for r in rows]

    # ---------------------------------------------------------- conversations
    def create_conversation(self, user_id: str, title: str) -> str:
        cid = _new_id()
        now = time.time()
        with self.connect() as c:
            c.execute(
                "INSERT INTO conversations(id,user_id,title,created_at,updated_at) VALUES (?,?,?,?,?)",
                (cid, user_id, title[:120], now, now),
            )
        return cid

    def get_conversation(self, conversation_id: str, user_id: str) -> dict | None:
        """Fetch a conversation *owned by* ``user_id`` (prevents IDOR)."""
        with self.connect() as c:
            row = c.execute(
                "SELECT * FROM conversations WHERE id=? AND user_id=?", (conversation_id, user_id)
            ).fetchone()
        return dict(row) if row else None

    def list_conversations(self, user_id: str, limit: int = 50) -> list[dict]:
        with self.connect() as c:
            rows = c.execute(
                "SELECT * FROM conversations WHERE user_id=? ORDER BY updated_at DESC LIMIT ?", (user_id, limit)
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_conversation(self, conversation_id: str, user_id: str) -> bool:
        with self.connect() as c:
            # the user removed the question and answer, so their ratings of it go too
            c.execute("DELETE FROM feedback WHERE message_id IN (SELECT m.id FROM messages m JOIN conversations cv"
                      " ON cv.id = m.conversation_id WHERE cv.id=? AND cv.user_id=?)", (conversation_id, user_id))
            c.execute("DELETE FROM messages WHERE conversation_id IN "
                      "(SELECT id FROM conversations WHERE id=? AND user_id=?)", (conversation_id, user_id))
            cur = c.execute("DELETE FROM conversations WHERE id=? AND user_id=?", (conversation_id, user_id))
        return cur.rowcount > 0

    def add_message(self, conversation_id: str, role: str, content: str, metadata: dict | None = None) -> str:
        mid = _new_id()
        now = time.time()
        with self.connect() as c:
            c.execute(
                "INSERT INTO messages(id,conversation_id,role,content,metadata,created_at) VALUES (?,?,?,?,?,?)",
                (mid, conversation_id, role, content, json.dumps(metadata or {}), now),
            )
            c.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, conversation_id))
        return mid

    def get_messages(self, conversation_id: str, limit: int = 200) -> list[dict]:
        with self.connect() as c:
            rows = c.execute(
                "SELECT * FROM (SELECT * FROM messages WHERE conversation_id=? ORDER BY created_at DESC LIMIT ?)"
                " ORDER BY created_at ASC",
                (conversation_id, limit),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["metadata"] = json.loads(d["metadata"])
            out.append(d)
        return out

    def message_owner(self, message_id: str) -> str | None:
        with self.connect() as c:
            row = c.execute(
                "SELECT c.user_id FROM messages m JOIN conversations c ON c.id = m.conversation_id WHERE m.id=?",
                (message_id,),
            ).fetchone()
        return row["user_id"] if row else None

    def message_metadata(self, message_id: str) -> dict:
        with self.connect() as c:
            row = c.execute("SELECT metadata FROM messages WHERE id=?", (message_id,)).fetchone()
        return json.loads(row["metadata"]) if row and row["metadata"] else {}

    # ---------------------------------------------------------------- feedback
    # ------------------------------------------------------------ access requests
    _ACCESS_SELECT = (
        "SELECT a.*, u.email AS user_email, u.name AS user_name, d.email AS decided_by_email,"
        " e.email AS ended_by_email FROM access_requests a"
        " LEFT JOIN users u ON u.id = a.user_id LEFT JOIN users d ON d.id = a.decided_by"
        " LEFT JOIN users e ON e.id = a.ended_by"
    )

    def create_access_request(self, user_id: str, department: str, level: int, reason: str, days: int) -> dict:
        """Raises sqlite3.IntegrityError if the user already has an open request for the department."""
        rid = _new_id()
        with self.connect() as c:
            c.execute(
                "INSERT INTO access_requests(id,user_id,department,level,reason,days,created_at)"
                " VALUES (?,?,?,?,?,?,?)", (rid, user_id, department, int(level), reason, int(days), time.time()),
            )
        return self.get_access_request(rid)

    def get_access_request(self, request_id: str) -> dict | None:
        with self.connect() as c:
            row = c.execute(self._ACCESS_SELECT + " WHERE a.id = ?", (request_id,)).fetchone()
        return dict(row) if row else None

    def list_access_requests(self, *, user_id: str | None = None, statuses: Sequence[str] | None = None,
                             departments: Sequence[str] | None = None, limit: int = 100) -> list[dict]:
        where, args = [], []
        if user_id:
            where.append("a.user_id = ?")
            args.append(user_id)
        if statuses:
            where.append(f"a.status IN ({','.join('?' * len(statuses))})")
            args.extend(statuses)
        if departments is not None:
            if not departments:
                return []
            where.append(f"a.department IN ({','.join('?' * len(departments))})")
            args.extend(departments)
        sql = self._ACCESS_SELECT + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY CASE a.status WHEN 'pending' THEN 0 ELSE 1 END, a.created_at DESC LIMIT ?"
        with self.connect() as c:
            return [dict(r) for r in c.execute(sql, (*args, limit)).fetchall()]

    def count_pending_access_requests(self, user_id: str) -> int:
        with self.connect() as c:
            return c.execute("SELECT COUNT(*) FROM access_requests WHERE user_id=? AND status='pending'",
                             (user_id,)).fetchone()[0]

    def decide_access_request(self, request_id: str, decider_id: str, *, approve: bool, note: str | None,
                              level: int | None = None, days: int | None = None) -> bool:
        """Approve or deny a pending request. False if it is no longer pending (decided, cancelled)."""
        now = time.time()
        with self.connect() as c:
            if approve:
                cur = c.execute(
                    "UPDATE access_requests SET status='approved', decided_by=?, decided_at=?, decision_note=?,"
                    " granted_level=?, expires_at=? WHERE id=? AND status='pending'",
                    (decider_id, now, note, int(level), now + int(days) * 86400, request_id),
                )
            else:
                cur = c.execute(
                    "UPDATE access_requests SET status='denied', decided_by=?, decided_at=?, decision_note=?"
                    " WHERE id=? AND status='pending'", (decider_id, now, note, request_id),
                )
            return cur.rowcount == 1

    def cancel_access_request(self, request_id: str, user_id: str) -> bool:
        with self.connect() as c:
            cur = c.execute(
                "UPDATE access_requests SET status='cancelled', ended_by=?, ended_at=?"
                " WHERE id=? AND user_id=? AND status='pending'", (user_id, time.time(), request_id, user_id),
            )
            return cur.rowcount == 1

    def revoke_access_grant(self, request_id: str, by_user_id: str, note: str | None = None) -> bool:
        """End an active grant early. False if it isn't active."""
        now = time.time()
        with self.connect() as c:
            cur = c.execute(
                "UPDATE access_requests SET status='revoked', ended_by=?, ended_at=?,"
                " decision_note=COALESCE(?, decision_note)"
                " WHERE id=? AND status='approved' AND expires_at > ?", (by_user_id, now, note, request_id, now),
            )
            return cur.rowcount == 1

    def active_grants(self, user_id: str) -> list[tuple[str, int]]:
        """(department, granted level) of the user's grants that haven't expired, been revoked or ended."""
        with self.connect() as c:
            rows = c.execute(
                "SELECT department, granted_level FROM access_requests"
                " WHERE user_id=? AND status='approved' AND expires_at > ?", (user_id, time.time()),
            ).fetchall()
        return [(r["department"], int(r["granted_level"])) for r in rows]

    def expire_access_grants(self) -> list[dict]:
        """Mark approved grants past their expiry as expired; returns them (for the audit log).

        Expired grants already stop working at ``expires_at`` (``active_grants`` checks the time), so this
        only keeps the status column honest.
        """
        now = time.time()
        with self.connect() as c:
            rows = c.execute(self._ACCESS_SELECT + " WHERE a.status='approved' AND a.expires_at <= ?",
                             (now,)).fetchall()
            if rows:
                c.execute("UPDATE access_requests SET status='expired', ended_at=expires_at"
                          " WHERE status='approved' AND expires_at <= ?", (now,))
        return [dict(r) for r in rows]

    def upsert_feedback(self, message_id: str, user_id: str, rating: int, comment: str | None,
                        reason: str | None = None) -> None:
        """Record or change a rating. A changed rating, reason or comment puts it back in the review queue."""
        now = time.time()
        with self.connect() as c:
            c.execute(
                "INSERT INTO feedback(id,message_id,user_id,rating,comment,reason,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?)"
                " ON CONFLICT(message_id,user_id) DO UPDATE SET"
                "  status = CASE WHEN feedback.rating IS NOT excluded.rating OR feedback.comment IS NOT"
                "   excluded.comment OR feedback.reason IS NOT excluded.reason THEN 'open' ELSE feedback.status END,"
                "  rating=excluded.rating, comment=excluded.comment, reason=excluded.reason,"
                "  updated_at=excluded.updated_at",
                (_new_id(), message_id, user_id, rating, comment, reason, now, now),
            )

    def ratings_for_conversation(self, conversation_id: str, user_id: str) -> dict[str, dict]:
        """The user's own ratings of the answers in one of their conversations."""
        with self.connect() as c:
            rows = c.execute(
                "SELECT f.message_id, f.rating, f.reason, f.comment FROM feedback f JOIN messages m"
                " ON m.id = f.message_id WHERE m.conversation_id=? AND f.user_id=?", (conversation_id, user_id),
            ).fetchall()
        return {r["message_id"]: {"rating": r["rating"], "reason": r["reason"], "comment": r["comment"]}
                for r in rows}

    def list_feedback(self, *, status: str | None = None, rating: int | None = None, limit: int = 50,
                      offset: int = 0) -> list[dict]:
        where, args = [], []
        if status:
            where.append("f.status = ?")
            args.append(status)
        if rating:
            where.append("f.rating = ?")
            args.append(rating)
        sql = _FEEDBACK_SELECT + (" WHERE " + " AND ".join(where) if where else "") + \
            " ORDER BY COALESCE(f.updated_at, f.created_at) DESC LIMIT ? OFFSET ?"
        with self.connect() as c:
            rows = c.execute(sql, (*args, limit, offset)).fetchall()
        return [dict(r) for r in rows]

    def get_feedback(self, feedback_id: str) -> dict | None:
        with self.connect() as c:
            row = c.execute(_FEEDBACK_SELECT + " WHERE f.id = ?", (feedback_id,)).fetchone()
        return dict(row) if row else None

    def feedback_counts(self) -> dict[str, dict[str, int]]:
        """Items per status, for helpful and unhelpful ratings."""
        with self.connect() as c:
            rows = c.execute(
                "SELECT f.status, f.rating, COUNT(*) AS n FROM feedback f JOIN messages m ON m.id = f.message_id"
                " GROUP BY f.status, f.rating"
            ).fetchall()
        out: dict[str, dict[str, int]] = {"up": {}, "down": {}}
        for r in rows:
            out["up" if r["rating"] > 0 else "down"][r["status"]] = r["n"]
        return out

    def review_feedback(self, feedback_id: str, reviewer_id: str, **fields) -> bool:
        """Set review fields (status, root_cause, review_note, expected, add_to_eval) and stamp the reviewer."""
        allowed = {"status", "root_cause", "review_note", "expected", "add_to_eval"}
        assert set(fields) <= allowed, set(fields) - allowed
        sets = [f"{k} = ?" for k in fields] + ["reviewed_by = ?", "reviewed_at = ?"]
        with self.connect() as c:
            cur = c.execute(f"UPDATE feedback SET {', '.join(sets)} WHERE id = ?",
                            (*fields.values(), reviewer_id, time.time(), feedback_id))
        return cur.rowcount > 0

    def feedback_since(self, since: float) -> list[dict]:
        """Ratings since a time, with the rated answer's metadata (for the summary)."""
        with self.connect() as c:
            rows = c.execute(
                "SELECT f.rating, f.reason, f.status, f.root_cause, f.created_at, m.metadata AS answer_metadata"
                " FROM feedback f JOIN messages m ON m.id = f.message_id WHERE f.created_at >= ?", (since,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ audit
    def audit(
        self,
        event_type: str,
        *,
        severity: str = "info",
        request_id: str | None = None,
        user_id: str | None = None,
        user_email: str | None = None,
        query: str | None = None,
        route: str | None = None,
        blocked: bool = False,
        reasons: list[str] | None = None,
        doc_ids: list[str] | None = None,
        latency_ms: float | None = None,
        details: dict | None = None,
        ts: float | None = None,  # only for loading demo history into an empty log (scripts/simulate_usage.py)
    ) -> None:
        values = (
            ts or time.time(), request_id, user_id, user_email, event_type, severity,
            query[:2000] if query else None, route, int(blocked), json.dumps(reasons or []),
            # as REAL reads it back: 12 is stored as 12.0, and hashing "12" would break the chain
            json.dumps(doc_ids or []), None if latency_ms is None else float(latency_ms),
            json.dumps(details or {}, default=str),
        )
        with self.connect() as c:
            if self._shared is None:
                c.execute("BEGIN IMMEDIATE")  # serialise writers across processes: one chain, no forks
            last = c.execute("SELECT row_hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
            prev = (last[0] if last else None) or _GENESIS
            c.execute(
                "INSERT INTO audit_log(ts,request_id,user_id,user_email,event_type,severity,query,route,blocked,"
                "reasons,doc_ids,latency_ms,details,prev_hash,row_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (*values, prev, self._audit_hash(prev, values)),
            )

    def _audit_hash(self, prev: str, values: tuple) -> str:
        payload = json.dumps([prev, *values], separators=(",", ":"), default=str)
        return hmac.new(self.audit_key, payload.encode(), hashlib.sha256).hexdigest()

    def audit_head(self) -> dict | None:
        """The newest audit row's id, hash and time: what an external anchor records."""
        with self.connect() as c:
            row = c.execute("SELECT id, row_hash, ts FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
        return None if row is None else {"id": row["id"], "row_hash": row["row_hash"], "ts": row["ts"]}

    def audit_hashes(self, ids: list[int]) -> tuple[dict[int, str | None], dict | None]:
        """Row hashes for these audit ids (missing ids are absent) and the pruning anchor, if any."""
        found: dict[int, str | None] = {}
        with self.connect() as c:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                marks = ",".join("?" * len(chunk))
                for row in c.execute(f"SELECT id, row_hash FROM audit_log WHERE id IN ({marks})", chunk).fetchall():
                    found[row["id"]] = row["row_hash"]
            anchor = c.execute("SELECT through_id, last_hash FROM audit_anchor WHERE id=1").fetchone()
        return found, (dict(anchor) if anchor else None)

    def verify_audit_chain(self) -> dict:
        """Recompute the chain; report the first broken link (edited, deleted or inserted row)."""
        with self.connect() as c:
            return self.verify_audit_chain_on(c)

    def verify_audit_chain_on(self, c) -> dict:
        """The chain check on an open connection (the SQLite → PostgreSQL migration checks before it commits)."""
        anchor = c.execute("SELECT through_id, last_hash, pruned_rows FROM audit_anchor WHERE id=1").fetchone()
        rows = c.execute(f"SELECT id,{','.join(_AUDIT_FIELDS)},prev_hash,row_hash FROM audit_log ORDER BY id")\
            .fetchall()
        # after retention pruned the oldest rows, the chain continues from the last pruned row's hash
        prev, checked, legacy = (anchor["last_hash"] if anchor else _GENESIS), 0, 0
        for r in rows:
            if r["row_hash"] is None:  # written before the chain existed
                legacy += 1
                continue
            values = tuple(r[f] for f in _AUDIT_FIELDS)
            if r["prev_hash"] != prev or not hmac.compare_digest(r["row_hash"], self._audit_hash(prev, values)):
                return {"valid": False, "checked": checked, "first_invalid_id": r["id"], "legacy_rows": legacy}
            prev, checked = r["row_hash"], checked + 1
        return {"valid": True, "checked": checked, "first_invalid_id": None, "legacy_rows": legacy,
                "pruned_rows": anchor["pruned_rows"] if anchor else 0}

    def list_audit(
        self, *, limit: int = 100, offset: int = 0, event_type: str | None = None, blocked: bool | None = None
    ) -> list[dict]:
        sql = "SELECT * FROM audit_log WHERE 1=1"
        args: list[Any] = []
        if event_type:
            sql += " AND event_type=?"
            args.append(event_type)
        if blocked is not None:
            sql += " AND blocked=?"
            args.append(int(blocked))
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        args += [limit, offset]
        with self.connect() as c:
            rows = c.execute(sql, args).fetchall()
        out = []
        erased = self.erased_index()
        for r in rows:
            d = dict(r)
            for k in ("reasons", "doc_ids", "details"):
                d[k] = json.loads(d[k])
            d["blocked"] = bool(d["blocked"])
            out.append(self.mask_erased(d, erased))
        return out

    # ------------------------------------------------------------------ erased people (right to be forgotten)
    def email_hash(self, email: str | None) -> str | None:
        if not email:
            return None
        return hmac.new(self.audit_key, b"erased:" + email.strip().lower().encode(), hashlib.sha256).hexdigest()

    def erased_index(self) -> tuple[set[str], set[str]]:
        with self.connect() as c:
            rows = c.execute("SELECT user_id, email_hash FROM erased_subjects").fetchall()
        return {r["user_id"] for r in rows}, {r["email_hash"] for r in rows}

    def mask_erased(self, row: dict, erased: tuple[set[str], set[str]]) -> dict:
        """An erased person's audit entry, as every view shows it: who and what they asked are hidden."""
        ids, hashes = erased
        if not ids:
            return row
        details = row.get("details") if isinstance(row.get("details"), dict) else None
        if row.get("user_id") in ids or self.email_hash(row.get("user_email")) in hashes:
            row = row | {"user_email": "[erased]", "query": "[erased]" if row.get("query") else row.get("query"),
                         "erased": True}
        if details and self.email_hash(details.get("requester")) in hashes:
            row = row | {"details": details | {"requester": "[erased]"}, "erased": True}
        return row

    def audit_stats(self) -> dict:
        with self.connect() as c:
            totals = c.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(blocked),0) AS blocked, AVG(latency_ms) AS avg_latency"
                " FROM audit_log WHERE event_type='chat'"
            ).fetchone()
            routes = c.execute(
                "SELECT route, COUNT(*) AS n FROM audit_log WHERE event_type='chat' GROUP BY route"
            ).fetchall()
            events = c.execute(
                "SELECT event_type, COUNT(*) AS n FROM audit_log GROUP BY event_type"
            ).fetchall()
            fb = c.execute(
                "SELECT COALESCE(SUM(CASE WHEN rating > 0 THEN 1 ELSE 0 END),0) AS up,"
                " COALESCE(SUM(CASE WHEN rating < 0 THEN 1 ELSE 0 END),0) AS down FROM feedback"
            ).fetchone()
        return {
            "chat_requests": totals["n"],
            "blocked_requests": totals["blocked"],
            "avg_latency_ms": round(totals["avg_latency"] or 0.0, 1),
            "routes": {r["route"] or "none": r["n"] for r in routes},
            "events": {r["event_type"]: r["n"] for r in events},
            "feedback": {"up": fb["up"], "down": fb["down"]},
        }

    # ---------------------------------------------------------- analytics
    def chat_audit_rows(self, since: float, *, outcome: str | None = None, limit: int | None = None,
                        exclude_erased: bool = False) -> list[dict]:
        sql = ("SELECT ts,user_id,route,blocked,doc_ids,latency_ms,details,query FROM audit_log"
               " WHERE event_type='chat' AND ts>=?")
        if exclude_erased:  # their questions are never quoted again (restriction of processing)
            sql += " AND (user_id IS NULL OR user_id NOT IN (SELECT user_id FROM erased_subjects))"
        args: list = [since]
        if outcome:
            sql += " AND json_extract(details,'$.outcome')=?"
            args.append(outcome)
        sql += " ORDER BY ts DESC"
        if limit:
            sql += " LIMIT ?"
            args.append(limit)
        with self.connect() as c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]

    def security_audit_rows(self, since: float) -> list[dict]:
        with self.connect() as c:
            return [dict(r) for r in c.execute(
                "SELECT ts,event_type,details FROM audit_log WHERE event_type LIKE 'security.%' AND ts>=?", (since,)
            ).fetchall()]

    def feedback_ratings(self, since: float) -> list[dict]:
        with self.connect() as c:
            return [dict(r) for r in c.execute(
                "SELECT rating,created_at FROM feedback WHERE created_at>=?", (since,)).fetchall()]

    def user_departments(self) -> dict[str, list[str]]:
        return {u["id"]: u["departments"] for u in self.list_users()}

    # ---------------------------------------------------------- restricted terms
    def add_restricted_term(self, term: str, department: str, classification: str) -> None:
        with self.connect() as c:
            c.execute(
                "INSERT OR REPLACE INTO restricted_terms(term,department,classification) VALUES (?,?,?)",
                (term.strip(), department, classification),
            )
        self.bump_corpus("*")  # the output guard changed: no cached answer skips it

    def list_restricted_terms(self) -> list[dict]:
        with self.connect() as c:
            rows = c.execute("SELECT * FROM restricted_terms").fetchall()
        return [dict(r) for r in rows]
