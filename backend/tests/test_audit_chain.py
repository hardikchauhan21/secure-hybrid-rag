"""Tamper-evident audit log (HMAC hash chain)."""

from __future__ import annotations

import hashlib
import hmac
import json

from app.db import Database


def _db(tmp_path, key=b"k1"):
    db = Database(tmp_path / "a.db", audit_key=key)
    for i in range(5):
        db.audit("chat", user_email=f"u{i}@x", query=f"q{i}", latency_ms=1.5 * i, details={"i": i})
    return db


def test_untouched_chain_verifies(tmp_path):
    assert _db(tmp_path).verify_audit_chain() == {"valid": True, "checked": 5, "first_invalid_id": None,
                                                  "legacy_rows": 0, "pruned_rows": 0}


def test_edited_row_is_detected(tmp_path):
    db = _db(tmp_path)
    with db.connect() as c:
        c.execute("UPDATE audit_log SET query='harmless' WHERE id=3")
    r = db.verify_audit_chain()
    assert not r["valid"] and r["first_invalid_id"] == 3


def test_deleted_row_is_detected(tmp_path):
    db = _db(tmp_path)
    with db.connect() as c:
        c.execute("DELETE FROM audit_log WHERE id=2")
    r = db.verify_audit_chain()
    assert not r["valid"] and r["first_invalid_id"] == 3


def test_reforging_without_the_key_fails(tmp_path):
    db = _db(tmp_path)
    # attacker with DB access edits row 3 and recomputes the chain with a guessed key
    with db.connect() as c:
        c.execute("UPDATE audit_log SET query='harmless' WHERE id=3")
        rows = c.execute("SELECT * FROM audit_log ORDER BY id").fetchall()
        prev = "0" * 64
        for r in rows:
            vals = [r[f] for f in ("ts", "request_id", "user_id", "user_email", "event_type", "severity", "query",
                                   "route", "blocked", "reasons", "doc_ids", "latency_ms", "details")]
            h = hmac.new(b"guessed", json.dumps([prev, *vals], separators=(",", ":")).encode(),
                         hashlib.sha256).hexdigest()
            c.execute("UPDATE audit_log SET prev_hash=?, row_hash=? WHERE id=?", (prev, h, r["id"]))
            prev = h
    assert not db.verify_audit_chain()["valid"]


def test_legacy_database_is_migrated(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, request_id TEXT,"
                " user_id TEXT, user_email TEXT, event_type TEXT NOT NULL, severity TEXT NOT NULL, query TEXT,"
                " route TEXT, blocked INTEGER NOT NULL DEFAULT 0, reasons TEXT NOT NULL DEFAULT '[]',"
                " doc_ids TEXT NOT NULL DEFAULT '[]', latency_ms REAL, details TEXT NOT NULL DEFAULT '{}')")
    con.execute("INSERT INTO audit_log(ts,event_type,severity) VALUES (1.0,'login','info')")
    con.commit()
    con.close()
    db = Database(path)
    db.audit("chat")
    assert db.verify_audit_chain() == {"valid": True, "checked": 1, "first_invalid_id": None, "legacy_rows": 1,
                                         "pruned_rows": 0}


def test_verify_endpoint_admin_only(client, tokens):
    from tests.conftest import auth

    assert client.get("/api/admin/audit/verify", headers=auth(tokens["carol"])).status_code == 403
    r = client.get("/api/admin/audit/verify", headers=auth(tokens["admin"]))
    assert r.status_code == 200 and r.json()["valid"] is True and r.json()["checked"] > 0


def test_a_whole_number_latency_keeps_the_chain_valid(tmp_path):
    """latency_ms is REAL: 12 reads back as 12.0, so it must be hashed as 12.0 too."""
    db = Database(tmp_path / "chain.db", audit_key=b"k")
    db.audit(event_type="query", latency_ms=12)
    db.audit(event_type="query", latency_ms=3.25)
    assert db.verify_audit_chain()["valid"]
