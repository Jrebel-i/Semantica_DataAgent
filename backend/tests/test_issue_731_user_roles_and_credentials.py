"""Tests for Issue #731: role deletion, dynamic MCP tool auth, DingTalk default role, and 1:1 personal LLM SK."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def app_client(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "issue731.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_AGENT_ROOT", str(tmp_path / "agents"))
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    admin_token = initialize()
    with TestClient(app) as client:
        yield client, admin_token


def test_role_delete_guards_preset_and_bound_users(app_client):
    client, admin = app_client

    # Preset role cannot be deleted
    res_preset = client.delete("/api/v1/admin/roles/platform_user", headers=_h(admin))
    assert res_preset.status_code == 409

    # Missing role returns 404
    res_missing = client.delete(
        "/api/v1/admin/roles/nonexistent_role", headers=_h(admin)
    )
    assert res_missing.status_code == 404

    # Create custom project role
    created = client.post(
        "/api/v1/admin/roles",
        headers=_h(admin),
        json={
            "name": "Temp Analyst",
            "scope": "project",
            "permissions": ["project.read", "knowledge.read"],
            "mcp_tools": ["describe_tables"],
        },
    )
    assert created.status_code == 201
    role_id = created.json()["id"]

    # Create a user and bind them to the custom role
    user_res = client.post(
        "/api/v1/admin/users",
        headers=_h(admin),
        json={"name": "analyst1", "role": "user"},
    )
    assert user_res.status_code == 201
    user_id = user_res.json()["id"]

    bind_res = client.put(
        f"/api/v1/projects/default/members/{user_id}",
        headers=_h(admin),
        json={"role_ids": [role_id]},
    )
    assert bind_res.status_code == 200

    # Deletion must be rejected with affected user count
    blocked = client.delete(f"/api/v1/admin/roles/{role_id}", headers=_h(admin))
    assert blocked.status_code == 409
    assert "1" in blocked.json()["detail"]

    # Unbind user -> deletion succeeds
    unbind_res = client.put(
        f"/api/v1/projects/default/members/{user_id}",
        headers=_h(admin),
        json={"role_ids": ["platform_user"]},
    )
    assert unbind_res.status_code == 200

    deleted = client.delete(f"/api/v1/admin/roles/{role_id}", headers=_h(admin))
    assert deleted.status_code == 204
    assert (
        client.get(f"/api/v1/admin/roles/{role_id}", headers=_h(admin)).status_code
        == 404
    )


def test_dynamic_mcp_tool_catalog_and_fine_grained_auth(app_client, monkeypatch):
    client, admin = app_client
    from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest

    from semantica_dataagent.app import create_mcp
    from semantica_dataagent.auth import Requester
    from semantica_dataagent.mcp_context import bind_mcp_context
    from semantica_dataagent.permissions import (
        _registered_mcp_tools,
        register_mcp_tools,
    )

    catalog = client.get("/api/v1/admin/roles", headers=_h(admin)).json()
    tool_names = {item["name"] for item in catalog["mcp_tools"]}
    assert {"describe_tables", "read_document", "get_capabilities"} <= tool_names

    # Create role with knowledge.read, but ONLY describe_tables + get_capabilities
    role_res = client.post(
        "/api/v1/admin/roles",
        headers=_h(admin),
        json={
            "name": "Tables Only Reader",
            "scope": "project",
            "permissions": ["project.read", "knowledge.read"],
            "mcp_tools": ["describe_tables", "get_capabilities"],
        },
    )
    assert role_res.status_code == 201
    role_id = role_res.json()["id"]

    user_res = client.post(
        "/api/v1/admin/users",
        headers=_h(admin),
        json={"name": "mcp_scoped", "role": "user"},
    )
    assert user_res.status_code == 201
    user = user_res.json()

    assert (
        client.put(
            f"/api/v1/projects/default/members/{user['id']}",
            headers=_h(admin),
            json={"role_ids": [role_id]},
        ).status_code
        == 200
    )

    server = create_mcp()
    requester = Requester(id=user["id"], role="user", token=user["token"])

    async def _run():
        with bind_mcp_context(requester, "default"):
            listed = await server._mcp_server.request_handlers[ListToolsRequest](
                ListToolsRequest()
            )
            listed_names = {t.name for t in listed.root.tools}
            assert "describe_tables" in listed_names
            assert "get_capabilities" in listed_names
            assert "read_document" not in listed_names

            # Denied tool call fails at permission gate
            denied = await server._mcp_server.request_handlers[CallToolRequest](
                CallToolRequest(
                    params=CallToolRequestParams(
                        name="read_document",
                        arguments={"doc_id": "document:metrics/a.md"},
                    )
                )
            )
            assert denied.root.isError
            assert denied.root.structuredContent["message"] == "Permission required"

    asyncio.run(_run())

    # Simulate newly added MCP tool -> appears in catalog, default unauthorized
    original_snapshot = dict(_registered_mcp_tools)
    try:
        extended = {
            name: SimpleNamespace(name=name, description=info.description)
            for name, info in original_snapshot.items()
        }
        extended["brand_new_mcp_tool"] = SimpleNamespace(
            name="brand_new_mcp_tool", description="A newly registered tool"
        )
        register_mcp_tools(extended)

        new_catalog = client.get("/api/v1/admin/roles", headers=_h(admin)).json()
        assert any(t["name"] == "brand_new_mcp_tool" for t in new_catalog["mcp_tools"])

        # Existing role does not get brand_new_mcp_tool automatically
        from semantica_dataagent.db import sessions
        from semantica_dataagent.permissions import effective_mcp_tools

        with sessions()() as db:
            assert "brand_new_mcp_tool" not in effective_mcp_tools(
                db, user["id"], "default"
            )

        # Grant brand_new_mcp_tool explicitly
        patch_res = client.patch(
            f"/api/v1/admin/roles/{role_id}",
            headers=_h(admin),
            json={
                "mcp_tools": [
                    "describe_tables",
                    "get_capabilities",
                    "brand_new_mcp_tool",
                ]
            },
        )
        assert patch_res.status_code == 200
        with sessions()() as db:
            assert "brand_new_mcp_tool" in effective_mcp_tools(
                db, user["id"], "default"
            )
    finally:
        # Restore original tools -> brand_new_mcp_tool is now an offline tool on role_id
        register_mcp_tools(
            {
                name: SimpleNamespace(name=name, description=info.description)
                for name, info in original_snapshot.items()
            }
        )

    # Role view & effective_mcp_tools safely handle offline tool
    got_role = client.get(f"/api/v1/admin/roles/{role_id}", headers=_h(admin))
    assert got_role.status_code == 200
    assert "brand_new_mcp_tool" in got_role.json()["mcp_tools"]
    from semantica_dataagent.db import sessions
    from semantica_dataagent.permissions import effective_mcp_tools

    with sessions()() as db:
        assert "brand_new_mcp_tool" not in effective_mcp_tools(
            db, user["id"], "default"
        )


def test_dingtalk_default_role_setting_and_first_login(app_client, monkeypatch):
    client, admin = app_client
    monkeypatch.setenv("DINGTALK_CLIENT_ID", "cid")
    monkeypatch.setenv("DINGTALK_CLIENT_SECRET", "csec")
    monkeypatch.setenv("DINGTALK_REDIRECT_URI", "https://app.example.com/cb")

    # Reject platform_admin
    bad_admin = client.put(
        "/api/v1/settings",
        headers=_h(admin),
        json={"values": {"dingtalk_default_role_id": "platform_admin"}},
    )
    assert bad_admin.status_code == 422

    # Reject custom role with user.manage
    priv_role = client.post(
        "/api/v1/admin/roles",
        headers=_h(admin),
        json={
            "name": "Priv Admin",
            "scope": "platform",
            "permissions": ["user.manage"],
        },
    ).json()
    bad_priv = client.put(
        "/api/v1/settings",
        headers=_h(admin),
        json={"values": {"dingtalk_default_role_id": priv_role["id"]}},
    )
    assert bad_priv.status_code == 422

    # Allow platform_user
    ok_set = client.put(
        "/api/v1/settings",
        headers=_h(admin),
        json={"values": {"dingtalk_default_role_id": "platform_user"}},
    )
    assert ok_set.status_code == 200
    assert ok_set.json()["dingtalk_default_role_id"] == "platform_user"

    # Mock DingTalk OAuth exchange & profile
    from semantica_dataagent import auth_api

    monkeypatch.setattr(
        auth_api, "_exchange_dingtalk_access_token", lambda cfg, code: "dt-access"
    )
    profile_state = {"unionId": "union-new-1", "nick": "DingNewUser"}
    monkeypatch.setattr(
        auth_api, "_fetch_dingtalk_profile", lambda cfg, tok: dict(profile_state)
    )

    start1 = client.get("/api/v1/auth/dingtalk/start").json()
    cb1 = client.post(
        "/api/v1/auth/dingtalk/callback",
        json={"auth_code": "code1", "state": start1["state"]},
    )
    assert cb1.status_code == 200
    dt_token = cb1.json()["token"]
    dt_user_id = cb1.json()["user_id"]

    # New user immediately has default project access from platform_user
    projects = client.get("/api/v1/projects", headers=_h(dt_token))
    assert projects.status_code == 200
    assert [p["id"] for p in projects.json()] == ["default"]

    # Admin changes default role to empty; existing user keeps their role on next login
    assert (
        client.put(
            "/api/v1/settings",
            headers=_h(admin),
            json={"values": {"dingtalk_default_role_id": ""}},
        ).status_code
        == 200
    )
    start2 = client.get("/api/v1/auth/dingtalk/start").json()
    cb2 = client.post(
        "/api/v1/auth/dingtalk/callback",
        json={"auth_code": "code2", "state": start2["state"]},
    )
    assert cb2.status_code == 200
    assert cb2.json()["user_id"] == dt_user_id
    projects2 = client.get("/api/v1/projects", headers=_h(cb2.json()["token"]))
    assert [p["id"] for p in projects2.json()] == ["default"]


def test_personal_llm_key_storage_and_strict_isolation(app_client, monkeypatch):
    client, admin = app_client
    from semantica_dataagent import agent_runner, assistant_catalog, conversation_api
    from semantica_dataagent.agent_runner import DONE, AgentEvent

    # Create provider with platform SK
    prov = client.post(
        "/api/v1/providers",
        headers=_h(admin),
        json={
            "name": "Corp Gateway",
            "type": "openai-responses",
            "base_url": "https://gateway.internal/v1",
            "api_key": "sk-platform-public-secret",
            "models": ["gpt-test"],
        },
    )
    assert prov.status_code == 201
    provider_id = prov.json()["id"]

    assert (
        client.put(
            "/api/v1/settings",
            headers=_h(admin),
            json={
                "values": {
                    "assistant_agent": "pi",
                    "assistant_provider_id": provider_id,
                    "assistant_model": "gpt-test",
                }
            },
        ).status_code
        == 200
    )

    # Create User A
    user_a = client.post(
        "/api/v1/admin/users",
        headers=_h(admin),
        json={"name": "user_a", "role": "user"},
    ).json()

    # Initially unconfigured
    st0 = client.get("/api/v1/me/llm-key", headers=_h(user_a["token"]))
    assert st0.status_code == 200
    assert st0.json() == {"configured": False, "masked_preview": None}

    class FakeRunner:
        agent_id = "pi"
        id = "pi"
        name = "Pi"
        supports_skills = False

        def available(self) -> bool:
            return True

        async def run(self, request):
            captured_keys.append(request.provider.api_key)
            captured_urls.append(request.provider.base_url)
            captured_envs.append(dict(request.skill_secrets or {}))
            yield AgentEvent(
                DONE,
                {
                    "text": "ok",
                    "sql": [],
                    "citations": [],
                    "stop_reason": "stop",
                },
            )

    captured_keys: list[str | None] = []
    captured_urls: list[str] = []
    captured_envs: list[dict[str, str]] = []
    monkeypatch.setattr(
        assistant_catalog, "resolve_runner_adapter", lambda db, agent: FakeRunner()
    )
    monkeypatch.setattr(
        conversation_api, "resolve_runner_adapter", lambda db, agent: FakeRunner()
    )
    monkeypatch.setattr(agent_runner, "get_runner", lambda name: FakeRunner())

    # Asking without personal SK must fail with 422 (NO fallback to platform SK)
    ask_payload = {
        "question": "有多少订单",
        "project": "default",
        "agent": "pi",
        "provider_id": provider_id,
        "model": "gpt-test",
    }
    ask_fail = client.post(
        "/api/v1/conversations/ask",
        headers=_h(user_a["token"]),
        json=ask_payload,
    )
    assert ask_fail.status_code == 422
    assert "个人" in ask_fail.json()["detail"]
    assert captured_keys == []

    # Bind personal SK for User A; response returns masked preview, never full key
    put_a = client.put(
        "/api/v1/me/llm-key",
        headers=_h(user_a["token"]),
        json={"api_key": "sk-personal-user-a"},
    )
    assert put_a.status_code == 200
    assert put_a.json() == {"configured": True, "masked_preview": "sk-p****er-a"}
    assert "sk-personal-user-a" not in put_a.text

    # Custom personal env var CRUD + reserved name guard + injection into Agent
    bad_env = client.put(
        "/api/v1/me/env-vars/PATH",
        headers=_h(user_a["token"]),
        json={"value": "/tmp/evil"},
    )
    assert bad_env.status_code == 422

    put_env = client.put(
        "/api/v1/me/env-vars/JEV_SK",
        headers=_h(user_a["token"]),
        json={"value": "jev-secret-value-9988"},
    )
    assert put_env.status_code == 200
    assert put_env.json()["name"] == "JEV_SK"
    assert put_env.json()["masked_preview"] == "jev-****9988"
    assert "jev-secret-value-9988" not in put_env.text

    env_list = client.get("/api/v1/me/env-vars", headers=_h(user_a["token"]))
    assert env_list.status_code == 200
    assert [item["name"] for item in env_list.json()] == ["JEV_SK"]

    ask_ok = client.post(
        "/api/v1/conversations/ask",
        headers=_h(user_a["token"]),
        json=ask_payload,
    )
    assert ask_ok.status_code == 200
    assert captured_keys == ["sk-personal-user-a"]
    assert captured_urls == ["https://gateway.internal/v1"]
    assert captured_envs == [{"JEV_SK": "jev-secret-value-9988"}]

    del_env = client.delete("/api/v1/me/env-vars/JEV_SK", headers=_h(user_a["token"]))
    assert del_env.status_code == 204
    assert client.get("/api/v1/me/env-vars", headers=_h(user_a["token"])).json() == []

    # Clear personal SK -> subsequent ask is rejected again
    cleared = client.put(
        "/api/v1/me/llm-key",
        headers=_h(user_a["token"]),
        json={"api_key": ""},
    )
    assert cleared.status_code == 200
    assert cleared.json() == {"configured": False, "masked_preview": None}
    ask_after_clear = client.post(
        "/api/v1/conversations/ask",
        headers=_h(user_a["token"]),
        json=ask_payload,
    )
    assert ask_after_clear.status_code == 422


def test_alembic_0079_upgrade_and_downgrade_roundtrip(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "mig79.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(db_path))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    from semantica_dataagent.cli import _migration_config

    cfg = _migration_config()
    command.upgrade(cfg, "0078")
    command.upgrade(cfg, "0079")
    with sqlite3.connect(db_path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(roles)").fetchall()}
        assert "mcp_tools" in cols
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "personal_llm_keys" in tables

    command.downgrade(cfg, "0078")
    with sqlite3.connect(db_path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(roles)").fetchall()}
        assert "mcp_tools" not in cols
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "personal_llm_keys" not in tables

    command.upgrade(cfg, "head")
