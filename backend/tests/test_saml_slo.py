"""SAML with our own key pair: signed requests, encrypted assertions, single logout in both directions."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.exceptions import InvalidSignature
from lxml import etree

from app.config import Settings

from .saml_idp import ENTITY, IDP_SLO, SLO, FakeSamlIdp, keypair
from .test_saml import MAPPING, error_of, finish, post, start

P = "urn:oasis:names:tc:SAML:2.0:protocol"
A = "urn:oasis:names:tc:SAML:2.0:assertion"
SP_KEY, SP_CERT = keypair("copilot")


@pytest.fixture
def sp(make_app_client):
    idp = FakeSamlIdp()

    def _make(**extra):
        settings = idp.settings(saml_sp_private_key=SP_KEY.decode(), saml_sp_certificate=SP_CERT,
                                saml_idp_slo_url=IDP_SLO, **extra)
        return make_app_client(oidc_group_mapping=MAPPING, **settings)
    client, svc = _make()
    return client, svc, idp, _make


def sign_in(client, idp, **kw):
    rid, relay = start(client, idp)
    assertion_kw = {k: kw.pop(k) for k in ("session_index", "subject", "email") if k in kw}
    resp = idp.response(idp.assertion(request_id=rid, **assertion_kw), request_id=rid, **kw)
    return finish(client, post(client, resp, relay))


def csrf(client) -> dict:
    return {"X-CSRF-Token": client.get("/api/auth/session").json()["csrf_token"]}


def signed_in(client) -> bool:
    return client.get("/api/auth/session").json()["authenticated"]


# ------------------------------------------------------------------ signed requests and metadata
def test_authn_requests_are_signed_and_the_metadata_says_so(sp):
    client = sp[0]
    r = client.get("/api/auth/saml/login", follow_redirects=False)
    request = FakeSamlIdp.check_redirect_signature(r.headers["location"], SP_CERT)  # raises if not ours
    assert request.tag == f"{{{P}}}AuthnRequest"
    md = etree.fromstring(client.get("/api/auth/saml/metadata").content)
    sp_desc = md[0]
    assert sp_desc.get("AuthnRequestsSigned") == "true"
    uses = [kd.get("use") for kd in sp_desc.iter("{urn:oasis:names:tc:SAML:2.0:metadata}KeyDescriptor")]
    assert uses == ["signing", "encryption"]
    slo = [s.get("Location") for s in sp_desc.iter("{urn:oasis:names:tc:SAML:2.0:metadata}SingleLogoutService")]
    assert slo == [SLO, SLO]
    # tampering with the signed query breaks the signature, as the IdP will see
    tampered = r.headers["location"].replace("RelayState=", "RelayState=x")
    with pytest.raises(InvalidSignature):
        FakeSamlIdp.check_redirect_signature(tampered, SP_CERT)


def test_without_a_key_nothing_is_signed(make_app_client):
    idp = FakeSamlIdp()
    client, _ = make_app_client(oidc_group_mapping=MAPPING, **idp.settings())
    location = client.get("/api/auth/saml/login", follow_redirects=False).headers["location"]
    assert "Signature=" not in location and "SigAlg=" not in location
    assert b'AuthnRequestsSigned="false"' in client.get("/api/auth/saml/metadata").content


def test_without_a_key_there_is_no_single_logout(make_app_client):
    # the IdP offers single logout, but unsigned logout messages would be refused or forgeable
    idp = FakeSamlIdp()
    client, _ = make_app_client(oidc_group_mapping=MAPPING, **idp.settings(saml_idp_slo_url=IDP_SLO))
    assert b"SingleLogoutService" not in client.get("/api/auth/saml/metadata").content
    sign_in(client, idp)
    out = client.post("/api/auth/logout", headers=csrf(client))
    assert out.json().get("logout_url") is None and not signed_in(client)  # the copilot session still ends
    message = idp.logout_request("u-1001", ["idp-session-1"])
    r = client.get("/api/auth/saml/slo?" + idp.redirect_query("SAMLRequest", message, sign=True),
                   follow_redirects=False)
    assert r.status_code == 400


# ------------------------------------------------------------------ encrypted assertions
@pytest.mark.parametrize("data_alg, sign_response", [("aes256-gcm", False), ("aes128-gcm", False),
                                                     ("aes256-cbc", False), ("aes128-cbc", True)])
def test_encrypted_assertions_sign_in(sp, data_alg, sign_response):
    client, _, idp, _ = sp
    r = sign_in(client, idp, encrypt_for=SP_CERT, data_alg=data_alg, sign_response=sign_response,
                sign_assertion=not sign_response)
    assert error_of(r) is None and signed_in(client)
    assert client.get("/api/auth/session").json()["user"]["email"] == "gina@helix.example"


@pytest.mark.parametrize("case, kwargs", [
    ("RSA 1.5 key transport (padding oracle)", {"key_alg": "rsa-1_5"}),
    ("ciphertext changed", {"tamper": True}),
    ("encrypted for another key", {"for_cert": keypair("someone-else")[1]}),
    ("decrypted assertion not signed, response not signed", {"sign_assertion": False}),
])
def test_bad_encrypted_assertions_are_refused(sp, case, kwargs):
    client, svc, idp, _ = sp
    rid, relay = start(client, idp)
    cert = kwargs.pop("for_cert", SP_CERT)
    resp = idp.response(idp.assertion(request_id=rid), request_id=rid, encrypt_for=cert, **kwargs)
    assert error_of(finish(client, post(client, resp, relay))) == "failed", case
    assert not signed_in(client)
    reason = next(e for e in svc.db.list_audit(limit=10) if e["event_type"] == "sso_login_failed")["details"]
    if "tamper" in kwargs or "for_cert" in case:
        assert "could not be decrypted" in reason["reason"]  # one message for every decryption failure


def test_an_encrypted_and_a_plain_assertion_together_are_refused(sp):
    client, _, idp, _ = sp
    rid, relay = start(client, idp)
    resp = idp.response(idp.assertion(request_id=rid), request_id=rid, encrypt_for=SP_CERT)
    resp.append(idp.sign(idp.assertion(request_id=rid, subject="attacker", email="evil@helix.example")))
    assert error_of(finish(client, post(client, resp, relay))) == "failed"


def test_encryption_can_be_required_and_needs_a_key(sp, make_app_client):
    _, _, idp, make = sp
    client2, _ = make(saml_require_encrypted_assertions=True)
    assert error_of(sign_in(client2, idp)) == "failed"  # plain assertion refused
    assert error_of(sign_in(client2, idp, encrypt_for=SP_CERT)) is None
    # encrypted, but we have no key
    plain, _ = make_app_client(oidc_group_mapping=MAPPING, **idp.settings())
    assert error_of(sign_in(plain, idp, encrypt_for=SP_CERT)) == "failed"


def test_key_settings_are_checked(tmp_path):
    idp = FakeSamlIdp()
    base = {"data_dir": tmp_path, "oidc_group_mapping": MAPPING, **idp.settings()}
    other_key, _ = keypair("other")
    for extra, message in (({"saml_sp_private_key": SP_KEY.decode()}, "go together"),
                           ({"saml_sp_private_key": other_key.decode(), "saml_sp_certificate": SP_CERT},
                            "does not belong"),
                           ({"saml_require_encrypted_assertions": True}, "needs SAML_SP_PRIVATE_KEY"),
                           ({"saml_sp_private_key": "not a key", "saml_sp_certificate": SP_CERT}, "not an unencrypted")):
        with pytest.raises(ValueError, match=message):
            Settings(**base, **extra)


# ------------------------------------------------------------------ single logout, started here
def test_signing_out_sends_a_signed_logout_request_and_takes_the_answer(sp):
    client, svc, idp, _ = sp
    sign_in(client, idp, session_index="sess-42")
    out = client.post("/api/auth/logout", headers=csrf(client))
    url = out.json()["logout_url"]
    assert url.startswith(IDP_SLO + "?")
    request = FakeSamlIdp.check_redirect_signature(url, SP_CERT)
    assert request.tag == f"{{{P}}}LogoutRequest" and request.findtext(f"{{{A}}}NameID") == "u-1001"
    assert request.findtext(f"{{{P}}}SessionIndex") == "sess-42" and request.get("Destination") == IDP_SLO
    assert not signed_in(client)
    # the IdP answers; only our own request's answer is taken, once
    answer = idp.redirect_query("SAMLResponse", idp.logout_response(request.get("ID")))
    r = client.get(f"/api/auth/saml/slo?{answer}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert client.get(f"/api/auth/saml/slo?{answer}", follow_redirects=False).status_code == 400
    forged = idp.redirect_query("SAMLResponse", idp.logout_response("_never-sent"))
    assert client.get(f"/api/auth/saml/slo?{forged}", follow_redirects=False).status_code == 400
    events = [e["event_type"] for e in svc.db.list_audit(limit=10)]
    assert "sso_idp_logout_answered" in events


def test_no_idp_logout_url_means_a_local_sign_out(make_app_client):
    idp = FakeSamlIdp()
    client, _ = make_app_client(oidc_group_mapping=MAPPING, **idp.settings())
    sign_in(client, idp)
    out = client.post("/api/auth/logout", headers=csrf(client))
    assert out.json().get("logout_url") is None and not signed_in(client)


# ------------------------------------------------------------------ single logout, started at the IdP
def _two_sessions(sp):
    client, svc, idp, _ = sp
    sign_in(client, idp, session_index="sess-A")
    other, _ = make_second(sp)
    sign_in(other, idp, session_index="sess-B")
    assert signed_in(client) and signed_in(other)
    return client, other, svc, idp


def make_second(sp):
    client, svc, _, _ = sp
    from fastapi.testclient import TestClient

    second = TestClient(client.app)
    return second, svc


def test_a_signed_idp_logout_ends_only_that_session(sp):
    client, other, svc, idp = _two_sessions(sp)
    message = idp.logout_request("u-1001", ["sess-A"])
    # from a third browser: the sessions must end on the server, not just lose a cookie in the caller
    bystander, _ = make_second((client, svc, idp, None))
    r = bystander.get(f"/api/auth/saml/slo?{idp.redirect_query('SAMLRequest', message, relay='rs-1')}",
                      follow_redirects=False)
    assert r.status_code == 303, r.text
    answer = FakeSamlIdp.check_redirect_signature(r.headers["location"], SP_CERT)  # our answer is signed
    assert answer.tag == f"{{{P}}}LogoutResponse" and answer.get("InResponseTo") == message.get("ID")
    assert answer.find(f"{{{P}}}Status/{{{P}}}StatusCode").get("Value").endswith("Success")
    assert parse_qs(urlparse(r.headers["location"]).query)["RelayState"] == ["rs-1"]
    assert not signed_in(client) and signed_in(other)  # the other IdP session is untouched
    event = next(e for e in svc.db.list_audit(limit=10) if e["event_type"] == "sso_single_logout")
    assert event["details"]["scope"] == "session"


def test_an_idp_logout_without_a_session_index_ends_every_session(sp):
    client, other, _, idp = _two_sessions(sp)
    form = {"SAMLRequest": FakeSamlIdp.encode(idp.sign(idp.logout_request("u-1001")))}  # HTTP-POST binding
    r = make_second((client, None, idp, None))[0].post("/api/auth/saml/slo", data=form, follow_redirects=False)
    assert r.status_code == 303, r.text
    assert not signed_in(client) and not signed_in(other)


@pytest.mark.parametrize("case", ["unsigned", "other key", "another issuer", "other destination", "expired",
                                  "replayed", "post unsigned"])
def test_forged_idp_logouts_are_refused(sp, case):
    client, other, svc, idp = _two_sessions(sp)
    kw = {"issuer": "https://evil.example.com"} if case == "another issuer" else \
        {"destination": "https://other.example.com/slo"} if case == "other destination" else \
        {"minutes": -30} if case == "expired" else {}
    message = idp.logout_request("u-1001", ["sess-A"], **kw)
    if case == "post unsigned":
        r = client.post("/api/auth/saml/slo", data={"SAMLRequest": FakeSamlIdp.encode(message)},
                        follow_redirects=False)
    else:
        query = idp.redirect_query("SAMLRequest", message, sign=case != "unsigned",
                                   key=keypair("evil")[0] if case == "other key" else None)
        if case == "replayed":
            assert client.get(f"/api/auth/saml/slo?{query}", follow_redirects=False).status_code == 303
            sign_in(client, idp, session_index="sess-C")
        r = client.get(f"/api/auth/saml/slo?{query}", follow_redirects=False)
    assert r.status_code == 400, case
    assert signed_in(client) and signed_in(other), case
    assert any(e["event_type"] == "sso_single_logout_rejected" for e in svc.db.list_audit(limit=10))


def test_a_session_revoked_by_the_idp_stays_revoked(sp):
    client, svc, idp, _ = sp
    sign_in(client, idp, session_index="sess-Z")
    cookie = dict(client.cookies)
    query = idp.redirect_query("SAMLRequest", idp.logout_request("u-1001", ["sess-Z"]))
    client.get(f"/api/auth/saml/slo?{query}", follow_redirects=False)
    # the old session cookie, replayed from elsewhere, is refused too (not just deleted in this browser)
    from fastapi.testclient import TestClient

    thief = TestClient(client.app, cookies=cookie)
    assert not thief.get("/api/auth/session").json()["authenticated"]
    assert svc.db.idp_session_revoked("saml:" + ENTITY, "sess-Z")
