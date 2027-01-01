"""JWT authentication.

Tokens carry only the subject (user id) and a ``token_version``. The principal is
re-loaded from the database on every request, so role/department changes,
deactivation and logout ("revoke all tokens") take effect immediately rather
than when the token expires.
"""

from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from dataclasses import dataclass

import jwt

from app.config import Settings
from app.db import Database
from app.security.passwords import DUMMY_HASH, verify_password
from app.security.rbac import Classification, Permission, Principal, Role


def sso_issuer(settings) -> str | None:
    """The issuer IdP sessions are recorded under: the OIDC issuer, or "saml:" + the SAML IdP's entityID."""
    if settings.saml_idp_entity_id:
        return "saml:" + settings.saml_idp_entity_id
    return settings.oidc_issuer


class AuthError(Exception):
    """Raised for any authentication failure (message is safe to show to clients)."""


@dataclass
class TokenPair:
    access_token: str
    expires_in: int
    token_type: str = "bearer"


def withheld_for(settings, role: str) -> frozenset[Permission]:
    """Permissions a deployment takes away from a role (separation of duties)."""
    if getattr(settings, "privacy_officer_only", False) and role == Role.ADMIN.value:
        return frozenset({Permission.MANAGE_PRIVACY})
    return frozenset()


def principal_from_user(user: dict, grants: list[tuple[str, int]] | None = None, settings=None) -> Principal:
    """``grants``: the user's active temporary grants, as ``Database.active_grants`` returns them."""
    return Principal(
        user_id=user["id"],
        email=user["email"],
        name=user["name"],
        role=Role(user["role"]),
        departments=frozenset(user["departments"]),
        clearance=Classification.parse(user["clearance"]),
        grants=frozenset((dept, Classification(level)) for dept, level in grants or ()),
        withheld_permissions=withheld_for(settings, user["role"]),
    )


class AuthService:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings

    def authenticate(self, email: str, password: str) -> dict:
        user = self.db.get_user_by_email(email)
        if user is None:
            verify_password(password, DUMMY_HASH)  # constant-ish timing for unknown users
            raise AuthError("Invalid email or password")
        if user["locked_until"] > time.time():
            raise AuthError("Account temporarily locked after repeated failures. Try again later.")
        if not verify_password(password, user["password_hash"]):
            self.db.record_login_failure(
                user["id"], self.settings.max_login_attempts, self.settings.login_lockout_seconds
            )
            raise AuthError("Invalid email or password")
        if not user["is_active"]:
            raise AuthError("Account disabled")
        self.db.record_login_success(user["id"])
        return user

    def issue_token(self, user: dict, source: str = "password", idp_session: str | None = None,
                    idp_name_format: str | None = None) -> TokenPair:
        """``source`` ("password" or "sso") is kept in the token, so logout knows to end the IdP session too."""
        now = int(time.time())
        ttl = self.settings.access_token_minutes * 60
        payload = {
            "sub": user["id"],
            "ver": user["token_version"],
            "iat": now,
            "nbf": now,
            "exp": now + ttl,
            "jti": uuid.uuid4().hex,
            "iss": "enterprise-rag-copilot",
            "src": source,
        }
        if idp_session and sso_issuer(self.settings):
            payload["isid"] = idp_session  # the IdP's session id: a logout for it ends this one
        if idp_name_format:
            payload["inf"] = idp_name_format
        token = jwt.encode(payload, self.settings.jwt_secret, algorithm=self.settings.jwt_algorithm)
        return TokenPair(access_token=token, expires_in=ttl)

    def principal_from_token(self, token: str) -> Principal:
        return self.verify(token)[0]

    def verify(self, token: str) -> tuple[Principal, dict]:
        """The principal and the token's claims; raises AuthError."""
        try:
            payload = jwt.decode(
                token,
                self.settings.jwt_secret,
                algorithms=[self.settings.jwt_algorithm],  # pin algorithm: blocks alg=none / confusion
                issuer="enterprise-rag-copilot",
                options={"require": ["sub", "exp", "iat", "ver"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthError("Token expired") from exc
        except jwt.PyJWTError as exc:
            raise AuthError("Invalid token") from exc
        user = self.db.get_user(payload["sub"])
        if user is None or not user["is_active"]:
            raise AuthError("Invalid token")
        if user["token_version"] != payload["ver"]:
            raise AuthError("Token revoked")
        issuer = sso_issuer(self.settings)
        if payload.get("isid") and issuer and self.db.idp_session_revoked(issuer, str(payload["isid"])):
            raise AuthError("Signed out at the identity provider")
        # grants are read on every request, so an approval, revocation or expiry applies to the next one
        return principal_from_user(user, self.db.active_grants(user["id"]), self.settings), payload

    def csrf_token(self, access_token: str) -> str:
        """CSRF token bound to one session token: HMAC(secret, token).

        Unlike a plain double-submit cookie, an attacker who can plant cookies (e.g. from a
        sibling subdomain) still cannot forge a matching header without the server secret.
        """
        return hmac.new(self.settings.jwt_secret.encode(), b"csrf|" + access_token.encode(),
                        hashlib.sha256).hexdigest()

    def verify_csrf(self, access_token: str, header_value: str) -> bool:
        return bool(header_value) and hmac.compare_digest(self.csrf_token(access_token), header_value)

    def revoke_all(self, user_id: str) -> None:
        self.db.bump_token_version(user_id)
