"""SAML 2.0 sign-in against a fake IdP that signs real responses, and the attacks SAML is known for."""

from __future__ import annotations

import copy
from urllib.parse import parse_qs, urlparse

import pytest
from lxml import etree

from .saml_idp import ACS, DS, FakeSamlIdp, keypair

A = "urn:oasis:names:tc:SAML:2.0:assertion"
MAPPING = {"finance": {"departments": ["finance"]}, "managers": {"role": "manager"},
           "clearance-confidential": {"clearance": "confidential"}}


@pytest.fixture
def saml(make_app_client):
    idp = FakeSamlIdp()

    def _make(**extra):
        client, svc = make_app_client(oidc_group_mapping=MAPPING, oidc_provider_name="Helix SAML",
                                      **idp.settings(**extra))
        return client, svc
    client, svc = _make()
    return client, svc, idp, _make


def start(client, idp):
    r = client.get("/api/auth/saml/login", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("https://idp.example.com/saml/sso?")
    return idp.request_of(r.headers["location"])


def post(client, response, relay):
    return client.post("/api/auth/saml/acs", data={"SAMLResponse": FakeSamlIdp.encode(response),
                                                   "RelayState": relay}, follow_redirects=False)


def finish(client, acs_response):
    assert acs_response.status_code == 303, acs_response.text
    location = acs_response.headers["location"]
    if "sso_error" in location:
        return location
    return client.get(location, follow_redirects=False)


def error_of(location_or_response) -> str | None:
    loc = location_or_response if isinstance(location_or_response, str) else location_or_response.headers["location"]
    return parse_qs(urlparse(loc).query).get("sso_error", [None])[0]


def sign_in(client, idp, **assertion):
    rid, relay = start(client, idp)
    resp = idp.response(idp.assertion(request_id=rid, **assertion), request_id=rid)
    return finish(client, post(client, resp, relay))


def test_sign_in_creates_the_account_with_mapped_access(saml):
    client, svc, idp, _ = saml
    assert client.get("/api/config").json()["auth"]["sso"] == {"provider": "Helix SAML",
                                                               "login_url": "/api/auth/saml/login"}
    r = sign_in(client, idp, groups=["/finance", "/managers", "unmapped"])
    assert r.status_code == 303 and r.headers["location"] == "/" and error_of(r) is None
    me = client.get("/api/auth/session").json()
    assert me["authenticated"] and me["user"]["departments"] == ["finance"] and me["user"]["role"] == "manager"
    assert me["user"]["email"] == "gina@helix.example" and me["user"]["name"] == "Gina Ortiz"
    event = next(e for e in svc.db.list_audit(limit=20) if e["event_type"] == "sso_login")
    assert event["details"]["protocol"] == "saml" and event["details"]["groups"] == ["finance", "managers"]
    # the second sign-in is the same account (bound to issuer + NameID), with access re-applied
    client.cookies.clear()
    r = sign_in(client, idp, groups=["/finance"])
    assert client.get("/api/auth/session").json()["user"]["role"] == "employee"
    assert sum(1 for u in svc.db.list_users() if u["email"] == "gina@helix.example") == 1


def test_a_signed_response_without_a_signed_assertion_works(saml):
    client, _, idp, _ = saml
    rid, relay = start(client, idp)
    resp = idp.response(idp.assertion(request_id=rid), request_id=rid, sign_assertion=False, sign_response=True)
    assert error_of(finish(client, post(client, resp, relay))) is None


def test_metadata_and_oidc_routes_are_off(saml):
    client, *_ = saml
    md = client.get("/api/auth/saml/metadata")
    assert md.status_code == 200 and ACS in md.text and 'WantAssertionsSigned="true"' in md.text
    assert client.get("/api/auth/oidc/login", follow_redirects=False).status_code == 404
    assert client.post("/api/auth/oidc/backchannel-logout", data={"logout_token": "x"}).status_code == 404


def _attempt(client, idp, mutate=None, *, assertion=None, response=None, relay=None):
    rid, good_relay = start(client, idp)
    a = idp.assertion(request_id=rid, **(assertion or {}))
    if mutate:
        a = mutate(a, rid)
    resp = idp.response(a, request_id=rid, **(response or {}))
    return error_of(finish(client, post(client, resp, relay or good_relay)))


@pytest.mark.parametrize("case, kwargs, code", [
    ("wrong issuer", {"assertion": {"issuer": "https://evil.example.com"}}, "failed"),
    ("wrong audience", {"assertion": {"audience": "https://other-app.example.com"}}, "failed"),
    ("wrong recipient", {"assertion": {"recipient": "https://evil.example.com/acs"}}, "failed"),
    ("expired", {"assertion": {"minutes": -5}}, "expired"),
    ("not yet valid", {"assertion": {"not_before_minutes": 10}}, "failed"),
    ("unsigned", {"response": {"sign_assertion": False}}, "failed"),
    ("signed by another key", {"response": {"key": keypair("evil")[0]}}, "failed"),
    ("for another destination", {"response": {"destination": "https://evil.example.com/acs"}}, "failed"),
    ("idp error", {"response": {"status": "urn:oasis:names:tc:SAML:2.0:status:Responder"}}, "failed"),
    ("no mapped group", {"assertion": {"groups": ["/staff"]}}, "no_access"),
    ("no groups attribute", {"assertion": {"groups": None}}, "no_access"),
    ("no email", {"assertion": {"email": None}}, "failed"),
    ("relay state of another request", {"relay": "x" * 32}, "failed"),
])
def test_bad_responses_are_refused(saml, case, kwargs, code):
    client, svc, idp, _ = saml
    assert _attempt(client, idp, **kwargs) == code, case
    assert client.get("/api/auth/session").json()["authenticated"] is False
    assert any(e["event_type"] == "sso_login_failed" for e in svc.db.list_audit(limit=10))


def test_tampering_after_signing_is_refused(saml):
    client, _, idp, _ = saml
    rid, relay = start(client, idp)
    resp = idp.response(idp.assertion(request_id=rid, groups=["/finance"]), request_id=rid)
    value = resp.find(f".//{{{A}}}Attribute[@Name='groups']/{{{A}}}AttributeValue")
    value.text = "/managers"  # promote yourself after the IdP signed
    assert error_of(finish(client, post(client, resp, relay))) == "failed"


def test_signature_wrapping_is_refused(saml):
    """XSW: keep the IdP's signed assertion somewhere, and put an unsigned one where the reader looks."""
    client, svc, idp, _ = saml
    for variant in ("moved_into_extensions", "evil_first", "evil_inside_signed"):
        rid, relay = start(client, idp)
        resp = idp.response(idp.assertion(request_id=rid, subject="u-1001", groups=["/finance"]), request_id=rid)
        signed = resp.find(f"{{{A}}}Assertion")
        evil = copy.deepcopy(signed)
        evil.set("ID", "_evil")
        evil.remove(evil.find(f"{{{DS}}}Signature"))
        evil.find(f"{{{A}}}Subject/{{{A}}}NameID").text = "u-admin"
        if variant == "moved_into_extensions":
            resp.remove(signed)
            ext = etree.SubElement(resp, "{urn:oasis:names:tc:SAML:2.0:protocol}Extensions")
            ext.append(signed)
            resp.append(evil)
        elif variant == "evil_first":
            resp.insert(list(resp).index(signed), evil)
        else:
            signed.append(evil)
        assert error_of(finish(client, post(client, resp, relay))) == "failed", variant
    assert not any(u["email"] == "gina@helix.example" for u in svc.db.list_users())


def test_replays_and_login_csrf_are_refused(saml):
    client, _, idp, _ = saml
    rid, relay = start(client, idp)
    resp = idp.response(idp.assertion(request_id=rid, assertion_id="_a1"), request_id=rid)
    acs = post(client, resp, relay)
    code_url = acs.headers["location"]
    assert client.get(code_url, follow_redirects=False).headers["location"] == "/"
    # the same response again: its request was used
    assert error_of(finish(client, post(client, resp, relay))) == "expired"
    # the same code again
    client.cookies.clear()
    rid2, relay2 = start(client, idp)
    assert error_of(client.get(code_url, follow_redirects=False)) == "expired"
    # the same assertion ID answering a new request (an IdP bug or a forged replay): refused
    resp2 = idp.response(idp.assertion(request_id=rid2, assertion_id="_a1"), request_id=rid2)
    assert error_of(finish(client, post(client, resp2, relay2))) == "failed"
    # unsolicited (IdP-initiated) responses are refused
    resp3 = idp.response(idp.assertion(request_id=None), request_id=None)
    assert error_of(finish(client, post(client, resp3, None))) == "failed"
    # login CSRF: an attacker's valid code finished in the victim's browser, which started its own sign-in
    attacker, _ = saml[3]()
    attacker.app = client.app
    rid_a, relay_a = start(client, idp)  # in the "attacker" session; then the victim starts their own
    resp_a = idp.response(idp.assertion(request_id=rid_a, subject="attacker", email="dave2@helix.example"),
                          request_id=rid_a)
    attacker_code = post(client, resp_a, relay_a).headers["location"]
    client.cookies.clear()
    start(client, idp)  # the victim's own transaction cookie
    assert error_of(client.get(attacker_code, follow_redirects=False)) == "failed"
    # no cookie at all
    client.cookies.clear()
    rid4, relay4 = start(client, idp)
    acs4 = post(client, idp.response(idp.assertion(request_id=rid4), request_id=rid4), relay4)
    client.cookies.clear()
    assert error_of(client.get(acs4.headers["location"], follow_redirects=False)) == "expired"


def test_xml_attacks_are_refused(saml):
    client, _, idp, _ = saml
    rid, relay = start(client, idp)
    xxe = (b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
           b'<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol">&x;</samlp:Response>')
    assert error_of(finish(client, post(client, xxe, relay))) == "failed"
    bomb = b'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;&a;">]><r>&b;</r>'
    assert error_of(finish(client, post(client, bomb, relay))) == "failed"
    enc = idp.response(None, request_id=rid)
    etree.SubElement(enc, f"{{{A}}}EncryptedAssertion")
    assert error_of(finish(client, post(client, enc, relay))) == "failed"
    assert client.post("/api/auth/saml/acs", data={"SAMLResponse": "not base64 at all!"},
                       follow_redirects=False).status_code == 303


def test_certificate_rotation_and_bare_base64(saml):
    _, _, idp, make = saml
    _, old_cert = keypair("old")
    body = "".join(idp.cert.strip().splitlines()[1:-1])
    client, _ = make(saml_idp_certificate=old_cert + "\n" + idp.cert)
    assert error_of(sign_in(client, idp)) is None
    client2, _ = make(saml_idp_certificate=body)
    assert error_of(sign_in(client2, idp)) is None


def test_settings_are_checked(tmp_path):
    from .conftest import make_settings

    idp = FakeSamlIdp()
    with pytest.raises(ValueError, match="one IdP"):
        make_settings(tmp_path, oidc_group_mapping=MAPPING, oidc_issuer="https://idp.example.com",
                      **idp.settings())
    with pytest.raises(ValueError, match="SAML_ACS_URL"):
        make_settings(tmp_path, oidc_group_mapping=MAPPING, **idp.settings(saml_acs_url=None))
    with pytest.raises(ValueError, match="PEM"):
        make_settings(tmp_path, oidc_group_mapping=MAPPING, **idp.settings(saml_idp_certificate="nope"))
    with pytest.raises(ValueError, match="OIDC_GROUP_MAPPING"):
        make_settings(tmp_path, **idp.settings())
    with pytest.raises(ValueError, match="https"):
        make_settings(tmp_path, oidc_group_mapping=MAPPING, **idp.settings(oidc_allow_http=False,
                                                                           saml_acs_url="http://copilot.example.com/acs"))


def test_idp_metadata_gives_the_sso_url_and_keys_and_follows_rotation(tmp_path):
    from app.security.saml import SamlServiceProvider

    from .conftest import make_settings
    from .saml_idp import ENTITY, SSO_URL, metadata

    idp = FakeSamlIdp()
    served = {"doc": metadata(ENTITY, [idp.cert]), "fetches": 0}

    def fetch(url):
        served["fetches"] += 1
        return served["doc"]

    settings = make_settings(tmp_path, oidc_group_mapping=MAPPING, **idp.settings(
        saml_idp_certificate=None, saml_idp_sso_url=None,
        saml_idp_metadata_url="https://idp.example.com/saml/metadata"))
    sp = SamlServiceProvider(settings, fetch=fetch)
    assert sp.authn_request_url("_r1", "relay").startswith(SSO_URL + "?")
    assert sp.parse_response(idp.encode(idp.response(idp.assertion(request_id="_r1"), request_id="_r1"))).subject
    assert served["fetches"] == 1  # cached
    # the IdP rotates its key: the first response signed with the new key triggers one refetch
    new_key, new_cert = keypair("rotated")
    served["doc"] = metadata(ENTITY, [new_cert])
    sp._last_fetch = 0  # a minute has passed since the last fetch
    resp = idp.response(idp.assertion(request_id="_r2"), request_id="_r2", key=new_key)
    for el in resp.iter(f"{{{DS}}}X509Certificate"):  # the new certificate in KeyInfo, as an IdP sends it
        el.text = "".join(new_cert.strip().splitlines()[1:-1])
    assert sp.parse_response(idp.encode(resp)).subject == "u-1001"
    assert served["fetches"] == 2
    # metadata for another entity is refused
    served["doc"] = metadata("https://other-idp.example.com", [idp.cert])
    sp2 = SamlServiceProvider(settings, fetch=fetch)
    with pytest.raises(Exception, match="does not describe"):
        sp2.authn_request_url("_r3", "relay")
    with pytest.raises(ValueError, match="SAML_IDP_METADATA_URL"):
        make_settings(tmp_path, oidc_group_mapping=MAPPING, **idp.settings(saml_idp_certificate=None))


def test_saml_and_oidc_identities_at_the_same_idp_stay_apart(saml):
    """Keycloak's SAML entityID is its OIDC issuer: the subjects differ, so the namespaces must too."""
    client, svc, idp, _ = saml
    from .saml_idp import ENTITY

    gina = svc.db.create_sso_user("gina@helix.example", "Gina", "!sso", "employee", ["finance"], "internal",
                                  ENTITY, "oidc-sub-123")
    assert error_of(sign_in(client, idp, subject="G-persistent-1", email="other@helix.example")) is None
    assert svc.db.get_identity("saml:" + ENTITY, "G-persistent-1") is not None
    assert svc.db.get_identity(ENTITY, "oidc-sub-123")["user_id"] == gina


def test_sha1_signatures_are_refused(saml, monkeypatch):
    """Real IdPs still offer RSA-SHA1; a SHA-1 signature is refused even when it is valid."""
    import signxml.signer
    from signxml import DigestAlgorithm, SignatureMethod, XMLSigner

    client, _, idp, _ = saml
    monkeypatch.setattr(signxml.signer, "_check_signing_algorithms", lambda *a: None)  # let the fake IdP sign
    rid, relay = start(client, idp)
    signed = XMLSigner(signature_algorithm=SignatureMethod.RSA_SHA1, digest_algorithm=DigestAlgorithm.SHA1,
                       c14n_algorithm="http://www.w3.org/2001/10/xml-exc-c14n#").sign(
        idp.assertion(request_id=rid), key=idp.key, cert=idp.cert)
    resp = idp.response(None, request_id=rid)
    resp.append(signed)
    assert error_of(finish(client, post(client, resp, relay))) == "failed"
    reason = next(e for e in saml[1].db.list_audit(limit=5) if e["event_type"] == "sso_login_failed")["details"]
    assert "sha1" in reason["reason"].lower(), reason
