"""Data retention, legal holds, exports and the right to be forgotten."""

import time

import pytest
from fastapi.testclient import TestClient

from app import privacy
from app.main import create_app
from app.retrieval.embeddings import HashEmbedder
from app.services import build_services

from .conftest import PASSWORD, auth, make_settings

DAY = 86400


@pytest.fixture
def svc(tmp_path):
    return build_services(make_settings(tmp_path), embedder=HashEmbedder())


def uid(svc, name):
    return svc.db.get_user_by_email(f"{name}@helix.example")["id"]


def conversation(svc, user, days_old, *, rating_by=None, text="How many vacation days do I get?"):
    cid = svc.db.create_conversation(user, text[:40])
    svc.db.add_message(cid, "user", text)
    answer = svc.db.add_message(cid, "assistant", "20 days.")
    if rating_by:
        svc.db.upsert_feedback(answer, rating_by, -1, "wrong")
    with svc.db.connect() as c:
        ts = time.time() - days_old * DAY
        c.execute("UPDATE conversations SET created_at=?, updated_at=? WHERE id=?", (ts, ts, cid))
    return cid


def conversation_ids(svc):
    with svc.db.connect() as c:
        return {r[0] for r in c.execute("SELECT id FROM conversations")}


def count(svc, table):
    with svc.db.connect() as c:
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def set_policy(svc, **kw):
    svc.db.put_setting(privacy.POLICY_KEY, privacy.default_policy(svc.settings) | kw, "admin@helix.example")


def test_policy_rules():
    policy = {"chat_days": 365, "department_chat_days": {"hr": 30, "legal": 0}}
    assert privacy.chat_days_for(policy, ["finance"]) == 365
    assert privacy.chat_days_for(policy, ["hr", "finance"]) == 30  # the strictest
    assert privacy.chat_days_for(policy, ["legal"]) == 0           # kept
    assert privacy.chat_days_for(policy, ["legal", "finance"]) == 365
    assert privacy.chat_days_for(policy, []) == 365
    good = {"chat_days": 90, "access_request_days": 0, "audit_days": 0, "department_chat_days": {"hr": 30}}
    assert privacy.validate_policy(good)["department_chat_days"] == {"hr": 30}
    for bad in ({"chat_days": -1}, {"audit_days": 10}, {"department_chat_days": {"nope": 3}},
                {"chat_days": True}, {"department_chat_days": {"hr": 1.5}}):
        with pytest.raises(privacy.PrivacyError):
            privacy.validate_policy(good | bad)


def test_retention_by_department_with_preview_and_report(svc):
    bob, alice, carol = uid(svc, "bob"), uid(svc, "alice"), uid(svc, "carol")
    set_policy(svc, chat_days=365, department_chat_days={"hr": 30})
    old_hr = conversation(svc, bob, 60, rating_by=bob)
    kept_fin = conversation(svc, alice, 60)
    old_fin = conversation(svc, alice, 400, rating_by=alice)
    new = conversation(svc, carol, 0)

    preview = privacy.run_retention(svc, dry_run=True, triggered_by="admin@helix.example")
    assert preview["counts"] | {} == {"conversations": 2, "messages": 4, "feedback": 2, "access_requests": 0,
                                      "audit_rows": 0}
    assert conversation_ids(svc) == {old_hr, kept_fin, old_fin, new}  # a preview deletes nothing

    result = privacy.run_retention(svc, triggered_by="admin@helix.example")
    assert result["counts"]["conversations"] == 2 and count(svc, "feedback") == 0
    assert conversation_ids(svc) == {kept_fin, new}
    assert result["details"]["by_department"]["hr"] == {"conversations": 1, "messages": 2, "days": 30}
    assert result["details"]["by_department"]["finance"]["days"] == 365
    runs = privacy.list_runs(svc.db, "retention")
    assert [r["dry_run"] for r in runs] == [False, True] and runs[0]["counts"]["messages"] == 4
    event = svc.db.list_audit(event_type="retention_run", limit=1)[0]
    assert event["details"]["counts"]["conversations"] == 2
    assert privacy.run_retention(svc)["counts"]["conversations"] == 0  # nothing left to do
    assert not privacy.retention_due(svc.db)  # the scheduled run counts for today


def test_legal_hold_blocks_retention_and_erasure(svc):
    bob = uid(svc, "bob")
    set_policy(svc, chat_days=30)
    old = conversation(svc, bob, 90)
    hold = privacy.place_hold(svc.db, bob, "Litigation: Smith v. Helix", "admin@helix.example")
    with pytest.raises(privacy.PrivacyError, match="already"):
        privacy.place_hold(svc.db, bob, "again", "admin@helix.example")
    result = privacy.run_retention(svc)
    assert result["counts"]["conversations"] == 0 and result["details"]["skipped_for_hold"] == 1
    assert old in conversation_ids(svc)
    admin = {"user_id": uid(svc, "admin"), "email": "admin@helix.example"}
    assert privacy.erase_user(svc, bob, actor=admin, dry_run=True)["status"] == "held"
    with pytest.raises(privacy.LegalHoldActive):
        privacy.erase_user(svc, bob, actor=admin)
    privacy.release_hold(svc.db, hold["id"], "admin@helix.example")
    assert privacy.active_holds(svc.db) == []
    assert privacy.run_retention(svc)["counts"]["conversations"] == 1


def test_closed_access_requests_expire(svc):
    carol, alice = uid(svc, "carol"), uid(svc, "alice")
    set_policy(svc, access_request_days=365)
    denied = svc.db.create_access_request(carol, "finance", 1, "Budget review", 3)
    svc.db.decide_access_request(denied["id"], alice, approve=False, note="no")
    pending = svc.db.create_access_request(carol, "finance", 1, "Budget review again", 3)
    with svc.db.connect() as c:
        c.execute("UPDATE access_requests SET created_at=?, decided_at=? WHERE id IN (?,?)",
                  (time.time() - 800 * DAY, time.time() - 800 * DAY, denied["id"], pending["id"]))
    assert privacy.run_retention(svc)["counts"]["access_requests"] == 1
    with svc.db.connect() as c:
        left = [r[0] for r in c.execute("SELECT id FROM access_requests")]
    assert left == [pending["id"]]  # an open request is never deleted


def test_audit_pruning_keeps_the_chain_verifiable(svc):
    bob = uid(svc, "bob")
    now = time.time()
    for i in range(6):
        svc.db.audit("chat", user_email="carol@helix.example", query=f"old {i}", ts=now - (400 - i) * DAY)
    svc.db.audit("chat", user_id=bob, user_email="bob@helix.example", query="held", ts=now - 300 * DAY)
    svc.db.audit("chat", user_email="carol@helix.example", query="old 7", ts=now - 250 * DAY)
    svc.db.audit("chat", user_email="carol@helix.example", query="recent", ts=now - DAY)
    before = svc.db.verify_audit_chain()["checked"]
    set_policy(svc, audit_days=90)

    hold = privacy.place_hold(svc.db, bob, "Investigation", "admin@helix.example")
    held = privacy.run_retention(svc)
    # stops at the held person's first row: the 6 rows before it go
    assert held["counts"]["audit_rows"] == 6
    check = svc.db.verify_audit_chain()
    assert check["valid"] and check["pruned_rows"] == 6 and check["checked"] == before - 6 + 1
    privacy.release_hold(svc.db, hold["id"], "admin@helix.example")
    assert privacy.run_retention(svc)["counts"]["audit_rows"] == 2
    queries = [r["query"] for r in svc.db.list_audit(event_type="chat", limit=50)]
    assert queries == ["recent"]
    svc.db.audit("chat", query="after pruning")
    assert svc.db.verify_audit_chain()["valid"] and svc.db.verify_audit_chain()["pruned_rows"] == 8

    with svc.db.connect() as c:  # a tampered log is never pruned: that would destroy the evidence
        c.execute("UPDATE audit_log SET query='edited' WHERE query='recent'")
    set_policy(svc, audit_days=30)
    result = privacy.run_retention(svc)
    assert result["status"] == "partial" and "broken" in result["details"]["audit"]["refused"]


def test_erasure(svc, tmp_path):
    carol, alice = uid(svc, "carol"), uid(svc, "alice")
    admin = {"user_id": uid(svc, "admin"), "email": "admin@helix.example"}
    mine = conversation(svc, carol, 1, rating_by=carol, text="Is the Falcon launch delayed?")
    theirs = conversation(svc, alice, 1)
    rated = svc.db.add_message(mine, "assistant", "Another answer.")
    svc.db.upsert_feedback(rated, alice, 1, None)  # odd, but feedback by others on her answers goes too
    svc.db.create_access_request(carol, "finance", 1, "Budget review", 3)
    svc.db.add_identity("https://idp.example", "carol-subject", carol)
    svc.ingestion.ingest("notes.md", b"# Carol notes\n\nThe build pipeline runs nightly at 02:00.",
                         department="engineering", classification="internal", uploaded_by="carol@helix.example")
    svc.db.audit("chat", user_id=carol, user_email="carol@helix.example", query="Is the Falcon launch delayed?",
                 details={"outcome": "not_found"})
    svc.db.audit("login_failed", user_email="CAROL@helix.example")  # no user id: matched by email
    svc.db.audit("access_requested", user_id=alice, user_email="alice@helix.example",
                 details={"requester": "carol@helix.example"})
    svc.db.audit("chat", user_id=alice, user_email="alice@helix.example", query="Q3 budget?")

    export = privacy.export_user(svc.db, carol)
    assert export["account"]["email"] == "carol@helix.example" and export["account"]["departments"] == ["engineering"]
    assert export["conversations"][0]["messages"][0]["content"] == "Is the Falcon launch delayed?"
    assert len(export["audit_log"]) == 2 and export["access_requests"][0]["reason"] == "Budget review"

    preview = privacy.erase_user(svc, carol, actor=admin, dry_run=True)
    assert preview["counts"] == {"conversations": 1, "messages": 3, "feedback": 1, "feedback_on_their_answers": 1,
                                 "access_requests": 1, "sso_links": 1, "account": 1, "names_replaced": 1,
                                 "cached_answers": 0, "audit_rows_masked": 2}
    assert svc.db.get_user(carol) is not None
    with pytest.raises(privacy.PrivacyError, match="your own"):
        privacy.erase_user(svc, admin["user_id"], actor=admin)

    result = privacy.erase_user(svc, carol, actor=admin, reference="DSAR-2026-114")
    assert result["status"] == "ok" and svc.db.get_user(carol) is None
    assert conversation_ids(svc) == {theirs} and count(svc, "feedback") == 0 and count(svc, "access_requests") == 0
    assert count(svc, "user_identities") == 0
    assert svc.db.list_documents()[0]["uploaded_by"] == privacy.ERASED

    # the audit log is untouched and still verifies, but every view masks her
    assert svc.db.verify_audit_chain()["valid"]
    rows = svc.db.list_audit(limit=50)
    masked = [r for r in rows if r.get("erased")]
    assert len(masked) == 3 and all(r["user_email"] == "[erased]" for r in masked if r["event_type"] != "access_requested")
    assert next(r for r in masked if r["event_type"] == "chat")["query"] == "[erased]"
    assert next(r for r in rows if r["event_type"] == "access_requested")["details"]["requester"] == "[erased]"
    assert not any("carol" in str(r).lower() for r in rows if r["event_type"] != "user_erased")
    assert next(r for r in rows if r["query"] == "Q3 budget?")["user_email"] == "alice@helix.example"
    gaps = svc.db.chat_audit_rows(0, exclude_erased=True)
    assert [r["query"] for r in gaps] == ["Q3 budget?"]
    erased_event = svc.db.list_audit(event_type="user_erased", limit=1)[0]
    assert erased_event["details"]["reference"] == "DSAR-2026-114" and "carol" not in str(erased_event)
    report = privacy.list_runs(svc.db, "erasure")[0]
    assert report["subject_id"] == carol and report["counts"]["messages"] == 3


# ------------------------------------------------------------------ API
@pytest.fixture
def api(tmp_path):
    svc = build_services(make_settings(tmp_path), embedder=HashEmbedder())
    with TestClient(create_app(svc.settings, services=svc)) as client:
        tokens = {n: client.post("/api/auth/login", json={"email": f"{n}@helix.example", "password": PASSWORD})
                  .json()["access_token"] for n in ("admin", "bob", "carol", "dave")}
        yield client, svc, tokens


def test_privacy_api(api):
    client, svc, t = api
    h = auth(t["admin"])
    carol = uid(svc, "carol")
    asked = client.post("/api/chat", json={"question": "What is the travel policy?", "allow_web": False},
                        headers=auth(t["carol"]))
    assert asked.status_code == 200

    for path in ("/api/admin/privacy/policy", "/api/admin/privacy/holds", "/api/admin/privacy/runs",
                 f"/api/admin/privacy/users/{carol}/export"):
        assert client.get(path, headers=auth(t["bob"])).status_code == 403, path  # managers aren't enough
    assert client.post(f"/api/admin/privacy/users/{carol}/erase", json={"dry_run": True},
                       headers=auth(t["bob"])).status_code == 403

    policy = client.get("/api/admin/privacy/policy", headers=h).json()
    assert policy["chat_days"] == 365 and policy["updated_by"] is None
    body = {"chat_days": 180, "department_chat_days": {"hr": 30}, "access_request_days": 365, "audit_days": 0}
    for bad in ({"department_chat_days": {"nope": 1}}, {"audit_days": 7}, {"chat_days": -5}):
        assert client.put("/api/admin/privacy/policy", json=body | bad, headers=h).status_code == 422
    saved = client.put("/api/admin/privacy/policy", json=body, headers=h).json()
    assert saved["department_chat_days"] == {"hr": 30} and saved["updated_by"] == "admin@helix.example"

    preview = client.post("/api/admin/privacy/retention/run", json={"dry_run": True}, headers=h).json()
    assert preview["dry_run"] and preview["counts"]["conversations"] == 0

    mine = client.get("/api/privacy/me/export", headers=auth(t["carol"]))
    assert mine.status_code == 200 and "attachment" in mine.headers["content-disposition"]
    assert mine.json()["conversations"][0]["messages"][0]["content"] == "What is the travel policy?"
    assert client.get(f"/api/admin/privacy/users/{carol}/export", headers=h).json()["account"]["name"]

    hold = client.post("/api/admin/privacy/holds", json={"user_id": carol, "reason": "HR investigation"}, headers=h)
    assert hold.status_code == 201
    assert client.post("/api/admin/privacy/holds", json={"user_id": "nobody", "reason": "HR investigation"},
                       headers=h).status_code == 404
    erase = {"confirm_email": "carol@helix.example", "reference": "ticket-9"}
    assert client.post(f"/api/admin/privacy/users/{carol}/erase", json=erase, headers=h).status_code == 409
    assert client.delete(f"/api/admin/privacy/holds/{hold.json()['id']}", headers=h).status_code == 204

    assert client.post(f"/api/admin/privacy/users/{carol}/erase", json={"confirm_email": "wrong@x.y"},
                       headers=h).status_code == 422
    done = client.post(f"/api/admin/privacy/users/{carol}/erase", json=erase, headers=h)
    assert done.status_code == 200 and done.json()["counts"]["conversations"] == 1
    assert client.get("/api/auth/me", headers=auth(t["carol"])).status_code == 401  # signed out at once
    assert client.post(f"/api/admin/privacy/users/{carol}/erase", json=erase, headers=h).status_code == 404
    audit = client.get("/api/admin/audit?limit=200", headers=h).json()
    assert not any("carol@" in str(r) for r in audit)
    assert client.get("/api/admin/audit/verify", headers=h).json()["valid"]
    events = {e["event_type"] for e in audit}
    assert {"retention_policy_changed", "legal_hold_placed", "legal_hold_released", "personal_data_exported",
            "user_erased"} <= events
    assert [r["kind"] for r in client.get("/api/admin/privacy/runs", headers=h).json()] == ["erasure", "retention"]
