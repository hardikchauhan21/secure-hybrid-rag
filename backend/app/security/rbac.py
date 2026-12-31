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
DEPARTMENTS: tuple[str, ...] = (COMPANY_WIDE, "finance", "hr", "engineering", "sales", "legal")


class Role(StrEnum):
    EMPLOYEE = "employee"
    MANAGER = "manager"
    ADMIN = "admin"


class Permission(StrEnum):
    CHAT = "chat"
    WEB_SEARCH = "web_search"
    UPLOAD = "upload"
    DELETE = "delete"
    VIEW_AUDIT = "view_audit"
    REVIEW_FEEDBACK = "review_feedback"  # sees other users' questions and answers: admins only
    MANAGE_ALL_DEPARTMENTS = "manage_all_departments"


ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.EMPLOYEE: frozenset({Permission.CHAT, Permission.WEB_SEARCH}),
    Role.MANAGER: frozenset({Permission.CHAT, Permission.WEB_SEARCH, Permission.UPLOAD, Permission.DELETE}),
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

    @property
    def permissions(self) -> frozenset[Permission]:
        return ROLE_PERMISSIONS[self.role] | self.extra_permissions

    def has(self, permission: Permission) -> bool:
        return permission in self.permissions

    @property
    def readable_departments(self) -> frozenset[str]:
        if self.has(Permission.MANAGE_ALL_DEPARTMENTS):
            return frozenset(DEPARTMENTS)
        return self.departments | {COMPANY_WIDE}

    def to_dict(self) -> dict:
        return {
            "user_id": self.user_id,
            "email": self.email,
            "name": self.name,
            "role": self.role.value,
            "departments": sorted(self.departments),
            "clearance": self.clearance.label,
            "permissions": sorted(p.value for p in self.permissions),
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
        )


def can_read(principal: Principal, department: str, classification: int | str | Classification) -> bool:
    """Return True if ``principal`` may read a document with the given attributes."""
    level = Classification.parse(classification)
    return department in principal.readable_departments and level <= principal.clearance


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


def retrieval_scope(principal: Principal) -> dict:
    """The attribute scope used to build the vector-store pre-filter."""
    return {
        "departments": sorted(principal.readable_departments),
        "max_level": int(principal.clearance),
    }
