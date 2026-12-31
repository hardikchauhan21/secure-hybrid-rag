"""Browser sessions: httpOnly cookie + CSRF token bound to the session."""

from __future__ import annotations

PASSWORD = "demo1234"


def _cookie_login(client, user="carol"):
    r = client.post("/api/auth/login", json={"email": f"{user}@helix.example", "password": PASSWORD,
                                             "session": "cookie"})
    assert r.status_code == 200, r.text
    return r


def test_cookie_login_never_exposes_token_to_javascript(make_app_client):
    client, _ = make_app_client()
    r = _cookie_login(client)
    body = r.json()
    assert body["access_token"] is None and body["csrf_token"]
    set_cookie = r.headers["set-cookie"].lower()
    assert "httponly" in set_cookie and "samesite=strict" in set_cookie and "path=/" in set_cookie
    assert r.headers["cache-control"] == "no-store"


def test_cookie_session_reads_work_without_csrf(make_app_client):
    client, _ = make_app_client()
    _cookie_login(client)
    assert client.get("/api/auth/me").json()["email"] == "carol@helix.example"
    assert client.get("/api/conversations").status_code == 200


def test_state_change_requires_matching_csrf_token(make_app_client):
    client, svc = make_app_client()
    csrf = _cookie_login(client).json()["csrf_token"]
    q = {"question": "How many PTO days do new employees get?"}
    assert client.post("/api/chat", json=q).status_code == 403  # no header
    assert client.post("/api/chat", json=q, headers={"X-CSRF-Token": "0" * 64}).status_code == 403
    r = client.post("/api/chat", json=q, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200
    assert any(e["event_type"] == "csrf_rejected" for e in svc.db.list_audit(limit=50))


def test_csrf_token_is_bound_to_the_session(make_app_client):
    client, _ = make_app_client()
    carol_csrf = _cookie_login(client, "carol").json()["csrf_token"]
    _cookie_login(client, "dave")  # new session cookie replaces carol's
    r = client.post("/api/chat", json={"question": "hi"}, headers={"X-CSRF-Token": carol_csrf})
    assert r.status_code == 403


def test_session_restore_and_logout_clears_cookie(make_app_client):
    client, _ = make_app_client()
    csrf = _cookie_login(client).json()["csrf_token"]
    restored = client.get("/api/auth/session").json()
    assert restored["authenticated"] and restored["csrf_token"] == csrf
    assert restored["user"]["email"] == "carol@helix.example"
    assert client.post("/api/auth/logout").status_code == 403  # logout is state-changing too
    r = client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200 and "copilot_session=" in r.headers["set-cookie"]
    assert r.json() == {"logout_url": None}
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/auth/session").json() == {"authenticated": False, "user": None, "csrf_token": None}


def test_bearer_clients_unaffected(make_app_client):
    client, _ = make_app_client()
    token = client.post("/api/auth/login", json={"email": "carol@helix.example", "password": PASSWORD}).json()
    assert token["access_token"] and token["csrf_token"] is None
    client.cookies.clear()
    r = client.post("/api/chat", json={"question": "hi"}, headers={"Authorization": f"Bearer {token['access_token']}"})
    assert r.status_code == 200


def test_secure_cookie_uses_host_prefix(make_app_client):
    client, _ = make_app_client(cookie_secure=True)
    r = client.post("/api/auth/login", json={"email": "carol@helix.example", "password": PASSWORD,
                                             "session": "cookie"})
    sc = r.headers["set-cookie"]
    assert sc.startswith("__Host-copilot_session=") and "secure" in sc.lower()
