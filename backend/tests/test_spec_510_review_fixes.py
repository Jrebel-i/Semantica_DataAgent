"""Regression tests for all 10 backend findings from Spec #510 review."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi import HTTPException
from fastapi.testclient import TestClient
from semantica_dataagent import cli


def _alembic_config(db_path: Path) -> Config:
    cfg = Config()
    cfg.set_main_option(
        "script_location", str(Path(cli.__file__).parent / "migrations")
    )
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg


def _schema_version(db_path: Path) -> str | None:
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    return str(row[0]) if row else None


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("DATAAGENT_AGENT_ROOT", str(tmp_path / "agents"))
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    admin_token = initialize()
    with TestClient(app) as c:
        yield c, admin_token


def _seed_0054_db(db_path: Path, *, with_eval_candidate: bool = True) -> dict[str, str]:
    from semantica_dataagent.db import digest

    command.upgrade(_alembic_config(db_path), "0054")
    admin_plain = "legacy-admin-secret-0054"
    pm_plain = "legacy-pm-secret-0054"
    eval_plain = "legacy-eval-secret-0054"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO tokens (id, digest, name, role, created_at, revoked) "
            "VALUES (?, ?, ?, ?, ?, 0)",
            ("tok-admin", digest(admin_plain), "Legacy Admin", "admin", "2026-01-01"),
        )
        conn.execute(
            "INSERT INTO tokens (id, digest, name, role, created_at, revoked) "
            "VALUES (?, ?, ?, ?, ?, 0)",
            ("tok-pm", digest(pm_plain), "Project Lead", "user", "2026-01-01"),
        )
        conn.execute(
            "INSERT INTO project_members (project_id, token_id, role) VALUES ('default', 'tok-pm', 'admin')"
        )
        if with_eval_candidate:
            conn.execute(
                "INSERT INTO tokens (id, digest, name, role, created_at, revoked) "
                "VALUES (?, ?, ?, ?, ?, 0)",
                (
                    "tok-eval",
                    digest(eval_plain),
                    "eval-1234abcd",
                    "user",
                    "2026-01-01",
                ),
            )
            conn.execute(
                "INSERT INTO project_members (project_id, token_id, role) VALUES ('default', 'tok-eval', 'member')"
            )
        conn.commit()
    return {"admin": admin_plain, "pm": pm_plain, "eval": eval_plain}


# ---------------------------------------------------------------------------
# High #1: Normal startup cannot bypass legacy pre-0055 eval-token triage
# ---------------------------------------------------------------------------


def test_high1_normal_startup_rejects_pre_0055_and_requires_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    from semantica_dataagent.legacy_migration import (
        LEGACY_MIGRATION_REQUIRED_KEY,
        LEGACY_MIGRATION_VERIFIED_KEY,
        run_offline_migration,
    )

    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    started: list[bool] = []
    monkeypatch.setattr(cli, "_serve", lambda: started.append(True))

    # 1. Fresh empty DB still initializes, migrates, and serves normally
    fresh_db = tmp_path / "fresh.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(fresh_db))
    assert cli.initialize()
    assert cli.main(["migrate"]) == 0
    assert cli.main(["serve"]) == 0
    assert started == [True]
    started.clear()

    # 2. Pre-0055 DB with legacy tokens is refused by migrate, serve, and init
    legacy_db = tmp_path / "legacy_0054.db"
    _seed_0054_db(legacy_db)
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(legacy_db))

    assert cli.main(["migrate"]) == 1
    err = capsys.readouterr().err
    assert "Pre-0055 databases are no longer supported" in err
    for subcommand in ("migrate-triage", "migrate-offline"):
        assert cli.main([subcommand, "--db", str(legacy_db)]) == 1
        assert "Pre-0055 databases are no longer supported" in capsys.readouterr().err
    assert _schema_version(legacy_db) == "0054"

    assert cli.main(["serve"]) == 1
    assert started == []
    assert _schema_version(legacy_db) == "0054"

    with pytest.raises(
        cli.MigrationError, match="Pre-0055 databases are no longer supported"
    ):
        cli.initialize()
    assert _schema_version(legacy_db) == "0054"

    # 3. Direct alembic upgrade head without migrate-offline still blocks serve
    bypassed_db = tmp_path / "bypassed.db"
    _seed_0054_db(bypassed_db)
    command.upgrade(_alembic_config(bypassed_db), "head")
    with sqlite3.connect(bypassed_db) as conn:
        rows = dict(
            conn.execute(
                "SELECT key, value FROM settings WHERE key IN (?, ?)",
                (LEGACY_MIGRATION_REQUIRED_KEY, LEGACY_MIGRATION_VERIFIED_KEY),
            ).fetchall()
        )
    assert rows.get(LEGACY_MIGRATION_REQUIRED_KEY) == "1"
    assert LEGACY_MIGRATION_VERIFIED_KEY not in rows

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(bypassed_db))
    assert cli.main(["serve"]) == 1
    assert started == []
    assert "migrate-offline" in capsys.readouterr().err

    # 4. After migrate-offline completes and verifies, serve starts cleanly
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(legacy_db))
    command.upgrade(_alembic_config(legacy_db), "0058")
    result = run_offline_migration(
        legacy_db,
        triage_decisions={"tok-eval": "eval"},
    )
    assert result.verification.ok
    with sqlite3.connect(legacy_db) as conn:
        verified = conn.execute(
            "SELECT value FROM settings WHERE key = ?",
            (LEGACY_MIGRATION_VERIFIED_KEY,),
        ).fetchone()
    assert verified is not None and verified[0]
    assert cli.main(["serve"]) == 0
    assert started == [True]


# ---------------------------------------------------------------------------
# High #2: Race between revocation and member/user/role writes + empty role
# ---------------------------------------------------------------------------


def test_high2_transactional_reauth_blocks_disabled_or_demoted_caller_and_empty_role(
    client,
):
    from semantica_dataagent.auth import Requester
    from semantica_dataagent.db import (
        PlatformRoleBinding,
        ProjectRoleBinding,
        User,
        sessions,
    )
    from semantica_dataagent.project_api import (
        ProjectMemberUpdate,
        delete_project_member,
        put_project_member,
    )
    from semantica_dataagent.project_context import current_project
    from semantica_dataagent.role_api import (
        RoleCreate,
        RoleUpdate,
        create_role,
        update_role,
    )
    from semantica_dataagent.user_api import (
        UserPlatformRolesUpdate,
        create_user_tx,
        disable_user_tx,
        reset_user_token_tx,
        restore_user_tx,
        set_admin_user_platform_roles,
    )

    c, admin_token = client
    h_admin = _headers(admin_token)

    # Create a second admin and a project manager + member
    admin2 = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={"name": "Admin2", "role": "admin"},
    ).json()
    pm = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={
            "name": "PM",
            "role": "user",
            "projects": [{"project_id": "default", "role": "admin"}],
        },
    ).json()
    member = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={
            "name": "TargetMember",
            "role": "user",
            "projects": [{"project_id": "default", "role": "member"}],
        },
    ).json()

    # Create an empty-permission project role and verify member PUT rejects it (422)
    empty_role = c.post(
        "/api/v1/admin/roles",
        headers=h_admin,
        json={
            "name": "EmptyRole",
            "scope": "project",
            "delegatable": True,
            "permissions": [],
        },
    ).json()
    resp_empty = c.put(
        f"/api/v1/projects/default/members/{member['id']}",
        headers=h_admin,
        json={"role_ids": [empty_role["id"]]},
    )
    assert resp_empty.status_code == 422

    # Simulate PM demoted between dependency check and BEGIN IMMEDIATE lock
    stale_pm = Requester(id=pm["id"], role="user", token=pm["token"])
    scope = current_project("default")
    with sessions().begin() as db:
        db.query(ProjectRoleBinding).filter(
            ProjectRoleBinding.user_id == pm["id"]
        ).delete()
    with pytest.raises(HTTPException) as exc:
        put_project_member(
            "default",
            member["id"],
            ProjectMemberUpdate(role="member"),
            scope,
            stale_pm,
        )
    assert exc.value.status_code == 404

    # Simulate PM disabled between dependency check and BEGIN IMMEDIATE lock
    with sessions().begin() as db:
        db.get(User, pm["id"]).status = "disabled"
    with pytest.raises(HTTPException) as exc:
        delete_project_member("default", member["id"], scope, stale_pm)
    assert exc.value.status_code == 401

    # Simulate Admin2 demoted from platform_admin before user/role write lock
    stale_admin2 = Requester(id=admin2["id"], role="admin", token=admin2["token"])
    with sessions().begin() as db:
        db.query(PlatformRoleBinding).filter(
            PlatformRoleBinding.user_id == admin2["id"]
        ).delete()
    with pytest.raises(HTTPException) as exc:
        create_user_tx(name="Ghost", role="user", projects=[], actor=stale_admin2)
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        disable_user_tx(user_id=member["id"], actor=stale_admin2)
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        reset_user_token_tx(
            user_id=member["id"], expected_credential_version=1, actor=stale_admin2
        )
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        set_admin_user_platform_roles(
            member["id"], UserPlatformRolesUpdate(role_ids=[]), stale_admin2
        )
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        create_role(
            RoleCreate(
                name="BlockedRole", scope="project", permissions=["project.read"]
            ),
            stale_admin2,
        )
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        update_role(empty_role["id"], RoleUpdate(name="Renamed"), stale_admin2)
    assert exc.value.status_code == 403

    # Simulate Admin2 disabled before restore lock -> 401
    with sessions().begin() as db:
        db.get(User, admin2["id"]).status = "disabled"
    with pytest.raises(HTTPException) as exc:
        restore_user_tx(
            user_id=pm["id"], expected_credential_version=1, actor=stale_admin2
        )
    assert exc.value.status_code == 401


# ---------------------------------------------------------------------------
# High #3: Custom role.manage is NOT a platform_admin delegation exemption
# ---------------------------------------------------------------------------


def test_high3_custom_role_manage_is_not_platform_admin_delegation_exemption(client):
    c, admin_token = client
    h_admin = _headers(admin_token)

    # Custom platform role with role.manage (not platform_admin)
    custom_plat = c.post(
        "/api/v1/admin/roles",
        headers=h_admin,
        json={
            "name": "CustomRoleMgr",
            "scope": "platform",
            "permissions": ["role.manage"],
        },
    ).json()
    # Non-delegatable role and superset role (sql.execute is not in project_manager)
    non_deleg = c.post(
        "/api/v1/admin/roles",
        headers=h_admin,
        json={
            "name": "NonDelegRead",
            "scope": "project",
            "delegatable": False,
            "permissions": ["project.read"],
        },
    ).json()
    superset = c.post(
        "/api/v1/admin/roles",
        headers=h_admin,
        json={
            "name": "SqlRunner",
            "scope": "project",
            "delegatable": True,
            "permissions": ["project.read", "sql.execute"],
        },
    ).json()

    actor = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={
            "name": "RoleMgrPM",
            "role": "user",
            "projects": [{"project_id": "default", "role": "admin"}],
        },
    ).json()
    assert (
        c.put(
            f"/api/v1/admin/users/{actor['id']}/roles",
            headers=h_admin,
            json={"role_ids": [custom_plat["id"]]},
        ).status_code
        == 200
    )
    target = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={"name": "TargetUser", "role": "user", "projects": []},
    ).json()

    h_actor = _headers(actor["token"])
    # Must NOT be treated as platform_admin on admin endpoints
    assert c.get("/api/v1/admin/roles", headers=h_actor).status_code == 403
    # Must obey non-delegatable flag and permission subset checks
    assert (
        c.put(
            f"/api/v1/projects/default/members/{target['id']}",
            headers=h_actor,
            json={"role_ids": [non_deleg["id"]]},
        ).status_code
        == 403
    )
    assert (
        c.put(
            f"/api/v1/projects/default/members/{target['id']}",
            headers=h_actor,
            json={"role_ids": [superset["id"]]},
        ).status_code
        == 403
    )


# ---------------------------------------------------------------------------
# High #4: Last explicit project manager consistency (project.read + triage)
# ---------------------------------------------------------------------------


def test_high4_last_explicit_project_manager_consistent_across_roles_and_triage(
    client, tmp_path: Path
):
    from semantica_dataagent.legacy_migration import (
        OfflineMigrationError,
        run_offline_migration,
    )

    c, admin_token = client
    h_admin = _headers(admin_token)

    proj = c.post(
        "/api/v1/projects",
        headers=h_admin,
        json={"name": "MgrGuardProj", "type": "warehouse"},
    ).json()
    pid = proj["id"]

    # Case A: Custom project role with project.read + member.manage -> removing project.read blocked (409)
    pm_role = c.post(
        "/api/v1/admin/roles",
        headers=h_admin,
        json={
            "name": "CustomPMRole",
            "scope": "project",
            "delegatable": True,
            "permissions": ["project.read", "member.manage"],
        },
    ).json()
    u1 = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={"name": "SolePM", "role": "user", "projects": []},
    ).json()
    assert (
        c.put(
            f"/api/v1/projects/{pid}/members/{u1['id']}",
            headers=h_admin,
            json={"role_ids": [pm_role["id"]]},
        ).status_code
        == 200
    )
    assert (
        c.patch(
            f"/api/v1/admin/roles/{pm_role['id']}",
            headers=h_admin,
            json={"permissions": ["member.manage"]},
        ).status_code
        == 409
    )

    # Case B: Sole PM gets member.manage from project role and project.read from platform role
    proj2 = c.post(
        "/api/v1/projects",
        headers=h_admin,
        json={"name": "SplitPermProj", "type": "warehouse"},
    ).json()
    pid2 = proj2["id"]
    manage_only = c.post(
        "/api/v1/admin/roles",
        headers=h_admin,
        json={
            "name": "ManageOnlyProj",
            "scope": "project",
            "delegatable": False,
            "permissions": ["member.manage"],
        },
    ).json()
    plat_read = c.post(
        "/api/v1/admin/roles",
        headers=h_admin,
        json={
            "name": "PlatRead",
            "scope": "platform",
            "permissions": ["project.read"],
        },
    ).json()
    u2 = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={"name": "SplitPM", "role": "user", "projects": []},
    ).json()
    assert (
        c.put(
            f"/api/v1/admin/users/{u2['id']}/roles",
            headers=h_admin,
            json={"role_ids": [plat_read["id"]]},
        ).status_code
        == 200
    )
    assert (
        c.put(
            f"/api/v1/projects/{pid2}/members/{u2['id']}",
            headers=h_admin,
            json={"role_ids": [manage_only["id"]]},
        ).status_code
        == 200
    )
    # Revoking platform role that supplies project.read -> 409
    assert (
        c.put(
            f"/api/v1/admin/users/{u2['id']}/roles",
            headers=h_admin,
            json={"role_ids": []},
        ).status_code
        == 409
    )
    # Editing platform role to drop project.read -> 409
    assert (
        c.patch(
            f"/api/v1/admin/roles/{plat_read['id']}",
            headers=h_admin,
            json={"permissions": []},
        ).status_code
        == 409
    )

    # Case C: Triage attempting to remove/disable the sole explicit project manager aborts & rolls back
    triage_db = tmp_path / "triage_pm.db"
    _seed_0054_db(triage_db, with_eval_candidate=False)
    command.upgrade(_alembic_config(triage_db), "0058")
    with pytest.raises(
        OfflineMigrationError, match="explicit active project manager"
    ) as raised:
        run_offline_migration(
            triage_db,
            triage_decisions={"tok-pm": "eval"},
            rollback_on_failure=True,
        )
    assert raised.value.rolled_back is True
    assert _schema_version(triage_db) == "0058"


# ---------------------------------------------------------------------------
# High #5: MCP eval marker intersection & live AgentCredential re-check
# ---------------------------------------------------------------------------


def test_high5_mcp_eval_marker_intersection_and_live_agent_credential_recheck(client):
    from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest
    from semantica_dataagent.app import create_mcp

    mcp = create_mcp()
    from semantica_dataagent.auth import Requester, issue_agent_credential
    from semantica_dataagent.db import (
        Conversation,
        Provider,
        Turn,
        sessions,
    )
    from semantica_dataagent.mcp_context import (
        DEFAULT_EVAL_ALLOWED_TOOLS,
        bind_mcp_context,
    )

    c, admin_token = client
    h_admin = _headers(admin_token)

    # Create a user with ONLY project.read + knowledge.query (NO knowledge.read)
    narrow_role = c.post(
        "/api/v1/admin/roles",
        headers=h_admin,
        json={
            "name": "NarrowSearchOnly",
            "scope": "project",
            "delegatable": True,
            "permissions": ["project.read", "knowledge.query"],
        },
    ).json()
    narrow_user = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={"name": "NarrowUser", "role": "user", "projects": []},
    ).json()
    assert (
        c.put(
            f"/api/v1/projects/default/members/{narrow_user['id']}",
            headers=h_admin,
            json={"role_ids": [narrow_role["id"]]},
        ).status_code
        == 200
    )

    # Seed a running conversation/turn and issue an AgentCredential for narrow_user
    with sessions().begin() as db:
        db.add(
            Provider(
                id="p1",
                name="P1",
                type="openai-completions",
                base_url="http://localhost",
                models="[]",
            )
        )
        db.add(
            Conversation(
                id="conv-h5",
                owner_id=narrow_user["id"],
                project_id="default",
                title="t",
                agent="pi",
                provider_id="p1",
                model="m",
            )
        )
        turn = Turn(
            conversation_id="conv-h5",
            answer="",
            sql="[]",
            citations="[]",
            sequence=1,
            question="q",
            status="running",
            started_at=datetime.now(UTC),
        )
        db.add(turn)
        db.flush()
        turn_id = turn.id

    agent_tok = issue_agent_credential(narrow_user["id"], "conv-h5", turn_id, "default")
    user_req = Requester(
        id=narrow_user["id"],
        role="user",
        token=narrow_user["token"],
        credential_type="user",
    )
    agent_req = Requester(
        id=narrow_user["id"],
        role="user",
        token=agent_tok,
        project_id="default",
        credential_type="agent",
    )

    tool_handler = mcp._mcp_server.request_handlers[CallToolRequest]

    def call(name, arguments):
        request = CallToolRequest(
            method="tools/call",
            params=CallToolRequestParams(name=name, arguments=arguments),
        )
        return asyncio.run(tool_handler(request)).root

    # Part A: With eval allowlist marker, ordinary user & agent MUST intersect with their own perms
    list_handler = mcp._mcp_server.request_handlers[ListToolsRequest]
    for req in (user_req, agent_req):
        with bind_mcp_context(
            req,
            project_id="default",
            evaluation_read_only=True,
            allowed_tools=DEFAULT_EVAL_ALLOWED_TOOLS,
        ):
            listed = asyncio.run(list_handler(ListToolsRequest(method="tools/list")))
            names = {t.name for t in listed.root.tools}
            assert "search_knowledge" in names
            assert "describe_tables" not in names  # requires knowledge.read

            result = call("describe_tables", {"tables": ["shop.orders"]})
            assert result.isError
            assert result.structuredContent["code"] == "invalid_input"

    # Part B: Reset owner's token before tool dispatch -> AgentCredential rejected mid-connection
    reset = c.post(
        f"/api/v1/admin/users/{narrow_user['id']}/reset-token",
        headers=h_admin,
        json={"expected_credential_version": 1},
    )
    assert reset.status_code == 200
    with bind_mcp_context(agent_req, project_id="default"):
        listed = asyncio.run(list_handler(ListToolsRequest(method="tools/list")))
        assert listed.root.tools == []
        result = call("search_knowledge", {"query": "orders"})
        assert result.isError
        assert "Invalid token" in result.structuredContent["message"]


# ---------------------------------------------------------------------------
# High #6: Offline rollback catches verification exceptions & rejects aliases
# ---------------------------------------------------------------------------


def test_high6_offline_rollback_catches_verify_exception_and_rejects_path_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent import legacy_migration as lm

    db_path = tmp_path / "prod_0058.db"
    _seed_0054_db(db_path)
    command.upgrade(_alembic_config(db_path), "0058")
    before = lm.capture_pre_migration_snapshot(db_path)

    # 1. Symlinked / aliased backup or rehearsal path rejected before any write
    symlink_path = tmp_path / "alias_to_prod.db"
    symlink_path.symlink_to(db_path)

    with pytest.raises(lm.MigrationSafetyError):
        lm.create_consistent_backup(db_path, symlink_path)
    with pytest.raises(lm.MigrationSafetyError):
        lm.run_offline_migration(db_path, backup_path=symlink_path)
    with pytest.raises(lm.MigrationSafetyError):
        lm.run_offline_migration(db_path, isolated_copy=symlink_path)
    assert _schema_version(db_path) == "0058"

    # 2. Exception raised inside verify_migrated_database triggers automatic rollback
    def _boom(*args, **kwargs):
        raise RuntimeError("injected verification crash")

    monkeypatch.setattr(lm, "verify_migrated_database", _boom)
    with pytest.raises(
        lm.OfflineMigrationError, match="injected verification crash"
    ) as raised:
        lm.run_offline_migration(
            db_path,
            triage_decisions={"tok-eval": "eval"},
            rollback_on_failure=True,
        )
    assert raised.value.rolled_back is True
    assert _schema_version(db_path) == "0058"
    assert lm.capture_pre_migration_snapshot(db_path) == before


# ---------------------------------------------------------------------------
# Medium #1: Scoped candidate user directory
# ---------------------------------------------------------------------------


def test_medium1_scoped_candidate_user_directory(client):
    c, admin_token = client
    h_admin = _headers(admin_token)

    p2 = c.post(
        "/api/v1/projects",
        headers=h_admin,
        json={"name": "SecondProj", "type": "warehouse"},
    ).json()["id"]

    # Multi-project manager omitting ?project= -> 422
    multi_pm = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={
            "name": "MultiPM",
            "role": "user",
            "projects": [
                {"project_id": "default", "role": "admin"},
                {"project_id": p2, "role": "admin"},
            ],
        },
    ).json()
    assert (
        c.get("/api/v1/users", headers=_headers(multi_pm["token"])).status_code == 422
    )

    # Manager with zero delegatable roles -> []
    bare_pm_role = c.post(
        "/api/v1/admin/roles",
        headers=h_admin,
        json={
            "name": "BarePM",
            "scope": "project",
            "delegatable": False,
            "permissions": ["project.read", "member.manage"],
        },
    ).json()
    bare_pm = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={"name": "BarePMUser", "role": "user", "projects": []},
    ).json()
    assert (
        c.put(
            f"/api/v1/projects/{p2}/members/{bare_pm['id']}",
            headers=h_admin,
            json={"role_ids": [bare_pm_role["id"]]},
        ).status_code
        == 200
    )
    bare_resp = c.get("/api/v1/users", headers=_headers(bare_pm["token"]))
    assert bare_resp.status_code == 200
    assert bare_resp.json() == []

    # Higher-privileged member in p2 (holds sql.execute) excluded from MultiPM's candidate list for p2
    high_role = c.post(
        "/api/v1/admin/roles",
        headers=h_admin,
        json={
            "name": "SqlAnalyst",
            "scope": "project",
            "delegatable": True,
            "permissions": ["project.read", "sql.execute"],
        },
    ).json()
    high_user = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={"name": "HighUser", "role": "user", "projects": []},
    ).json()
    normal_user = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={"name": "NormalUser", "role": "user", "projects": []},
    ).json()
    assert (
        c.put(
            f"/api/v1/projects/{p2}/members/{high_user['id']}",
            headers=h_admin,
            json={"role_ids": [high_role["id"]]},
        ).status_code
        == 200
    )

    scoped_resp = c.get(
        "/api/v1/users",
        params={"project": p2},
        headers=_headers(multi_pm["token"]),
    )
    assert scoped_resp.status_code == 200
    ids = {item["id"] for item in scoped_resp.json()}
    assert normal_user["id"] in ids
    assert high_user["id"] not in ids
    assert all(item["role"] != "admin" for item in scoped_resp.json())


# ---------------------------------------------------------------------------
# Medium #2: Freeze protection on archived project writes
# ---------------------------------------------------------------------------


def test_medium2_archived_project_blocks_schedule_auto_build_and_member_writes(client):
    c, admin_token = client
    h_admin = _headers(admin_token)

    pid = c.post(
        "/api/v1/projects",
        headers=h_admin,
        json={"name": "ArchiveFreezeProj", "type": "warehouse"},
    ).json()["id"]
    member = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={
            "name": "MemberToFreeze",
            "role": "user",
            "projects": [{"project_id": pid, "role": "member"}],
        },
    ).json()

    assert c.post(f"/api/v1/projects/{pid}/archive", headers=h_admin).status_code == 200

    # Read-only GET endpoints remain allowed
    assert c.get(f"/api/v1/projects/{pid}/schedule", headers=h_admin).status_code == 200
    assert (
        c.get(f"/api/v1/projects/{pid}/auto-build", headers=h_admin).status_code == 200
    )
    assert c.get(f"/api/v1/projects/{pid}/members", headers=h_admin).status_code == 200
    assert (
        c.get(f"/api/v1/projects/{pid}/delegatable-roles", headers=h_admin).status_code
        == 200
    )

    # Write endpoints return 409 项目已归档
    for resp in (
        c.put(
            f"/api/v1/projects/{pid}/schedule",
            headers=h_admin,
            json={"interval_seconds": 60},
        ),
        c.put(
            f"/api/v1/projects/{pid}/auto-build",
            headers=h_admin,
            json={"enabled": False},
        ),
        c.put(
            f"/api/v1/projects/{pid}/members/{member['id']}",
            headers=h_admin,
            json={"role": "admin"},
        ),
        c.delete(
            f"/api/v1/projects/{pid}/members/{member['id']}",
            headers=h_admin,
        ),
    ):
        assert resp.status_code == 409, resp.text
        assert resp.json()["detail"] == "项目已归档"


# ---------------------------------------------------------------------------
# Medium #3 & #4: AdminUserView bindings, delegatable-roles, compat preserve
# ---------------------------------------------------------------------------


def test_medium3_and_4_admin_user_bindings_delegatable_roles_and_compat_preserve(
    client,
):
    c, admin_token = client
    h_admin = _headers(admin_token)

    extra_role = c.post(
        "/api/v1/admin/roles",
        headers=h_admin,
        json={
            "name": "ExtraCustomCap",
            "scope": "project",
            "delegatable": False,
            "permissions": ["sql.execute"],
        },
    ).json()
    pm = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={
            "name": "PMViewer",
            "role": "user",
            "projects": [{"project_id": "default", "role": "admin"}],
        },
    ).json()
    member = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={
            "name": "CompatMember",
            "role": "user",
            "projects": [{"project_id": "default", "role": "member"}],
        },
    ).json()
    assert (
        c.put(
            f"/api/v1/projects/default/members/{member['id']}",
            headers=h_admin,
            json={"role_ids": ["platform_user", extra_role["id"]]},
        ).status_code
        == 200
    )

    # AdminUserView exposes platform_role_ids and project_bindings
    detail = c.get(f"/api/v1/admin/users/{member['id']}", headers=h_admin).json()
    assert detail["platform_role_ids"] == []
    assert detail["project_bindings"] == [
        {
            "project_id": "default",
            "role_ids": sorted(["platform_user", extra_role["id"]]),
            "compat_role": "member",
        }
    ]

    # GET /delegatable-roles: admin gets all project roles, PM gets only delegatable subset
    admin_roles = {
        r["id"]
        for r in c.get(
            "/api/v1/projects/default/delegatable-roles", headers=h_admin
        ).json()
    }
    pm_roles = {
        r["id"]
        for r in c.get(
            "/api/v1/projects/default/delegatable-roles", headers=_headers(pm["token"])
        ).json()
    }
    assert extra_role["id"] in admin_roles
    assert extra_role["id"] not in pm_roles
    assert {"project_manager", "platform_user"} <= pm_roles

    from semantica_dataagent.db import ProjectRoleBinding, sessions

    with sessions().begin() as db:
        binding = db.get(
            ProjectRoleBinding, ("default", member["id"], extra_role["id"])
        )
        binding.granted_by = pm["id"]

    # Legacy compat PUT with matching {role: "member"} preserves extra_role
    preserved = c.put(
        f"/api/v1/projects/default/members/{member['id']}",
        headers=h_admin,
        json={"role": "member"},
    )
    assert preserved.status_code == 200
    assert sorted(preserved.json()["role_ids"]) == sorted(
        ["platform_user", extra_role["id"]]
    )

    with sessions()() as db:
        binding = db.get(
            ProjectRoleBinding, ("default", member["id"], extra_role["id"])
        )
        assert binding.granted_by == pm["id"]

    # Explicit role_ids replaces bindings cleanly
    replaced = c.put(
        f"/api/v1/projects/default/members/{member['id']}",
        headers=h_admin,
        json={"role_ids": ["platform_user"]},
    )
    assert replaced.status_code == 200
    assert replaced.json()["role_ids"] == ["platform_user"]


# ---------------------------------------------------------------------------
# Low #1: User audit persisted in the same DB transaction
# ---------------------------------------------------------------------------


def test_low1_user_audit_persisted_in_same_transaction(client):
    from semantica_dataagent.db import UserAudit, sessions

    c, admin_token = client
    h_admin = _headers(admin_token)
    admin_id = c.get("/api/v1/me", headers=h_admin).json()["user_id"]

    u = c.post(
        "/api/v1/admin/users",
        headers=h_admin,
        json={"name": "AuditedUser", "role": "user", "projects": []},
    ).json()
    uid = u["id"]
    assert (
        c.post(
            f"/api/v1/admin/users/{uid}/reset-token",
            headers=h_admin,
            json={"expected_credential_version": 1},
        ).status_code
        == 200
    )
    assert (
        c.post(f"/api/v1/admin/users/{uid}/disable", headers=h_admin).status_code == 200
    )
    assert (
        c.post(
            f"/api/v1/admin/users/{uid}/restore",
            headers=h_admin,
            json={"expected_credential_version": 2},
        ).status_code
        == 200
    )
    assert (
        c.put(
            f"/api/v1/admin/users/{uid}/roles",
            headers=h_admin,
            json={"role_ids": ["knowledge_maintainer"]},
        ).status_code
        == 200
    )
    # Failed mutation (version conflict) must NOT write an audit row
    assert (
        c.post(
            f"/api/v1/admin/users/{uid}/reset-token",
            headers=h_admin,
            json={"expected_credential_version": 999},
        ).status_code
        == 409
    )

    with sessions()() as db:
        rows = (
            db.query(UserAudit)
            .filter(UserAudit.target_user_id == uid)
            .order_by(UserAudit.id)
            .all()
        )
    assert [r.action for r in rows] == [
        "user.create",
        "user.reset_token",
        "user.disable",
        "user.restore",
        "user.roles_update",
    ]
    assert all(r.actor_id == admin_id for r in rows)
    assert all(r.created_at is not None for r in rows)
    assert json.loads(rows[-1].detail) == {"role_ids": ["knowledge_maintainer"]}


def test_backup_and_restore_preserve_unrelated_temporary_paths(tmp_path):
    from semantica_dataagent.legacy_migration import (
        create_consistent_backup,
        restore_database_backup,
    )

    source = tmp_path / "source.sqlite"
    backup = tmp_path / "backup.sqlite"
    target = tmp_path / "target.sqlite"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE records (value TEXT)")
        db.execute("INSERT INTO records VALUES ('preserved')")
    unrelated = [
        tmp_path / ".backup.sqlite.tmp",
        tmp_path / ".target.sqlite.restore.tmp",
    ]
    for path in unrelated:
        path.write_text("existing file", encoding="utf-8")

    create_consistent_backup(source, backup)
    restore_database_backup(backup, target)

    assert all(
        path.read_text(encoding="utf-8") == "existing file" for path in unrelated
    )
    with sqlite3.connect(target) as db:
        assert db.execute("SELECT value FROM records").fetchone() == ("preserved",)
