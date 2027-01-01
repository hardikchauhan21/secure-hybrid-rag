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

With our own key pair (``SAML_SP_PRIVATE_KEY`` / ``SAML_SP_CERTIFICATE``) AuthnRequests and logout messages are
signed (HTTP-Redirect binding, RSA-SHA256), and **encrypted assertions** are accepted: AES-GCM or AES-CBC content,
RSA-OAEP key transport (RSA 1.5 is refused: padding-oracle attacks). When only the assertion is signed, its
signature is checked after decryption, on the decrypted assertion; when the whole Response is signed, before.

**Single logout** (HTTP-Redirect, or HTTP-POST for the IdP's messages), at ``/api/auth/saml/slo``:

* signing out of the copilot sends the IdP a LogoutRequest for this person (NameID) and this IdP session
  (SessionIndex), then the IdP answers here;
* a LogoutRequest from the IdP (the person signed out of another application) must be signed with the IdP's key,
  addressed here, unexpired and not replayed; it ends the copilot sessions started from that IdP session (or all
  of the person's, with no SessionIndex), and is answered with a LogoutResponse.

XML is parsed without DTDs, entities or network access.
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
from urllib.parse import quote_plus, unquote_plus, urlencode
from xml.sax.saxutils import escape, quoteattr

import jwt
from cryptography import x509
from cryptography.exceptions import InvalidSignature as CryptoInvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding, load_pem_private_key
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
XENC = "http://www.w3.org/2001/04/xmlenc#"
XENC11 = "http://www.w3.org/2009/xmlenc11#"
NS = {"samlp": PROTOCOL, "saml": ASSERTION, "ds": DSIG, "xenc": XENC, "xenc11": XENC11}
BEARER = "urn:oasis:names:tc:SAML:2.0:cm:bearer"
SUCCESS = "urn:oasis:names:tc:SAML:2.0:status:Success"
POST_BINDING = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
REDIRECT_BINDING = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect"
RSA_SHA256 = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
# HTTP-Redirect signatures we accept from the IdP (SHA-1 is refused)
_REDIRECT_SIG_ALGS = {RSA_SHA256: hashes.SHA256, "http://www.w3.org/2001/04/xmldsig-more#rsa-sha384": hashes.SHA384,
                      "http://www.w3.org/2001/04/xmldsig-more#rsa-sha512": hashes.SHA512}
_AES_CBC = {XENC + "aes128-cbc": 16, XENC + "aes192-cbc": 24, XENC + "aes256-cbc": 32}
_AES_GCM = {XENC11 + "aes128-gcm": 16, XENC11 + "aes192-gcm": 24, XENC11 + "aes256-gcm": 32}
_DIGESTS = {DSIG + "sha1": hashes.SHA1, XENC + "sha256": hashes.SHA256, XENC + "sha512": hashes.SHA512,
            "http://www.w3.org/2001/04/xmldsig-more#sha384": hashes.SHA384}
_MGFS = {XENC11 + "mgf1sha1": hashes.SHA1, XENC11 + "mgf1sha224": hashes.SHA224, XENC11 + "mgf1sha256": hashes.SHA256,
         XENC11 + "mgf1sha384": hashes.SHA384, XENC11 + "mgf1sha512": hashes.SHA512}
LOGOUT_SECONDS = 600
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


def load_sp_key(key_pem: str, cert_pem: str) -> tuple[RSAPrivateKey, str]:
    """Our RSA private key and certificate (PEM), checked to be a pair."""
    try:
        key = load_pem_private_key(key_pem.strip().encode(), password=None)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"SAML_SP_PRIVATE_KEY is not an unencrypted PEM private key: {exc}") from exc
    if not isinstance(key, RSAPrivateKey) or key.key_size < 2048:
        raise ValueError("SAML_SP_PRIVATE_KEY must be an RSA key of at least 2048 bits")
    try:
        cert = load_certificates(cert_pem)[0]
    except ValueError as exc:
        raise ValueError(f"SAML_SP_CERTIFICATE is not a PEM certificate: {exc}") from exc
    public = x509.load_pem_x509_certificate(cert.encode()).public_key()
    if not isinstance(public, RSAPublicKey) or public.public_numbers() != key.public_key().public_numbers():
        raise ValueError("SAML_SP_CERTIFICATE does not belong to SAML_SP_PRIVATE_KEY")
    return key, cert


def _cert_body(pem: str) -> str:
    return "".join(line for line in pem.strip().splitlines() if "-----" not in line)


def _deflate(xml: str) -> str:
    return base64.b64encode(zlib.compress(xml.encode())[2:-4]).decode()  # raw DEFLATE (HTTP-Redirect binding)


def _inflate(value: str) -> bytes:
    try:
        data = base64.b64decode(value, validate=False)
        out = zlib.decompressobj(-15)
        xml = out.decompress(data, MAX_RESPONSE_BYTES)
        if out.unconsumed_tail:
            raise SSOError("failed", "the SAML message is too large")
        return xml
    except (ValueError, zlib.error) as exc:
        raise SSOError("failed", "the SAML message is not DEFLATE + base64") from exc


def _raw_query_pairs(query: str) -> dict[str, str]:
    """The query's parameters *as sent* (still URL-encoded): a redirect signature covers those exact bytes."""
    out: dict[str, str] = {}
    for part in query.split("&"):
        name, _, value = part.partition("=")
        if name and name not in out:
            out[name] = value
    return out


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
    session_index: str | None = None  # the IdP session: a LogoutRequest naming it ends this copilot session
    name_id_format: str | None = None


def parse_idp_slo(data: bytes, entity_id: str) -> tuple[str | None, str | None]:
    """From IdP metadata: the HTTP-Redirect SingleLogoutService Location and ResponseLocation (or None)."""
    root = _parse(data)
    md = "urn:oasis:names:tc:SAML:2.0:metadata"
    entities = [root] if root.tag == f"{{{md}}}EntityDescriptor" else root.findall(f".//{{{md}}}EntityDescriptor")
    entity = next((e for e in entities if e.get("entityID") == entity_id), None)
    idp = entity.find(f"{{{md}}}IDPSSODescriptor") if entity is not None else None
    if idp is None:
        return None, None
    for slo in idp.findall(f"{{{md}}}SingleLogoutService"):
        if slo.get("Binding") == REDIRECT_BINDING and slo.get("Location"):
            return slo.get("Location"), slo.get("ResponseLocation") or slo.get("Location")
    return None, None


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
        self._metadata: tuple[float, str | None, list[str], tuple[str | None, str | None]] | None = None
        self._last_fetch = 0.0
        self.pinned = load_certificates(settings.saml_idp_certificate) if settings.saml_idp_certificate else []
        self.key: RSAPrivateKey | None = None
        self.cert: str | None = None
        if settings.saml_sp_private_key and settings.saml_sp_certificate:
            self.key, self.cert = load_sp_key(settings.saml_sp_private_key, settings.saml_sp_certificate)

    @property
    def slo_url(self) -> str:
        """Ours: where the IdP sends logout messages."""
        if self.s.saml_slo_url:
            return self.s.saml_slo_url
        acs = self.s.saml_acs_url or ""
        return acs[:-4] + "/slo" if acs.endswith("/acs") else acs.rstrip("/") + "/slo"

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
                body = self._fetch(url)
                sso, certs = parse_idp_metadata(body, self.s.saml_idp_entity_id)
                self._metadata = (time.time(), sso, certs, parse_idp_slo(body, self.s.saml_idp_entity_id))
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

    def idp_slo(self) -> tuple[str | None, str | None]:
        """The IdP's SingleLogoutService (Location, ResponseLocation), or (None, None) without single logout."""
        if self.s.saml_idp_slo_url:
            return self.s.saml_idp_slo_url, self.s.saml_idp_slo_url
        if self.s.saml_idp_metadata_url:
            try:
                self._idp()
            except SSOError:
                return None, None
            if self._metadata:
                return self._metadata[3]
        return None, None

    # ------------------------------------------------------------ requests (HTTP-Redirect)
    def _redirect(self, url: str, kind: str, xml: str, relay_state: str | None) -> str:
        """``url`` with the message, signed over the exact query bytes when we have a key."""
        pairs = [(kind, _deflate(xml))] + ([("RelayState", relay_state)] if relay_state else [])
        if self.key is not None:
            pairs.append(("SigAlg", RSA_SHA256))
            signed = urlencode(pairs)
            signature = self.key.sign(signed.encode(), asym_padding.PKCS1v15(), hashes.SHA256())
            query = signed + "&Signature=" + quote_plus(base64.b64encode(signature).decode())
        else:
            query = urlencode(pairs)
        return url + ("&" if "?" in url else "?") + query

    def authn_request_url(self, request_id: str, relay_state: str) -> str:
        sso_url, _ = self._idp()
        issued = _now().strftime("%Y-%m-%dT%H:%M:%SZ")
        xml = (f'<samlp:AuthnRequest xmlns:samlp="{PROTOCOL}" xmlns:saml="{ASSERTION}" ID={quoteattr(request_id)}'
               f' Version="2.0" IssueInstant="{issued}" Destination={quoteattr(sso_url)}'
               f' ProtocolBinding="{POST_BINDING}" AssertionConsumerServiceURL={quoteattr(self.s.saml_acs_url)}>'
               f"<saml:Issuer>{escape(self.s.saml_sp_entity_id)}</saml:Issuer>"
               f'<samlp:NameIDPolicy AllowCreate="true"/></samlp:AuthnRequest>')
        return self._redirect(sso_url, "SAMLRequest", xml, relay_state)

    def logout_request_url(self, request_id: str, name_id: str, name_id_format: str | None,
                           session_index: str | None) -> str | None:
        slo, _ = self.idp_slo()
        if not slo or self.key is None:  # single logout needs our key: unsigned logout messages are refused
            return None
        now = _now()
        fmt = f" Format={quoteattr(name_id_format)}" if name_id_format else ""
        index = f"<samlp:SessionIndex>{escape(session_index)}</samlp:SessionIndex>" if session_index else ""
        xml = (f'<samlp:LogoutRequest xmlns:samlp="{PROTOCOL}" xmlns:saml="{ASSERTION}" ID={quoteattr(request_id)}'
               f' Version="2.0" IssueInstant="{now.strftime("%Y-%m-%dT%H:%M:%SZ")}" Destination={quoteattr(slo)}'
               f' NotOnOrAfter="{(now + dt.timedelta(seconds=LOGOUT_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")}">'
               f"<saml:Issuer>{escape(self.s.saml_sp_entity_id)}</saml:Issuer>"
               f"<saml:NameID{fmt}>{escape(name_id)}</saml:NameID>{index}</samlp:LogoutRequest>")
        return self._redirect(slo, "SAMLRequest", xml, None)

    def logout_response_url(self, in_response_to: str | None, relay_state: str | None, ok: bool) -> str | None:
        _, response_location = self.idp_slo()
        if not response_location:
            return None
        code = SUCCESS if ok else "urn:oasis:names:tc:SAML:2.0:status:Requester"
        reply_to = f" InResponseTo={quoteattr(in_response_to)}" if in_response_to else ""
        xml = (f'<samlp:LogoutResponse xmlns:samlp="{PROTOCOL}" xmlns:saml="{ASSERTION}"'
               f' ID="_{secrets.token_hex(20)}" Version="2.0" IssueInstant="{_now().strftime("%Y-%m-%dT%H:%M:%SZ")}"'
               f" Destination={quoteattr(response_location)}{reply_to}>"
               f"<saml:Issuer>{escape(self.s.saml_sp_entity_id)}</saml:Issuer>"
               f'<samlp:Status><samlp:StatusCode Value="{code}"/></samlp:Status></samlp:LogoutResponse>')
        return self._redirect(response_location, "SAMLResponse", xml, relay_state)

    def metadata(self) -> str:
        keys = ""
        if self.cert:
            info = (f'<ds:KeyInfo xmlns:ds="{DSIG}"><ds:X509Data><ds:X509Certificate>{_cert_body(self.cert)}'
                    "</ds:X509Certificate></ds:X509Data></ds:KeyInfo>")
            methods = "".join(f'<md:EncryptionMethod Algorithm="{a}"/>' for a in (
                XENC11 + "aes256-gcm", XENC11 + "aes128-gcm", XENC + "aes256-cbc", XENC + "aes128-cbc",
                XENC + "rsa-oaep-mgf1p", XENC11 + "rsa-oaep"))
            keys = (f'<md:KeyDescriptor use="signing">{info}</md:KeyDescriptor>'
                    f'<md:KeyDescriptor use="encryption">{info}{methods}</md:KeyDescriptor>')
        signed = "true" if self.key is not None else "false"
        # single logout only with our key: an IdP signs its logout messages and expects ours signed too
        slo = (f'<md:SingleLogoutService Binding="{REDIRECT_BINDING}" Location={quoteattr(self.slo_url)}/>'
               f'<md:SingleLogoutService Binding="{POST_BINDING}" Location={quoteattr(self.slo_url)}/>'
               if self.key is not None else "")
        return (f'<?xml version="1.0"?>\n<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata"'
                f" entityID={quoteattr(self.s.saml_sp_entity_id)}>"
                f'<md:SPSSODescriptor AuthnRequestsSigned="{signed}" WantAssertionsSigned="true"'
                f' protocolSupportEnumeration="{PROTOCOL}">{keys}{slo}'
                f"<md:NameIDFormat>urn:oasis:names:tc:SAML:2.0:nameid-format:persistent</md:NameIDFormat>"
                f'<md:AssertionConsumerService Binding="{POST_BINDING}" Location={quoteattr(self.s.saml_acs_url)}'
                f' index="0" isDefault="true"/></md:SPSSODescriptor></md:EntityDescriptor>\n')

    # ------------------------------------------------------------ encrypted assertions
    def _decrypt(self, encrypted: etree._Element) -> etree._Element:
        """The Assertion inside an EncryptedAssertion, parsed in its namespace context. Every failure gives the
        same error: an attacker must not learn which step failed (padding oracles)."""
        if self.key is None:
            raise SSOError("failed", "the assertion is encrypted but no SAML_SP_PRIVATE_KEY is configured: set one "
                                     "or turn assertion encryption off at the IdP")
        data = encrypted.find("xenc:EncryptedData", NS)
        method = data.find("xenc:EncryptionMethod", NS) if data is not None else None
        algorithm = method.get("Algorithm") if method is not None else None
        ek = encrypted.find(".//xenc:EncryptedKey", NS)
        km = ek.find("xenc:EncryptionMethod", NS) if ek is not None else None
        key_alg = km.get("Algorithm") if km is not None else None
        if key_alg == XENC + "rsa-1_5":
            raise SSOError("failed", "RSA 1.5 key transport is refused (padding-oracle attacks): use RSA-OAEP at the "
                                     "IdP")
        if key_alg not in (XENC + "rsa-oaep-mgf1p", XENC11 + "rsa-oaep") or algorithm not in {**_AES_CBC, **_AES_GCM}:
            raise SSOError("failed", f"unsupported assertion encryption: {str(key_alg)[-40:]} / "
                                     f"{str(algorithm)[-40:]}")
        try:
            digest_el = km.find("ds:DigestMethod", NS)
            digest = _DIGESTS[digest_el.get("Algorithm")] if digest_el is not None else hashes.SHA1
            mgf_el = km.find("xenc11:MGF", NS)
            mgf = _MGFS[mgf_el.get("Algorithm")] if mgf_el is not None and key_alg == XENC11 + "rsa-oaep" \
                else hashes.SHA1
            wrapped = base64.b64decode("".join(ek.findtext("xenc:CipherData/xenc:CipherValue", "", NS).split()))
            cek = self.key.decrypt(wrapped, asym_padding.OAEP(mgf=asym_padding.MGF1(mgf()), algorithm=digest(),
                                                              label=None))
            body = base64.b64decode("".join(data.findtext("xenc:CipherData/xenc:CipherValue", "", NS).split()))
            if algorithm in _AES_GCM:
                if len(cek) != _AES_GCM[algorithm]:
                    raise ValueError("key size")
                plain = AESGCM(cek).decrypt(body[:12], body[12:], None)
            else:
                if len(cek) != _AES_CBC[algorithm] or len(body) < 32 or len(body) % 16:
                    raise ValueError("key or block size")
                decryptor = Cipher(algorithms.AES(cek), modes.CBC(body[:16])).decryptor()
                padded = decryptor.update(body[16:]) + decryptor.finalize()
                pad = padded[-1]
                if not 1 <= pad <= 16:
                    raise ValueError("padding")
                plain = padded[:-pad]  # XML Encryption padding: only the last byte is defined
        except Exception as exc:
            raise SSOError("failed", "the encrypted assertion could not be decrypted with our key") from exc
        if plain.lstrip().startswith(b"<?xml"):
            plain = plain.split(b"?>", 1)[1]
        # parse in the namespace context of the EncryptedAssertion, as XML Encryption says
        declarations = "".join(f' xmlns:{k}="{escape(v)}"' if k else f' xmlns="{escape(v)}"'
                               for k, v in encrypted.nsmap.items())
        holder = _parse(f"<holder{declarations}>".encode() + plain + b"</holder>")
        children = list(holder)
        if len(children) != 1 or children[0].tag != f"{{{ASSERTION}}}Assertion" or (holder.text or "").strip():
            raise SSOError("failed", "the encrypted assertion does not hold exactly one Assertion")
        return children[0]

    def verify_redirect(self, query: str, kind: str) -> bytes:
        """An HTTP-Redirect message from the IdP, signed with its key over the exact query bytes; the XML."""
        pairs = _raw_query_pairs(query)
        if kind not in pairs or "Signature" not in pairs or "SigAlg" not in pairs:
            raise SSOError("failed", f"the {kind} is not signed (the IdP must sign logout messages)")
        sig_alg = unquote_plus(pairs["SigAlg"])
        if sig_alg not in _REDIRECT_SIG_ALGS:
            raise SSOError("failed", f"unsupported signature algorithm: {sig_alg[-40:]}")
        signed = "&".join(f"{n}={pairs[n]}" for n in (kind, "RelayState", "SigAlg") if n in pairs).encode()
        try:
            signature = base64.b64decode(unquote_plus(pairs["Signature"]), validate=False)
        except ValueError as exc:
            raise SSOError("failed", "the signature is not base64") from exc
        for pem in self._idp()[1]:
            public = x509.load_pem_x509_certificate(pem.encode()).public_key()
            try:
                public.verify(signature, signed, asym_padding.PKCS1v15(), _REDIRECT_SIG_ALGS[sig_alg]())
                return _inflate(unquote_plus(pairs[kind]))
            except (CryptoInvalidSignature, TypeError, ValueError):
                continue
        raise SSOError("failed", "the SAML signature is invalid or not from the configured IdP certificate")

    def verify_posted(self, value: str, tag: str) -> etree._Element:
        """An HTTP-POST message from the IdP, with an enveloped XML signature; only the signed XML is returned."""
        from signxml import InvalidInput, InvalidSignature, SignatureConfiguration, XMLVerifier

        try:
            raw = base64.b64decode(value, validate=False)
        except ValueError as exc:
            raise SSOError("failed", "the SAML message is not base64") from exc
        if len(raw) > MAX_RESPONSE_BYTES:
            raise SSOError("failed", "the SAML message is too large")
        root = _parse(raw)
        if root.tag != f"{{{PROTOCOL}}}{tag}" or root.find("ds:Signature", NS) is None:
            raise SSOError("failed", f"not a signed {tag}")
        for cert in self._idp()[1]:
            try:
                signed = XMLVerifier().verify(raw, x509_cert=cert, expect_config=SignatureConfiguration(
                    location="./", expect_references=1)).signed_xml
            except (InvalidSignature, InvalidInput):
                continue
            if signed.tag == f"{{{PROTOCOL}}}{tag}":
                return signed
        raise SSOError("failed", "the SAML signature is invalid or not from the configured IdP certificate")

    # ------------------------------------------------------------ response
    def _verified(self, raw: bytes) -> etree._Element:
        """The signed assertion, from the signed XML only."""
        try:
            return self._verified_with(raw, self._idp()[1])
        except SSOError as exc:
            if not exc.reason.startswith("the SAML signature") or self.pinned or not self.s.saml_idp_metadata_url:
                raise
            return self._verified_with(raw, self._idp(refresh=True)[1])  # the IdP may have rotated its key

    def _verified_with(self, raw: bytes, certificates: list[str], decrypted: bool = False) -> etree._Element:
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
        encrypted = root.findall(".//saml:EncryptedAssertion", NS)
        if encrypted:
            if len(encrypted) != 1 or len(root.findall("saml:EncryptedAssertion", NS)) != 1 \
                    or root.findall(".//saml:Assertion", NS):
                raise SSOError("failed", "the response must carry exactly one assertion, directly in the Response")
        elif self.s.saml_require_encrypted_assertions and not decrypted:
            raise SSOError("failed", "the assertion is not encrypted (SAML_REQUIRE_ENCRYPTED_ASSERTIONS)")
        elif len(root.findall(".//saml:Assertion", NS)) != 1 or len(root.findall("saml:Assertion", NS)) != 1:
            raise SSOError("failed", "the response must carry exactly one assertion, directly in the Response")
        response_signed = root.find("ds:Signature", NS) is not None
        if encrypted and not response_signed:
            # only the assertion is signed, inside the encryption: decrypt, then check its signature as usual
            root.replace(encrypted[0], self._decrypt(encrypted[0]))
            return self._verified_with(etree.tostring(root), certificates, decrypted=True)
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
                inner = signed.find("saml:EncryptedAssertion", NS)
                # the Response signature covers the encrypted form: what it decrypts to is covered too
                assertion = self._decrypt(inner) if inner is not None else signed.find("saml:Assertion", NS)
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
        authn = assertion.find("saml:AuthnStatement", NS)
        index = authn.get("SessionIndex") if authn is not None else None
        name_format = subject.find("saml:NameID", NS).get("Format")
        return SamlAssertion(name_id.strip(), attributes, assertion_id, request_id, expires.timestamp(),
                             index if index and len(index) <= 255 else None,
                             name_format if name_format and len(name_format) <= 255 else None)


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

    def logout_url(self, claims: dict | None = None) -> str | None:
        """A LogoutRequest to the IdP for the session these token claims describe; None without single logout
        (the IdP session then stays, docs/SSO.md#saml)."""
        claims = claims or {}
        user_id = claims.get("sub")
        subject = self.db.identity_subject(str(user_id), self.issuer) if user_id else None
        if not subject:
            return None
        request_id = "_" + secrets.token_hex(20)
        url = self.sp.logout_request_url(request_id, subject, claims.get("inf"), claims.get("isid"))
        if url:
            self.db.put_pending("saml_logout", request_id, {"user_id": user_id}, LOGOUT_SECONDS)
        return url

    def _logout_checks(self, root: etree._Element, tag: str) -> None:
        if root.tag != f"{{{PROTOCOL}}}{tag}":
            raise SSOError("failed", f"not a SAML {tag}: {etree.QName(root).localname}")
        issuer = (root.findtext("saml:Issuer", namespaces=NS) or "").strip()
        if issuer != self.settings.saml_idp_entity_id:
            raise SSOError("failed", f"the {tag} is from another issuer: {issuer[:80]!r}")
        destination = root.get("Destination")
        if destination is not None and destination != self.sp.slo_url:
            raise SSOError("failed", f"the {tag} is addressed to another service")

    def idp_logout(self, message: str, relay_state: str | None, raw_query: str | None) -> tuple[dict, str | None]:
        """A LogoutRequest from the IdP (HTTP-Redirect with ``raw_query``, else HTTP-POST): end the sessions it
        names. Returns what happened and the LogoutResponse URL to send the browser to."""
        if self.sp.key is None:
            raise SSOError("failed", "single logout is off: it needs SAML_SP_PRIVATE_KEY and SAML_SP_CERTIFICATE")
        root = _parse(self.sp.verify_redirect(raw_query, "SAMLRequest")) if raw_query is not None \
            else self.sp.verify_posted(message, "LogoutRequest")
        self._logout_checks(root, "LogoutRequest")
        now = _now()
        skew = dt.timedelta(seconds=CLOCK_SKEW_SECONDS)
        not_after = _time(root.get("NotOnOrAfter"), "NotOnOrAfter")
        issued = _time(root.get("IssueInstant"), "IssueInstant")
        if (not_after and now - skew >= not_after) or (issued and now - issued > dt.timedelta(seconds=LOGOUT_SECONDS)
                                                       + skew):
            raise SSOError("expired", "the LogoutRequest has expired")
        request_id = root.get("ID")
        if not request_id or len(request_id) > 255:
            raise SSOError("failed", "the LogoutRequest has no ID")
        if not self.db.remember_logout_jti("saml-logout:" + self.issuer, request_id, LOGOUT_SECONDS + 120):
            raise SSOError("failed", "LogoutRequest replayed (its ID was already used)")
        name_id = (root.findtext("saml:NameID", namespaces=NS) or "").strip()
        if not name_id:
            raise SSOError("failed", "the LogoutRequest has no NameID (encrypted NameIDs are not supported)")
        indexes = [i.text.strip() for i in root.findall("samlp:SessionIndex", NS) if i.text and i.text.strip()]
        identity = self.db.get_identity(self.issuer, name_id)
        ttl = self.settings.access_token_minutes * 60 + CLOCK_SKEW_SECONDS
        if indexes:
            for index in indexes[:20]:
                self.db.revoke_idp_session(self.issuer, index, ttl)
            scope = "session"
        elif identity:
            self.db.bump_token_version(identity["user_id"])
            scope = "all_sessions"
        else:
            scope = "unknown_subject"
        outcome = {"scope": scope, "user_id": identity["user_id"] if identity else None, "sessions": len(indexes)}
        return outcome, self.sp.logout_response_url(request_id, relay_state, ok=True)

    def logout_answered(self, message: str, raw_query: str | None) -> dict:
        """The IdP's LogoutResponse to our LogoutRequest. The copilot session ended already; this only reports
        whether the IdP session did. Signed (checked) or not, it changes nothing here."""
        if self.sp.key is None:
            raise SSOError("failed", "single logout is off: it needs SAML_SP_PRIVATE_KEY and SAML_SP_CERTIFICATE")
        signed = bool(raw_query and "Signature=" in raw_query) or None
        if raw_query is not None:
            xml = self.sp.verify_redirect(raw_query, "SAMLResponse") if signed else \
                _inflate(unquote_plus(_raw_query_pairs(raw_query).get("SAMLResponse", "")))
            root = _parse(xml)
        else:
            try:
                root, signed = self.sp.verify_posted(message, "LogoutResponse"), True
            except SSOError:
                root, signed = _parse(base64.b64decode(message, validate=False)), False
        self._logout_checks(root, "LogoutResponse")
        pending = self.db.take_pending("saml_logout", root.get("InResponseTo") or "")
        if pending is None:
            raise SSOError("expired", "the LogoutResponse answers no logout request of ours")
        status = root.find("samlp:Status/samlp:StatusCode", NS)
        value = (status.get("Value") if status is not None else None) or "no status"
        return {"user_id": pending["user_id"], "status": value.rsplit(":", 1)[-1], "signed": bool(signed)}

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
                                                   "attributes": assertion.attributes,
                                                   "session_index": assertion.session_index,
                                                   "name_id_format": assertion.name_id_format}, HANDOFF_SECONDS)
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
        result = self._sign_in(self.issuer, subject, profile, access)
        result.idp_session = handoff.get("session_index")
        result.idp_name_format = handoff.get("name_id_format")
        return result
