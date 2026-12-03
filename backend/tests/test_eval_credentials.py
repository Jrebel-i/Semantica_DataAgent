"""Tests for Ticket #513: dedicated scoped, TTL-limited, project- and tool-bound eval credentials."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from semantica_dataagent import app as app_module
from semantica_dataagent import eval as eval_module
from semantica_dataagent import mcp_context, telemetry
from semantica_dataagent.db import (
    Build,
    EvalCredential,
    KnowledgeGeneration,
    ProjectMember,
    ProjectRoleBinding,
    Token,
    User,
    digest,
    sessions,
)
from semantica_dataagent.eval import issue_eval_credential, revoke_eval_credential
from semantica_dataagent.mcp_context import DEFAULT_EVAL_ALLOWED_TOOLS


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    from semantica_dataagent.cli import initialize

    token = initialize()
    with TestClient(app_module.app, base_url="http://127.0.0.1:8000") as test_client:
        yield test_client, token


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _mcp_headers(token: str, **extra: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        **extra,
    }


def _create_project(
    c: TestClient, admin: str, name: str, project_type: str = "warehouse"
) -> dict:
    res = c.post(
        "/api/v1/projects",
        headers=_headers(admin),
        json={"name": name, "type": project_type},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _mcp_call(
    c: TestClient,
    token: str,
    name: str,
    arguments: dict,
    *,
    path: str = "/mcp/",
    extra_headers: dict[str, str] | None = None,
):
    return c.post(
        path,
        headers=_mcp_headers(token, **(extra_headers or {})),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )


def _mcp_list_tools(
    c: TestClient,
    token: str,
    *,
    path: str = "/mcp/",
    extra_headers: dict[str, str] | None = None,
):
    return c.post(
        path,
        headers=_mcp_headers(token, **(extra_headers or {})),
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )


def test_legacy_temporary_token_helpers_removed_and_eval_credential_never_touches_users(
    client,
):
    c, admin = client
    assert not hasattr(eval_module, "temporary_token")
    assert not hasattr(eval_module, "remove_token")

    with sessions()() as db:
        users_before = db.query(User).count()
        tokens_before = db.query(Token).count()
        members_before = db.query(ProjectMember).count()
        bindings_before = db.query(ProjectRoleBinding).count()

    # Admin-only REST endpoint
    normal = c.post(
        "/api/v1/admin/users",
        headers=_headers(admin),
        json={"name": "NormalUser", "role": "user"},
    ).json()["token"]
    assert (
        c.post("/api/v1/eval-tokens", json={"project_id": "default"}).status_code == 401
    )
    assert (
        c.post(
            "/api/v1/eval-tokens",
            headers=_headers(normal),
            json={"project_id": "default"},
        ).status_code
        == 403
    )

    # Disallowed/mutating/empty tool lists rejected with 422
    for bad_tools in (
        [],
        ["execute_query"],
        ["propose_query"],
        ["sample_table_data"],
        ["ask_dataagent"],
        ["propose_correction"],
        ["report_knowledge_gap"],
        ["unknown_tool"],
    ):
        bad = c.post(
            "/api/v1/eval-tokens",
            headers=_headers(admin),
            json={"project_id": "default", "allowed_tools": bad_tools},
        )
        assert bad.status_code == 422, (bad_tools, bad.text)

    issued = c.post(
        "/api/v1/eval-tokens",
        headers=_headers(admin),
        json={"project_id": "default", "ttl_seconds": 600},
    )
    assert issued.status_code == 201, issued.text
    body = issued.json()
    eval_token = body["token"]
    assert body["id"].startswith("eval-")
    assert body["project_id"] == "default"
    assert set(body["allowed_tools"]) == DEFAULT_EVAL_ALLOWED_TOOLS
    assert body["expires_at"].endswith("Z")

    # Plaintext never written to SQLite; zero new users/tokens/members/bindings
    db_bytes = Path(os.environ["DATAAGENT_DB_PATH"]).read_bytes().decode("latin1")
    assert eval_token not in db_bytes
    with sessions()() as db:
        assert db.query(User).count() == users_before + 1  # only NormalUser
        assert db.query(Token).count() == tokens_before + 1
        assert db.query(ProjectMember).count() == members_before + 1
        assert db.query(ProjectRoleBinding).count() == bindings_before + 1
        row = db.get(EvalCredential, digest(eval_token))
        assert row is not None and row.id == body["id"]


def test_dedicated_eval_credential_always_401_on_workbench_and_rest_logins(client):
    c, _admin = client
    token, cred_id = issue_eval_credential("default", ttl_seconds=600)
    try:
        headers = _headers(token)
        for method, path, kwargs in (
            ("GET", "/api/v1/me", {}),
            ("GET", "/api/v1/projects", {}),
            ("GET", "/api/v1/conversations", {}),
            ("GET", "/api/v1/tables", {}),
            ("GET", "/api/v1/admin/users", {}),
            ("GET", "/api/v1/admin/roles", {}),
            ("GET", "/api/v1/settings", {}),
            ("GET", "/api/v1/tokens", {}),
            ("GET", "/api/v1/me/dtb-token", {}),
            ("POST", "/api/v1/eval-tokens", {"json": {"project_id": "default"}}),
        ):
            res = c.request(method, path, headers=headers, **kwargs)
            assert res.status_code == 401, (method, path, res.status_code, res.text)
    finally:
        revoke_eval_credential(cred_id)


def test_eval_credential_mcp_project_generation_tool_limits_ttl_and_revocation(
    client, monkeypatch
):
    c, admin = client
    project_b = _create_project(c, admin, f"EvalScopeB {uuid4().hex[:6]}")["id"]
    with sessions().begin() as db:
        build = Build(
            project_id=project_b,
            generation="eval_gen_b",
            status="succeeded",
            started_at="2026-12-01T00:00:00Z",
            counts="{}",
        )
        db.add(build)
        db.flush()
        db.add(
            KnowledgeGeneration(
                name="eval_gen_b", project_id=project_b, build_id=build.id
            )
        )

    telemetry_events = []
    monkeypatch.setattr(
        telemetry,
        "submit",
        lambda *args, **kwargs: telemetry_events.append((args, kwargs)),
    )

    # Issue narrowed credential pinned to project_b + eval_gen_b + 2 allowed tools
    issued = c.post(
        "/api/v1/eval-tokens",
        headers=_headers(admin),
        json={
            "project_id": project_b,
            "generation": "eval_gen_b",
            "allowed_tools": ["get_capabilities", "list_categories"],
            "ttl_seconds": 300,
        },
    )
    assert issued.status_code == 201, issued.text
    eval_token = issued.json()["token"]

    # /mcp redirect accepts valid eval credential
    redir = c.post("/mcp", headers=_mcp_headers(eval_token), follow_redirects=False)
    assert redir.status_code == 307

    # tools/list exposes ONLY the credential's narrowed allowlist
    listed = _mcp_list_tools(c, eval_token)
    assert listed.status_code == 200, listed.text
    listed_names = sorted(t["name"] for t in listed.json()["result"]["tools"])
    assert listed_names == ["get_capabilities", "list_categories"]

    # get_capabilities succeeds on bound project & pinned generation, exposes only bound project
    cap = _mcp_call(c, eval_token, "get_capabilities", {})
    assert cap.status_code == 200, cap.text
    cap_body = cap.json()["result"]
    assert not cap_body.get("isError", False)
    cap_data = cap_body["structuredContent"]
    assert cap_data["project"]["id"] == project_b
    assert cap_data["current_generation"] == "eval_gen_b"
    assert [p["id"] for p in cap_data["projects"]] == [project_b]
    assert cap_data["tools"] == ["get_capabilities", "list_categories"]

    # Allowed read tool NOT in this credential's narrowed allowlist is rejected
    denied_read = _mcp_call(c, eval_token, "validate_sql", {"sql": "SELECT 1"})
    assert denied_read.status_code == 200
    assert denied_read.json()["result"]["isError"] is True
    assert (
        denied_read.json()["result"]["structuredContent"]["message"]
        == "当前评测凭据未授权调用此工具"
    )

    # Online/mutating tool is rejected without invoking handler
    executed = []
    monkeypatch.setattr(
        app_module,
        "_execute_query",
        lambda *a, **kw: executed.append((a, kw)),
    )
    denied_online = _mcp_call(c, eval_token, "execute_query", {"sql": "SELECT 1"})
    assert denied_online.status_code == 200
    assert denied_online.json()["result"]["isError"] is True
    assert (
        denied_online.json()["result"]["structuredContent"]["message"]
        == "该工具不适用于只读评测"
    )
    assert executed == []

    # Cross-project override via query param or header fails closed
    cross_query = _mcp_call(
        c, eval_token, "get_capabilities", {}, path="/mcp/?project=default"
    )
    assert cross_query.status_code == 200
    assert cross_query.json()["result"]["isError"] is True
    assert cross_query.json()["result"]["structuredContent"]["message"] == "项目不存在"
    cross_header = _mcp_call(
        c,
        eval_token,
        "get_capabilities",
        {},
        extra_headers={"X-Dataagent-Project": "default"},
    )
    assert cross_header.status_code == 200
    assert cross_header.json()["result"]["isError"] is True

    # No telemetry emitted for dedicated eval credential MCP calls
    assert telemetry_events == []

    # Cross-process revocation check (simulating DB revocation while server cache is warm)
    with sessions().begin() as db:
        row = db.get(EvalCredential, digest(eval_token))
        row.revoked_at = datetime.now(UTC).replace(tzinfo=None)
    revoked_resp = _mcp_call(c, eval_token, "get_capabilities", {})
    assert revoked_resp.status_code == 401
    revoked_redir = c.post(
        "/mcp", headers=_mcp_headers(eval_token), follow_redirects=False
    )
    assert revoked_redir.status_code == 401


def test_eval_credential_ttl_expiry_and_archived_project_rejection(client, monkeypatch):
    c, admin = client
    project_c = _create_project(c, admin, f"EvalArchive {uuid4().hex[:6]}")["id"]

    # Cross-process DB expiry (clear in-memory cache so DB expires_at path is exercised)
    token_ttl, cred_id = issue_eval_credential(project_c, ttl_seconds=60)
    with mcp_context._eval_lock:
        mcp_context._eval_bindings.clear()
    ok = _mcp_call(c, token_ttl, "get_capabilities", {})
    assert ok.status_code == 200 and not ok.json()["result"].get("isError", False)

    with sessions().begin() as db:
        row = db.query(EvalCredential).filter_by(id=cred_id).one()
        row.expires_at = (datetime.now(UTC) - timedelta(seconds=10)).replace(
            tzinfo=None
        )
    expired_resp = _mcp_call(c, token_ttl, "get_capabilities", {})
    assert expired_resp.status_code == 401

    # Archived/frozen project rejects eval credential with 409
    token_arch, cred_arch = issue_eval_credential(project_c, ttl_seconds=600)
    try:
        arch = c.post(f"/api/v1/projects/{project_c}/archive", headers=_headers(admin))
        assert arch.status_code == 200, arch.text
        frozen = _mcp_call(c, token_arch, "get_capabilities", {})
        assert frozen.status_code == 409
    finally:
        revoke_eval_credential(cred_arch)

    # Credential bound to a nonexistent project is rejected with 401 on MCP
    ghost = c.post(
        "/api/v1/eval-tokens",
        headers=_headers(admin),
        json={"project_id": "nonexistent-project"},
    ).json()["token"]
    assert _mcp_call(c, ghost, "get_capabilities", {}).status_code == 401
    assert (
        c.post(
            "/api/v1/eval-tokens/revoke",
            headers=_headers(admin),
            json={"token": ghost},
        ).status_code
        == 204
    )
