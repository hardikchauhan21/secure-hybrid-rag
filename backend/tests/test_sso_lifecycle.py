"""Account lifecycle from the identity provider: back-channel logout (OIDC) and SCIM deprovisioning."""

from __future__ import annotations

import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.security.oidc import BACKCHANNEL_EVENT

from .test_sso import CLIENT_ID, ISSUER, sign_in, sso  # noqa: F401  (sso is a fixture, used by name)

LOGOUT = "/api/auth/oidc/backchannel-logout"


def logout_token(idp, **claims) -> str:
    now = int(time.time())
    body = {"iss": ISSUER, "aud": CLIENT_ID, "iat": now, "exp": now + 120, "jti": uuid.uuid4().hex,
            "events": {BACKCHANNEL_EVENT: {}}} | claims
    return idp.sign({k: v for k, v in body.items() if v is not None})


def session_token(client, idp, **claims) -> str:
    """Sign in through the fake IdP and return the copilot session token."""
    response = sign_in(client, idp, **claims)
    assert response.status_code == 303 and "sso_error" not in response.headers["location"]
    token = client.cookies.get("copilot_session")
    client.cookies.clear()
    return token


def signed_in(client, token) -> bool:
    return client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_logout_for_an_idp_session_ends_only_that_session(sso):
    client, svc, idp = sso()
    laptop = session_token(client, idp, sid="kc-session-laptop")
    phone = session_token(client, idp, sid="kc-session-phone")
    assert signed_in(client, laptop) and signed_in(client, phone)

    r = client.post(LOGOUT, data={"logout_token": logout_token(idp, sub="u-frank", sid="kc-session-laptop")})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert not signed_in(client, laptop)
    assert signed_in(client, phone)  # signed out at the IdP on the laptop only
    event = next(e for e in svc.db.list_audit(limit=20) if e["event_type"] == "sso_backchannel_logout")
    assert event["user_email"] == "frank@helix.example" and event["details"]["ended"] == "session"


def test_logout_for_a_subject_ends_every_session(sso):
    client, _, idp = sso()
    first, second = session_token(client, idp, sid="a"), session_token(client, idp)
    r = client.post(LOGOUT, data={"logout_token": logout_token(idp, sub="u-frank")})
    assert r.status_code == 200
    assert not signed_in(client, first) and not signed_in(client, second)
    assert signed_in(client, session_token(client, idp))  # signing in again works


def test_unknown_subject_is_accepted_without_effect(sso):
    client, _, idp = sso()
    token = session_token(client, idp)
    assert client.post(LOGOUT, data={"logout_token": logout_token(idp, sub="someone-else")}).status_code == 200
    assert signed_in(client, token)


def _other_key_token(idp, **claims):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    return jwt.encode({"iss": ISSUER, "aud": CLIENT_ID, "iat": now, "jti": "x", "sub": "u-frank",
                       "events": {BACKCHANNEL_EVENT: {}}}, other, algorithm="RS256", headers={"kid": idp.kid})


@pytest.mark.parametrize("bad", [
    {"events": None},                                 # an ordinary token, not a logout token
    {"events": {"http://example.com/other": {}}},
    {"nonce": "n-123"},                               # an ID token must never log anyone out
    {"aud": "another-client"},
    {"iss": "https://evil.test/realms/helix"},
    {"sub": None, "sid": None},
    {"iat": int(time.time()) - 3600},                 # too old
    {"exp": int(time.time()) - 600},
    {"jti": None},
])
def test_invalid_logout_tokens_are_refused(sso, bad):
    client, svc, idp = sso()
    token = session_token(client, idp)
    claims = {"sub": "u-frank"} | bad
    r = client.post(LOGOUT, data={"logout_token": logout_token(idp, **claims)})
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"
    assert signed_in(client, token)
    assert any(e["event_type"] == "sso_backchannel_logout_rejected" for e in svc.db.list_audit(limit=10))


def test_forged_and_replayed_logout_tokens_are_refused(sso):
    client, _, idp = sso()
    token = session_token(client, idp)
    assert client.post(LOGOUT, data={"logout_token": _other_key_token(idp)}).status_code == 400
    unsigned = jwt.encode({"iss": ISSUER, "aud": CLIENT_ID, "iat": int(time.time()), "jti": "y", "sub": "u-frank",
                           "events": {BACKCHANNEL_EVENT: {}}}, "", algorithm="none")
    assert client.post(LOGOUT, data={"logout_token": unsigned}).status_code == 400
    assert client.post(LOGOUT, data={"logout_token": "not-a-jwt"}).status_code == 400
    assert client.post(LOGOUT, data={}).status_code == 400
    assert signed_in(client, token)

    good = logout_token(idp, sid="only-once")
    assert client.post(LOGOUT, data={"logout_token": good}).status_code == 200
    assert client.post(LOGOUT, data={"logout_token": good}).status_code == 400  # replay (same jti)


def test_backchannel_logout_needs_sso(make_app_client):
    client, _ = make_app_client()
    assert client.post(LOGOUT, data={"logout_token": "x"}).status_code == 404


# ------------------------------------------------------------------ SCIM
SCIM_TOKEN = "scim-" + "x" * 40
USER = "urn:ietf:params:scim:schemas:core:2.0:User"
PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


@pytest.fixture
def scim(make_app_client):
    client, svc = make_app_client(scim_token=SCIM_TOKEN)
    client.headers["Authorization"] = f"Bearer {SCIM_TOKEN}"
    return client, svc


def password_session(client, email) -> str:
    return client.post("/api/auth/login", json={"email": email, "password": "demo1234"},
                       headers={"Authorization": ""}).json()["access_token"]


def test_scim_okta_lifecycle(scim):
    """Okta: look up by userName, create, deactivate with a PATCH without path, reactivate."""
    client, svc = scim
    found = client.get("/scim/v2/Users", params={"filter": 'userName eq "gina@helix.example"', "startIndex": 1,
                                                 "count": 100})
    assert found.status_code == 200 and found.json()["totalResults"] == 0
    assert found.headers["content-type"].startswith("application/scim+json")
    created = client.post("/scim/v2/Users", json={
        "schemas": [USER], "userName": "Gina@helix.example", "name": {"givenName": "Gina", "familyName": "Ortiz"},
        "emails": [{"primary": True, "value": "gina@helix.example", "type": "work"}], "displayName": "Gina Ortiz",
        "active": True, "externalId": "00u1abcd", "groups": []})
    assert created.status_code == 201, created.text
    gina = created.json()
    assert gina["userName"] == "gina@helix.example" and gina["active"] and gina["externalId"] == "00u1abcd"
    assert created.headers["location"].endswith(f"/scim/v2/Users/{gina['id']}")
    user = svc.db.get_user(gina["id"])
    # lifecycle only: access comes from groups at sign-in, and the account can't use a password
    assert (user["role"], user["departments"], user["clearance"]) == ("employee", [], "public")
    assert client.post("/api/auth/login", json={"email": "gina@helix.example", "password": "!sso"},
                       headers={"Authorization": ""}).status_code == 401
    assert client.post("/scim/v2/Users", json={"schemas": [USER], "userName": "gina@helix.example"}).status_code == 409

    off = client.patch(f"/scim/v2/Users/{gina['id']}", json={
        "schemas": [PATCH], "Operations": [{"op": "replace", "value": {"active": False}}]})
    assert off.status_code == 200 and off.json()["active"] is False
    assert not svc.db.get_user(gina["id"])["is_active"]
    on = client.patch(f"/scim/v2/Users/{gina['id']}", json={
        "schemas": [PATCH], "Operations": [{"op": "replace", "value": {"active": True}}]})
    assert on.json()["active"] is True
    events = [e["event_type"] for e in svc.db.list_audit(limit=20)]
    assert {"scim_user_provisioned", "scim_user_deactivated", "scim_user_reactivated"} <= set(events)


def test_scim_entra_deactivation_ends_sessions_at_once(scim):
    """Entra ID: filter by userName, link the existing account, then {"op": "Replace", "path": "active",
    "value": "False"}. The person's open session stops working on the next request."""
    client, svc = scim
    session = password_session(client, "carol@helix.example")
    me = {"Authorization": f"Bearer {session}"}
    assert client.get("/api/auth/me", headers=me).status_code == 200
    # an existing account isn't visible to the IdP until it is provisioned (linked)
    assert client.get("/scim/v2/Users", params={"filter": 'userName eq "carol@helix.example"'}).json()[
        "totalResults"] == 0
    linked = client.post("/scim/v2/Users", json={"schemas": [USER], "userName": "carol@helix.example",
                                                 "active": True, "externalId": "e5f1-entra",
                                                 "name": {"formatted": "Carol Engineer"}})
    assert linked.status_code == 201
    carol = linked.json()["id"]
    assert svc.db.get_user(carol)["role"] == "employee" and svc.db.get_user(carol)["departments"] == ["engineering"]
    assert client.get("/scim/v2/Users", params={"filter": 'externalId eq "e5f1-entra"'}).json()["totalResults"] == 1

    r = client.patch(f"/scim/v2/Users/{carol}", json={"schemas": [PATCH], "Operations": [
        {"op": "Replace", "path": "active", "value": "False"},
        {"op": "Replace", "path": "name.familyName", "value": "Engineer-Smith"},
        {"op": "Add", "path": "title", "value": "SRE"}]})
    assert r.status_code == 200, r.text
    assert r.json()["active"] is False and r.json()["name"]["formatted"] == "Carol Engineer-Smith"
    assert client.get("/api/auth/me", headers=me).status_code == 401  # signed out at once
    assert client.post("/api/auth/login", json={"email": "carol@helix.example", "password": "demo1234"},
                       headers={"Authorization": ""}).status_code in (401, 403)

    # DELETE deprovisions: disabled, and no longer the IdP's to see or reactivate; the data stays
    assert client.delete(f"/scim/v2/Users/{carol}").status_code == 204
    assert client.get(f"/scim/v2/Users/{carol}").status_code == 404
    assert svc.db.get_user(carol) is not None and not svc.db.get_user(carol)["is_active"]


def test_scim_only_reaches_accounts_it_provisioned(scim):
    client, svc = scim
    alice = svc.db.get_user_by_email("alice@helix.example")["id"]
    for method, body in (("get", None), ("put", {"active": False}), ("delete", None),
                         ("patch", {"Operations": [{"op": "replace", "path": "active", "value": False}]})):
        r = client.request(method.upper(), f"/scim/v2/Users/{alice}", json=body)
        assert r.status_code == 404, method
        assert r.json()["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:Error"]
    assert svc.db.get_user(alice)["is_active"]
    listed = client.get("/scim/v2/Users").json()
    assert listed["totalResults"] == 0  # local accounts are invisible
    # the break-glass admin can't be taken over
    r = client.post("/scim/v2/Users", json={"schemas": [USER], "userName": "admin@helix.example"})
    assert r.status_code == 409 and "SCIM_MANAGE_ADMINS" in r.json()["detail"]


def test_scim_rejects_bad_tokens_and_input(scim, make_app_client):
    client, svc = scim
    for auth in ("", "Bearer wrong-token", f"Basic {SCIM_TOKEN}", f"Bearer {SCIM_TOKEN}x"):
        r = client.get("/scim/v2/Users", headers={"Authorization": auth})
        assert r.status_code == 401, auth
    assert any(e["event_type"] == "scim_auth_failed" for e in svc.db.list_audit(limit=10))
    bad = [
        ("get", "/scim/v2/Users?filter=" + 'name.givenName sw "A"', None, 400),
        ("get", "/scim/v2/Users?filter=userName eq unquoted", None, 400),
        ("get", "/scim/v2/Users?count=abc", None, 400),
        ("post", "/scim/v2/Users", {"schemas": [USER], "userName": "not-an-email"}, 400),
        ("post", "/scim/v2/Users", {"schemas": [USER], "userName": "x@helix.example", "active": "maybe"}, 400),
    ]
    for method, path, body, code in bad:
        assert client.request(method.upper(), path, json=body).status_code == code, path
    assert client.post("/scim/v2/Users", content=b"{not json", headers={"Content-Type": "application/scim+json"}
                       ).status_code == 400
    assert client.post("/scim/v2/Users", content=b"x" * 70000).status_code == 413
    created = client.post("/scim/v2/Users", json={"schemas": [USER], "userName": "hal@helix.example"}).json()
    r = client.patch(f"/scim/v2/Users/{created['id']}", json={"Operations": [{"op": "remove", "path": "active"}]})
    assert r.status_code == 400
    r = client.patch(f"/scim/v2/Users/{created['id']}", json={"Operations": [
        {"op": "replace", "path": "userName", "value": "alice@helix.example"}]})
    assert r.status_code == 409  # never take another account's email
    assert client.get("/scim/v2/ServiceProviderConfig").json()["patch"]["supported"] is True

    off, _ = make_app_client()  # SCIM_TOKEN unset: the endpoints don't exist
    assert off.get("/scim/v2/Users", headers={"Authorization": f"Bearer {SCIM_TOKEN}"}).status_code == 404


def test_scim_domain_restriction_and_sso_sign_in_after_provisioning(sso):
    client, svc, idp = sso(scim_token=SCIM_TOKEN, oidc_allowed_email_domains=["helix.example"],
                           oidc_link_by_email=True)
    h = {"Authorization": f"Bearer {SCIM_TOKEN}"}
    assert client.post("/scim/v2/Users", json={"schemas": [USER], "userName": "eve@evil.test"},
                       headers=h).status_code == 400
    made = client.post("/scim/v2/Users", json={"schemas": [USER], "userName": "frank@helix.example"},
                       headers=h).json()
    # provisioned first, then signs in: SSO links on the verified email and applies the group mapping
    token = session_token(client, idp)
    assert signed_in(client, token)
    assert svc.db.get_user(made["id"])["departments"] == ["engineering"]
    client.patch(f"/scim/v2/Users/{made['id']}", headers=h,
                 json={"Operations": [{"op": "replace", "path": "active", "value": False}]})
    assert not signed_in(client, token)
    r = sign_in(client, idp)
    assert "sso_error=disabled" in r.headers["location"]  # and can't sign in again
