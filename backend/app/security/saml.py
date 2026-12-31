"""SAML 2.0 single sign-on, for identity providers where SAML is the norm (ADFS, older Okta / Entra ID apps,
Shibboleth, Keycloak). docs/SSO.md#saml.

Service-provider-initiated only, the way OpenID Connect works here:

1. ``GET /api/auth/saml/login``: an ``AuthnRequest`` with a random ID goes to the IdP (HTTP-Redirect binding).
   The ID is kept server-side, single use, for 10 minutes, and in a signed cookie in this browser.
2. ``POST /api/auth/saml/acs``: the IdP's ``Response`` (HTTP-POST binding). Its signature is checked against
   the IdP certificate configured here (never one sent in the message), and **only the signed XML is read**, so
   a wrapped or injected assertion is never trusted. The assertion must name this IdP, this audience, this
   ACS URL, be in its validity window, answer one of our requests (no IdP-initiated sign-in), and not be a
   replay. The result is handed off under a one-time code.
3. ``GET /api/auth/saml/finish``: the IdP's POST is cross-site, so the browser doesn't send the SameSite cookie
   there; this redirect does. The code must belong to the request this browser started (login CSRF), then the
   groups map to access exactly as for OpenID Connect (``OIDC_GROUP_MAPPING``; no mapped group, no access).

XML is parsed without DTDs, entities or network access. No encrypted assertions, no single logout.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import secrets
import time
import zlib
from dataclasses import dataclass
from urllib.parse import urlencode
from xml.sax.saxutils import escape, quoteattr

import jwt
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from lxml import etree

from app.config import Settings
from app.db import Database
from app.security.oidc import (
    CLOCK_SKEW_SECONDS,
    TRANSACTION_SECONDS,
    SSOError,
    SsoResult,
    SsoService,
    resolve_access,
)

PROTOCOL = "urn:oasis:names:tc:SAML:2.0:protocol"
ASSERTION = "urn:oasis:names:tc:SAML:2.0:assertion"
DSIG = "http://www.w3.org/2000/09/xmldsig#"
NS = {"samlp": PROTOCOL, "saml": ASSERTION, "ds": DSIG}
BEARER = "urn:oasis:names:tc:SAML:2.0:cm:bearer"
SUCCESS = "urn:oasis:names:tc:SAML:2.0:status:Success"
POST_BINDING = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
MAX_RESPONSE_BYTES = 256 * 1024
HANDOFF_SECONDS = 120
_CANCEL_STATUS = ("AuthnFailed", "NoPassive", "RequestDenied")


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _time(value: str | None, what: str) -> dt.datetime | None:
    if value is None:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise SSOError("failed", f"{what} is not a time: {value[:40]!r}") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


def load_certificates(pem: str) -> list[str]:
    """One or more PEM certificates (several while the IdP rotates its key); a bare base64 body is accepted."""
    text = pem.strip()
    if "BEGIN CERTIFICATE" not in text:
        body = "".join(text.split())
        text = "-----BEGIN CERTIFICATE-----\n" + "\n".join(body[i:i + 64] for i in range(0, len(body), 64)) + \
            "\n-----END CERTIFICATE-----"
    certs = [c.public_bytes(Encoding.PEM).decode() for c in x509.load_pem_x509_certificates(text.encode())]
    if not certs:
        raise ValueError("SAML_IDP_CERTIFICATE holds no certificate")
    return certs


def _parse(data: bytes) -> etree._Element:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, dtd_validation=False,
                             huge_tree=False, remove_pis=True)
    try:
        root = etree.fromstring(data, parser)
    except etree.XMLSyntaxError as exc:
        raise SSOError("failed", "the SAML response is not well-formed XML") from exc
    if root.getroottree().docinfo.doctype:
        raise SSOError("failed", "the SAML response has a DOCTYPE (refused: entity expansion, XXE)")
    return root


@dataclass
class SamlAssertion:
    subject: str
    attributes: dict[str, list[str]]
    assertion_id: str
    request_id: str
    not_on_or_after: float


def parse_idp_metadata(data: bytes, entity_id: str) -> tuple[str | None, list[str]]:
    """From IdP metadata: the HTTP-Redirect SingleSignOnService URL and the signing certificates of ``entity_id``."""
    root = _parse(data)
    md = "urn:oasis:names:tc:SAML:2.0:metadata"
    entities = [root] if root.tag == f"{{{md}}}EntityDescriptor" else root.findall(f".//{{{md}}}EntityDescriptor")
    entity = next((e for e in entities if e.get("entityID") == entity_id), None)
    if entity is None:
        raise SSOError("failed", f"the IdP metadata does not describe {entity_id!r}")
    idp = entity.find(f"{{{md}}}IDPSSODescriptor")
    if idp is None:
        raise SSOError("failed", "the IdP metadata has no IDPSSODescriptor")
    sso = next((s.get("Location") for s in idp.findall(f"{{{md}}}SingleSignOnService")
                if s.get("Binding") == "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect"), None)
    certs = []
    for kd in idp.findall(f"{{{md}}}KeyDescriptor"):
        if kd.get("use") in (None, "signing"):
            for c in kd.findall(f".//{{{DSIG}}}X509Certificate"):
                if c.text and c.text.strip():
                    certs += load_certificates(c.text)
    return sso, certs


class SamlServiceProvider:
    """Builds requests and checks responses; holds no state (that lives in the database).

    The IdP's SSO URL and signing certificates come from the settings, or from its metadata
    (``SAML_IDP_METADATA_URL``): fetched on first use, every hour, and again (at most once a minute) when a
    signature doesn't verify, so a rotated key is picked up. Settings given explicitly win."""

    def __init__(self, settings: Settings, fetch=None):
        self.s = settings
        self._fetch = fetch or self._http_get
        self._metadata: tuple[float, str | None, list[str]] | None = None
        self._last_fetch = 0.0
        self.pinned = load_certificates(settings.saml_idp_certificate) if settings.saml_idp_certificate else []

    @staticmethod
    def _http_get(url: str) -> bytes:
        import httpx

        with httpx.Client(timeout=10, follow_redirects=False) as client, client.stream("GET", url) as r:
            if r.status_code != 200:
                raise SSOError("failed", f"IdP metadata: HTTP {r.status_code}")
            body = b""
            for chunk in r.iter_bytes():
                body += chunk
                if len(body) > 1_000_000:
                    raise SSOError("failed", "IdP metadata is larger than 1 MB")
            return body

    def _idp(self, *, refresh: bool = False) -> tuple[str, list[str]]:
        url = self.s.saml_idp_metadata_url
        stale = self._metadata is None or refresh or time.time() - self._metadata[0] > 3600
        if url and stale and (self._metadata is None or time.time() - self._last_fetch >= 60):
            self._last_fetch = time.time()
            try:
                sso, certs = parse_idp_metadata(self._fetch(url), self.s.saml_idp_entity_id)
                self._metadata = (time.time(), sso, certs)
            except SSOError:
                if self._metadata is None:
                    raise
            except Exception as exc:  # unreachable IdP: keep the last good metadata
                if self._metadata is None:
                    raise SSOError("failed", f"IdP metadata unavailable: {type(exc).__name__}") from exc
        sso = self.s.saml_idp_sso_url or (self._metadata[1] if self._metadata else None)
        certs = self.pinned or (self._metadata[2] if self._metadata else [])
        if not sso or not certs:
            raise SSOError("failed", "the IdP's SSO URL or signing certificate is unknown (metadata incomplete)")
        return sso, certs

    # ------------------------------------------------------------ request
    def authn_request_url(self, request_id: str, relay_state: str) -> str:
        sso_url, _ = self._idp()
        issued = _now().strftime("%Y-%m-%dT%H:%M:%SZ")
        xml = (f'<samlp:AuthnRequest xmlns:samlp="{PROTOCOL}" xmlns:saml="{ASSERTION}" ID={quoteattr(request_id)}'
               f' Version="2.0" IssueInstant="{issued}" Destination={quoteattr(sso_url)}'
               f' ProtocolBinding="{POST_BINDING}" AssertionConsumerServiceURL={quoteattr(self.s.saml_acs_url)}>'
               f"<saml:Issuer>{escape(self.s.saml_sp_entity_id)}</saml:Issuer>"
               f'<samlp:NameIDPolicy AllowCreate="true"/></samlp:AuthnRequest>')
        deflated = zlib.compress(xml.encode())[2:-4]  # raw DEFLATE, as the HTTP-Redirect binding wants
        query = urlencode({"SAMLRequest": base64.b64encode(deflated).decode(), "RelayState": relay_state})
        return sso_url + ("&" if "?" in sso_url else "?") + query

    def metadata(self) -> str:
        return (f'<?xml version="1.0"?>\n<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata"'
                f" entityID={quoteattr(self.s.saml_sp_entity_id)}>"
                f'<md:SPSSODescriptor AuthnRequestsSigned="false" WantAssertionsSigned="true"'
                f' protocolSupportEnumeration="{PROTOCOL}">'
                f"<md:NameIDFormat>urn:oasis:names:tc:SAML:2.0:nameid-format:persistent</md:NameIDFormat>"
                f'<md:AssertionConsumerService Binding="{POST_BINDING}" Location={quoteattr(self.s.saml_acs_url)}'
                f' index="0" isDefault="true"/></md:SPSSODescriptor></md:EntityDescriptor>\n')

    # ------------------------------------------------------------ response
    def _verified(self, raw: bytes) -> etree._Element:
        """The signed assertion, from the signed XML only."""
        try:
            return self._verified_with(raw, self._idp()[1])
        except SSOError as exc:
            if not exc.reason.startswith("the SAML signature") or self.pinned or not self.s.saml_idp_metadata_url:
                raise
            return self._verified_with(raw, self._idp(refresh=True)[1])  # the IdP may have rotated its key

    def _verified_with(self, raw: bytes, certificates: list[str]) -> etree._Element:
        from signxml import InvalidInput, InvalidSignature, SignatureConfiguration, XMLVerifier

        root = _parse(raw)
        if root.tag != f"{{{PROTOCOL}}}Response":
            raise SSOError("failed", f"not a SAML Response: {etree.QName(root).localname}")
        status = root.find("samlp:Status/samlp:StatusCode", NS)
        value = status.get("Value") if status is not None else None
        if value != SUCCESS:
            inner = root.find("samlp:Status/samlp:StatusCode/samlp:StatusCode", NS)
            detail = (inner.get("Value") if inner is not None else value) or "no status"
            raise SSOError("cancelled" if detail.endswith(_CANCEL_STATUS) else "failed",
                           f"the IdP answered {detail.rsplit(':', 1)[-1]}")
        if root.findall(".//saml:EncryptedAssertion", NS):
            raise SSOError("failed", "encrypted assertions are not supported: turn assertion encryption off")
        if len(root.findall(".//saml:Assertion", NS)) != 1 or len(root.findall("saml:Assertion", NS)) != 1:
            raise SSOError("failed", "the response must carry exactly one assertion, directly in the Response")
        response_signed = root.find("ds:Signature", NS) is not None
        location = "./" if response_signed else f"./{{{ASSERTION}}}Assertion/"
        errors = []
        for cert in certificates:
            try:
                result = XMLVerifier().verify(raw, x509_cert=cert, expect_config=SignatureConfiguration(
                    location=location, expect_references=1))
            except (InvalidSignature, InvalidInput) as exc:
                errors.append(str(exc)[:120])
                continue
            signed = result.signed_xml
            if response_signed:
                if signed.tag != f"{{{PROTOCOL}}}Response":
                    break
                assertion = signed.find("saml:Assertion", NS)
            else:
                assertion = signed
            if assertion is None or assertion.tag != f"{{{ASSERTION}}}Assertion":
                break
            return assertion
        raise SSOError("failed", "the SAML signature is invalid or not from the configured IdP certificate"
                       + (f": {errors[0]}" if errors else ""))

    def parse_response(self, saml_response: str) -> SamlAssertion:
        if len(saml_response) > MAX_RESPONSE_BYTES * 4 // 3 + 4:
            raise SSOError("failed", "the SAML response is too large")
        try:
            raw = base64.b64decode(saml_response, validate=False)
        except ValueError as exc:
            raise SSOError("failed", "SAMLResponse is not base64") from exc
        root = _parse(raw)
        assertion = self._verified(raw)
        now = _now()
        skew = dt.timedelta(seconds=CLOCK_SKEW_SECONDS)

        issuer = assertion.findtext("saml:Issuer", namespaces=NS)
        if (issuer or "").strip() != self.s.saml_idp_entity_id:
            raise SSOError("failed", f"the assertion is from another issuer: {str(issuer)[:80]!r}")
        destination = root.get("Destination")
        if destination is not None and destination != self.s.saml_acs_url:
            raise SSOError("failed", "the response is addressed to another service")
        conditions = assertion.find("saml:Conditions", NS)
        if conditions is None:
            raise SSOError("failed", "the assertion has no Conditions")
        not_before = _time(conditions.get("NotBefore"), "NotBefore")
        not_after = _time(conditions.get("NotOnOrAfter"), "NotOnOrAfter")
        if not_before and now + skew < not_before:
            raise SSOError("failed", "the assertion is not valid yet (clock skew?)")
        if not_after and now - skew >= not_after:
            raise SSOError("expired", "the assertion has expired")
        audiences = [a.text.strip() for a in conditions.findall("saml:AudienceRestriction/saml:Audience", NS)
                     if a.text]
        if self.s.saml_sp_entity_id not in audiences:
            raise SSOError("failed", "the assertion is for another audience")

        subject = assertion.find("saml:Subject", NS)
        name_id = subject.findtext("saml:NameID", namespaces=NS) if subject is not None else None
        if not name_id or not name_id.strip() or len(name_id.strip()) > 255:
            raise SSOError("failed", "the assertion has no usable NameID")
        confirmation = None
        for sc in subject.findall("saml:SubjectConfirmation", NS):
            data = sc.find("saml:SubjectConfirmationData", NS)
            if sc.get("Method") == BEARER and data is not None and data.get("Recipient") == self.s.saml_acs_url:
                confirmation = data
                break
        if confirmation is None:
            raise SSOError("failed", "no bearer SubjectConfirmation for this ACS URL")
        confirm_after = _time(confirmation.get("NotOnOrAfter"), "SubjectConfirmationData NotOnOrAfter")
        if confirm_after is None or now - skew >= confirm_after:
            raise SSOError("expired", "the assertion's confirmation has expired")
        request_id = confirmation.get("InResponseTo")
        if not request_id:
            raise SSOError("failed", "unsolicited (IdP-initiated) sign-in is not accepted: start it from the copilot")
        if root.get("InResponseTo") not in (None, request_id):
            raise SSOError("failed", "the response and the assertion answer different requests")
        assertion_id = assertion.get("ID")
        if not assertion_id:
            raise SSOError("failed", "the assertion has no ID")

        attributes: dict[str, list[str]] = {}
        for attr in assertion.findall("saml:AttributeStatement/saml:Attribute", NS):
            values = [v.text.strip() for v in attr.findall("saml:AttributeValue", NS) if v.text and v.text.strip()]
            for key in filter(None, (attr.get("Name"), attr.get("FriendlyName"))):
                attributes.setdefault(key, []).extend(values[:2000])
        expires = min(t for t in (not_after, confirm_after) if t is not None)
        return SamlAssertion(name_id.strip(), attributes, assertion_id, request_id, expires.timestamp())


class SamlService(SsoService):
    """SAML sign-in, sharing account linking, group mapping and audit with OpenID Connect."""

    protocol = "saml"

    def __init__(self, settings: Settings, db: Database, sp: SamlServiceProvider | None = None):
        self.settings = settings
        self.db = db
        self.sp = sp or SamlServiceProvider(settings)
        # its own key purpose: a SAML transaction can't pass for an OIDC one or a session token
        self._key = hmac.new(settings.jwt_secret.encode(), b"saml-transaction-v1", hashlib.sha256).digest()

    @property
    def issuer(self) -> str:
        # its own namespace: an IdP's SAML entityID is often its OIDC issuer string, with other subject ids
        return "saml:" + self.settings.saml_idp_entity_id

    def logout_url(self) -> str | None:
        return None  # no single logout: the IdP session stays (docs/SSO.md#saml)

    def begin(self) -> tuple[str, str]:
        request_id = "_" + secrets.token_hex(20)  # an xsd:ID must not start with a digit
        relay = secrets.token_urlsafe(24)
        self.db.put_pending("saml_request", request_id, {"relay": relay}, TRANSACTION_SECONDS)
        now = int(time.time())
        cookie = jwt.encode({"typ": "saml-tx", "rid": request_id, "iat": now, "exp": now + TRANSACTION_SECONDS},
                            self._key, algorithm="HS256")
        return self.sp.authn_request_url(request_id, relay), cookie

    def accept(self, saml_response: str, relay_state: str | None) -> str:
        """Check the IdP's POST; returns a one-time code for the browser to finish with."""
        assertion = self.sp.parse_response(saml_response)
        pending = self.db.take_pending("saml_request", assertion.request_id)
        if pending is None:
            raise SSOError("expired", "the sign-in request is unknown, used or older than 10 minutes")
        if relay_state is not None and not hmac.compare_digest(relay_state.encode(), pending["relay"].encode()):
            raise SSOError("failed", "RelayState does not match the request")
        ttl = max(1.0, assertion.not_on_or_after - time.time()) + CLOCK_SKEW_SECONDS
        if not self.db.remember_logout_jti("saml-assertion:" + self.issuer, assertion.assertion_id, ttl):
            raise SSOError("failed", "assertion replayed (its ID was already used)")
        code = secrets.token_urlsafe(32)
        self.db.put_pending("saml_handoff", code, {"rid": assertion.request_id, "subject": assertion.subject,
                                                   "attributes": assertion.attributes}, HANDOFF_SECONDS)
        return code

    def complete_handoff(self, code: str | None, tx_cookie: str | None) -> SsoResult:
        if not tx_cookie:
            raise SSOError("expired", "no sign-in cookie: it expired, cookies are blocked, or another browser "
                                      "started the sign-in")
        try:
            tx = jwt.decode(tx_cookie, self._key, algorithms=["HS256"], options={"require": ["exp", "iat"]})
        except jwt.ExpiredSignatureError as exc:
            raise SSOError("expired", "the sign-in took longer than 10 minutes") from exc
        except jwt.PyJWTError as exc:
            raise SSOError("failed", f"sign-in cookie rejected: {exc}") from exc
        if tx.get("typ") != "saml-tx" or not isinstance(tx.get("rid"), str):
            raise SSOError("failed", "sign-in cookie is not a SAML transaction")
        handoff = self.db.take_pending("saml_handoff", code or "") if code and len(code) <= 64 else None
        if handoff is None:
            raise SSOError("expired", "the sign-in code is unknown, used or expired")
        if not hmac.compare_digest(handoff["rid"].encode(), tx["rid"].encode()):
            raise SSOError("failed", "this sign-in was started in another browser (login CSRF?)")
        attrs = handoff["attributes"]
        s = self.settings

        def first(name: str) -> str | None:
            values = attrs.get(name) or []
            return values[0] if values else None

        groups = attrs.get(s.saml_groups_attribute)
        name = first(s.saml_name_attribute) or " ".join(
            filter(None, (first(s.saml_first_name_attribute), first(s.saml_last_name_attribute)))) or None
        # SAML has no email_verified: the IdP vouches for the address it asserts (SAML_EMAIL_VERIFIED)
        profile = {"email": first(s.saml_email_attribute), "name": name, "email_verified": s.saml_email_verified}
        subject = handoff["subject"]
        if groups is None:
            groups, reason = [], f"the IdP sent no {s.saml_groups_attribute!r} attribute"
        else:
            groups = [g.rsplit("/", 1)[-1] if s.saml_group_basename else g for g in groups]
            reason = f"none of the user's {len(groups)} groups is mapped: {groups[:10]}"
        access = resolve_access(groups, s.oidc_group_mapping, s.oidc_default_clearance)
        if access is None:
            self._revoke_if_known(self.issuer, subject)
            raise SSOError("no_access", reason)
        return self._sign_in(self.issuer, subject, profile, access)
