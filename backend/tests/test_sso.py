"""Single sign-on (OpenID Connect) against a fake identity provider with real RSA / EC keys.

The fake IdP enforces what a real one does (PKCE, single-use codes, client authentication), and the
tests tamper with every part of the flow that an attacker controls.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import parse_qsl, unquote, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from app.config import GroupGrant
from app.security.oidc import TransactionCodec, extract_groups, resolve_access

ISSUER = "https://idp.test/realms/helix"
CLIENT_ID = "helix-copilot"
SECRET = "s3cret:with/odd chars&more"  # exercises RFC 6749 form-encoding of Basic credentials
REDIRECT = "https://copilot.test/api/auth/oidc/callback"
ENDPOINTS = "https://idp.test/realms/helix/protocol/openid-connect"
MAPPING = {
    "everyone": {},
    "finance": {"departments": ["finance"]},
    "engineering": {"departments": ["engineering"]},
    "managers": {"role": "manager"},
    "clearance-confidential": {"clearance": "confidential"},
    "copilot-admins": {"role": "admin", "clearance": "restricted"},
}


class FakeIdP:
    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid, self.alg = "k1", "RS256"
        self.codes: dict[str, dict] = {}
        self.discovery_overrides: dict = {}
        self.userinfo_claims: dict | None = None
        self.forge = None  # claims -> ID token string, to send a tampered token
        self.calls: list[str] = []

    def public_jwk(self) -> dict:
        algorithm = RSAAlgorithm if self.alg.startswith(("RS", "PS")) else ECAlgorithm
        jwk = json.loads(algorithm.to_jwk(self.key.public_key()))
        return jwk | {"kid": self.kid, "use": "sig", "alg": self.alg}

    def rotate(self, alg="RS256"):
        self.alg = alg
        self.key = (rsa.generate_private_key(public_exponent=65537, key_size=2048) if alg == "RS256"
                    else ec.generate_private_key(ec.SECP256R1()))
        self.kid = secrets.token_hex(4)

    def authorize(self, query: dict, *, sub="u-frank", email="frank@helix.example", groups=("engineering",),
                  **claims) -> str:
        """The user signs in at the IdP. Checks the request like a real IdP, returns the code."""
        assert query["response_type"] == "code" and query["client_id"] == CLIENT_ID
        assert query["redirect_uri"] == REDIRECT and "openid" in query["scope"].split()
        assert query["code_challenge_method"] == "S256" and len(query["code_challenge"]) == 43
        now = int(time.time())
        token_claims = {"iss": ISSUER, "aud": CLIENT_ID, "azp": CLIENT_ID, "sub": sub, "iat": now, "exp": now + 300,
                        "nonce": query["nonce"], "email": email, "email_verified": True, "name": "Frank Example",
                        "groups": list(groups) if groups is not None else None} | claims
        code = secrets.token_urlsafe(16)
        self.codes[code] = {"claims": {k: v for k, v in token_claims.items() if v is not None},
                            "challenge": query["code_challenge"]}
        return code

    def sign(self, claims: dict) -> str:
        return jwt.encode(claims, self.key, algorithm=self.alg, headers={"kid": self.kid})

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(path.rsplit("/", 1)[-1])
        if path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json={
                "issuer": ISSUER, "authorization_endpoint": f"{ENDPOINTS}/auth", "token_endpoint": f"{ENDPOINTS}/token",
                "jwks_uri": f"{ENDPOINTS}/certs", "userinfo_endpoint": f"{ENDPOINTS}/userinfo",
                "end_session_endpoint": f"{ENDPOINTS}/logout",
                "id_token_signing_alg_values_supported": ["RS256", "ES256"],
                "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
            } | self.discovery_overrides)
        if path.endswith("/certs"):
            return httpx.Response(200, json={"keys": [self.public_jwk(), {"kty": "RSA", "use": "enc", "kid": "e1",
                                                                          "n": "AQAB", "e": "AQAB"}]})
        if path.endswith("/token"):
            form = dict(parse_qsl(request.content.decode()))
            user, _, password = base64.b64decode(request.headers["authorization"].split()[1]).decode().partition(":")
            if (unquote(user), unquote(password)) != (CLIENT_ID, SECRET):
                return httpx.Response(401, json={"error": "invalid_client"})
            grant = self.codes.pop(form.get("code", ""), None)  # single use
            if grant is None or form.get("redirect_uri") != REDIRECT:
                return httpx.Response(400, json={"error": "invalid_grant"})
            challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=")
            if challenge.decode() != grant["challenge"]:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "PKCE"})
            claims = grant["claims"]
            id_token = self.forge(claims) if self.forge else self.sign(claims)
            return httpx.Response(200, json={"access_token": f"at-{claims.get('sub')}", "token_type": "Bearer",
                                             "id_token": id_token, "expires_in": 300})
        if path.endswith("/userinfo"):
            sub = request.headers.get("authorization", "").removeprefix("Bearer at-")
            return httpx.Response(200, json={"sub": sub} | (self.userinfo_claims or {}))
        return httpx.Response(404)


@pytest.fixture
def sso(make_app_client):
    made = []

    def _make(**overrides):
        idp = FakeIdP()
        settings = dict(oidc_issuer=ISSUER, oidc_client_id=CLIENT_ID, oidc_client_secret=SECRET,
                        oidc_redirect_uri=REDIRECT, oidc_group_mapping=MAPPING, oidc_provider_name="Helix IdP")
        client, svc = make_app_client(**(settings | overrides))
        if svc.sso is not None:
            svc.sso.client.http = httpx.Client(transport=httpx.MockTransport(idp.handler))
        made.append(svc)
        return client, svc, idp

    yield _make
    # every refusal must come from a check, never from a crash that happens to look like one
    crashes = [e["details"]["reason"] for svc in made for e in failures(svc) if "internal error" in
               e["details"]["reason"]]
    assert not crashes, crashes


def start(client) -> dict:
    r = client.get("/api/auth/oidc/login", follow_redirects=False)
    assert r.status_code == 302, r.text
    assert r.headers["location"].startswith(f"{ENDPOINTS}/auth?")
    return dict(parse_qsl(urlparse(r.headers["location"]).query))


def sign_in(client, idp, *, extra_params: dict | None = None, **claims):
    query = start(client)
    code = idp.authorize(query, **claims)
    params = {"code": code, "state": query["state"]} | (extra_params or {})
    return client.get("/api/auth/oidc/callback", params=params, follow_redirects=False)


def error_of(response) -> str | None:
    assert response.status_code == 303, response.text
    return dict(parse_qsl(urlparse(response.headers["location"]).query)).get("sso_error")


def session_user(client) -> dict | None:
    return client.get("/api/auth/session").json()["user"]


def failures(svc) -> list[dict]:
    return [e for e in svc.db.list_audit(limit=100) if e["event_type"] == "sso_login_failed"]


# ------------------------------------------------------------------ the flow
def test_login_redirect_carries_pkce_state_and_nonce_and_a_lax_cookie(sso):
    client, _, _ = sso()
    first = client.get("/api/auth/oidc/login", follow_redirects=False)
    q1 = dict(parse_qsl(urlparse(first.headers["location"]).query))
    q2 = start(client)
    assert q1["code_challenge_method"] == "S256" and q1["scope"] == "openid email profile"
    assert len({q1["state"], q2["state"], q1["nonce"], q2["nonce"]}) == 4  # fresh per sign-in
    cookie = first.headers["set-cookie"].lower()
    assert "copilot_sso=" in cookie and "httponly" in cookie and "samesite=lax" in cookie and "max-age=600" in cookie
    assert first.headers["cache-control"] == "no-store"


def test_first_sign_in_creates_the_account_from_group_mapping(sso):
    client, svc, idp = sso()
    r = sign_in(client, idp, groups=["engineering", "clearance-confidential", "unrelated-group"])
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookies = r.headers.get_list("set-cookie")
    session = next(c.lower() for c in cookies if c.startswith("copilot_session="))
    assert "httponly" in session and "samesite=strict" in session and "path=/" in session
    assert any(c.startswith("copilot_sso=") and "max-age=0" in c.lower() for c in cookies)  # transaction used up
    user = session_user(client)
    assert (user["email"], user["name"], user["role"]) == ("frank@helix.example", "Frank Example", "employee")
    assert user["departments"] == ["engineering"] and user["clearance"] == "confidential"
    login = next(e for e in svc.db.list_audit(limit=20) if e["event_type"] == "sso_login")
    assert login["details"]["account"] == "created"
    assert login["details"]["groups"] == ["clearance-confidential", "engineering"]  # only mapped groups kept
    # an account made by SSO has no password: not even the marker string works
    r = client.post("/api/auth/login", json={"email": "frank@helix.example", "password": "!sso"})
    assert r.status_code == 401
    # the session is a normal one: chat works with the CSRF token
    csrf = client.get("/api/auth/session").json()["csrf_token"]
    assert client.post("/api/chat", json={"question": "hi"}, headers={"X-CSRF-Token": csrf}).status_code == 200


def test_each_sign_in_resyncs_access_and_removal_revokes_it(sso):
    client, svc, idp = sso()
    assert error_of(sign_in(client, idp, groups=["finance", "managers", "clearance-confidential"])) is None
    assert (session_user(client)["role"], session_user(client)["departments"]) == ("manager", ["finance"])
    other_device = client.cookies.get("copilot_session")
    # moved to engineering at the IdP: the next sign-in applies it, and other sessions see it at once
    assert error_of(sign_in(client, idp, groups=["engineering"])) is None
    user = session_user(client)
    assert (user["role"], user["departments"], user["clearance"]) == ("employee", ["engineering"], "internal")
    changed = next(e for e in svc.db.list_audit(limit=20) if e["event_type"] == "sso_access_changed")
    assert changed["details"]["before"]["departments"] == ["finance"]
    assert changed["details"]["after"]["departments"] == ["engineering"]
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {other_device}"}).json()
    assert me["departments"] == ["engineering"]
    # removed from every mapped group: refused, every session ended, access removed
    assert error_of(sign_in(client, idp, groups=["contractors"])) == "no_access"
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {other_device}"}).status_code == 401
    stored = svc.db.get_user_by_email("frank@helix.example")
    assert (stored["departments"], stored["clearance"]) == ([], "public")


def test_no_mapped_group_means_no_account(sso):
    client, svc, idp = sso()
    r = sign_in(client, idp, groups=["contractors", "/finance"])  # exact names only: "/finance" is not "finance"
    assert error_of(r) == "no_access" and session_user(client) is None
    assert svc.db.get_user_by_email("frank@helix.example") is None
    assert "contractors" in failures(svc)[0]["details"]["reason"]


def test_groups_from_userinfo_when_the_id_token_has_none(sso):
    client, _, idp = sso()
    idp.userinfo_claims = {"groups": ["finance"]}
    assert error_of(sign_in(client, idp, groups=None)) is None
    assert session_user(client)["departments"] == ["finance"]


def test_userinfo_about_another_subject_is_rejected(sso):
    client, svc, idp = sso()
    idp.userinfo_claims = {"sub": "someone-else", "groups": ["copilot-admins"]}
    assert error_of(sign_in(client, idp, groups=None)) == "failed"
    assert "another subject" in failures(svc)[0]["details"]["reason"]


def test_custom_groups_claim_path(sso):
    client, _, idp = sso(oidc_groups_claim="realm_access.roles")
    r = sign_in(client, idp, groups=None, realm_access={"roles": ["finance", "managers"]})
    assert error_of(r) is None and session_user(client)["role"] == "manager"


# --------------------------------------------------------------- tampering
def _hs256_with_public_key(claims: dict, public_pem: bytes) -> str:
    """The RS256 -> HS256 key-confusion attack: an HMAC "signed" with the IdP's public key."""
    def seg(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=")
    signing_input = seg({"alg": "HS256", "typ": "JWT", "kid": "k1"}) + b"." + seg(claims)
    sig = base64.urlsafe_b64encode(hmac.new(public_pem, signing_input, hashlib.sha256).digest()).rstrip(b"=")
    return (signing_input + b"." + sig).decode()


ATTACKER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
FORGERIES = {
    "alg none": lambda idp, c: jwt.encode(c, None, algorithm="none"),
    "hs256 with public key": lambda idp, c: _hs256_with_public_key(c, idp.key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)),
    "attacker key, same kid": lambda idp, c: jwt.encode(c, ATTACKER, algorithm="RS256", headers={"kid": "k1"}),
    "unknown kid": lambda idp, c: jwt.encode(c, ATTACKER, algorithm="RS256", headers={"kid": "evil"}),
    "not a jwt": lambda idp, c: "not.a.token",
}


@pytest.mark.parametrize("forgery", FORGERIES)
def test_forged_id_tokens_are_rejected(sso, forgery):
    client, svc, idp = sso()
    idp.forge = lambda claims: FORGERIES[forgery](idp, claims | {"groups": ["copilot-admins"]})
    assert error_of(sign_in(client, idp)) == "failed"
    assert session_user(client) is None and svc.db.get_user_by_email("frank@helix.example") is None


@pytest.mark.parametrize(("claims", "code"), [
    ({"nonce": "replayed-from-another-sign-in"}, "failed"),
    ({"aud": "another-client"}, "failed"),
    ({"aud": [CLIENT_ID, "another-client"], "azp": "another-client"}, "failed"),
    ({"iss": "https://evil.test/realms/helix"}, "failed"),
    ({"exp": int(time.time()) - 300}, "expired"),
    ({"iat": int(time.time()) + 3600}, "failed"),
    ({"sub": None}, "failed"),
])
def test_id_token_claims_are_validated(sso, claims, code):
    client, svc, idp = sso()
    assert error_of(sign_in(client, idp, **claims)) == code
    assert session_user(client) is None
    assert "internal error" not in failures(svc)[0]["details"]["reason"]  # rejected by a check, not a crash


def test_state_must_match_this_browsers_sign_in(sso):
    """Login CSRF: an attacker's own code and state, replayed into the victim's browser."""
    client, svc, idp = sso()
    attacker_query = start(client)  # stands in for a sign-in the attacker started in their own browser
    code = idp.authorize(attacker_query, sub="u-attacker", email="mallory@helix.example")
    start(client)  # the victim's own sign-in: their cookie holds a different state
    r = client.get("/api/auth/oidc/callback", params={"code": code, "state": attacker_query["state"]},
                   follow_redirects=False)
    assert error_of(r) == "failed" and session_user(client) is None
    assert "state" in failures(svc)[0]["details"]["reason"]


@pytest.mark.parametrize("cookie", ["missing", "forged", "expired", "session token"])
def test_transaction_cookie_must_be_ours_and_fresh(sso, cookie):
    client, svc, idp = sso()
    query = start(client)
    code = idp.authorize(query)
    tx = {"state": query["state"], "nonce": "n", "verifier": "v" * 64}
    client.cookies.clear()
    if cookie == "forged":
        client.cookies.set("copilot_sso", TransactionCodec("attacker-secret" * 3).encode(tx))
    elif cookie == "expired":
        client.cookies.set("copilot_sso", TransactionCodec(svc.settings.jwt_secret).encode(tx, now=time.time() - 700))
    elif cookie == "session token":
        user = svc.db.get_user_by_email("carol@helix.example")
        client.cookies.set("copilot_sso", svc.auth.issue_token(user).access_token)
    r = client.get("/api/auth/oidc/callback", params={"code": code, "state": query["state"]}, follow_redirects=False)
    assert error_of(r) == ("failed" if cookie in ("forged", "session token") else "expired")
    assert session_user(client) is None


def test_callback_cannot_be_replayed(sso):
    """Reloading the callback page (or replaying its URL) does not sign in again."""
    client, _, idp = sso()
    query = start(client)
    params = {"code": idp.authorize(query), "state": query["state"]}
    assert error_of(client.get("/api/auth/oidc/callback", params=params, follow_redirects=False)) is None
    client.post("/api/auth/logout", headers={"X-CSRF-Token": client.get("/api/auth/session").json()["csrf_token"]})
    assert error_of(client.get("/api/auth/oidc/callback", params=params, follow_redirects=False)) == "expired"
    assert session_user(client) is None


def test_mix_up_iss_parameter_is_rejected(sso):
    client, _, idp = sso()
    assert error_of(sign_in(client, idp, extra_params={"iss": "https://evil.test"})) == "failed"
    client2, _, idp2 = sso()
    assert error_of(sign_in(client2, idp2, extra_params={"iss": ISSUER})) is None


def test_idp_errors_are_never_reflected(sso):
    client, _, _ = sso()
    query = start(client)
    r = client.get("/api/auth/oidc/callback", params={"state": query["state"], "error": "access_denied",
                                                       "error_description": "<script>alert(1)</script>"},
                   follow_redirects=False)
    assert r.headers["location"] == "/?sso_error=cancelled"


def test_discovery_must_name_the_configured_issuer(sso):
    client, svc, idp = sso()
    idp.discovery_overrides = {"issuer": "https://evil.test/realms/helix"}
    r = client.get("/api/auth/oidc/login", follow_redirects=False)
    assert error_of(r) == "unavailable" and "discovery issuer" in failures(svc)[0]["details"]["reason"]


def test_discovery_endpoints_must_use_tls(sso):
    client, _, idp = sso()
    idp.discovery_overrides = {"token_endpoint": "http://idp.test/token"}
    assert error_of(client.get("/api/auth/oidc/login", follow_redirects=False)) == "unavailable"


def test_an_unreachable_idp_is_reported_not_raised(sso):
    client, svc, _ = sso()

    def down(request):
        raise httpx.ConnectError("connection refused")
    svc.sso.client.http = httpx.Client(transport=httpx.MockTransport(down))
    assert error_of(client.get("/api/auth/oidc/login", follow_redirects=False)) == "unavailable"


def test_a_hung_idp_fails_fast_instead_of_tying_up_threads(sso):
    """After a timeout, sign-ins fail at once for a while rather than each waiting out the timeout again."""
    from app.security.oidc import IDP_COOLDOWN_SECONDS

    client, svc, idp = sso()
    attempts = []

    def hung(request):
        attempts.append(request.url.path)
        raise httpx.ConnectTimeout("timed out")
    svc.sso.client.http = httpx.Client(transport=httpx.MockTransport(hung))
    for _ in range(5):
        assert error_of(client.get("/api/auth/oidc/login", follow_redirects=False)) == "unavailable"
    assert len(attempts) == 1
    assert "next attempt in" in failures(svc)[0]["details"]["reason"]  # newest first

    svc.sso.client.http = httpx.Client(transport=httpx.MockTransport(idp.handler))  # the IdP is back
    svc.sso.client._down_until -= IDP_COOLDOWN_SECONDS  # ...and the pause is over
    assert error_of(sign_in(client, idp)) is None


def test_an_idp_error_response_does_not_pause_sign_ins(sso):
    client, svc, idp = sso()
    real = idp.handler
    broken = {"on": True}

    def flaky(request):
        if broken["on"]:
            return httpx.Response(503, json={"error": "maintenance"})
        return real(request)
    svc.sso.client.http = httpx.Client(transport=httpx.MockTransport(flaky))
    assert error_of(client.get("/api/auth/oidc/login", follow_redirects=False)) == "unavailable"
    broken["on"] = False  # reachable all along, so the next sign-in tries straight away
    assert error_of(sign_in(client, idp)) is None


# ---------------------------------------------------------- key handling
def test_key_rotation_refetches_keys_once(sso):
    client, svc, idp = sso()
    assert error_of(sign_in(client, idp)) is None
    idp.rotate(alg="ES256")  # new key id, and an EC key this time
    svc.sso.client._jwks_at -= 61  # a minute later
    assert error_of(sign_in(client, idp)) is None
    assert idp.calls.count("certs") == 2


def test_unknown_key_ids_cannot_force_a_refetch_storm(sso):
    client, _, idp = sso()
    assert error_of(sign_in(client, idp)) is None
    idp.forge = lambda c: jwt.encode(c, ATTACKER, algorithm="RS256", headers={"kid": secrets.token_hex(4)})
    for _ in range(5):
        assert error_of(sign_in(client, idp)) == "failed"
    assert idp.calls.count("certs") == 1  # cached keys were fetched less than a minute ago


# ----------------------------------------------------- linking by email
def test_existing_local_account_is_not_taken_over_by_default(sso):
    client, svc, idp = sso()
    alice_before = svc.db.get_user_by_email("alice@helix.example")
    r = sign_in(client, idp, sub="u-alice", email="alice@helix.example", groups=["copilot-admins"])
    assert error_of(r) == "account_exists" and session_user(client) is None
    assert svc.db.get_user_by_email("alice@helix.example") == alice_before


def test_linking_by_email_needs_a_verified_email(sso):
    client, _, idp = sso(oidc_link_by_email=True)
    r = sign_in(client, idp, sub="u-alice", email="alice@helix.example", email_verified=False)
    assert error_of(r) == "email_unverified"


def test_linking_by_email_moves_the_account_to_idp_groups(sso):
    client, svc, idp = sso(oidc_link_by_email=True)
    r = sign_in(client, idp, sub="u-alice", email="ALICE@helix.example", groups=["finance", "managers"])
    assert error_of(r) is None
    user = session_user(client)
    assert (user["email"], user["role"], user["departments"]) == ("alice@helix.example", "manager", ["finance"])
    assert user["clearance"] == "internal"  # from the mapping now, not the local "confidential"
    login = next(e for e in svc.db.list_audit(limit=20) if e["event_type"] == "sso_login")
    assert login["details"]["account"] == "linked"
    # a second IdP account claiming the same email can't link to it too
    r = sign_in(client, idp, sub="u-impostor", email="alice@helix.example")
    assert error_of(r) == "account_exists"


def test_accounts_follow_the_subject_not_the_email(sso):
    """nOAuth: identity is (issuer, subject). A new email at the IdP updates the account; another
    subject claiming that email gets nothing."""
    client, svc, idp = sso()
    assert error_of(sign_in(client, idp, sub="u-frank", email="frank@helix.example")) is None
    frank_id = session_user(client)["user_id"]
    assert error_of(sign_in(client, idp, sub="u-frank", email="frank.new@helix.example")) is None
    assert session_user(client)["user_id"] == frank_id
    assert session_user(client)["email"] == "frank.new@helix.example"
    r = sign_in(client, idp, sub="u-mallory", email="frank.new@helix.example")
    assert error_of(r) == "account_exists"
    assert svc.db.get_user_by_email("frank.new@helix.example")["id"] == frank_id


def test_email_domain_allow_list_and_verification_for_new_accounts(sso):
    client, _, idp = sso(oidc_allowed_email_domains=["helix.example"])
    assert error_of(sign_in(client, idp, email="frank@gmail.example")) == "no_access"
    assert error_of(sign_in(client, idp, email="frank@helix.example", email_verified=False)) == "email_unverified"
    client2, _, idp2 = sso(oidc_require_verified_email=False)
    assert error_of(sign_in(client2, idp2, email_verified=None)) is None  # e.g. Entra ID sends no such claim


def test_disabled_accounts_cannot_sign_in(sso):
    client, svc, idp = sso()
    assert error_of(sign_in(client, idp)) is None
    with svc.db.connect() as c:
        c.execute("UPDATE users SET is_active=0 WHERE email='frank@helix.example'")
    assert error_of(sign_in(client, idp)) == "disabled"


def test_a_failed_identity_link_leaves_no_half_created_account():
    import sqlite3

    from app.db import Database
    db = Database(":memory:")
    carol = db.get_user(db.create_user("carol@helix.example", "Carol", "x", "employee", [], "internal"))
    db.add_identity("https://idp.test", "dup-subject", carol["id"])
    with pytest.raises(sqlite3.IntegrityError):
        db.create_sso_user("new@helix.example", "New", "!sso", "employee", [], "internal", "https://idp.test",
                           "dup-subject")
    assert db.get_user_by_email("new@helix.example") is None


# ----------------------------------------------------- around the flow
def test_logout_after_sso_ends_the_idp_session_too(sso):
    client, _, idp = sso()
    assert error_of(sign_in(client, idp)) is None
    csrf = client.get("/api/auth/session").json()["csrf_token"]
    url = client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).json()["logout_url"]
    assert url.startswith(f"{ENDPOINTS}/logout?")
    params = dict(parse_qsl(urlparse(url).query))
    assert params == {"client_id": CLIENT_ID, "post_logout_redirect_uri": "https://copilot.test/"}
    r = client.post("/api/auth/login", json={"email": "carol@helix.example", "password": "demo1234",
                                             "session": "cookie"})
    assert client.post("/api/auth/logout", headers={"X-CSRF-Token": r.json()["csrf_token"]}).json() == {
        "logout_url": None}


def test_public_config_announces_sso(sso, make_app_client):
    client, _, _ = sso()
    assert client.get("/api/config").json()["auth"] == {
        "password_login": "enabled", "sso": {"provider": "Helix IdP", "login_url": "/api/auth/oidc/login"}}
    plain, _ = make_app_client()
    assert plain.get("/api/config").json()["auth"]["sso"] is None
    assert plain.get("/api/auth/oidc/login", follow_redirects=False).status_code == 404
    assert plain.get("/api/auth/oidc/callback", follow_redirects=False).status_code == 404


@pytest.mark.parametrize(("mode", "carol", "admin"), [("enabled", 200, 200), ("admins_only", 403, 200),
                                                      ("disabled", 403, 403)])
def test_password_login_modes(sso, mode, carol, admin):
    client, svc, _ = sso(password_login=mode)
    for user, expected in (("carol", carol), ("admin", admin)):
        r = client.post("/api/auth/login", json={"email": f"{user}@helix.example", "password": "demo1234"})
        assert r.status_code == expected, (user, r.text)
    if mode == "admins_only":
        assert any(e["event_type"] == "login_denied" for e in svc.db.list_audit(limit=20))


def test_sso_callbacks_are_rate_limited_separately_from_passwords(sso):
    client, _, idp = sso(sso_rate_limit_per_minute=2, login_rate_limit_per_minute=1)
    for _ in range(5):
        start(client)  # starting costs nothing and calls nobody: not limited
    assert error_of(sign_in(client, idp)) is None
    assert error_of(sign_in(client, idp)) is None  # a shared office IP isn't capped by the password limit
    assert error_of(sign_in(client, idp)) == "rate_limited"


def test_admin_sees_which_accounts_use_sso(sso):
    client, svc, idp = sso()
    assert error_of(sign_in(client, idp, groups=["engineering", "contractors"])) is None
    admin = svc.auth.issue_token(svc.db.get_user_by_email("admin@helix.example")).access_token
    users = {u["email"]: u for u in client.get("/api/admin/users",
                                               headers={"Authorization": f"Bearer {admin}"}).json()}
    assert users["frank@helix.example"]["sso"] and users["frank@helix.example"]["sso_groups"] == ["engineering"]
    assert users["carol@helix.example"]["sso"] is False


# ------------------------------------------------------------------- units
def test_group_grants_merge_to_the_highest_role_and_clearance():
    mapping = {k: GroupGrant(**v) for k, v in MAPPING.items()}
    access = resolve_access(["finance", "engineering", "managers", "clearance-confidential"], mapping, "internal")
    assert (access.role, access.departments, access.clearance) == ("manager", ("engineering", "finance"),
                                                                    "confidential")
    assert resolve_access(["everyone"], mapping, "public").clearance == "public"
    assert resolve_access(["Finance", "finance-admins"], mapping, "internal") is None  # exact, case-sensitive
    assert resolve_access([], mapping, "internal") is None


@pytest.mark.parametrize(("claims", "path", "expected"), [
    ({"groups": ["a", "b"]}, "groups", ["a", "b"]),
    ({"groups": "a"}, "groups", ["a"]),
    ({"groups": ["a", 3, None]}, "groups", ["a"]),
    ({"realm_access": {"roles": ["x"]}}, "realm_access.roles", ["x"]),
    ({"https://helix.example/groups": ["x"]}, "https://helix.example/groups", ["x"]),
    ({}, "groups", None),
    ({"groups": {"a": 1}}, "groups", None),
])
def test_extract_groups(claims, path, expected):
    assert extract_groups(claims, path) == expected
