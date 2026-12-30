from __future__ import annotations

import time

import jwt
import pytest

from app.config import Settings
from app.db import Database
from app.security.auth import AuthError, AuthService
from app.security.passwords import hash_password, verify_password
from app.security.rbac import Classification, Permission, Principal, Role, can_manage, can_read

from .conftest import make_settings


def P(role="employee", depts=("engineering",), clearance="internal") -> Principal:
    return Principal("u1", "u@x", "U", Role(role), frozenset(depts), Classification.parse(clearance))


@pytest.mark.parametrize(
    "principal,dept,cls,expected",
    [
        (P(), "engineering", "internal", True),
        (P(), "engineering", "confidential", False),  # above clearance
        (P(), "finance", "internal", False),  # other department
        (P(), "company", "internal", True),  # company-wide
        (P(), "company", "public", True),
        (P(depts=()), "company", "internal", True),
        (P(depts=()), "engineering", "public", False),
        (P(role="admin", depts=("company",), clearance="restricted"), "hr", "restricted", True),
        (P(role="manager", depts=("hr",), clearance="restricted"), "hr", "restricted", True),
        (P(role="manager", depts=("hr",), clearance="restricted"), "finance", "internal", False),
    ],
)
def test_can_read_matrix(principal, dept, cls, expected):
    assert can_read(principal, dept, cls) is expected


def test_can_manage():
    mgr = P(role="manager", depts=("finance",), clearance="confidential")
    assert can_manage(mgr, "finance", "confidential")
    assert not can_manage(mgr, "finance", "restricted")  # above own clearance
    assert not can_manage(mgr, "hr", "internal")  # other department
    assert not can_manage(P(), "engineering", "internal")  # employees cannot upload
    admin = P(role="admin", depts=("company",), clearance="restricted")
    assert can_manage(admin, "legal", "restricted")
    assert not can_manage(admin, "nonexistent", "internal")


def test_role_permissions():
    assert P().has(Permission.CHAT) and not P().has(Permission.UPLOAD)
    assert P(role="manager").has(Permission.UPLOAD) and not P(role="manager").has(Permission.VIEW_AUDIT)
    assert P(role="admin").has(Permission.VIEW_AUDIT)


def test_classification_parse():
    assert Classification.parse("Confidential") is Classification.CONFIDENTIAL
    assert Classification.parse(3) is Classification.RESTRICTED
    with pytest.raises(ValueError):
        Classification.parse("top-secret")


def test_password_hashing():
    h = hash_password("s3cret!")
    assert verify_password("s3cret!", h)
    assert not verify_password("wrong", h)
    assert not verify_password("s3cret!", "garbage")
    assert hash_password("s3cret!") != h  # salted


@pytest.fixture
def auth_service(tmp_path):
    settings = make_settings(tmp_path, max_login_attempts=3, login_lockout_seconds=60)
    db = Database(":memory:")
    db.create_user("x@helix.example", "X", hash_password("pw123456"), "employee", ["sales"], "internal")
    return AuthService(db, settings), db, settings


def test_login_and_token_roundtrip(auth_service):
    svc, _, _ = auth_service
    user = svc.authenticate("X@helix.example", "pw123456")  # email is case-insensitive
    principal = svc.principal_from_token(svc.issue_token(user).access_token)
    assert principal.email == "x@helix.example" and principal.departments == {"sales"}


def test_wrong_password_and_lockout(auth_service):
    svc, _, _ = auth_service
    for _ in range(3):
        with pytest.raises(AuthError, match="Invalid"):
            svc.authenticate("x@helix.example", "nope")
    with pytest.raises(AuthError, match="locked"):
        svc.authenticate("x@helix.example", "pw123456")  # even the right password is refused while locked


def test_unknown_user(auth_service):
    svc, _, _ = auth_service
    with pytest.raises(AuthError, match="Invalid email or password"):
        svc.authenticate("ghost@helix.example", "pw")


def test_token_tampering_rejected(auth_service):
    svc, _, settings = auth_service
    user = svc.authenticate("x@helix.example", "pw123456")
    good = svc.issue_token(user).access_token
    payload = jwt.decode(good, settings.jwt_secret, algorithms=["HS256"], issuer="enterprise-rag-copilot")
    forged_none = jwt.encode(payload, None, algorithm="none")
    forged_key = jwt.encode(payload, "attacker-key-attacker-key-attacker-key", algorithm="HS256")
    for bad in (forged_none, forged_key, good[:-4] + "AAAA", "not.a.token"):
        with pytest.raises(AuthError):
            svc.principal_from_token(bad)


def test_expired_token(auth_service):
    svc, _, settings = auth_service
    user = svc.authenticate("x@helix.example", "pw123456")
    now = int(time.time())
    token = jwt.encode({"sub": user["id"], "ver": 0, "iat": now - 100, "exp": now - 10,
                        "iss": "enterprise-rag-copilot"}, settings.jwt_secret, algorithm="HS256")
    with pytest.raises(AuthError, match="expired"):
        svc.principal_from_token(token)


def test_revocation(auth_service):
    svc, _, _ = auth_service
    user = svc.authenticate("x@helix.example", "pw123456")
    token = svc.issue_token(user).access_token
    svc.revoke_all(user["id"])
    with pytest.raises(AuthError, match="revoked"):
        svc.principal_from_token(token)


def test_production_rejects_insecure_defaults():
    with pytest.raises(ValueError, match="JWT_SECRET"):
        Settings(app_env="production")
    with pytest.raises(ValueError, match="demo users"):
        Settings(app_env="production", jwt_secret="x" * 40)
    ok = Settings(app_env="production", jwt_secret="x" * 40, seed_demo_users=False)
    assert ok.app_env == "production"


def test_provider_requires_key():
    with pytest.raises(ValueError, match="GROQ_API_KEY"):
        Settings(llm_provider="groq")
