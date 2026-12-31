"""A fake SAML identity provider for tests: signs real responses with its own key."""

from __future__ import annotations

import base64
import datetime as dt
import uuid
import zlib
from urllib.parse import parse_qs, urlparse

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from lxml import etree
from signxml import XMLSigner

P = "urn:oasis:names:tc:SAML:2.0:protocol"
A = "urn:oasis:names:tc:SAML:2.0:assertion"
DS = "http://www.w3.org/2000/09/xmldsig#"
ENTITY = "https://idp.example.com/saml"
SSO_URL = "https://idp.example.com/saml/sso"
SP_ENTITY = "https://copilot.example.com/api/auth/saml/metadata"
ACS = "http://testserver/api/auth/saml/acs"


def keypair(cn: str = "idp"):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.UTC)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=365)).sign(key, hashes.SHA256()))
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    return key_pem, cert.public_bytes(serialization.Encoding.PEM).decode()


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeSamlIdp:
    def __init__(self):
        self.key, self.cert = keypair()

    def settings(self, **extra) -> dict:
        return {"saml_idp_entity_id": ENTITY, "saml_idp_sso_url": SSO_URL, "saml_idp_certificate": self.cert,
                "saml_sp_entity_id": SP_ENTITY, "saml_acs_url": ACS, "oidc_allow_http": True, **extra}

    @staticmethod
    def request_of(location: str) -> tuple[str, str]:
        """The AuthnRequest ID and RelayState from the redirect to the IdP."""
        q = parse_qs(urlparse(location).query)
        xml = zlib.decompress(base64.b64decode(q["SAMLRequest"][0]), -15)
        root = etree.fromstring(xml)
        assert root.get("AssertionConsumerServiceURL") == ACS
        assert root.findtext(f"{{{A}}}Issuer") == SP_ENTITY
        return root.get("ID"), q["RelayState"][0]

    def assertion(self, *, request_id: str | None, subject="u-1001", email="gina@helix.example",
                  groups=("/finance",), issuer=ENTITY, audience=SP_ENTITY, recipient=ACS, minutes=5,
                  not_before_minutes=-1, assertion_id=None, name="Gina Ortiz") -> etree._Element:
        now = dt.datetime.now(dt.UTC)
        root = etree.Element(f"{{{A}}}Assertion", nsmap={"saml": A},
                             ID=assertion_id or "_" + uuid.uuid4().hex, Version="2.0", IssueInstant=_iso(now))
        etree.SubElement(root, f"{{{A}}}Issuer").text = issuer
        etree.SubElement(root, f"{{{DS}}}Signature", Id="placeholder", nsmap={"ds": DS})
        subj = etree.SubElement(root, f"{{{A}}}Subject")
        etree.SubElement(subj, f"{{{A}}}NameID").text = subject
        sc = etree.SubElement(subj, f"{{{A}}}SubjectConfirmation", Method="urn:oasis:names:tc:SAML:2.0:cm:bearer")
        data = etree.SubElement(sc, f"{{{A}}}SubjectConfirmationData", Recipient=recipient,
                                NotOnOrAfter=_iso(now + dt.timedelta(minutes=minutes)))
        if request_id:
            data.set("InResponseTo", request_id)
        cond = etree.SubElement(root, f"{{{A}}}Conditions", NotBefore=_iso(now + dt.timedelta(
            minutes=not_before_minutes)), NotOnOrAfter=_iso(now + dt.timedelta(minutes=minutes)))
        etree.SubElement(etree.SubElement(cond, f"{{{A}}}AudienceRestriction"), f"{{{A}}}Audience").text = audience
        etree.SubElement(root, f"{{{A}}}AuthnStatement", AuthnInstant=_iso(now))
        stmt = etree.SubElement(root, f"{{{A}}}AttributeStatement")
        for attr, values in (("email", [email] if email else []), ("displayName", [name]), ("groups", groups)):
            if values is None:
                continue
            el = etree.SubElement(stmt, f"{{{A}}}Attribute", Name=attr)
            for v in values:
                etree.SubElement(el, f"{{{A}}}AttributeValue").text = v
        return root

    def sign(self, element: etree._Element, key=None, cert=None) -> etree._Element:
        return XMLSigner(c14n_algorithm="http://www.w3.org/2001/10/xml-exc-c14n#").sign(
            element, key=key or self.key, cert=cert or self.cert)

    def response(self, assertion: etree._Element | None, *, request_id: str | None, sign_assertion=True,
                 sign_response=False, status="urn:oasis:names:tc:SAML:2.0:status:Success", key=None,
                 destination=ACS) -> etree._Element:
        now = dt.datetime.now(dt.UTC)
        root = etree.Element(f"{{{P}}}Response", nsmap={"samlp": P, "saml": A}, ID="_" + uuid.uuid4().hex,
                             Version="2.0", IssueInstant=_iso(now), Destination=destination)
        if request_id:
            root.set("InResponseTo", request_id)
        etree.SubElement(root, f"{{{A}}}Issuer").text = ENTITY
        if sign_response:
            etree.SubElement(root, f"{{{DS}}}Signature", Id="placeholder", nsmap={"ds": DS})
        etree.SubElement(etree.SubElement(root, f"{{{P}}}Status"), f"{{{P}}}StatusCode", Value=status)
        if assertion is not None:
            if sign_assertion:
                assertion = self.sign(assertion, key=key)
            else:
                assertion.remove(assertion.find(f"{{{DS}}}Signature"))
            root.append(assertion)
        if sign_response:
            root = self.sign(root, key=key)
        return root

    @staticmethod
    def encode(response: etree._Element | bytes) -> str:
        raw = response if isinstance(response, bytes) else etree.tostring(response)
        return base64.b64encode(raw).decode()


def metadata(entity: str, certs: list[str], sso: str = SSO_URL) -> bytes:
    keys = "".join(
        '<md:KeyDescriptor use="signing"><ds:KeyInfo><ds:X509Data><ds:X509Certificate>'
        + "".join(c.strip().splitlines()[1:-1]) + "</ds:X509Certificate></ds:X509Data></ds:KeyInfo></md:KeyDescriptor>"
        for c in certs)
    return (f'<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" xmlns:ds="{DS}" '
            f'entityID="{entity}"><md:IDPSSODescriptor protocolSupportEnumeration="{P}">{keys}'
            '<md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" '
            'Location="https://idp.example.com/post"/>'
            '<md:SingleSignOnService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect" '
            f'Location="{sso}"/></md:IDPSSODescriptor></md:EntityDescriptor>').encode()
