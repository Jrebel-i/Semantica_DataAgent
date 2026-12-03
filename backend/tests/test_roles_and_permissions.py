"""Tests for Ticket #512: scoped roles, preset roles, and the permission evaluator."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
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


def _assert_single_alembic_head(cfg: Config) -> None:
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1, heads


def _make_user(c, admin_token, name="U", role="user", projects=None):
    body = {"name": name, "role": role}
    if projects is not None:
        body["projects"] = projects
    res = c.post("/api/v1/admin/users", headers=_h(admin_token), json=body)
    assert res.status_code == 201, res.text
    return res.json()


def _make_project(c, admin_token, name="P"):
    res = c.post(
        "/api/v1/projects",
        headers=_h(admin_token),
        json={"name": name, "type": "warehouse"},
    )
    assert res.status_code in (200, 201), res.text
    return res.json()["id"]


def test_preset_roles_catalog_and_admin_only(client):
    c, admin = client
    user = _make_user(c, admin)
    assert c.get("/api/v1/admin/roles").status_code == 401
    assert c.get("/api/v1/admin/roles", headers=_h(user["token"])).status_code == 403
    catalog = c.get("/api/v1/admin/roles", headers=_h(admin)).json()
    roles = {r["id"]: r for r in catalog["roles"]}
    assert {
        "platform_admin",
        "knowledge_maintainer",
        "project_manager",
        "platform_user",
    } <= set(roles)
    assert all(roles[i]["preset"] for i in roles)
    assert roles["platform_admin"]["scope"] == "platform"
    assert roles["platform_user"]["scope"] == "project"
    km = set(roles["knowledge_maintainer"]["permissions"])
    assert "project.create" in km and "knowledge.publish" in km
    assert "member.manage" not in km and "sql.execute" not in km
    assert "user.manage" not in km
    pm = set(roles["project_manager"]["permissions"])
    assert "member.manage" in pm and "datasource.manage" not in pm
    pu = set(roles["platform_user"]["permissions"])
    assert "sql.execute" not in pu and "result.download" not in pu
    assert {p["id"] for p in catalog["permissions"]} >= pm | pu | km
    # catalog matches the code-maintained presets (migration seed + startup sync)
    from semantica_dataagent.permissions import PRESET_ROLES

    for preset in PRESET_ROLES:
        assert roles[preset.id]["permissions"] == sorted(preset.permissions)
        assert roles[preset.id]["delegatable"] == preset.delegatable


def test_me_summary_keeps_compat_role(client):
    c, admin = client
    me = c.get("/api/v1/me", headers=_h(admin)).json()
    assert me["role"] == "admin"
    assert me["name"] == "initial admin" and me["user_id"]
    assert "user.manage" in me["permissions"]
    user = _make_user(c, admin, name="Zed")
    me = c.get("/api/v1/me", headers=_h(user["token"])).json()
    assert me["role"] == "user" and me["user_id"] == user["id"]
    assert me["name"] == "Zed"
    assert me["permissions"] == []


def test_preset_roles_immutable_and_custom_role_validation(client):
    c, admin = client
    h = _h(admin)
    assert (
        c.patch(
            "/api/v1/admin/roles/platform_user",
            headers=h,
            json={"permissions": ["project.read"]},
        ).status_code
        == 409
    )
    bad = c.post(
        "/api/v1/admin/roles",
        headers=h,
        json={"name": "x", "scope": "project", "permissions": ["nope"]},
    )
    assert bad.status_code == 422
    bad = c.post(
        "/api/v1/admin/roles",
        headers=h,
        json={"name": "x", "scope": "project", "permissions": ["user.manage"]},
    )
    assert bad.status_code == 422
    ok = c.post(
        "/api/v1/admin/roles",
        headers=h,
        json={
            "name": "Analyst",
            "scope": "project",
            "delegatable": True,
            "permissions": ["project.read", "sql.execute"],
        },
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["preset"] is False
    dup = c.post(
        "/api/v1/admin/roles",
        headers=h,
        json={"name": "Analyst", "scope": "project", "permissions": []},
    )
    assert dup.status_code == 409
    got = c.get(f"/api/v1/admin/roles/{ok.json()['id']}", headers=h)
    assert got.json()["permissions"] == ["project.read", "sql.execute"]
    assert c.get("/api/v1/admin/roles/missing", headers=h).status_code == 404


def test_binding_tables_prevent_duplicates_and_derive_legacy(client):
    c, admin = client
    pid = _make_project(c, admin)
    u = _make_user(c, admin, projects=[{"project_id": pid, "role": "member"}])

    import os

    with sqlite3.connect(os.environ["DATAAGENT_DB_PATH"]) as conn:
        rows = conn.execute(
            "SELECT project_id, role_id FROM project_role_bindings WHERE user_id=?",
            (u["id"],),
        ).fetchall()
        assert rows == [(pid, "platform_user")]
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO project_role_bindings (project_id, user_id, role_id, "
                "created_at) VALUES (?, ?, 'platform_user', '2026-01-01')",
                (pid, u["id"]),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO project_role_bindings (project_id, user_id, role_id, "
                "created_at) VALUES (NULL, ?, 'platform_user', '2026-01-01')",
                (u["id"],),
            )
        admin_rows = conn.execute(
            "SELECT role_id FROM platform_role_bindings WHERE user_id = "
            "(SELECT id FROM users WHERE role='admin')"
        ).fetchall()
        assert admin_rows == [("platform_admin",)]
    # member -> admin promotion and removal follow through the legacy API
    assert (
        c.put(
            f"/api/v1/projects/{pid}/members/{u['id']}",
            headers=_h(admin),
            json={"role": "admin"},
        ).status_code
        == 200
    )
    with sqlite3.connect(os.environ["DATAAGENT_DB_PATH"]) as conn:
        assert conn.execute(
            "SELECT role_id FROM project_role_bindings WHERE user_id=?", (u["id"],)
        ).fetchall() == [("project_manager",)]
    _make_user(c, admin, name="Other", projects=[{"project_id": pid, "role": "admin"}])
    assert (
        c.delete(
            f"/api/v1/projects/{pid}/members/{u['id']}", headers=_h(admin)
        ).status_code
        == 204
    )
    with sqlite3.connect(os.environ["DATAAGENT_DB_PATH"]) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM project_role_bindings WHERE user_id=?",
                (u["id"],),
            ).fetchone()[0]
            == 0
        )


def _bind(role_id, user_id, project_id=None, granted_by=None):
    from semantica_dataagent.db import (
        PlatformRoleBinding,
        ProjectRoleBinding,
        sessions,
    )

    with sessions().begin() as db:
        if project_id is None:
            db.add(
                PlatformRoleBinding(
                    user_id=user_id, role_id=role_id, granted_by=granted_by
                )
            )
        else:
            db.add(
                ProjectRoleBinding(
                    project_id=project_id,
                    user_id=user_id,
                    role_id=role_id,
                    granted_by=granted_by,
                )
            )


def test_evaluator_union_of_platform_and_project_bindings(client):
    c, admin = client
    from semantica_dataagent.db import sessions
    from semantica_dataagent.permissions import effective_permissions, evaluate

    sales = _make_project(c, admin, "Sales")
    finance = _make_project(c, admin, "Fin")
    u = _make_user(c, admin, projects=[])
    _bind("project_manager", u["id"], sales)
    _bind("platform_user", u["id"], finance)
    _bind("knowledge_maintainer", u["id"])
    with sessions()() as db:
        sales_perms = effective_permissions(db, u["id"], sales)
        fin_perms = effective_permissions(db, u["id"], finance)
        assert {"member.manage", "knowledge.publish"} <= sales_perms
        assert "member.manage" not in fin_perms
        assert "knowledge.publish" in fin_perms  # platform binding applies everywhere
        assert "sql.execute" not in sales_perms
        assert evaluate(db, u["id"], "member.manage", sales).allowed
        denied = evaluate(db, u["id"], "member.manage", finance)
        assert not denied.allowed and denied.status_code == 403
        # platform-only point ignores project scope
        assert evaluate(db, u["id"], "project.create", finance).allowed
        assert not evaluate(db, u["id"], "user.manage").allowed
        assert not evaluate(db, "nobody", "project.read", sales).allowed


def test_evaluator_gates_types_frozen_and_disabled_users(client):
    c, admin = client
    from semantica_dataagent.db import sessions
    from semantica_dataagent.permissions import evaluate

    pid = _make_project(c, admin)
    admin_id = c.get("/api/v1/me", headers=_h(admin)).json()["user_id"]
    with sessions()() as db:
        assert evaluate(
            db, admin_id, "sql.execute", pid, project_type="warehouse"
        ).allowed
        doc = evaluate(db, admin_id, "sql.execute", pid, project_type="document")
        assert not doc.allowed and doc.status_code == 422
        frozen = evaluate(db, admin_id, "build.run", pid, project_frozen=True)
        assert not frozen.allowed and frozen.status_code == 409
        # read points still work on frozen projects
        assert evaluate(
            db, admin_id, "knowledge.read", pid, project_frozen=True
        ).allowed
    u = _make_user(c, admin, projects=[])
    _bind("platform_user", u["id"], pid)
    c.post(f"/api/v1/admin/users/{u['id']}/disable", headers=_h(admin))
    with sessions()() as db:
        assert not evaluate(db, u["id"], "project.read", pid).allowed


def test_custom_role_expansion_conflicts_with_delegation(client):
    c, admin = client
    h = _h(admin)
    from semantica_dataagent.db import sessions
    from semantica_dataagent.permissions import delegatable_permissions

    sales = _make_project(c, admin, "S")
    finance = _make_project(c, admin, "F")
    role = c.post(
        "/api/v1/admin/roles",
        headers=h,
        json={
            "name": "Reader+",
            "scope": "project",
            "delegatable": True,
            "permissions": ["project.read"],
        },
    ).json()
    manager = _make_user(c, admin, name="Mgr", projects=[])
    member = _make_user(c, admin, name="Mem", projects=[])
    _bind("project_manager", manager["id"], sales)
    _bind(role["id"], member["id"], sales, granted_by=manager["id"])
    with sessions()() as db:
        assert "sql.execute" not in delegatable_permissions(db, manager["id"], sales)
        # delegation capability is evaluated per target project only
        assert delegatable_permissions(db, manager["id"], finance) == frozenset()
    # within the manager's delegatable set: allowed
    ok = c.patch(
        f"/api/v1/admin/roles/{role['id']}",
        headers=h,
        json={"permissions": ["project.read", "knowledge.query"]},
    )
    assert ok.status_code == 200, ok.text
    # beyond it: 409 with a conflict list, and nothing changes
    res = c.patch(
        f"/api/v1/admin/roles/{role['id']}",
        headers=h,
        json={"permissions": ["project.read", "knowledge.query", "sql.execute"]},
    )
    assert res.status_code == 409
    conflicts = res.json()["detail"]["conflicts"]
    assert conflicts == [
        {
            "project_id": sales,
            "user_id": member["id"],
            "granted_by": manager["id"],
            "excess_permissions": ["sql.execute"],
        }
    ]
    unchanged = c.get(f"/api/v1/admin/roles/{role['id']}", headers=h).json()
    assert "sql.execute" not in unchanged["permissions"]
    # admin-granted bindings are not delegations and expand freely
    admin_bound = c.post(
        "/api/v1/admin/roles",
        headers=h,
        json={
            "name": "AdminGiven",
            "scope": "project",
            "permissions": ["project.read"],
        },
    ).json()
    _bind(admin_bound["id"], member["id"], finance, granted_by=None)
    assert (
        c.patch(
            f"/api/v1/admin/roles/{admin_bound['id']}",
            headers=h,
            json={"permissions": ["project.read", "sql.execute"]},
        ).status_code
        == 200
    )


def test_migration_0056_seeds_and_backfills_bindings(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(db_path))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    from semantica_dataagent.cli import _migration_config

    cfg = _migration_config()
    command.upgrade(cfg, "0055")
    with sqlite3.connect(db_path) as conn:
        for uid, role in (("a", "admin"), ("m", "user"), ("pm", "user")):
            conn.execute(
                "INSERT INTO users (id, credential_digest, name, role, status, "
                "credential_version, issued_at, created_at) VALUES "
                "(?, ?, ?, ?, 'active', 1, '2026-01-01', '2026-01-01')",
                (uid, "d" + uid, uid, role),
            )
        conn.execute("INSERT INTO project_members VALUES ('default', 'm', 'member')")
        conn.execute("INSERT INTO project_members VALUES ('default', 'pm', 'admin')")
        conn.commit()
    command.upgrade(cfg, "0056")
    command.upgrade(cfg, "0056")  # idempotent
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM roles WHERE preset=1").fetchone() == (
            4,
        )
        assert conn.execute(
            "SELECT user_id, role_id FROM platform_role_bindings"
        ).fetchall() == [("a", "platform_admin")]
        assert sorted(
            conn.execute(
                "SELECT user_id, role_id FROM project_role_bindings"
            ).fetchall()
        ) == [("m", "platform_user"), ("pm", "project_manager")]
        stored = {
            r[0]: json.loads(r[1])
            for r in conn.execute("SELECT id, permissions FROM roles")
        }
    from semantica_dataagent.permissions import PRESET_ROLES

    for preset in PRESET_ROLES:
        assert stored[preset.id] == sorted(preset.permissions)

    _assert_single_alembic_head(cfg)
