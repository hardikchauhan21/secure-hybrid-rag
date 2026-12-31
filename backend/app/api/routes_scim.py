"""SCIM 2.0 (RFC 7643 / 7644) Users endpoint: the identity provider creates, updates and deactivates accounts.

Scope: account **lifecycle**, and with ``SCIM_GROUP_ACCESS`` access too. SCIM decides who exists and who is
active. What someone can read comes from their groups: at single sign-on, and, with ``SCIM_GROUP_ACCESS``, at
once when the IdP pushes a group change to ``/Groups`` (names mapped through ``OIDC_GROUP_MAPPING``, as at sign-in).
A provisioned account starts as employee · no departments · public and can't use a password. Deactivating
(``active: false``, or DELETE) disables the account and ends all its sessions at
once; the IdP can reactivate it. SCIM never hard-deletes: erasing personal data is the privacy officer's decision.

The IdP authenticates with a bearer token (``SCIM_TOKEN``, compared in constant time). It can only see and change
accounts it provisioned or linked (by email, on create), never other local accounts, and it can't take over an
existing admin account unless ``SCIM_MANAGE_ADMINS`` is on.
"""

from __future__ import annotations

import hmac
import json
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from app.api.deps import client_ip, get_services
from app.security.oidc import SSO_PASSWORD_HASH, clean_email, resolve_access
from app.security.rbac import Classification, Role
from app.services import Services

router = APIRouter(prefix="/scim/v2", tags=["scim"])

USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
MAX_MEMBERS_PER_REQUEST = 1000
LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"
PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
MEDIA_TYPE = "application/scim+json"
MAX_BODY = 64 * 1024
MAX_PAGE = 200


class ScimError(Exception):
    def __init__(self, status: int, detail: str, scim_type: str | None = None):
        super().__init__(detail)
        self.status, self.detail, self.scim_type = status, detail, scim_type


def _response(body: Any, status: int = 200, headers: dict | None = None) -> Response:
    return Response(json.dumps(body), status_code=status, media_type=MEDIA_TYPE, headers=headers)


def _error(exc: ScimError) -> Response:
    body = {"schemas": [ERROR_SCHEMA], "status": str(exc.status), "detail": exc.detail}
    if exc.scim_type:
        body["scimType"] = exc.scim_type
    return _response(body, exc.status)


def _authorized(request: Request, services: Services) -> None:
    expected = services.settings.scim_token
    if not expected:
        raise ScimError(404, "SCIM is not enabled")
    given = request.headers.get("authorization", "")
    scheme, _, token = given.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip().encode(), expected.encode()):
        services.db.audit("scim_auth_failed", severity="warning",
                          details={"ip": client_ip(request), "path": request.url.path})
        raise ScimError(401, "Bearer token missing or wrong")


def _iso(ts: float | None) -> str:
    return datetime.fromtimestamp(ts or 0, UTC).isoformat().replace("+00:00", "Z")


def _resource(request: Request, services: Services, user: dict, link: dict) -> dict:
    first, _, last = user["name"].partition(" ")
    return {
        "schemas": [USER_SCHEMA],
        "id": user["id"],
        "externalId": link.get("external_id"),
        "userName": user["email"],
        "name": {"formatted": user["name"], "givenName": first, "familyName": last},
        "displayName": user["name"],
        "emails": [{"value": user["email"], "type": "work", "primary": True}],
        "active": bool(user["is_active"]),
        "groups": [{"value": g["id"], "display": g["display_name"], "type": "direct",
                    "$ref": str(request.url_for("scim_get_group", group_id=g["id"]))}
                   for g in services.db.scim_user_groups(user["id"])],
        "meta": {"resourceType": "User", "created": _iso(link.get("created_at")),
                 "lastModified": _iso(link.get("updated_at")),
                 "location": str(request.url_for("scim_get_user", user_id=user["id"]))},
    }


async def _body(request: Request) -> dict:
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise ScimError(413, "Request too large")
    try:
        body = json.loads(raw or b"{}")
    except ValueError as exc:
        raise ScimError(400, "Body is not JSON", "invalidSyntax") from exc
    if not isinstance(body, dict):
        raise ScimError(400, "Body must be a JSON object", "invalidSyntax")
    return body


def _bool(value: Any) -> bool:
    """Entra ID sends "True" / "False" as strings."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise ScimError(400, f"active must be a boolean, not {str(value)[:20]!r}", "invalidValue")


def _name_of(body: dict) -> str | None:
    name = body.get("name") if isinstance(body.get("name"), dict) else {}
    formatted = name.get("formatted") or body.get("displayName") or \
        " ".join(p for p in (name.get("givenName"), name.get("familyName")) if isinstance(p, str) and p)
    return str(formatted).strip()[:200] or None if formatted else None


def _email_of(body: dict) -> str | None:
    emails = body.get("emails") if isinstance(body.get("emails"), list) else []
    primary = next((e.get("value") for e in emails if isinstance(e, dict) and e.get("primary")), None)
    return clean_email(body.get("userName")) or clean_email(primary) or \
        clean_email(next((e.get("value") for e in emails if isinstance(e, dict)), None))


def _linked(services: Services, user_id: str) -> tuple[dict, dict]:
    link = services.db.scim_link(user_id)
    user = services.db.get_user(user_id) if link else None
    if not user or not link:
        raise ScimError(404, "User not found")
    return user, link


def _set_active(services: Services, user: dict, active: bool, request: Request) -> None:
    if services.db.set_user_active(user["id"], active):
        services.db.audit("scim_user_reactivated" if active else "scim_user_deactivated",
                          severity="info" if active else "warning", user_id=user["id"], user_email=user["email"],
                          details={"ip": client_ip(request), "sessions_ended": not active})


def _apply(services: Services, user: dict, changes: dict, request: Request) -> None:
    """Apply name, email, externalId and active from a SCIM body or patch."""
    name = _name_of(changes) if ("name" in changes or "displayName" in changes) else None
    email = _email_of(changes) if ("userName" in changes or "emails" in changes) else None
    if email and email != user["email"]:
        if services.db.get_user_by_email(email):
            raise ScimError(409, f"{email} belongs to another account", "uniqueness")
        _check_domain(services, email)
    if (name and name != user["name"]) or (email and email != user["email"]):
        services.db.update_user_profile(user["id"], name=name if name != user["name"] else None,
                                        email=email if email != user["email"] else None)
    if "externalId" in changes:
        ext = changes["externalId"]
        services.db.put_scim_link(user["id"], str(ext)[:255] if ext not in (None, "") else None)
    if "active" in changes:
        _set_active(services, user, _bool(changes["active"]), request)


def _check_domain(services: Services, email: str) -> None:
    allowed = {d.lower().lstrip("@") for d in services.settings.oidc_allowed_email_domains}
    if allowed and email.rsplit("@", 1)[1] not in allowed:
        raise ScimError(400, "Email domain is not allowed (OIDC_ALLOWED_EMAIL_DOMAINS)", "invalidValue")


# ------------------------------------------------------------------ discovery
@router.get("/ServiceProviderConfig")
async def service_provider_config(request: Request, services: Services = Depends(get_services)) -> Response:
    try:
        _authorized(request, services)
    except ScimError as exc:
        return _error(exc)
    return _response({
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"],
        "patch": {"supported": True}, "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
        "filter": {"supported": True, "maxResults": MAX_PAGE}, "changePassword": {"supported": False},
        "sort": {"supported": False}, "etag": {"supported": False},
        "authenticationSchemes": [{"type": "oauthbearertoken", "name": "Bearer token", "primary": True,
                                   "description": "SCIM_TOKEN"}],
    })


@router.get("/ResourceTypes")
async def resource_types(request: Request, services: Services = Depends(get_services)) -> Response:
    try:
        _authorized(request, services)
    except ScimError as exc:
        return _error(exc)
    kind = "urn:ietf:params:scim:schemas:core:2.0:ResourceType"
    return _response({"schemas": [LIST_SCHEMA], "totalResults": 2, "Resources": [
        {"schemas": [kind], "id": "User", "name": "User", "endpoint": "/Users", "schema": USER_SCHEMA},
        {"schemas": [kind], "id": "Group", "name": "Group", "endpoint": "/Groups", "schema": GROUP_SCHEMA}]})


# ------------------------------------------------------------------ users
def _filter(expression: str, attrs: tuple[str, ...] = ("userName", "externalId")) -> tuple[str, str]:
    """Only the filters IdPs send before creating something: userName (or displayName) eq "x", externalId eq "x"."""
    attr, op, value = [*expression.strip().split(" ", 2), "", ""][:3]
    value = value.strip()
    if op.lower() != "eq" or attr not in attrs or len(value) < 2 or value[0] != '"' or value[-1] != '"':
        raise ScimError(400, "Supported filters: " + " and ".join(f'{a} eq "..."' for a in attrs), "invalidFilter")
    return attr, value[1:-1].replace('\\"', '"')


@router.get("/Users")
async def scim_list_users(request: Request, services: Services = Depends(get_services)) -> Response:
    try:
        _authorized(request, services)
        q = request.query_params
        try:
            start = max(1, int(q.get("startIndex", 1)))
            count = max(0, min(MAX_PAGE, int(q.get("count", 100))))
        except ValueError as exc:
            raise ScimError(400, "startIndex and count must be integers", "invalidValue") from exc
        links = services.db.scim_links()
        if q.get("filter"):
            attr, value = _filter(q["filter"])
            if attr == "userName":
                user = services.db.get_user_by_email((clean_email(value) or "").lower())
                # an unlinked account with this email is reported as absent: the IdP then POSTs, which links it
                users = [user] if user and user["id"] in links else []
            else:
                users = [u for uid, link in links.items() if link.get("external_id") == value
                         and (u := services.db.get_user(uid))]
        else:
            users = [u for uid in links if (u := services.db.get_user(uid))]
        users.sort(key=lambda u: u["email"])
        page = users[start - 1:start - 1 + count]
        resources = [_resource(request, services, u, links[u["id"]]) for u in page]
        return _response({"schemas": [LIST_SCHEMA], "totalResults": len(users), "startIndex": start,
                          "itemsPerPage": len(page), "Resources": resources})
    except ScimError as exc:
        return _error(exc)


@router.get("/Users/{user_id}", name="scim_get_user")
async def scim_get_user(user_id: str, request: Request, services: Services = Depends(get_services)) -> Response:
    try:
        _authorized(request, services)
        user, link = _linked(services, user_id)
        return _response(_resource(request, services, user, link))
    except ScimError as exc:
        return _error(exc)


@router.post("/Users")
async def scim_create_user(request: Request, services: Services = Depends(get_services)) -> Response:
    """Provision someone. An existing account with the same email is linked, not duplicated (Okta and Entra ID
    match on userName)."""
    try:
        _authorized(request, services)
        body = await _body(request)
        email = _email_of(body)
        if not email:
            raise ScimError(400, "userName must be an email address", "invalidValue")
        _check_domain(services, email)
        existing = services.db.get_user_by_email(email)
        if existing and services.db.scim_link(existing["id"]):
            raise ScimError(409, f"{email} is already provisioned", "uniqueness")
        if existing and existing["role"] == Role.ADMIN.value and not services.settings.scim_manage_admins:
            # keeps a break-glass admin: a compromised or misconfigured IdP can't lock every admin out
            raise ScimError(409, "Admin accounts are not managed by SCIM (SCIM_MANAGE_ADMINS)", "uniqueness")
        ext = body.get("externalId")
        if existing:
            user, how = existing, "linked"
        else:
            uid = services.db.create_user(email, _name_of(body) or email.split("@")[0], SSO_PASSWORD_HASH,
                                          Role.EMPLOYEE.value, [], Classification.PUBLIC.label)
            user, how = services.db.get_user(uid), "created"
        services.db.put_scim_link(user["id"], str(ext)[:255] if ext not in (None, "") else None)
        if how == "linked":
            _apply(services, user, {k: body[k] for k in ("name", "displayName") if k in body}, request)
        if "active" in body:
            _set_active(services, services.db.get_user(user["id"]), _bool(body["active"]), request)
        services.db.audit("scim_user_provisioned", user_id=user["id"], user_email=email,
                          details={"ip": client_ip(request), "account": how})
        user, link = _linked(services, user["id"])
        resource = _resource(request, services, user, link)
        return _response(resource, 201, headers={"Location": resource["meta"]["location"]})
    except ScimError as exc:
        return _error(exc)


@router.put("/Users/{user_id}")
async def scim_replace_user(user_id: str, request: Request, services: Services = Depends(get_services)) -> Response:
    try:
        _authorized(request, services)
        user, _ = _linked(services, user_id)
        body = await _body(request)
        _apply(services, user, {k: body[k] for k in ("name", "displayName", "userName", "emails", "externalId",
                                                      "active") if k in body}, request)
        services.db.audit("scim_user_updated", user_id=user_id, user_email=user["email"],
                          details={"ip": client_ip(request), "fields": sorted(k for k in body if k != "schemas")})
        user, link = _linked(services, user_id)
        return _response(_resource(request, services, user, link))
    except ScimError as exc:
        return _error(exc)


_PATCH_PATHS = {"active": "active", "username": "userName", "externalid": "externalId", "displayname": "displayName",
                "name.formatted": "name", "name.givenname": "name", "name.familyname": "name",
                "emails": "emails", 'emails[type eq "work"].value': "emails"}


@router.patch("/Users/{user_id}")
async def scim_patch_user(user_id: str, request: Request, services: Services = Depends(get_services)) -> Response:
    """PatchOp. Okta: {"op": "replace", "value": {"active": false}}. Entra ID: {"op": "Replace", "path": "active",
    "value": "False"}."""
    try:
        _authorized(request, services)
        user, _ = _linked(services, user_id)
        body = await _body(request)
        ops = body.get("Operations")
        if not isinstance(ops, list) or not ops or len(ops) > 50:
            raise ScimError(400, "Operations must be a non-empty list", "invalidSyntax")
        changes: dict = {}
        name = {"formatted": user["name"]}
        for op in ops:
            if not isinstance(op, dict) or str(op.get("op", "")).lower() not in ("replace", "add"):
                raise ScimError(400, "Only add and replace operations are supported", "invalidSyntax")
            path, value = op.get("path"), op.get("value")
            if path is None:
                if not isinstance(value, dict):
                    raise ScimError(400, "An operation without a path needs an object value", "invalidValue")
                items = value.items()
            else:
                items = [(path, value)]
            for key, val in items:
                field = _PATCH_PATHS.get(str(key).lower())
                if field is None:
                    continue  # attributes the copilot doesn't keep (title, phoneNumbers, enterprise extension...)
                if field == "emails" and not isinstance(val, list):
                    val = [{"value": val, "primary": True}]
                if field == "name":
                    part = str(key).lower().split(".")[-1]
                    if isinstance(val, dict):
                        name |= val
                    elif part in ("givenname", "familyname"):
                        name["formatted"] = None
                        name[{"givenname": "givenName", "familyname": "familyName"}[part]] = val
                    else:
                        name["formatted"] = val
                    changes["name"] = name
                    continue
                changes[field] = val
        if changes.get("name") and not changes["name"].get("formatted"):
            first, _, last = user["name"].partition(" ")
            changes["name"] = {"givenName": changes["name"].get("givenName", first),
                               "familyName": changes["name"].get("familyName", last)}
        _apply(services, user, changes, request)
        services.db.audit("scim_user_updated", user_id=user_id, user_email=user["email"],
                          details={"ip": client_ip(request), "fields": sorted(changes)})
        user, link = _linked(services, user_id)
        return _response(_resource(request, services, user, link))
    except ScimError as exc:
        return _error(exc)


@router.delete("/Users/{user_id}", status_code=204)
async def scim_delete_user(user_id: str, request: Request, services: Services = Depends(get_services)) -> Response:
    """Deprovision: the account is disabled and its sessions end; its data stays until retention or erasure."""
    try:
        _authorized(request, services)
        user, _ = _linked(services, user_id)
        _set_active(services, user, False, request)
        with services.db.connect() as c:  # no longer the IdP's: it can't see or reactivate the account
            c.execute("DELETE FROM scim_users WHERE user_id=?", (user_id,))
        for group in services.db.scim_user_groups(user_id):
            services.db.set_scim_group_members(group["id"], remove=[user_id])
        services.db.audit("scim_user_deprovisioned", severity="warning", user_id=user_id, user_email=user["email"],
                          details={"ip": client_ip(request), "at": time.time()})
        return Response(status_code=204)
    except ScimError as exc:
        return _error(exc)



# ------------------------------------------------------------------ groups
def _group_resource(request: Request, services: Services, group: dict, *, members: bool = True) -> dict:
    body = {
        "schemas": [GROUP_SCHEMA], "id": group["id"], "externalId": group.get("external_id"),
        "displayName": group["display_name"],
        "meta": {"resourceType": "Group", "created": _iso(group["created_at"]),
                 "lastModified": _iso(group["updated_at"]),
                 "location": str(request.url_for("scim_get_group", group_id=group["id"]))},
    }
    if members:
        body["members"] = []
        for uid in services.db.scim_group_members(group["id"]):
            user = services.db.get_user(uid)
            body["members"].append({"value": uid, "display": user["email"] if user else None, "type": "User",
                                    "$ref": str(request.url_for("scim_get_user", user_id=uid))})
    return body


def _group(services: Services, group_id: str) -> dict:
    group = services.db.scim_group(group_id)
    if not group:
        raise ScimError(404, "Group not found")
    return group


def _group_name(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ScimError(400, "displayName is required", "invalidValue")
    return value.strip()[:255]


def _member_ids(services: Services, value: Any, *, provisioned: bool = True) -> list[str]:
    """Member references; to add one, it must be an account the IdP provisioned or linked."""
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list) or len(value) > MAX_MEMBERS_PER_REQUEST:
        raise ScimError(400, f"members must be a list of at most {MAX_MEMBERS_PER_REQUEST}", "invalidValue")
    links = services.db.scim_links()
    ids = []
    for member in value:
        uid = member.get("value") if isinstance(member, dict) else None
        if not isinstance(uid, str) or (provisioned and uid not in links):
            raise ScimError(400, f"member {str(uid)[:40]!r} is not a provisioned user", "invalidValue")
        ids.append(uid)
    return ids


def _sync_access(services: Services, user_ids: set[str] | list[str], request: Request, why: str) -> None:
    """With SCIM_GROUP_ACCESS: set each user's access from their SCIM groups, as single sign-on would.

    In no mapped group, access drops to employee · no departments · public and open sessions end."""
    if not services.settings.scim_group_access:
        return
    for uid in sorted(set(user_ids)):
        user = services.db.get_user(uid)
        if user is None or (user["role"] == Role.ADMIN.value and not services.settings.scim_manage_admins):
            continue
        groups = [g["display_name"] for g in services.db.scim_user_groups(uid)]
        access = resolve_access(groups, services.settings.oidc_group_mapping,
                                services.settings.oidc_default_clearance)
        before = {"role": user["role"], "departments": sorted(user["departments"]), "clearance": user["clearance"]}
        if access is None:
            after = {"role": Role.EMPLOYEE.value, "departments": [], "clearance": Classification.PUBLIC.label}
        else:
            after = access.as_dict()
        if services.db.update_user_access(uid, after["role"], after["departments"], after["clearance"]):
            if access is None:
                services.db.bump_token_version(uid)
            services.db.audit("scim_access_changed", severity="warning" if access is None else "info",
                              user_id=uid, user_email=user["email"],
                              details={"ip": client_ip(request), "why": why, "before": before, "after": after,
                                       "groups": list(access.groups) if access else [],
                                       "sessions_ended": access is None})


@router.get("/Groups")
async def scim_list_groups(request: Request, services: Services = Depends(get_services)) -> Response:
    try:
        _authorized(request, services)
        q = request.query_params
        try:
            start = max(1, int(q.get("startIndex", 1)))
            count = max(0, min(MAX_PAGE, int(q.get("count", 100))))
        except ValueError as exc:
            raise ScimError(400, "startIndex and count must be integers", "invalidValue") from exc
        groups = services.db.scim_groups()
        if q.get("filter"):
            attr, value = _filter(q["filter"], ("displayName", "externalId"))
            key = "display_name" if attr == "displayName" else "external_id"
            groups = [g for g in groups if g.get(key) == value]
        page = groups[start - 1:start - 1 + count]
        members = "members" not in (q.get("excludedAttributes") or "")
        return _response({"schemas": [LIST_SCHEMA], "totalResults": len(groups), "startIndex": start,
                          "itemsPerPage": len(page),
                          "Resources": [_group_resource(request, services, g, members=members) for g in page]})
    except ScimError as exc:
        return _error(exc)


@router.get("/Groups/{group_id}", name="scim_get_group")
async def scim_get_group(group_id: str, request: Request, services: Services = Depends(get_services)) -> Response:
    try:
        _authorized(request, services)
        members = "members" not in (request.query_params.get("excludedAttributes") or "")
        return _response(_group_resource(request, services, _group(services, group_id), members=members))
    except ScimError as exc:
        return _error(exc)


@router.post("/Groups")
async def scim_create_group(request: Request, services: Services = Depends(get_services)) -> Response:
    try:
        _authorized(request, services)
        body = await _body(request)
        name = _group_name(body.get("displayName"))
        if services.db.scim_group_by_name(name):
            raise ScimError(409, f"group {name!r} already exists", "uniqueness")
        members = _member_ids(services, body.get("members") or [])
        ext = body.get("externalId")
        gid = services.db.create_scim_group(name, str(ext)[:255] if ext not in (None, "") else None)
        changed = services.db.set_scim_group_members(gid, add=members)
        services.db.audit("scim_group_created", details={"ip": client_ip(request), "group": name,
                                                         "members": len(members)})
        _sync_access(services, changed, request, f"added to {name}")
        resource = _group_resource(request, services, _group(services, gid))
        return _response(resource, 201, headers={"Location": resource["meta"]["location"]})
    except ScimError as exc:
        return _error(exc)


def _rename(services: Services, group: dict, name: str) -> set[str]:
    """Renaming changes which mapping applies: every member's access is recomputed."""
    if name == group["display_name"]:
        return set()
    other = services.db.scim_group_by_name(name)
    if other and other["id"] != group["id"]:
        raise ScimError(409, f"group {name!r} already exists", "uniqueness")
    services.db.update_scim_group(group["id"], name=name)
    return set(services.db.scim_group_members(group["id"]))


@router.put("/Groups/{group_id}")
async def scim_replace_group(group_id: str, request: Request, services: Services = Depends(get_services)) -> Response:
    try:
        _authorized(request, services)
        group = _group(services, group_id)
        body = await _body(request)
        name = _group_name(body.get("displayName"))
        members = _member_ids(services, body.get("members") or [])
        changed = _rename(services, group, name)
        ext = body.get("externalId")
        services.db.update_scim_group(group_id, external_id=str(ext)[:255] if ext not in (None, "") else None,
                                      set_external_id="externalId" in body)
        changed |= services.db.set_scim_group_members(group_id, replace=members)
        services.db.audit("scim_group_updated", details={"ip": client_ip(request), "group": name,
                                                         "changed_members": len(changed)})
        _sync_access(services, changed, request, f"group {name} replaced")
        return _response(_group_resource(request, services, _group(services, group_id)))
    except ScimError as exc:
        return _error(exc)


def _member_filter(path: str) -> str | None:
    """members[value eq "id"] (Okta's and the RFC's way of removing one member)."""
    inner = path[len("members"):].strip()
    if not (inner.startswith("[") and inner.endswith("]")):
        return None
    attr, op, value = [*inner[1:-1].strip().split(" ", 2), "", ""][:3]
    value = value.strip()
    if attr != "value" or op.lower() != "eq" or len(value) < 2 or value[0] != '"' or value[-1] != '"':
        raise ScimError(400, 'Supported member filter: members[value eq "..."]', "invalidFilter")
    return value[1:-1]


@router.patch("/Groups/{group_id}")
async def scim_patch_group(group_id: str, request: Request, services: Services = Depends(get_services)) -> Response:
    """PatchOp: add / remove / replace members (Entra ID: {"op": "Remove", "path": "members", "value": [...]};
    Okta: {"op": "remove", "path": "members[value eq \"id\"]"}), and replace displayName / externalId."""
    try:
        _authorized(request, services)
        group = _group(services, group_id)
        body = await _body(request)
        ops = body.get("Operations")
        if not isinstance(ops, list) or not ops or len(ops) > 50:
            raise ScimError(400, "Operations must be a non-empty list", "invalidSyntax")
        changed: set[str] = set()
        for op in ops:
            kind = str(op.get("op", "")).lower() if isinstance(op, dict) else ""
            if kind not in ("add", "remove", "replace"):
                raise ScimError(400, "Operations are add, remove and replace", "invalidSyntax")
            path, value = op.get("path"), op.get("value")
            items = value.items() if path is None and isinstance(value, dict) else [(path, value)]
            for key, val in items:
                key = str(key or "")
                low = key.lower()
                if low.startswith("members"):
                    one = _member_filter(key)
                    if one is not None:
                        if kind != "remove":
                            raise ScimError(400, "A member filter is for remove", "invalidSyntax")
                        changed |= services.db.set_scim_group_members(group_id, remove=[one])
                    elif kind == "add":
                        changed |= services.db.set_scim_group_members(group_id, add=_member_ids(services, val))
                    elif kind == "replace":
                        changed |= services.db.set_scim_group_members(group_id, replace=_member_ids(services, val))
                    elif val is None:  # remove "members": everyone
                        changed |= services.db.set_scim_group_members(group_id, replace=[])
                    else:
                        changed |= services.db.set_scim_group_members(
                            group_id, remove=_member_ids(services, val, provisioned=False))
                elif low == "displayname" and kind != "remove":
                    changed |= _rename(services, _group(services, group_id), _group_name(val))
                elif low == "externalid":
                    ext = None if kind == "remove" or val in (None, "") else str(val)[:255]
                    services.db.update_scim_group(group_id, external_id=ext, set_external_id=True)
                elif path is None and not key:
                    raise ScimError(400, "An operation without a path needs an object value", "invalidValue")
                # other attributes (description...) are not kept
        group = _group(services, group_id)
        services.db.audit("scim_group_updated", details={"ip": client_ip(request), "group": group["display_name"],
                                                         "changed_members": len(changed)})
        _sync_access(services, changed, request, f"membership of {group['display_name']} changed")
        if request.query_params.get("excludedAttributes") == "members" or len(changed) > 100:
            return Response(status_code=204)
        return _response(_group_resource(request, services, group))
    except ScimError as exc:
        return _error(exc)


@router.delete("/Groups/{group_id}", status_code=204)
async def scim_delete_group(group_id: str, request: Request, services: Services = Depends(get_services)) -> Response:
    try:
        _authorized(request, services)
        group = _group(services, group_id)
        members = services.db.delete_scim_group(group_id)
        services.db.audit("scim_group_deleted", severity="warning",
                          details={"ip": client_ip(request), "group": group["display_name"], "members": len(members)})
        _sync_access(services, members, request, f"group {group['display_name']} deleted")
        return Response(status_code=204)
    except ScimError as exc:
        return _error(exc)
