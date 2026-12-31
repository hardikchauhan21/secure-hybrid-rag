"""Audit anchors: the chain head in write-once (Object Lock) storage catches a re-forged audit log."""

from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app.audit_anchor import AnchorError, AuditAnchors
from app.db import Database

from .conftest import auth, make_settings

moto = pytest.importorskip("moto")
BUCKET = "audit-anchors"


@pytest.fixture
def s3(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with moto.mock_aws():
        import boto3

        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket=BUCKET, ObjectLockEnabledForBucket=True)
        yield client


def _write(db: Database, n: int, start: int = 0) -> None:
    for i in range(start, start + n):
        db.audit(event_type="chat", user_id="u", query=f"question {i}")


def test_anchors_match_an_untouched_log_and_are_locked(s3):
    db = Database(":memory:", audit_key=b"k" * 32)
    anchors = AuditAnchors(db, BUCKET, client=s3, retention_days=30)
    assert anchors.publish() is None  # nothing to anchor yet
    _write(db, 3)
    first = anchors.publish()
    assert first["through_id"] == 3 and first["key"] == "audit-anchors/000000000003.json"
    assert anchors.publish() is None  # the head is already anchored
    _write(db, 2, 3)
    anchors.publish()
    head = s3.head_object(Bucket=BUCKET, Key=first["key"])
    assert head["ObjectLockMode"] == "COMPLIANCE"
    assert head["ObjectLockRetainUntilDate"] > dt.datetime.now(dt.UTC) + dt.timedelta(days=29)
    result = anchors.verify()
    assert result["valid"] and result["anchors"] == 2 and result["matched"] == 2
    assert result["latest"]["through_id"] == 5


def test_a_re_forged_chain_verifies_on_its_own_but_not_against_the_anchors(s3):
    key = b"k" * 32
    db = Database(":memory:", audit_key=key)
    _write(db, 4)
    anchors = AuditAnchors(db, BUCKET, client=s3)
    anchors.publish()
    # someone with the database AND the key rewrites row 2 and re-computes every later hash
    with db.connect() as c:
        c.execute("UPDATE audit_log SET query='nothing to see' WHERE id=2")
        rows = c.execute("SELECT * FROM audit_log ORDER BY id").fetchall()
        prev = "0" * 64
        for r in rows:
            values = tuple(r[f] for f in ("ts", "request_id", "user_id", "user_email", "event_type", "severity",
                                          "query", "route", "blocked", "reasons", "doc_ids", "latency_ms",
                                          "details"))
            h = db._audit_hash(prev, values)
            c.execute("UPDATE audit_log SET prev_hash=?, row_hash=? WHERE id=?", (prev, h, r["id"]))
            prev = h
    assert db.verify_audit_chain()["valid"]  # the chain alone can't tell
    result = anchors.verify()
    assert not result["valid"] and result["mismatched"] == [{"key": "audit-anchors/000000000004.json",
                                                            "row_id": 4}]


def test_deleted_rows_are_missing_and_pruned_rows_are_expected(s3):
    db = Database(":memory:", audit_key=b"k" * 32)
    anchors = AuditAnchors(db, BUCKET, client=s3)
    _write(db, 2)
    anchors.publish()
    _write(db, 2, 2)
    anchors.publish()
    with db.connect() as c:  # audit retention pruned rows 1-2 and recorded an anchor for them
        last = c.execute("SELECT row_hash FROM audit_log WHERE id=2").fetchone()[0]
        c.execute("DELETE FROM audit_log WHERE id<=2")
        c.execute("INSERT INTO audit_anchor(id, through_id, last_hash, pruned_rows, updated_at) VALUES (1,2,?,2,0)",
                  (last,))
    result = anchors.verify()
    assert result["valid"] and result["pruned"] == 1 and result["matched"] == 1
    with db.connect() as c:  # rows deleted outside retention
        c.execute("DELETE FROM audit_log WHERE id=4")
    result = anchors.verify()
    assert not result["valid"] and result["missing"] == [{"key": "audit-anchors/000000000004.json", "row_id": 4}]


def test_an_anchor_cannot_be_overwritten_or_deleted(s3):
    db = Database(":memory:", audit_key=b"k" * 32)
    _write(db, 1)
    written = AuditAnchors(db, BUCKET, client=s3).publish()
    version = s3.head_object(Bucket=BUCKET, Key=written["key"])["VersionId"]
    with pytest.raises(Exception, match=r"AccessDenied|locked|retention"):
        s3.delete_object(Bucket=BUCKET, Key=written["key"], VersionId=version)


def test_an_unlocked_anchor_proves_nothing(s3):
    db = Database(":memory:", audit_key=b"k" * 32)
    _write(db, 1)
    s3.put_object(Bucket=BUCKET, Key="audit-anchors/000000000001.json",
                  Body=b'{"through_id": 1, "row_hash": "x"}')
    result = AuditAnchors(db, BUCKET, client=s3).verify()
    assert not result["valid"] and result["unlocked"] == ["audit-anchors/000000000001.json"]


def test_storage_errors_are_reported_not_raised_raw():
    class Broken:
        def put_object(self, **kw):
            raise ConnectionError("unreachable")

        def list_objects_v2(self, **kw):
            raise ConnectionError("unreachable")

    db = Database(":memory:")
    _write(db, 1)
    anchors = AuditAnchors(db, BUCKET, client=Broken())
    with pytest.raises(AnchorError, match="ConnectionError"):
        anchors.publish()
    with pytest.raises(AnchorError):
        anchors.verify()
    with pytest.raises(ValueError):
        AuditAnchors(db, BUCKET, client=Broken(), mode="NONE")


def test_api_and_scheduled_anchor(s3, tmp_path):
    from app.main import _anchor_due, create_app
    from app.retrieval.embeddings import HashEmbedder
    from app.services import build_services

    settings = make_settings(tmp_path, audit_anchor_bucket=BUCKET)
    svc = build_services(settings, embedder=HashEmbedder())
    svc.anchors.s3 = s3
    with TestClient(create_app(settings, svc)) as client:
        token = client.post("/api/auth/login", json={"email": "admin@helix.example",
                                                     "password": "demo1234"}).json()["access_token"]
        r = client.post("/api/admin/audit/anchors", headers=auth(token))
        assert r.status_code == 200 and r.json()["written"]["through_id"] >= 1
        assert _anchor_due(svc) is None  # written a moment ago: not due for an hour
        r = client.get("/api/admin/audit/anchors", headers=auth(token))
        assert r.json()["configured"] and r.json()["valid"] and r.json()["matched"] == 1
        employee = client.post("/api/auth/login", json={"email": "carol@helix.example",
                                                        "password": "demo1234"}).json()["access_token"]
        assert client.get("/api/admin/audit/anchors", headers=auth(employee)).status_code == 403
    events = [e["event_type"] for e in svc.db.list_audit(limit=50)]
    assert "audit_anchor_written" in events


def test_not_configured(tmp_path):
    from app.main import create_app
    from app.retrieval.embeddings import HashEmbedder
    from app.services import build_services

    settings = make_settings(tmp_path)
    svc = build_services(settings, embedder=HashEmbedder())
    assert svc.anchors is None
    with TestClient(create_app(settings, svc)) as client:
        token = client.post("/api/auth/login", json={"email": "admin@helix.example",
                                                     "password": "demo1234"}).json()["access_token"]
        assert client.get("/api/admin/audit/anchors", headers=auth(token)).json() == {"configured": False}
        assert client.post("/api/admin/audit/anchors", headers=auth(token)).status_code == 409
