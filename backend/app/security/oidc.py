"""Single sign-on with OpenID Connect: the authorization code flow with PKCE.

A sign-in, step by step (OIDC Core 1.0, RFC 7636 PKCE, RFC 9207 issuer identification, RFC 9700):

1. ``GET /api/auth/oidc/login`` starts a *transaction* with three random values, kept in a signed,
   ten-minute cookie: ``state`` ties the callback to this browser (login CSRF), ``nonce`` ties the ID
   token to this sign-in (replay), and the PKCE verifier ties the code to this client (interception).
   The browser goes to the identity provider (IdP) with the PKCE challenge.
2. The IdP signs the user in and redirects to ``/api/auth/oidc/callback?code&state[&iss]``.
3. The callback checks ``state`` and ``iss``, exchanges the code at the token endpoint (verifier and
   client secret, server to server), and validates the ID token: signature with the IdP's published key
   (asymmetric algorithms only), issuer, audience and azp, expiry, nonce.
4. The user's IdP groups are mapped to departments, role and clearance (no mapped group: no access),
   the account is found by (issuer, subject) or created, and a normal session cookie is issued.

Accounts are keyed by (issuer, subject), never by email: an email claim can change, be unverified or be
chosen by the user at some IdPs (the "nOAuth" class of account takeovers). Linking an IdP account to an
existing local account by email is opt-in and needs a verified email.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode, urlparse

import httpx
import jwt

from app.config import GroupGrant, Settings
from app.db import Database
from app.security.rbac import Classification, Role

logger = logging.getLogger(__name__)

# Asymmetric signatures only. "none" is never accepted, and HS* would let anyone who holds the client
# secret mint ID tokens (and invites the RS256/HS256 key-confusion attack).
SIGNING_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA")
BACKCHANNEL_EVENT = "http://schemas.openid.net/event/backchannel-logout"
LOGOUT_TOKEN_MAX_AGE = 600  # seconds: older logout tokens are refused, and their jti is remembered this long
SSO_PASSWORD_HASH = "!sso"  # not a valid scrypt hash: accounts created by SSO can never use a password
TRANSACTION_SECONDS = 600
CLOCK_SKEW_SECONDS = 60
METADATA_TTL_SECONDS = 3600
JWKS_MIN_REFRESH_SECONDS = 60  # an unknown key id refetches the JWKS at most once a minute
MAX_RESPONSE_BYTES = 1_000_000
# After a connection failure or timeout, IdP calls fail at once for this long. Otherwise, while the IdP hangs, every
# sign-in would hold one of the API's worker threads for the whole timeout, password sign-ins included.
IDP_COOLDOWN_SECONDS = 15
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_ROLE_RANK = (Role.EMPLOYEE, Role.MANAGER, Role.DPO, Role.ADMIN)
_CANCEL_ERRORS = frozenset({"access_denied", "login_required", "consent_required", "interaction_required"})

# What the user is told (the UI turns each code into a sentence). The reason goes to the audit log only.
ERROR_CODES = frozenset({"cancelled", "expired", "failed", "no_access", "account_exists", "email_unverified",
                         "disabled", "unavailable", "rate_limited"})


class SSOError(Exception):
    def __init__(self, code: str, reason: str):
        if code not in ERROR_CODES:
            code = "failed"
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason


@dataclass(frozen=True)
class ProviderMetadata:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    userinfo_endpoint: str | None
    end_session_endpoint: str | None
    signing_algorithms: tuple[str, ...]
    token_auth_methods: tuple[str, ...]


@dataclass(frozen=True)
class SsoAccess:
    role: str
    departments: tuple[str, ...]
    clearance: str
    groups: tuple[str, ...]  # the mapped groups that granted it

    def as_dict(self) -> dict:
        return {"role": self.role, "departments": list(self.departments), "clearance": self.clearance}


@dataclass
class SsoResult:
    user: dict
    how: str  # "existing" | "linked" | "created"
    access: SsoAccess
    previous: dict | None = None  # role/departments/clearance before this sign-in, if they changed
    events: list[dict] = field(default_factory=list)
    idp_session: str | None = None  # the IdP's "sid" (SAML: SessionIndex): a logout for it ends this session
    idp_name_format: str | None = None  # SAML: the NameID Format, repeated in our LogoutRequest


# ------------------------------------------------------------------ helpers
def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def pkce_challenge(verifier: str) -> str:
    return _b64url(hashlib.sha256(verifier.encode("ascii")).digest())


def claim_at(claims: Mapping[str, Any], path: str) -> Any:
    """A claim by name ("groups", "https://example.com/groups") or dotted path ("realm_access.roles")."""
    if path in claims:
        return claims[path]
    value: Any = claims
    for part in path.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return value


def extract_groups(claims: Mapping[str, Any], path: str) -> list[str] | None:
    """The user's groups, or None when the claim is absent (as opposed to an empty list)."""
    value = claim_at(claims, path)
    if value is None:
        return None
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return None
    return [v for v in value if isinstance(v, str)][:2000]


def resolve_access(groups: list[str], mapping: Mapping[str, GroupGrant], default_clearance: str) -> SsoAccess | None:
    """Merge the grants of the user's mapped groups; None when no group is mapped (fail closed).

    Group names match exactly. Departments add up; the highest role and clearance win; with no clearance
    granted, ``default_clearance`` applies.
    """
    matched = sorted({g for g in groups if g in mapping})
    if not matched:
        return None
    grants = [mapping[g] for g in matched]
    departments = tuple(sorted({d for g in grants for d in g.departments}))
    role = max((Role(g.role) for g in grants if g.role), key=_ROLE_RANK.index, default=Role.EMPLOYEE)
    levels = [Classification.parse(g.clearance) for g in grants if g.clearance]
    clearance = max(levels) if levels else Classification.parse(default_clearance)
    return SsoAccess(role.value, departments, clearance.label, tuple(matched))


_EMAIL = re.compile(r"^[^@\s]{1,64}@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


def clean_email(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value if len(value) <= 254 and _EMAIL.match(value) else None


def display_name(profile: Mapping[str, Any]) -> str | None:
    name = profile.get("name")
    if not isinstance(name, str) or not name.strip():
        parts = [profile.get("given_name"), profile.get("family_name")]
        name = " ".join(p for p in parts if isinstance(p, str))
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    return name[:120] or None


def is_verified(value: Any) -> bool:
    return value is True or (isinstance(value, str) and value.lower() == "true")  # some IdPs send "true"


def _host(url: str) -> str:
    return urlparse(url).netloc


# ------------------------------------------------------- signed transaction
class TransactionCodec:
    """The per-sign-in secrets, in a cookie signed with a key derived from JWT_SECRET (its own purpose, so a
    transaction can never pass for a session token or the other way round)."""

    def __init__(self, secret: str):
        self._key = hmac.new(secret.encode(), b"oidc-transaction-v1", hashlib.sha256).digest()

    @staticmethod
    def new() -> dict:
        return {"state": _b64url(secrets.token_bytes(32)), "nonce": _b64url(secrets.token_bytes(32)),
                "verifier": _b64url(secrets.token_bytes(48))}  # 64 chars; PKCE allows 43-128

    def encode(self, tx: dict, now: float | None = None) -> str:
        now = int(time.time() if now is None else now)
        return jwt.encode({**tx, "typ": "oidc-tx", "iat": now, "exp": now + TRANSACTION_SECONDS}, self._key,
                          algorithm="HS256")

    def decode(self, value: str | None) -> dict:
        if not value:
            raise SSOError("expired", "no sign-in cookie: it expired, cookies are blocked, or another browser "
                                      "finished the sign-in")
        try:
            data = jwt.decode(value, self._key, algorithms=["HS256"], options={"require": ["exp", "iat"]})
        except jwt.ExpiredSignatureError as exc:
            raise SSOError("expired", "the sign-in took longer than 10 minutes") from exc
        except jwt.PyJWTError as exc:
            raise SSOError("failed", f"sign-in cookie rejected: {exc}") from exc
        if data.get("typ") != "oidc-tx" or not all(isinstance(data.get(k), str) for k in ("state", "nonce",
                                                                                           "verifier")):
            raise SSOError("failed", "sign-in cookie is not a transaction")
        return data


# ---------------------------------------------------------------- the IdP
class OIDCClient:
    """Talks to one OpenID provider: discovery, keys, code exchange, ID token validation, userinfo."""

    def __init__(self, settings: Settings, http: httpx.Client | None = None):
        if not settings.oidc_issuer or not settings.oidc_client_id or not settings.oidc_redirect_uri:
            raise ValueError("OIDC is not configured")
        self.settings = settings
        self.issuer = settings.oidc_issuer
        self.client_id = settings.oidc_client_id
        self.redirect_uri = settings.oidc_redirect_uri
        self.discovery_url = (settings.oidc_discovery_url
                              or self.issuer.rstrip("/") + "/.well-known/openid-configuration")
        self.http = http or httpx.Client(timeout=httpx.Timeout(10.0), follow_redirects=False)
        self._lock = threading.Lock()
        self._meta: ProviderMetadata | None = None
        self._meta_at = 0.0
        self._jwks: list[dict] = []
        self._jwks_at = 0.0
        self._down_until = 0.0

    # -- transport
    def _request(self, method: str, url: str, **kwargs: Any) -> tuple[int, Any]:
        with self._lock:
            wait = self._down_until - time.monotonic()
        if wait > 0:
            raise SSOError("unavailable", f"{_host(url)} unreachable; next attempt in {math.ceil(wait)} s")
        body = bytearray()
        try:
            with self.http.stream(method, url, **kwargs) as resp:
                for chunk in resp.iter_bytes():
                    body += chunk
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise SSOError("unavailable", f"{_host(url)} sent more than {MAX_RESPONSE_BYTES} bytes")
                status = resp.status_code
        except httpx.TransportError as exc:  # refused, reset, timed out: the IdP is down or cut off
            with self._lock:
                self._down_until = time.monotonic() + IDP_COOLDOWN_SECONDS
            raise SSOError("unavailable", f"{_host(url)} unreachable: {type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            raise SSOError("unavailable", f"{_host(url)} failed: {type(exc).__name__}") from exc
        try:
            return status, json.loads(bytes(body)) if body else None
        except ValueError:
            return status, None

    def _url_allowed(self, url: Any) -> bool:
        if not isinstance(url, str):
            return False
        parsed = urlparse(url)
        if not parsed.hostname:
            return False
        return parsed.scheme == "https" or (parsed.scheme == "http" and (
            self.settings.oidc_allow_http or parsed.hostname in LOCAL_HOSTS))

    # -- discovery and keys
    def metadata(self) -> ProviderMetadata:
        with self._lock:
            if self._meta and time.monotonic() - self._meta_at < METADATA_TTL_SECONDS:
                return self._meta
        status, doc = self._request("GET", self.discovery_url, headers={"Accept": "application/json"})
        if status != 200 or not isinstance(doc, dict):
            raise SSOError("unavailable", f"discovery document: HTTP {status}")
        # OIDC Discovery 4.3: the document must name exactly the configured issuer (impersonation, mix-up)
        if doc.get("issuer") != self.issuer:
            raise SSOError("unavailable", f"discovery issuer {str(doc.get('issuer'))[:200]!r} is not OIDC_ISSUER")
        urls: dict[str, str | None] = {}
        for name in ("authorization_endpoint", "token_endpoint", "jwks_uri", "userinfo_endpoint",
                     "end_session_endpoint"):
            value = doc.get(name)
            required = name in ("authorization_endpoint", "token_endpoint", "jwks_uri")
            if value is None and not required:
                urls[name] = None
            elif not self._url_allowed(value):
                raise SSOError("unavailable", f"discovery {name} must be an https URL")
            else:
                urls[name] = value
        algs = doc.get("id_token_signing_alg_values_supported") or ["RS256"]
        methods = doc.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        meta = ProviderMetadata(
            issuer=self.issuer,
            authorization_endpoint=urls["authorization_endpoint"] or "",
            token_endpoint=urls["token_endpoint"] or "",
            jwks_uri=urls["jwks_uri"] or "",
            userinfo_endpoint=urls["userinfo_endpoint"],
            end_session_endpoint=urls["end_session_endpoint"],
            signing_algorithms=tuple(a for a in algs if isinstance(a, str)),
            token_auth_methods=tuple(m for m in methods if isinstance(m, str)),
        )
        with self._lock:
            self._meta, self._meta_at = meta, time.monotonic()
        return meta

    def _jwks_keys(self, *, refresh: bool) -> list[dict]:
        meta = self.metadata()
        with self._lock:
            age = time.monotonic() - self._jwks_at
            if self._jwks and age < (JWKS_MIN_REFRESH_SECONDS if refresh else METADATA_TTL_SECONDS):
                return self._jwks
        status, doc = self._request("GET", meta.jwks_uri, headers={"Accept": "application/json"})
        if status != 200 or not isinstance(doc, dict) or not isinstance(doc.get("keys"), list):
            raise SSOError("unavailable", f"JWKS: HTTP {status}")
        keys = [k for k in doc["keys"] if isinstance(k, dict)]
        with self._lock:
            self._jwks, self._jwks_at = keys, time.monotonic()
        return keys

    def _candidate_keys(self, kid: Any, alg: str) -> list[Any]:
        """Public keys that may have signed a token with this kid and alg (key rotation: refetch once)."""
        for refresh in (False, True):
            jwks = [k for k in self._jwks_keys(refresh=refresh)
                    if k.get("use", "sig") == "sig" and k.get("alg", alg) == alg
                    and (kid is None or k.get("kid") == kid)]
            keys = []
            for jwk in jwks:
                try:
                    keys.append(jwt.PyJWK(jwk, algorithm=alg).key)
                except jwt.PyJWTError:  # wrong key type for this alg
                    continue
            if keys:
                return keys
        raise SSOError("failed", f"no {alg} signing key {str(kid)[:80]!r} at the IdP")

    # -- the protocol
    def authorization_url(self, tx: dict) -> str:
        meta = self.metadata()
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": self.settings.oidc_scopes,
            "state": tx["state"],
            "nonce": tx["nonce"],
            "code_challenge": pkce_challenge(tx["verifier"]),
            "code_challenge_method": "S256",
        }
        sep = "&" if "?" in meta.authorization_endpoint else "?"
        return meta.authorization_endpoint + sep + urlencode(params)

    def exchange_code(self, code: str, verifier: str) -> dict:
        meta = self.metadata()
        data = {"grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
                "code_verifier": verifier}
        auth = None
        secret = self.settings.oidc_client_secret
        if not secret:
            data["client_id"] = self.client_id  # public client: PKCE is the proof
        elif "client_secret_basic" in meta.token_auth_methods:
            auth = (quote(self.client_id, safe=""), quote(secret, safe=""))  # RFC 6749 2.3.1
        else:
            data |= {"client_id": self.client_id, "client_secret": secret}
        status, body = self._request("POST", meta.token_endpoint, data=data, auth=auth,
                                     headers={"Accept": "application/json"})
        if status != 200 or not isinstance(body, dict):
            error = str(body.get("error"))[:60] if isinstance(body, dict) else ""
            # invalid_grant: the code expired or was already used (e.g. the callback page was reloaded)
            raise SSOError("expired" if error == "invalid_grant" else "failed",
                           f"token endpoint: HTTP {status} {error}".strip())
        if not isinstance(body.get("id_token"), str):
            raise SSOError("failed", "token response has no id_token (is 'openid' in the scopes?)")
        if body.get("access_token") and str(body.get("token_type", "")).lower() != "bearer":
            raise SSOError("failed", "token response is not a bearer token")
        return body

    def validate_id_token(self, id_token: str, nonce: str) -> dict:
        meta = self.metadata()
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError as exc:
            raise SSOError("failed", "malformed ID token") from exc
        alg = header.get("alg")
        if alg not in SIGNING_ALGORITHMS or alg not in meta.signing_algorithms:
            raise SSOError("failed", f"ID token algorithm {str(alg)[:20]!r} is not allowed")
        claims: dict | None = None
        for key in self._candidate_keys(header.get("kid"), alg):
            try:
                claims = jwt.decode(
                    id_token, key=key, algorithms=[alg], audience=self.client_id, issuer=self.issuer,
                    leeway=CLOCK_SKEW_SECONDS, options={"require": ["iss", "sub", "aud", "exp", "iat"]},
                )
                break
            except jwt.InvalidSignatureError:
                continue  # several keys without a kid: try the next
            except jwt.ExpiredSignatureError as exc:
                raise SSOError("expired", "ID token expired") from exc
            except jwt.PyJWTError as exc:
                raise SSOError("failed", f"ID token rejected: {exc}") from exc
        if claims is None:
            raise SSOError("failed", "ID token signature does not verify with the IdP's keys")
        audiences = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
        azp = claims.get("azp")
        if (len(audiences) > 1 or azp is not None) and azp != self.client_id:  # OIDC Core 3.1.3.7
            raise SSOError("failed", "ID token was issued to another client (azp)")
        if not hmac.compare_digest(str(claims.get("nonce", "")).encode(), nonce.encode()):
            raise SSOError("failed", "ID token nonce does not match this sign-in (replay?)")
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub or len(sub) > 255:
            raise SSOError("failed", "ID token has no usable subject")
        return claims

    def validate_logout_token(self, token: str) -> dict:
        """OpenID Connect Back-Channel Logout 1.0, section 2.6: a signed JWT from the IdP, not an ID token."""
        meta = self.metadata()
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise SSOError("failed", "malformed logout token") from exc
        alg = header.get("alg")
        if alg not in SIGNING_ALGORITHMS or alg not in meta.signing_algorithms:
            raise SSOError("failed", f"logout token algorithm {str(alg)[:20]!r} is not allowed")
        claims: dict | None = None
        for key in self._candidate_keys(header.get("kid"), alg):
            try:
                claims = jwt.decode(token, key=key, algorithms=[alg], audience=self.client_id, issuer=self.issuer,
                                    leeway=CLOCK_SKEW_SECONDS, options={"require": ["iss", "aud", "iat", "jti"]})
                break
            except jwt.InvalidSignatureError:
                continue
            except jwt.PyJWTError as exc:
                raise SSOError("failed", f"logout token rejected: {exc}") from exc
        if claims is None:
            raise SSOError("failed", "logout token signature does not verify with the IdP's keys")
        if not isinstance(claims.get("events"), dict) or not isinstance(claims["events"].get(BACKCHANNEL_EVENT), dict):
            raise SSOError("failed", "not a logout token (no back-channel logout event)")
        if "nonce" in claims:  # an ID token must never be accepted as a logout token
            raise SSOError("failed", "logout token must not contain a nonce")
        sub, sid = claims.get("sub"), claims.get("sid")
        if not (isinstance(sub, str) and sub) and not (isinstance(sid, str) and sid):
            raise SSOError("failed", "logout token names neither a subject nor a session")
        if not isinstance(claims["iat"], int | float) or claims["iat"] < time.time() - LOGOUT_TOKEN_MAX_AGE:
            raise SSOError("failed", "logout token is too old")
        audiences = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
        if len(audiences) > 1 and claims.get("azp") not in (None, self.client_id):
            raise SSOError("failed", "logout token was issued to another client (azp)")
        if not isinstance(claims["jti"], str) or not 0 < len(claims["jti"]) <= 255:
            raise SSOError("failed", "logout token has no usable jti")
        return claims

    def userinfo(self, access_token: str, subject: str) -> dict | None:
        meta = self.metadata()
        if not meta.userinfo_endpoint or not access_token:
            return None
        status, body = self._request("GET", meta.userinfo_endpoint, headers={
            "Authorization": f"Bearer {access_token}", "Accept": "application/json"})
        if status != 200 or not isinstance(body, dict):
            logger.warning("userinfo: HTTP %s", status)
            return None
        if body.get("sub") != subject:  # OIDC Core 5.3.4: guards against token substitution
            raise SSOError("failed", "userinfo is about another subject than the ID token")
        return body

    def logout_url(self, post_logout_redirect_uri: str) -> str | None:
        """RP-initiated logout, so the next "Sign in with SSO" asks for credentials again."""
        try:
            endpoint = self.metadata().end_session_endpoint
        except SSOError:
            return None
        if not endpoint:
            return None
        params = urlencode({"client_id": self.client_id, "post_logout_redirect_uri": post_logout_redirect_uri})
        return endpoint + ("&" if "?" in endpoint else "?") + params


# ----------------------------------------------------- sign-in orchestration
class SsoService:
    def __init__(self, settings: Settings, db: Database, client: OIDCClient | None = None):
        self.settings = settings
        self.db = db
        self.client = client or OIDCClient(settings)
        self.codec = TransactionCodec(settings.jwt_secret)

    @property
    def post_logout_redirect_uri(self) -> str:
        if self.settings.oidc_post_logout_redirect_uri:
            return self.settings.oidc_post_logout_redirect_uri
        parsed = urlparse(self.settings.oidc_redirect_uri or "")
        return f"{parsed.scheme}://{parsed.netloc}/"

    def logout_url(self, claims: dict | None = None) -> str | None:
        return self.client.logout_url(self.post_logout_redirect_uri)

    def begin(self) -> tuple[str, str]:
        """The IdP authorization URL, and the signed transaction for the cookie."""
        tx = self.codec.new()
        return self.client.authorization_url(tx), self.codec.encode(tx)

    def complete(self, params: Mapping[str, str], tx_cookie: str | None) -> SsoResult:
        tx = self.codec.decode(tx_cookie)
        state = params.get("state") or ""
        if not hmac.compare_digest(state.encode(), tx["state"].encode()):
            raise SSOError("failed", "state does not match this browser's sign-in (login CSRF?)")
        if params.get("error"):
            error = params["error"][:60]
            raise SSOError("cancelled" if error in _CANCEL_ERRORS else "failed",
                           f"IdP returned {error}: {params.get('error_description', '')[:200]}")
        meta = self.client.metadata()
        if "iss" in params and params["iss"] != meta.issuer:  # RFC 9207: response from another IdP (mix-up)
            raise SSOError("failed", "authorization response names another issuer")
        code = params.get("code")
        if not code:
            raise SSOError("failed", "no authorization code")
        tokens = self.client.exchange_code(code, tx["verifier"])
        claims = self.client.validate_id_token(tokens["id_token"], tx["nonce"])
        claim = self.settings.oidc_groups_claim
        groups = extract_groups(claims, claim)
        profile: dict = dict(claims)
        if groups is None or not claims.get("email"):
            info = self.client.userinfo(str(tokens.get("access_token") or ""), claims["sub"])
            if info:
                profile = {**info, **claims}  # the signed ID token wins
                if groups is None:
                    groups = extract_groups(info, claim)
        if groups is None:
            hint = " (Entra ID group overage: emit only groups assigned to the app)" \
                if "groups" in (claims.get("_claim_names") or {}) else ""
            groups = []
            reason = f"the IdP sent no {claim!r} claim{hint}"
        else:
            reason = f"none of the user's {len(groups)} groups is mapped: {groups[:10]}"
        access = resolve_access(groups, self.settings.oidc_group_mapping, self.settings.oidc_default_clearance)
        if access is None:
            self._revoke_if_known(meta.issuer, claims["sub"])
            raise SSOError("no_access", reason)
        result = self._sign_in(meta.issuer, claims["sub"], profile, access)
        sid = claims.get("sid")
        result.idp_session = sid if isinstance(sid, str) and 0 < len(sid) <= 255 else None
        return result

    def backchannel_logout(self, logout_token: str) -> dict:
        """The IdP ended a session: end the copilot sessions it covers.

        With ``sid``, only sessions started from that IdP session end (the person stays signed in elsewhere);
        with only ``sub``, every session of the account ends. A token is accepted once (``jti``).
        """
        claims = self.client.validate_logout_token(logout_token)
        issuer = self.client.issuer
        if not self.db.remember_logout_jti(issuer, claims["jti"], LOGOUT_TOKEN_MAX_AGE + CLOCK_SKEW_SECONDS):
            raise SSOError("failed", "logout token replayed (jti already used)")
        identity = self.db.get_identity(issuer, claims["sub"]) if isinstance(claims.get("sub"), str) else None
        sid = claims.get("sid") if isinstance(claims.get("sid"), str) else None
        if sid:
            self.db.revoke_idp_session(issuer, sid, self.settings.access_token_minutes * 60 + CLOCK_SKEW_SECONDS)
            scope = "session"
        elif identity:
            self.db.bump_token_version(identity["user_id"])
            scope = "all_sessions"
        else:
            scope = "unknown_subject"  # nobody here: still a valid request, answered 200 as the spec asks
        return {"scope": scope, "user_id": identity["user_id"] if identity else None, "sid": sid}

    def _revoke_if_known(self, issuer: str, subject: str) -> None:
        """Removed from every mapped group at the IdP: end the account's sessions and remove its access."""
        identity = self.db.get_identity(issuer, subject)
        if identity:
            self.db.update_user_access(identity["user_id"], Role.EMPLOYEE.value, [],
                                       Classification.PUBLIC.label)
            self.db.bump_token_version(identity["user_id"])

    def _sign_in(self, issuer: str, subject: str, profile: dict, access: SsoAccess) -> SsoResult:
        for attempt in range(2):
            try:
                user, how = self._find_or_create(issuer, subject, profile, access)
                break
            except sqlite3.IntegrityError:  # a concurrent first sign-in of the same account won the race
                if attempt:
                    raise SSOError("failed", "could not create the account") from None
        if not user["is_active"]:
            raise SSOError("disabled", "the account is disabled in the copilot")
        before = {"role": user["role"], "departments": sorted(user["departments"]), "clearance": user["clearance"]}
        changed = self.db.update_user_access(user["id"], access.role, list(access.departments), access.clearance)
        if how != "created":
            self._refresh_profile(user, profile)
        self.db.touch_identity(issuer, subject, list(access.groups))
        fresh = self.db.get_user(user["id"]) or user
        return SsoResult(user=fresh, how=how, access=access, previous=before if changed and how != "created" else None)

    def _find_or_create(self, issuer: str, subject: str, profile: dict, access: SsoAccess) -> tuple[dict, str]:
        identity = self.db.get_identity(issuer, subject)
        if identity:
            user = self.db.get_user(identity["user_id"])
            if user is None:
                raise SSOError("failed", "identity points to a deleted account")
            return user, "existing"
        email = clean_email(profile.get("email"))
        if not email:
            raise SSOError("failed", "the IdP sent no usable email address (is 'email' in the scopes?)")
        domain = email.rsplit("@", 1)[1]
        allowed = {d.lower().lstrip("@") for d in self.settings.oidc_allowed_email_domains}
        if allowed and domain not in allowed:
            raise SSOError("no_access", f"email domain {domain!r} is not in OIDC_ALLOWED_EMAIL_DOMAINS")
        verified = is_verified(profile.get("email_verified"))
        existing = self.db.get_user_by_email(email)
        if existing:
            if not self.settings.oidc_link_by_email:
                raise SSOError("account_exists", f"{email} has a local account and OIDC_LINK_BY_EMAIL is off")
            if not existing["is_active"]:
                raise SSOError("disabled", f"{email} is disabled in the copilot")
            if not verified:  # never link on an unverified email, whatever the settings
                raise SSOError("email_unverified", f"{email} is not verified at the IdP: not linking")
            if self.db.has_identity(existing["id"], issuer):
                raise SSOError("account_exists", f"{email} is already linked to another account at this IdP")
            self.db.add_identity(issuer, subject, existing["id"])
            return existing, "linked"
        if self.settings.oidc_require_verified_email and not verified:
            raise SSOError("email_unverified", f"{email} is not verified at the IdP")
        uid = self.db.create_sso_user(email, display_name(profile) or email.split("@")[0], SSO_PASSWORD_HASH,
                                      access.role, list(access.departments), access.clearance, issuer, subject)
        user = self.db.get_user(uid)
        if user is None:
            raise SSOError("failed", "could not create the account")
        return user, "created"

    def _refresh_profile(self, user: dict, profile: dict) -> None:
        name = display_name(profile)
        email = clean_email(profile.get("email"))
        new_email = None
        if email and email != user["email"] and is_verified(profile.get("email_verified")):
            new_email = None if self.db.get_user_by_email(email) else email  # never take another account's email
        if (name and name != user["name"]) or new_email:
            try:
                self.db.update_user_profile(user["id"], name=name if name != user["name"] else None,
                                            email=new_email)
            except sqlite3.IntegrityError:
                logger.warning("SSO profile update skipped for %s: email taken", user["id"])
