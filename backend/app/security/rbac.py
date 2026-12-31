"""Role- and attribute-based access control.

The access model combines three attributes:

* **Department** – every document belongs to exactly one department. ``company``
  documents are visible to everyone in the organisation.
* **Classification** – ``public < internal < confidential < restricted``. A user
  may only read documents at or below their *clearance*.
* **Role** – grants *capabilities* (upload, delete, view audit log, use web
  search) independent of document visibility.

The same policy is enforced in two places (defense in depth):

1. as a **pre-retrieval filter** pushed down into the vector database, so
   unauthorised chunks are never even scored, and
2. as a **post-retrieval check** (``can_read``) on every chunk before it reaches
   the LLM. A mismatch is logged as a security event.

**Temporary grants** (approved access requests) add one department up to one level
for a limited time, e.g. ``finance`` up to ``confidential`` for 7 days. They are
loaded with the user on every request, so an approval, revocation or expiry takes
effect at once, and they reach both enforcement points: the vector-store filter
becomes "own departments up to own clearance OR finance up to confidential".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum, StrEnum


class Classification(IntEnum):
    PUBLIC = 0
    INTERNAL = 1
    CONFIDENTIAL = 2
    RESTRICTED = 3

    @classmethod
    def parse(cls, value: str | int | Classification) -> Classification:
        if isinstance(value, Classification):
            return value
        if isinstance(value, int):
            return cls(value)
        try:
            return cls[value.strip().upper()]
        except KeyError as exc:
            raise ValueError(f"Unknown classification: {value!r}") from exc

    @property
    def label(self) -> str:
        return self.name.lower()


COMPANY_WIDE = "company"
MAX_GRANT_LEVEL = 2  # Classification.CONFIDENTIAL: restricted data is never opened by an access request
DEPARTMENTS: tuple[str, ...] = (COMPANY_WIDE, "finance", "hr", "engineering", "sales", "legal")


class Role(StrEnum):
    EMPLOYEE = "employee"
    MANAGER = "manager"
    DPO = "dpo"  # data protection officer: retention, legal holds, exports and erasure; reads no extra documents
    ADMIN = "admin"


class Permission(StrEnum):
    CHAT = "chat"
    WEB_SEARCH = "web_search"
    UPLOAD = "upload"
    DELETE = "delete"
    VIEW_AUDIT = "view_audit"
    REVIEW_FEEDBACK = "review_feedback"  # sees other users' questions and answers: admins only
    APPROVE_ACCESS = "approve_access"  # decide access requests: managers for their departments, admins for all
    MANAGE_ALL_DEPARTMENTS = "manage_all_departments"
    MANAGE_PRIVACY = "manage_privacy"  # retention policy, legal holds, exports and erasure of anyone's data


ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.EMPLOYEE: frozenset({Permission.CHAT, Permission.WEB_SEARCH}),
    Role.MANAGER: frozenset({Permission.CHAT, Permission.WEB_SEARCH, Permission.UPLOAD, Permission.DELETE,
                             Permission.APPROVE_ACCESS}),
    # separation of duties: the officer handles personal data, but can't read, upload or delete other departments'
    # documents. Admins keep the permission unless PRIVACY_OFFICER_ONLY withholds it (see AuthService).
    Role.DPO: frozenset({Permission.CHAT, Permission.WEB_SEARCH, Permission.MANAGE_PRIVACY}),
    Role.ADMIN: frozenset(Permission),
}


@dataclass(frozen=True)
class Principal:
    """The authenticated user on whose behalf a request is executed."""

    user_id: str
    email: str
    name: str
    role: Role
    departments: frozenset[str]
    clearance: Classification
    extra_permissions: frozenset[Permission] = field(default_factory=frozenset)
    # active temporary grants: (department, highest classification) pairs, already filtered by expiry
    grants: frozenset[tuple[str, Classification]] = field(default_factory=frozenset)
    # taken away by deployment settings, e.g. manage_privacy from admins when only the officer may erase
    withheld_permissions: frozenset[Permission] = field(default_factory=frozenset)

    @property
    def permissions(self) -> frozenset[Permission]:
        return (ROLE_PERMISSIONS[self.role] | self.extra_permissions) - self.withheld_permissions

    def has(self, permission: Permission) -> bool:
        return permission in self.permissions

    @property
    def readable_departments(self) -> frozenset[str]:
        if self.has(Permission.MANAGE_ALL_DEPARTMENTS):
            return frozenset(DEPARTMENTS)
        return self.departments | {COMPANY_WIDE}

    def granted_level(self, department: str) -> Classification | None:
        """The highest level a temporary grant opens in ``department`` (None without a grant)."""
        levels = [level for dept, level in self.grants if dept == department]
        return max(levels) if levels else None

    def to_dict(self) -> dict:
        return {
            "user_id": self.user_id,
            "email": self.email,
            "name": self.name,
            "role": self.role.value,
            "departments": sorted(self.departments),
            "clearance": self.clearance.label,
            "permissions": sorted(p.value for p in self.permissions),
            "grants": [{"department": d, "classification": lvl.label} for d, lvl in sorted(self.grants)],
        }

    @classmethod
    def from_dict(cls, data: dict) -> Principal:
        return cls(
            user_id=data["user_id"],
            email=data["email"],
            name=data["name"],
            role=Role(data["role"]),
            departments=frozenset(data["departments"]),
            clearance=Classification.parse(data["clearance"]),
            grants=frozenset((g["department"], Classification.parse(g["classification"]))
                             for g in data.get("grants", [])),
        )


def can_read(principal: Principal, department: str, classification: int | str | Classification) -> bool:
    """Return True if ``principal`` may read a document with the given attributes."""
    level = Classification.parse(classification)
    if department in principal.readable_departments and level <= principal.clearance:
        return True
    granted = principal.granted_level(department)
    return granted is not None and level <= granted


def can_manage(principal: Principal, department: str, classification: int | str | Classification) -> bool:
    """May the principal upload/delete documents in ``department`` at ``classification``?"""
    if not principal.has(Permission.UPLOAD):
        return False
    level = Classification.parse(classification)
    if level > principal.clearance:
        return False
    if principal.has(Permission.MANAGE_ALL_DEPARTMENTS):
        return department in DEPARTMENTS
    return department in principal.departments


def can_approve(principal: Principal, department: str, classification: int | str | Classification) -> bool:
    """May the principal grant temporary access to ``department`` up to ``classification``?

    Admins: any department. Managers: their own departments (not ones they only hold a grant for), and only up
    to their own clearance, so nobody hands out more than they hold. Never above ``MAX_GRANT_LEVEL``.
    """
    level = Classification.parse(classification)
    if level > MAX_GRANT_LEVEL or department == COMPANY_WIDE or department not in DEPARTMENTS:
        return False
    if not principal.has(Permission.APPROVE_ACCESS) or level > principal.clearance:
        return False
    return principal.has(Permission.MANAGE_ALL_DEPARTMENTS) or department in principal.departments


def retrieval_scope(principal: Principal) -> dict:
    """The attribute scope used to build the vector-store pre-filter.

    ``grants`` lists only grants that open something the base scope doesn't (a grant at or below what the
    user can already read adds nothing to the filter).
    """
    base = principal.readable_departments
    grants = []
    for dept in sorted({d for d, _ in principal.grants}):
        level = principal.granted_level(dept)
        if dept in base and level <= principal.clearance:
            continue
        grants.append((dept, int(level)))
    return {
        "departments": sorted(base),
        "max_level": int(principal.clearance),
        "grants": grants,
    }
