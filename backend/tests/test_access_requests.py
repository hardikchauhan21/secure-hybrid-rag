"""Temporary access: request, approve, use, revoke, expire. Grants must reach the DB filter and the chunk check."""

import pytest
from fastapi.testclient import TestClient

from app.api import routes_access
from app.main import create_app
from app.retrieval.embeddings import HashEmbedder
from app.security.rbac import Classification, Principal, Role, can_approve, can_manage, can_read, retrieval_scope
from app.services import build_services
from scripts.ingest_corpus import ingest_manifest

from .conftest import PASSWORD, auth, make_settings

REVENUE = "What was total revenue in Q3 2026?"
FIGURE = "48.2"


@pytest.fixture(scope="module")
def env(tmp_path_factory, corpus_dir):
    """An app of its own: grants change what the demo users can read, which other modules rely on."""
    svc = build_services(make_settings(tmp_path_factory.mktemp("access")), embedder=HashEmbedder())
    ingest_manifest(svc, corpus_dir)
    with TestClient(create_app(svc.settings, services=svc)) as client:
        tokens = {}
        for name in ("admin", "alice", "bob", "carol", "dave", "erin"):
            r = client.post("/api/auth/login", json={"email": f"{name}@helix.example", "password": PASSWORD})
            tokens[name] = r.json()["access_token"]
        yield client, svc, tokens


def ask(client, token, question=REVENUE) -> dict:
    r = client.post("/api/chat", json={"question": question}, headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()


def request_access(client, token, department="finance", classification="confidential", **extra):
    body = {"department": department, "classification": classification,
            "reason": "Preparing the quarterly engineering budget review", **extra}
    return client.post("/api/access/requests", json=body, headers=auth(token))


def act(client, token, rid, action, **body):
    return client.post(f"/api/access/requests/{rid}/{action}", json=body, headers=auth(token))


def person(role="employee", departments=("engineering",), clearance="internal", grants=()):
    return Principal(user_id="u", email="u@x", name="U", role=Role(role), departments=frozenset(departments),
                     clearance=Classification.parse(clearance),
                     grants=frozenset((d, Classification.parse(lvl)) for d, lvl in grants))


# ------------------------------------------------------------------ the policy
def test_a_grant_opens_one_department_up_to_one_level():
    carol = person(grants=[("finance", "confidential")])
    assert can_read(carol, "finance", "confidential") and can_read(carol, "finance", "public")
    assert not can_read(carol, "finance", "restricted")
    assert not can_read(carol, "hr", "internal")  # nothing else
    assert not can_read(carol, "engineering", "confidential")  # her own clearance is unchanged
    assert retrieval_scope(carol) == {"departments": ["company", "engineering"], "max_level": 1,
                                      "grants": [("finance", 2)]}
    # a grant that opens nothing new adds nothing to the filter
    assert retrieval_scope(person(grants=[("engineering", "public")]))["grants"] == []
    # grants never give the right to upload or delete
    assert not can_manage(person("manager", ["finance"], "confidential", [("hr", "internal")]), "hr", "internal")


def test_who_can_grant_what():
    alice = person("manager", ["finance"], "confidential")
    assert can_approve(alice, "finance", "confidential")
    assert not can_approve(alice, "hr", "internal")  # not her department
    assert not can_approve(person("manager", ["finance"], "internal"), "finance", "confidential")  # above her own
    assert not can_approve(person("manager", ["sales"], "confidential", [("finance", "internal")]),
                           "finance", "internal")  # a grant doesn't make you an approver
    assert not can_approve(person("employee", ["finance"], "confidential"), "finance", "internal")
    admin = person("admin", ["company"], "restricted")
    assert can_approve(admin, "legal", "confidential")
    assert not can_approve(admin, "hr", "restricted")  # restricted is never granted
    assert not can_approve(admin, "company", "internal")


def test_the_database_filter_applies_the_grant_level(env):
    _, svc, _ = env
    search = svc.store.hybrid_search
    no_grant = search(REVENUE, ["company", "engineering"], 1, limit=10, candidates=40)
    assert not [h for h in no_grant if h.department == "finance"]
    internal = search(REVENUE, ["company", "engineering"], 1, limit=10, candidates=40, grants=[("finance", 1)])
    assert all(h.classification_level <= 1 for h in internal if h.department == "finance")
    confidential = search(REVENUE, ["company", "engineering"], 1, limit=10, candidates=40, grants=[("finance", 2)])
    finance = [h for h in confidential if h.department == "finance"]
    assert finance and any(FIGURE in h.text for h in finance)
    # the base clause still holds for everything else: no engineering chunk above internal
    assert all(h.classification_level <= 1 for h in confidential if h.department != "finance")


# ------------------------------------------------------------------ the flow
def test_request_approve_use_and_revoke(env):
    client, svc, t = env
    before = ask(client, t["carol"])
    assert FIGURE not in before["answer"]

    r = request_access(client, t["carol"], days=3)
    assert r.status_code == 201, r.text
    req = r.json()
    assert (req["status"], req["department"], req["classification"], req["days"]) == ("pending", "finance",
                                                                                      "confidential", 3)

    # who sees it: alice (finance manager) and the admin; not bob (hr manager), not employees
    assert any(i["id"] == req["id"] and i["can_decide"]
               for i in client.get("/api/access/review", headers=auth(t["alice"])).json()["items"])
    assert any(i["id"] == req["id"] for i in client.get("/api/access/review", headers=auth(t["admin"])).json()["items"])
    assert all(i["id"] != req["id"] for i in client.get("/api/access/review", headers=auth(t["bob"])).json()["items"])
    assert client.get("/api/access/review", headers=auth(t["dave"])).status_code == 403
    assert act(client, t["bob"], req["id"], "approve").status_code == 403
    assert act(client, t["dave"], req["id"], "approve").status_code == 403
    assert act(client, t["carol"], req["id"], "approve").status_code == 403  # not her own
    assert client.get("/api/access", headers=auth(t["alice"])).json()["pending_reviews"] >= 1

    assert act(client, t["alice"], req["id"], "approve", classification="restricted").status_code == 422
    ok = act(client, t["alice"], req["id"], "approve", note="for the budget review")
    assert ok.status_code == 200, ok.text
    grant = ok.json()
    assert grant["status"] == "approved" and grant["granted_classification"] == "confidential"
    assert grant["decided_by"] == "alice@helix.example"
    assert 2.9 * 86400 < grant["expires_at"] - grant["decided_at"] < 3.1 * 86400
    assert act(client, t["admin"], req["id"], "approve").status_code == 409  # decided once

    # the same session token now reads finance: no new sign-in needed
    after = ask(client, t["carol"])
    assert FIGURE in after["answer"], after["answer"]
    granted = [c for c in after["citations"] if c.get("via_grant")]
    assert granted and all(c["department"] == "finance" for c in granted)
    chat = svc.db.list_audit(event_type="chat", limit=1)[0]
    assert chat["user_email"] == "carol@helix.example" and chat["details"]["via_grant"]
    me = client.get("/api/auth/me", headers=auth(t["carol"])).json()
    assert me["grants"] == [{"department": "finance", "classification": "confidential"}]
    docs = client.get("/api/documents", headers=auth(t["carol"])).json()
    assert any(d["department"] == "finance" for d in docs)
    overview = client.get("/api/access", headers=auth(t["carol"])).json()
    assert [g["id"] for g in overview["grants"]] == [req["id"]]
    assert overview["grants"][0]["can_revoke"]
    # an answer without grant-only sources has no flag
    assert not any(c.get("via_grant") for c in ask(client, t["carol"], "How do I roll back a failed deployment?")
                   ["citations"])

    decided = client.get("/api/access/review", params={"status": "decided"}, headers=auth(t["alice"])).json()
    assert any(i["id"] == req["id"] and i["can_revoke"] for i in decided["items"])
    assert client.get("/api/access/review", params={"status": "bogus"}, headers=auth(t["alice"])).status_code == 422
    revoked = act(client, t["alice"], req["id"], "revoke", note="review done")
    assert revoked.status_code == 200 and revoked.json()["status"] == "revoked"
    assert FIGURE not in ask(client, t["carol"])["answer"]  # at once
    # a follow-up in the conversation where she got the figure: that answer is no longer context for the model
    seen = []
    original = svc.agent.invoke

    def spy(*args, **kwargs):
        seen.append(kwargs.get("history"))
        return original(*args, **kwargs)

    svc.agent.invoke = spy
    try:
        follow = client.post("/api/chat", json={"question": "and how does that compare to Q2?",
                                                "conversation_id": after["conversation_id"]}, headers=auth(t["carol"]))
    finally:
        svc.agent.invoke = original
    assert follow.status_code == 200 and FIGURE not in follow.json()["answer"]
    assert seen and seen[0] is not None and not any(FIGURE in h["content"] for h in seen[0])
    assert act(client, t["alice"], req["id"], "revoke").status_code == 409

    events = {e["event_type"]: e for e in svc.db.list_audit(limit=200)}
    for name in ("access_requested", "access_approved", "access_revoked"):
        assert events[name]["details"]["request_id"] == req["id"], name
    assert events["access_approved"]["user_email"] == "alice@helix.example"


def test_grants_expire_on_time(env):
    client, svc, t = env
    rid = request_access(client, t["dave"], department="finance", classification="internal").json()["id"]
    assert act(client, t["admin"], rid, "approve", days=1).status_code == 200
    assert ("finance", 1) in svc.db.active_grants(svc.db.get_user_by_email("dave@helix.example")["id"])
    with svc.db.connect() as c:  # a day later
        c.execute("UPDATE access_requests SET expires_at = expires_at - 86401 WHERE id = ?", (rid,))
    me = client.get("/api/auth/me", headers=auth(t["dave"])).json()
    assert me["grants"] == []  # stops working at expires_at, before any clean-up runs
    overview = client.get("/api/access", headers=auth(t["dave"])).json()
    assert next(r for r in overview["requests"] if r["id"] == rid)["status"] == "expired"
    audit = svc.db.list_audit(event_type="access_expired", limit=5)
    assert any(e["details"]["request_id"] == rid for e in audit)
    assert act(client, t["dave"], rid, "revoke").status_code == 409


def test_an_approver_can_grant_less_or_deny(env):
    client, _, t = env
    rid = request_access(client, t["erin"], department="hr", classification="confidential").json()["id"]
    assert act(client, t["bob"], rid, "approve", classification="internal", days=2).json()[
        "granted_classification"] == "internal"
    me = client.get("/api/auth/me", headers=auth(t["erin"])).json()
    assert me["grants"] == [{"department": "hr", "classification": "internal"}]
    assert act(client, t["erin"], rid, "revoke").json()["status"] == "revoked"  # the holder can end it early

    rid = request_access(client, t["erin"], department="sales").json()["id"]
    denied = act(client, t["admin"], rid, "deny", note="ask your manager first")
    assert denied.json()["status"] == "denied" and denied.json()["decision_note"] == "ask your manager first"
    assert act(client, t["admin"], rid, "approve").status_code == 409
    assert client.get("/api/auth/me", headers=auth(t["erin"])).json()["grants"] == []


def test_request_validation(env, monkeypatch):
    client, _, t = env
    assert request_access(client, t["carol"], department="company").status_code == 422
    assert request_access(client, t["carol"], department="marketing").status_code == 422
    assert request_access(client, t["carol"], classification="restricted").status_code == 422
    assert request_access(client, t["carol"], department="engineering",
                          classification="internal").status_code == 409  # she already can
    assert request_access(client, t["admin"], department="legal").status_code == 409
    assert request_access(client, t["carol"], days=31).status_code == 422
    assert request_access(client, t["carol"], reason="need it").status_code == 422
    assert request_access(client, t["carol"], extra="x").status_code == 422

    first = request_access(client, t["carol"], department="legal")
    assert first.status_code == 201
    assert request_access(client, t["carol"], department="legal").status_code == 409  # one open request
    assert act(client, t["dave"], first.json()["id"], "cancel").status_code == 404  # only her own
    assert act(client, t["carol"], first.json()["id"], "cancel").json()["status"] == "cancelled"
    assert act(client, t["admin"], first.json()["id"], "approve").status_code == 409
    assert request_access(client, t["carol"], department="legal").status_code == 201  # may ask again

    monkeypatch.setattr(routes_access, "MAX_PENDING_PER_USER", 1)
    assert request_access(client, t["carol"], department="sales").status_code == 429


def test_the_reason_is_redacted_for_approvers(env):
    client, _, t = env
    r = request_access(client, t["dave"], department="legal",
                       reason="Contract question, call me on 555-867-5309, SSN 123-45-6789")
    assert r.status_code == 201
    assert "123-45-6789" not in r.json()["reason"] and "Contract question" in r.json()["reason"]


def test_what_a_user_may_ask_for(env):
    client, _, t = env
    carol = client.get("/api/access", headers=auth(t["carol"])).json()
    options = {o["department"]: o["classifications"] for o in carol["requestable"]}
    assert options["finance"] == ["public", "internal", "confidential"]
    assert options["engineering"] == ["confidential"]  # she reads engineering up to internal
    assert "company" not in options and not carol["can_review"]
    assert client.get("/api/access", headers=auth(t["admin"])).json()["requestable"] == []


def test_access_requests_can_be_turned_off(make_app_client):
    client, _ = make_app_client(access_requests=False)
    token = client.post("/api/auth/login", json={"email": "carol@helix.example", "password": PASSWORD}).json()
    assert client.get("/api/access", headers=auth(token["access_token"])).status_code == 404


def test_requests_need_the_csrf_token_in_a_browser_session(env):
    client, _, _ = env
    r = client.post("/api/auth/login", json={"email": "carol@helix.example", "password": PASSWORD,
                                             "session": "cookie"})
    assert r.status_code == 200
    try:
        body = {"department": "sales", "reason": "Need the pipeline numbers for planning"}
        assert client.post("/api/access/requests", json=body).status_code == 403
        ok = client.post("/api/access/requests", json=body, headers={"X-CSRF-Token": r.json()["csrf_token"]})
        assert ok.status_code in (201, 409, 429)
    finally:
        client.cookies.clear()
