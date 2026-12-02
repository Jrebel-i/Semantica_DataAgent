"""Tests for Ticket #514: project-scoped permissions, delegation, last-manager protection, and candidate users."""

from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    token = initialize()
    with TestClient(app) as test_client:
        yield test_client, token


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_user(c, admin, name="User", role="user", projects=None):
    body: dict[str, object] = {"name": name, "role": role}
    if projects is not None:
        body["projects"] = projects
    res = c.post("/api/v1/admin/users", headers=_h(admin), json=body)
    assert res.status_code == 201, res.text
    return res.json()


def _create_project(c, token, name, project_type="warehouse"):
    res = c.post(
        "/api/v1/projects",
        headers=_h(token),
        json={"name": name, "type": project_type},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _create_custom_role(
    c, admin, name, permissions, *, scope="project", delegatable=True
):
    res = c.post(
        "/api/v1/admin/roles",
        headers=_h(admin),
        json={
            "name": name,
            "scope": scope,
            "delegatable": delegatable,
            "permissions": permissions,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


def test_project_lifecycle_and_knowledge_maintainer_create_boundary(client):
    c, admin = client
    km = _create_user(c, admin, name="KM", projects=[])
    assert (
        c.put(
            f"/api/v1/admin/users/{km['id']}/roles",
            headers=_h(admin),
            json={"role_ids": ["knowledge_maintainer"]},
        ).status_code
        == 200
    )
    pm_user = _create_user(
        c, admin, name="PM", projects=[{"project_id": "default", "role": "admin"}]
    )
    member = _create_user(c, admin, name="Member")

    # Project manager and regular member cannot create projects
    assert (
        c.post(
            "/api/v1/projects",
            headers=_h(pm_user["token"]),
            json={"name": "Nope1", "type": "warehouse"},
        ).status_code
        == 403
    )
    assert (
        c.post(
            "/api/v1/projects",
            headers=_h(member["token"]),
            json={"name": "Nope2", "type": "warehouse"},
        ).status_code
        == 403
    )

    # Knowledge maintainer CAN create projects, but does NOT get member.manage
    created = _create_project(c, km["token"], "KM Knowledge Base", "warehouse")
    pid = created["id"]
    assert created["my_role"] == "member"
    assert "project.create" in created["permissions"]
    assert "knowledge.publish" in created["permissions"]
    assert "member.manage" not in created["permissions"]

    # KM cannot manage members, rename, archive, restore, or delete the project
    assert (
        c.get(f"/api/v1/projects/{pid}/members", headers=_h(km["token"])).status_code
        == 403
    )
    assert (
        c.put(
            f"/api/v1/projects/{pid}/members/{member['id']}",
            headers=_h(km["token"]),
            json={"role": "member"},
        ).status_code
        == 403
    )
    assert (
        c.patch(
            f"/api/v1/projects/{pid}",
            headers=_h(km["token"]),
            json={"name": "Renamed"},
        ).status_code
        == 403
    )
    assert (
        c.post(f"/api/v1/projects/{pid}/archive", headers=_h(km["token"])).status_code
        == 403
    )
    assert (
        c.post(f"/api/v1/projects/{pid}/restore", headers=_h(km["token"])).status_code
        == 403
    )
    assert (
        c.post(
            f"/api/v1/projects/{pid}/delete",
            headers=_h(km["token"]),
            json={"name": "KM Knowledge Base"},
        ).status_code
        == 403
    )

    # Platform admin retains full lifecycle control
    archived = c.post(f"/api/v1/projects/{pid}/archive", headers=_h(admin))
    assert archived.status_code == 200
    assert archived.json()["status"] == "archived"
    restored = c.post(f"/api/v1/projects/{pid}/restore", headers=_h(admin))
    assert restored.status_code == 200
    assert restored.json()["status"] == "active"


def test_project_manager_rename_frozen_guard_and_split_config_permissions(client):
    c, admin = client
    sales = _create_project(c, admin, "Sales", "warehouse")
    finance = _create_project(c, admin, "Finance", "warehouse")
    sales_id, finance_id = sales["id"], finance["id"]

    mgr = _create_user(
        c,
        admin,
        name="SalesMgr",
        projects=[
            {"project_id": sales_id, "role": "admin"},
            {"project_id": finance_id, "role": "member"},
        ],
    )
    mgr_h = _h(mgr["token"])

    # Project listing includes my_role and effective permissions per project
    listed = {
        item["id"]: item for item in c.get("/api/v1/projects", headers=mgr_h).json()
    }
    assert listed[sales_id]["my_role"] == "admin"
    assert {"member.manage", "project.rename", "project.settings"} <= set(
        listed[sales_id]["permissions"]
    )
    assert listed[finance_id]["my_role"] == "member"
    assert "member.manage" not in listed[finance_id]["permissions"]
    assert "project.rename" not in listed[finance_id]["permissions"]

    # Sales manager can rename and edit regular settings in Sales
    renamed = c.patch(
        f"/api/v1/projects/{sales_id}", headers=mgr_h, json={"name": "Sales V2"}
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Sales V2"
    assert (
        c.put(
            f"/api/v1/projects/{sales_id}/auto-build",
            headers=mgr_h,
            json={"enabled": False},
        ).status_code
        == 200
    )
    assert (
        c.put(
            f"/api/v1/projects/{sales_id}/schedule",
            headers=mgr_h,
            json={"interval_seconds": 3600},
        ).status_code
        == 200
    )

    # Cross-project direct API bypass in Finance is rejected (403)
    assert (
        c.patch(
            f"/api/v1/projects/{finance_id}",
            headers=mgr_h,
            json={"name": "Hacked Finance"},
        ).status_code
        == 403
    )
    assert (
        c.put(
            f"/api/v1/projects/{finance_id}/auto-build",
            headers=mgr_h,
            json={"enabled": False},
        ).status_code
        == 403
    )

    # Plain project_manager is rejected on split sensitive config endpoints (403)
    assert (
        c.post(
            f"/api/v1/projects/{sales_id}/pull-instances",
            headers=mgr_h,
            json={
                "instance_id": "ds1",
                "plugin_id": "dtb",
                "display_name": "DS1",
                "enabled": False,
                "parameters": {},
            },
        ).status_code
        == 403
    )
    assert (
        c.put(
            f"/api/v1/projects/{sales_id}/executors",
            headers=mgr_h,
            json={"executors": []},
        ).status_code
        == 403
    )
    assert (
        c.get(
            f"/api/v1/projects/{sales_id}/discovery-config", headers=mgr_h
        ).status_code
        == 403
    )
    assert (
        c.get(
            f"/api/v1/projects/{sales_id}/evolution/config", headers=mgr_h
        ).status_code
        == 403
    )
    assert (
        c.get(
            f"/api/v1/projects/{sales_id}/evolution-policy", headers=mgr_h
        ).status_code
        == 403
    )

    # Granting explicit config permissions via custom project role unlocks each endpoint
    ops_role = _create_custom_role(
        c,
        admin,
        "ProjectOps",
        [
            "project.read",
            "datasource.manage",
            "executor.manage",
            "discovery.manage",
            "evolution.manage",
        ],
        delegatable=False,
    )
    assert (
        c.put(
            f"/api/v1/projects/{sales_id}/members/{mgr['id']}",
            headers=_h(admin),
            json={"role_ids": ["project_manager", ops_role["id"]]},
        ).status_code
        == 200
    )
    assert (
        c.put(
            f"/api/v1/projects/{sales_id}/executors",
            headers=mgr_h,
            json={"executors": []},
        ).status_code
        == 200
    )
    assert (
        c.get(
            f"/api/v1/projects/{sales_id}/discovery-config", headers=mgr_h
        ).status_code
        == 200
    )
    assert (
        c.get(
            f"/api/v1/projects/{sales_id}/evolution/config", headers=mgr_h
        ).status_code
        == 200
    )
    assert (
        c.get(
            f"/api/v1/projects/{sales_id}/evolution-policy", headers=mgr_h
        ).status_code
        == 200
    )

    # Frozen (archived) project rejects rename with 409 for both manager and admin
    assert (
        c.post(f"/api/v1/projects/{sales_id}/archive", headers=_h(admin)).status_code
        == 200
    )
    for tok in (mgr["token"], admin):
        res = c.patch(
            f"/api/v1/projects/{sales_id}",
            headers=_h(tok),
            json={"name": "Frozen Rename"},
        )
        assert res.status_code == 409, res.text
        assert res.json()["detail"] == "项目已归档"


def test_scoped_member_delegation_and_compat_member_fields(client):
    c, admin = client
    sales = _create_project(c, admin, "SalesDeleg", "warehouse")
    finance = _create_project(c, admin, "FinDeleg", "warehouse")
    sales_id, finance_id = sales["id"], finance["id"]

    mgr = _create_user(
        c,
        admin,
        name="DelegMgr",
        projects=[{"project_id": sales_id, "role": "admin"}],
    )
    target = _create_user(c, admin, name="TargetUser", projects=[])

    sql_role = _create_custom_role(
        c,
        admin,
        "SqlRunner",
        ["project.read", "sql.execute"],
        delegatable=True,
    )
    non_deleg_role = _create_custom_role(
        c,
        admin,
        "LockedReader",
        ["project.read"],
        delegatable=False,
    )
    subset_role = _create_custom_role(
        c,
        admin,
        "ReaderOnly",
        ["project.read", "knowledge.read"],
        delegatable=True,
    )

    # Even if mgr holds sql.execute in Finance, delegation in Sales only evaluates Sales permissions
    assert (
        c.put(
            f"/api/v1/projects/{finance_id}/members/{mgr['id']}",
            headers=_h(admin),
            json={"role_ids": [sql_role["id"]]},
        ).status_code
        == 200
    )

    # Manager cannot assign platform role (422)
    assert (
        c.put(
            f"/api/v1/projects/{sales_id}/members/{target['id']}",
            headers=_h(mgr["token"]),
            json={"role_ids": ["knowledge_maintainer"]},
        ).status_code
        == 422
    )
    # Manager cannot assign non-delegatable project role (403)
    assert (
        c.put(
            f"/api/v1/projects/{sales_id}/members/{target['id']}",
            headers=_h(mgr["token"]),
            json={"role_ids": [non_deleg_role["id"]]},
        ).status_code
        == 403
    )
    # Manager cannot assign delegatable role exceeding Sales permissions (403)
    assert (
        c.put(
            f"/api/v1/projects/{sales_id}/members/{target['id']}",
            headers=_h(mgr["token"]),
            json={"role_ids": [sql_role["id"]]},
        ).status_code
        == 403
    )

    # Manager CAN assign delegatable subset role in Sales
    assigned = c.put(
        f"/api/v1/projects/{sales_id}/members/{target['id']}",
        headers=_h(mgr["token"]),
        json={"role_ids": [subset_role["id"]]},
    )
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    assert body["id"] == target["id"]
    assert body["user_id"] == target["id"]
    assert body["token_id"] == target["id"]
    assert body["role"] == "member"
    assert body["role_ids"] == [subset_role["id"]]

    # GET /members returns both user_id and compat token_id with same value
    members = {
        item["user_id"]: item
        for item in c.get(
            f"/api/v1/projects/{sales_id}/members", headers=_h(mgr["token"])
        ).json()
    }
    assert members[target["id"]]["token_id"] == target["id"]
    assert members[target["id"]]["role_ids"] == [subset_role["id"]]


def test_last_explicit_project_manager_protection_across_all_mutations(client):
    c, admin = client
    p_managed = _create_project(c, admin, "ManagedProj", "warehouse")
    p_unmanaged = _create_project(c, admin, "UnmanagedProj", "warehouse")
    pid = p_managed["id"]

    # Custom role that grants member.manage
    custom_mgr_role = _create_custom_role(
        c,
        admin,
        "CustomMgr",
        ["project.read", "member.manage"],
        delegatable=True,
    )
    sole_mgr = _create_user(c, admin, name="SoleMgr", projects=[])
    second_mgr = _create_user(c, admin, name="SecondMgr", projects=[])
    plain_member = _create_user(
        c,
        admin,
        name="PlainMem",
        projects=[{"project_id": p_unmanaged["id"], "role": "member"}],
    )

    assert (
        c.put(
            f"/api/v1/projects/{pid}/members/{sole_mgr['id']}",
            headers=_h(admin),
            json={"role_ids": [custom_mgr_role["id"]]},
        ).status_code
        == 200
    )

    # All 4 mutation paths return 409 when sole explicit manager would drop 1 -> 0
    assert (
        c.put(
            f"/api/v1/projects/{pid}/members/{sole_mgr['id']}",
            headers=_h(admin),
            json={"role": "member"},
        ).status_code
        == 409
    )
    assert (
        c.delete(
            f"/api/v1/projects/{pid}/members/{sole_mgr['id']}",
            headers=_h(admin),
        ).status_code
        == 409
    )
    assert (
        c.post(
            f"/api/v1/admin/users/{sole_mgr['id']}/disable",
            headers=_h(admin),
        ).status_code
        == 409
    )
    assert (
        c.delete(
            f"/api/v1/tokens/{sole_mgr['id']}",
            headers=_h(admin),
        ).status_code
        == 409
    )
    assert (
        c.patch(
            f"/api/v1/admin/roles/{custom_mgr_role['id']}",
            headers=_h(admin),
            json={"permissions": ["project.read"]},
        ).status_code
        == 409
    )

    # Project with 0 explicit managers is unaffected when disabling a normal member
    assert (
        c.post(
            f"/api/v1/admin/users/{plain_member['id']}/disable",
            headers=_h(admin),
        ).status_code
        == 200
    )

    # Handing off to a second manager allows disabling the first, then protects the remaining one
    assert (
        c.put(
            f"/api/v1/projects/{pid}/members/{second_mgr['id']}",
            headers=_h(admin),
            json={"role": "admin"},
        ).status_code
        == 200
    )
    assert (
        c.post(
            f"/api/v1/admin/users/{sole_mgr['id']}/disable",
            headers=_h(admin),
        ).status_code
        == 200
    )
    assert (
        c.post(
            f"/api/v1/admin/users/{second_mgr['id']}/disable",
            headers=_h(admin),
        ).status_code
        == 409
    )


def test_candidate_users_directory_project_scoping_and_admin_catalog_isolation(client):
    c, admin = client
    sales = _create_project(c, admin, "SalesUsers", "warehouse")
    finance = _create_project(c, admin, "FinUsers", "warehouse")
    sales_id, finance_id = sales["id"], finance["id"]

    sales_mgr = _create_user(
        c,
        admin,
        name="SalesMgr",
        projects=[
            {"project_id": sales_id, "role": "admin"},
            {"project_id": finance_id, "role": "member"},
        ],
    )
    candidate = _create_user(c, admin, name="Candidate", projects=[])
    disabled_user = _create_user(c, admin, name="Disabled", projects=[])
    assert (
        c.post(
            f"/api/v1/admin/users/{disabled_user['id']}/disable",
            headers=_h(admin),
        ).status_code
        == 200
    )

    # Sales manager can query candidates for Sales, gets 3-field shape without admins or disabled users
    res = c.get(
        "/api/v1/users",
        params={"project": sales_id},
        headers=_h(sales_mgr["token"]),
    )
    assert res.status_code == 200, res.text
    rows = res.json()
    assert all(set(row) == {"id", "name", "role"} for row in rows)
    ids = {row["id"] for row in rows}
    assert candidate["id"] in ids
    assert disabled_user["id"] not in ids
    assert all(row["role"] != "admin" for row in rows)

    # Sales manager cannot query candidates for Finance (only a member there -> 403)
    assert (
        c.get(
            "/api/v1/users",
            params={"project": finance_id},
            headers=_h(sales_mgr["token"]),
        ).status_code
        == 403
    )

    # Full account and role catalogs remain Admin-only
    assert (
        c.get("/api/v1/admin/users", headers=_h(sales_mgr["token"])).status_code == 403
    )
    assert (
        c.get("/api/v1/admin/roles", headers=_h(sales_mgr["token"])).status_code == 403
    )
