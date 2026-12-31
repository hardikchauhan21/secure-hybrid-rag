"""SCIM Groups: the IdP pushes group membership, and with SCIM_GROUP_ACCESS it sets access at once."""

from __future__ import annotations

import pytest

from .test_sso import MAPPING
from .test_sso_lifecycle import PATCH, SCIM_TOKEN, USER, password_session

GROUP = "urn:ietf:params:scim:schemas:core:2.0:Group"


@pytest.fixture
def scim_groups(make_app_client):
    client, svc = make_app_client(scim_token=SCIM_TOKEN, scim_group_access=True, oidc_group_mapping=MAPPING)
    client.headers["Authorization"] = f"Bearer {SCIM_TOKEN}"
    return client, svc


def provision(client, email: str) -> str:
    r = client.post("/scim/v2/Users", json={"schemas": [USER], "userName": email, "displayName": email.split("@")[0]})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def access(svc, uid):
    u = svc.db.get_user(uid)
    return u["role"], u["departments"], u["clearance"]


def test_okta_style_group_push_sets_and_removes_access(scim_groups):
    client, svc = scim_groups
    gina = provision(client, "gina@helix.example")
    assert client.get("/scim/v2/Groups", params={"filter": 'displayName eq "finance"'}).json()["totalResults"] == 0
    created = client.post("/scim/v2/Groups", json={"schemas": [GROUP], "displayName": "finance",
                                                   "members": [{"value": gina}]})
    assert created.status_code == 201, created.text
    finance = created.json()["id"]
    assert created.headers["location"].endswith(f"/scim/v2/Groups/{finance}")
    assert access(svc, gina) == ("employee", ["finance"], "internal")  # the mapping's default clearance
    mgr = client.post("/scim/v2/Groups", json={"schemas": [GROUP], "displayName": "managers"}).json()["id"]
    r = client.patch(f"/scim/v2/Groups/{mgr}", json={"schemas": [PATCH], "Operations": [
        {"op": "add", "path": "members", "value": [{"value": gina, "display": "gina@helix.example"}]}]})
    assert r.status_code == 200 and [m["value"] for m in r.json()["members"]] == [gina]
    assert access(svc, gina) == ("manager", ["finance"], "internal")
    # the user resource lists the groups
    groups = {g["display"] for g in client.get(f"/scim/v2/Users/{gina}").json()["groups"]}
    assert groups == {"finance", "managers"}
    # Okta removes one member with a filter path
    client.patch(f"/scim/v2/Groups/{mgr}", json={"schemas": [PATCH], "Operations": [
        {"op": "remove", "path": f'members[value eq "{gina}"]'}]})
    assert access(svc, gina) == ("employee", ["finance"], "internal")
    events = [e for e in svc.db.list_audit(limit=50) if e["event_type"] == "scim_access_changed"]
    assert len(events) == 3


def test_entra_style_remove_from_last_group_ends_sessions(scim_groups):
    client, svc = scim_groups
    uid = provision(client, "dave@helix.example")  # links the demo account, which has a password
    eng = client.post("/scim/v2/Groups", json={"schemas": [GROUP], "displayName": "engineering",
                                               "externalId": "entra-1"}).json()["id"]
    client.patch(f"/scim/v2/Groups/{eng}", json={"schemas": [PATCH], "Operations": [
        {"op": "Add", "path": "members", "value": [{"value": uid}]}]})
    assert access(svc, uid)[1] == ["engineering"]
    token = password_session(client, "dave@helix.example")
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200 and me.json()["departments"] == ["engineering"]
    r = client.patch(f"/scim/v2/Groups/{eng}", json={"schemas": [PATCH], "Operations": [
        {"op": "Remove", "path": "members", "value": [{"value": uid}]}]})
    assert r.status_code == 200
    assert access(svc, uid) == ("employee", [], "public")
    # in no mapped group: the open session ends at once, as when SSO finds no mapped group
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert client.get("/scim/v2/Groups", params={"filter": 'externalId eq "entra-1"'}).json()["totalResults"] == 1


def test_rename_put_and_delete_recompute_access(scim_groups):
    client, svc = scim_groups
    a, b = provision(client, "gina@helix.example"), provision(client, "hugo@helix.example")
    gid = client.post("/scim/v2/Groups", json={"schemas": [GROUP], "displayName": "finance",
                                               "members": [{"value": a}, {"value": b}]}).json()["id"]
    # renamed to a name that maps to another department: every member moves
    client.patch(f"/scim/v2/Groups/{gid}", json={"schemas": [PATCH], "Operations": [
        {"op": "replace", "value": {"displayName": "engineering"}}]})
    assert access(svc, a)[1] == access(svc, b)[1] == ["engineering"]
    # PUT replaces the member list
    r = client.put(f"/scim/v2/Groups/{gid}", json={"schemas": [GROUP], "displayName": "engineering",
                                                  "members": [{"value": b}]})
    assert r.status_code == 200 and [m["value"] for m in r.json()["members"]] == [b]
    assert access(svc, a) == ("employee", [], "public") and access(svc, b)[1] == ["engineering"]
    assert client.delete(f"/scim/v2/Groups/{gid}").status_code == 204
    assert access(svc, b) == ("employee", [], "public")
    assert client.get(f"/scim/v2/Groups/{gid}").status_code == 404


def test_unmapped_groups_grant_nothing_and_admins_are_untouched(scim_groups):
    client, svc = scim_groups
    uid = provision(client, "gina@helix.example")
    client.post("/scim/v2/Groups", json={"schemas": [GROUP], "displayName": "all-staff-newsletter",
                                         "members": [{"value": uid}]})
    assert access(svc, uid) == ("employee", [], "public")
    # an admin account isn't SCIM's to link (SCIM_MANAGE_ADMINS), so it can't be made a member
    admin = svc.db.get_user_by_email("admin@helix.example")
    r = client.post("/scim/v2/Groups", json={"schemas": [GROUP], "displayName": "finance",
                                             "members": [{"value": admin["id"]}]})
    assert r.status_code == 400 and r.json()["scimType"] == "invalidValue"
    assert svc.db.get_user(admin["id"])["role"] == "admin"


def test_groups_only_reference_provisioned_users_and_reject_bad_input(scim_groups):
    client, svc = scim_groups
    carol = svc.db.get_user_by_email("carol@helix.example")  # a local account the IdP never linked
    assert client.post("/scim/v2/Groups", json={"displayName": "finance", "members": [{"value": carol["id"]}]}
                       ).status_code == 400
    assert client.post("/scim/v2/Groups", json={"displayName": ""}).status_code == 400
    client.post("/scim/v2/Groups", json={"displayName": "finance"})
    dup = client.post("/scim/v2/Groups", json={"displayName": "finance"})
    assert dup.status_code == 409 and dup.json()["scimType"] == "uniqueness"
    assert client.get("/scim/v2/Groups", params={"filter": 'members eq "x"'}).status_code == 400
    gid = client.get("/scim/v2/Groups").json()["Resources"][0]["id"]
    bad = [{"op": "move", "path": "members"}]
    assert client.patch(f"/scim/v2/Groups/{gid}", json={"Operations": bad}).status_code == 400
    assert client.patch(f"/scim/v2/Groups/{gid}", json={"Operations": [
        {"op": "add", "path": 'members[value eq "x"]'}]}).status_code == 400
    client.headers["Authorization"] = "Bearer wrong"
    assert client.get("/scim/v2/Groups").status_code == 401
    assert client.get("/scim/v2/ResourceTypes").status_code == 401


def test_excluded_members_and_resource_types(scim_groups):
    client, _ = scim_groups
    uid = provision(client, "gina@helix.example")
    client.post("/scim/v2/Groups", json={"displayName": "finance", "members": [{"value": uid}]})
    listed = client.get("/scim/v2/Groups", params={"excludedAttributes": "members"}).json()["Resources"]
    assert listed and "members" not in listed[0]
    types = {t["id"] for t in client.get("/scim/v2/ResourceTypes").json()["Resources"]}
    assert types == {"User", "Group"}


def test_deprovisioning_leaves_every_group(scim_groups):
    client, _ = scim_groups
    uid = provision(client, "gina@helix.example")
    gid = client.post("/scim/v2/Groups", json={"displayName": "finance", "members": [{"value": uid}]}).json()["id"]
    assert client.delete(f"/scim/v2/Users/{uid}").status_code == 204
    assert client.get(f"/scim/v2/Groups/{gid}").json()["members"] == []


def test_without_group_access_groups_are_kept_but_grant_nothing(make_app_client):
    client, svc = make_app_client(scim_token=SCIM_TOKEN)
    client.headers["Authorization"] = f"Bearer {SCIM_TOKEN}"
    uid = provision(client, "gina@helix.example")
    r = client.post("/scim/v2/Groups", json={"displayName": "finance", "members": [{"value": uid}]})
    assert r.status_code == 201
    assert access(svc, uid) == ("employee", [], "public")  # lifecycle only: access still comes from sign-in


def test_group_access_needs_a_mapping(tmp_path):
    from .conftest import make_settings

    with pytest.raises(ValueError, match="SCIM_GROUP_ACCESS"):
        make_settings(tmp_path, scim_group_access=True, scim_token=SCIM_TOKEN)
