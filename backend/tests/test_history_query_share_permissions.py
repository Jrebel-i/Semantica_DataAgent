"""Tests for Ticket #516: consistent history, SQL, sampling, download & share permissions."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from semantica_dataagent.agent_runner import DONE, AgentEvent


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATAAGENT_AGENT_MODE", "local")
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_AGENT_ROOT", str(tmp_path / "agents"))
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    token = initialize()
    with TestClient(app, base_url="http://127.0.0.1:8000") as test_client:
        yield test_client, token


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _mcp_headers(token: str, **extra: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Host": "127.0.0.1:8000",
        **extra,
    }


def _mcp_call(
    c: TestClient,
    token: str,
    name: str,
    arguments: dict,
    *,
    project: str | None = None,
) -> dict:
    extra = {"X-Dataagent-Project": project} if project is not None else {}
    resp = c.post(
        "/mcp/",
        headers=_mcp_headers(token, **extra),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["result"]


def _create_project(
    c: TestClient, admin: str, name: str, project_type: str = "warehouse"
) -> dict:
    resp = c.post(
        "/api/v1/projects",
        headers=_h(admin),
        json={"name": name, "type": project_type},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _create_user(
    c: TestClient,
    admin: str,
    name: str,
    *,
    role: str = "user",
    projects: list[dict] | None = None,
) -> dict:
    body: dict[str, object] = {"name": name, "role": role}
    if projects is not None:
        body["projects"] = projects
    resp = c.post("/api/v1/admin/users", headers=_h(admin), json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _create_role(
    c: TestClient,
    admin: str,
    name: str,
    permissions: list[str],
    *,
    scope: str = "project",
    delegatable: bool = True,
) -> dict:
    resp = c.post(
        "/api/v1/admin/roles",
        headers=_h(admin),
        json={
            "name": name,
            "scope": scope,
            "delegatable": delegatable,
            "permissions": permissions,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _bind_project_role(user_id: str, project_id: str, role_id: str) -> None:
    from semantica_dataagent.db import ProjectRoleBinding, sessions

    with sessions().begin() as db:
        if db.get(ProjectRoleBinding, (project_id, user_id, role_id)) is None:
            db.add(
                ProjectRoleBinding(
                    project_id=project_id,
                    user_id=user_id,
                    role_id=role_id,
                    granted_by=None,
                )
            )


def _unbind_project_role(user_id: str, project_id: str, role_id: str) -> None:
    from semantica_dataagent.db import ProjectRoleBinding, sessions

    with sessions().begin() as db:
        row = db.get(ProjectRoleBinding, (project_id, user_id, role_id))
        if row is not None:
            db.delete(row)


def _bind_platform_role(user_id: str, role_id: str) -> None:
    from semantica_dataagent.db import PlatformRoleBinding, sessions

    with sessions().begin() as db:
        if db.get(PlatformRoleBinding, (user_id, role_id)) is None:
            db.add(
                PlatformRoleBinding(
                    user_id=user_id,
                    role_id=role_id,
                    granted_by=None,
                )
            )


def _create_provider(c: TestClient, admin: str) -> str:
    resp = c.post(
        "/api/v1/providers",
        headers=_h(admin),
        json={
            "name": "Local gateway",
            "base_url": "http://127.0.0.1:3425",
            "models": ["model-a"],
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


class _DoneRunner:
    agent_id = "pi"
    effort_levels = ("low", "medium", "high")

    def available(self) -> bool:
        return True

    async def run(self, _request):
        yield AgentEvent(DONE, {"text": "ok", "sql": [], "citations": []})


def _install_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    from semantica_dataagent import agent_runner

    monkeypatch.setitem(agent_runner.RUNNERS, "pi", _DoneRunner())


def _install_executor(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from semantica_dataagent import knowledge, query_api, sql_validation

    submissions: list[str] = []

    class _Plugin:
        def bind(self, config, token):
            return self

        async def estimate(self, sql):
            return {"partitions": 1, "rows": 1}

        async def submit(self, sql, limit):
            submissions.append(sql)
            return f"key-{len(submissions)}"

        async def wait(self, key):
            return {"columns": ["id"], "data": [[1]]}

        async def download(self, key, fmt):
            return b"id\n1\n", "text/csv"

    monkeypatch.setattr(
        knowledge,
        "describe",
        lambda names=None, **kwargs: [
            {
                "database": "shop",
                "name": "orders",
                "comment": "orders",
                "fields": [
                    {"name": "id", "type": "bigint", "partition": False},
                ],
            }
        ],
    )
    monkeypatch.setattr(
        sql_validation,
        "validate_sql",
        lambda sql, dialect="doris", **kwargs: {"status": "pass"},
    )
    monkeypatch.setattr(
        query_api,
        "_config",
        lambda project_id=None: (
            _Plugin(),
            {
                "row_limit": 100,
                "download_limit": 100,
                "confirmation_ttl_seconds": 1800,
            },
        ),
    )
    return submissions


def _conversation_id_from_sse(body: str) -> str:
    for block in body.split("\n\n"):
        event_name = None
        for line in block.splitlines():
            if line.startswith("event: "):
                event_name = line[7:].strip()
            elif line.startswith("data: "):
                data = json.loads(line[6:])
                if (
                    event_name == "conversation"
                    and isinstance(data, dict)
                    and data.get("conversation_id")
                ):
                    return data["conversation_id"]
    raise AssertionError(f"missing conversation SSE event in {body[:200]!r}")


def _ask(
    c: TestClient,
    token: str,
    provider_id: str,
    project_id: str,
    question: str = "hello",
) -> str:
    resp = c.post(
        "/api/v1/conversations/ask",
        headers=_h(token),
        json={
            "question": question,
            "agent": "pi",
            "provider_id": provider_id,
            "model": "model-a",
            "project": project_id,
        },
    )
    assert resp.status_code == 200, resp.text
    return _conversation_id_from_sse(resp.text)


def _add_query(
    owner_id: str,
    project_id: str,
    *,
    status: str = "planned",
    source: str | None = None,
    conversation_id: str | None = None,
    turn_id: int | None = None,
    rows: str | None = None,
) -> str:
    from semantica_dataagent.db import QueryExecution, sessions

    qid = uuid.uuid4().hex
    plan: dict[str, object] = {"project_id": project_id, "execution_limit": 100}
    if source:
        plan["source"] = source
    with sessions().begin() as db:
        db.add(
            QueryExecution(
                id=qid,
                owner_id=owner_id,
                conversation_id=conversation_id,
                turn_id=turn_id,
                plan_data=json.dumps(plan),
                sql="SELECT id FROM shop.orders",
                status=status,
                rows=rows,
                row_count=1 if rows else None,
            )
        )
    return qid


def _add_awaiting_turn(
    owner_id: str, project_id: str, provider_id: str, query_id: str
) -> tuple[str, int]:
    from semantica_dataagent.db import (
        Conversation,
        QueryExecution,
        Turn,
        TurnEvent,
        sessions,
    )

    conv_id = uuid.uuid4().hex
    with sessions().begin() as db:
        db.add(
            Conversation(
                id=conv_id,
                owner_id=owner_id,
                project_id=project_id,
                title="awaiting",
                agent="pi",
                provider_id=provider_id,
                model="model-a",
            )
        )
        db.flush()
        turn = Turn(
            conversation_id=conv_id,
            provider_id=provider_id,
            model="model-a",
            sequence=1,
            question="confirm sql",
            status="awaiting_confirmation",
            answer="",
            sql="[]",
            citations="[]",
        )
        db.add(turn)
        db.flush()
        query = db.get(QueryExecution, query_id)
        query.conversation_id = conv_id
        query.turn_id = turn.id
        db.add(
            TurnEvent(
                turn_id=turn.id,
                seq=1,
                type="query_plan",
                data=json.dumps({"id": query_id}),
            )
        )
        return conv_id, turn.id


def _audit_pairs() -> list[tuple[str, str]]:
    from semantica_dataagent.db import QueryAudit, sessions

    with sessions()() as db:
        return [
            (row.kind, row.status)
            for row in db.query(QueryAudit).order_by(QueryAudit.created_at).all()
        ]


def test_personal_history_and_query_result_consistency_across_archived_and_removal(
    client, monkeypatch
):
    from semantica_dataagent.db import Project, sessions

    c, admin = client
    _install_runner(monkeypatch)
    provider_id = _create_provider(c, admin)

    proj_a = _create_project(c, admin, "History A", "warehouse")
    proj_b = _create_project(c, admin, "History B", "warehouse")
    proj_c = _create_project(c, admin, "History C", "warehouse")

    member = _create_user(
        c,
        admin,
        "alice",
        projects=[
            {"project_id": proj_a["id"], "role": "member"},
            {"project_id": proj_b["id"], "role": "member"},
            {"project_id": proj_c["id"], "role": "member"},
        ],
    )
    other = _create_user(
        c,
        admin,
        "bob",
        projects=[
            {"project_id": proj_a["id"], "role": "member"},
            {"project_id": proj_b["id"], "role": "member"},
        ],
    )

    conv_a = _ask(c, member["token"], provider_id, proj_a["id"], "question A")
    conv_b = _ask(c, member["token"], provider_id, proj_b["id"], "question B")
    conv_c = _ask(c, member["token"], provider_id, proj_c["id"], "question C")

    rows_json = json.dumps({"columns": ["id"], "data": [[42]]})
    query_a = _add_query(
        member["id"], proj_a["id"], status="succeeded", source="mcp", rows=rows_json
    )
    query_b = _add_query(
        member["id"], proj_b["id"], status="succeeded", source="mcp", rows=rows_json
    )
    query_c = _add_query(
        member["id"], proj_c["id"], status="succeeded", source="mcp", rows=rows_json
    )

    # Record turn IDs to verify workbench answer-integrity stability across token rotation.
    detail_b_before = c.get(
        f"/api/v1/conversations/{conv_b}", headers=_h(member["token"])
    )
    assert detail_b_before.status_code == 200
    turn_ids_before = [t["id"] for t in detail_b_before.json()["turns"]]
    assert len(turn_ids_before) == 1

    # Other users (even platform admin) cannot read or mutate alice's history or query results.
    for intruder in (other["token"], admin):
        assert (
            c.get(f"/api/v1/conversations/{conv_b}", headers=_h(intruder)).status_code
            == 404
        )
        assert (
            c.patch(
                f"/api/v1/conversations/{conv_b}",
                headers=_h(intruder),
                json={"title": "hijack"},
            ).status_code
            == 404
        )
        assert (
            c.delete(
                f"/api/v1/conversations/{conv_b}", headers=_h(intruder)
            ).status_code
            == 404
        )
        assert (
            c.post(
                f"/api/v1/conversations/{conv_b}/end", headers=_h(intruder)
            ).status_code
            == 404
        )
        assert (
            c.get(f"/api/v1/queries/{query_b}", headers=_h(intruder)).status_code == 404
        )

    # Pure token rotation preserves ownership (stable user_id) and conversation/turn IDs.
    rotated = c.post(
        f"/api/v1/admin/users/{member['id']}/reset-token",
        headers=_h(admin),
        json={"expected_credential_version": 1},
    )
    assert rotated.status_code == 200, rotated.text
    token = rotated.json()["token"]

    detail_b_after = c.get(f"/api/v1/conversations/{conv_b}", headers=_h(token))
    assert detail_b_after.status_code == 200
    assert detail_b_after.json()["id"] == conv_b
    assert [t["id"] for t in detail_b_after.json()["turns"]] == turn_ids_before

    # Archived project: authorized member keeps read-only history & query result access,
    # cannot mutate via PATCH, and can still delete their own conversation.
    assert (
        c.post(
            f"/api/v1/projects/{proj_a['id']}/archive", headers=_h(admin)
        ).status_code
        == 200
    )
    listed = c.get("/api/v1/conversations", headers=_h(token)).json()
    assert {item["id"] for item in listed} == {conv_a, conv_b, conv_c}
    assert [
        item["id"]
        for item in c.get(
            f"/api/v1/conversations?project={proj_a['id']}", headers=_h(token)
        ).json()
    ] == [conv_a]
    assert (
        c.get(f"/api/v1/conversations/{conv_a}", headers=_h(token)).status_code == 200
    )
    qa_resp = c.get(f"/api/v1/queries/{query_a}", headers=_h(token))
    assert qa_resp.status_code == 200, qa_resp.text
    assert qa_resp.json()["rows"] == [[42]]
    assert (
        c.get(f"/api/v1/conversations/{conv_a}/share", headers=_h(token)).status_code
        == 200
    )
    assert (
        c.delete(f"/api/v1/conversations/{conv_a}/share", headers=_h(token)).status_code
        == 204
    )
    patch_archived = c.patch(
        f"/api/v1/conversations/{conv_a}",
        headers=_h(token),
        json={"title": "cannot mutate frozen"},
    )
    assert patch_archived.status_code == 409, patch_archived.text
    assert patch_archived.json()["detail"] == "项目已归档"
    assert (
        c.delete(f"/api/v1/conversations/{conv_a}", headers=_h(token)).status_code
        == 204
    )

    # Removing member from project B invalidates list AND every direct endpoint (404).
    assert (
        c.delete(
            f"/api/v1/projects/{proj_b['id']}/members/{member['id']}",
            headers=_h(admin),
        ).status_code
        == 204
    )
    listed_after = c.get("/api/v1/conversations", headers=_h(token)).json()
    assert [item["id"] for item in listed_after] == [conv_c]
    assert (
        c.get(
            f"/api/v1/conversations?project={proj_b['id']}", headers=_h(token)
        ).status_code
        == 404
    )
    assert (
        c.get(f"/api/v1/conversations/{conv_b}", headers=_h(token)).status_code == 404
    )
    assert (
        c.patch(
            f"/api/v1/conversations/{conv_b}",
            headers=_h(token),
            json={"title": "blocked"},
        ).status_code
        == 404
    )
    assert (
        c.delete(f"/api/v1/conversations/{conv_b}", headers=_h(token)).status_code
        == 404
    )
    assert (
        c.post(f"/api/v1/conversations/{conv_b}/end", headers=_h(token)).status_code
        == 404
    )
    assert (
        c.get(f"/api/v1/conversations/{conv_b}/share", headers=_h(token)).status_code
        == 404
    )
    assert (
        c.post(f"/api/v1/conversations/{conv_b}/share", headers=_h(token)).status_code
        == 404
    )
    assert (
        c.delete(f"/api/v1/conversations/{conv_b}/share", headers=_h(token)).status_code
        == 404
    )
    assert c.get(f"/api/v1/queries/{query_b}", headers=_h(token)).status_code == 404
    assert (
        c.post(
            "/api/v1/conversations/ask",
            headers=_h(token),
            json={"question": "resume", "conversation_id": conv_b},
        ).status_code
        == 404
    )

    # Deleting project also hides history and query results with 404.
    with sessions().begin() as db:
        db.get(Project, proj_c["id"]).status = "deleting"
    assert c.get("/api/v1/conversations", headers=_h(token)).json() == []
    assert (
        c.get(
            f"/api/v1/conversations?project={proj_c['id']}", headers=_h(token)
        ).status_code
        == 404
    )
    assert (
        c.get(f"/api/v1/conversations/{conv_c}", headers=_h(token)).status_code == 404
    )
    assert c.get(f"/api/v1/queries/{query_c}", headers=_h(token)).status_code == 404

    # Custom role with project.read but without history.read_own cannot view history or query results.
    proj_d = _create_project(c, admin, "No History Role", "warehouse")
    no_hist_role = _create_role(c, admin, "ProjectReadOnly", ["project.read"])
    user_nh = _create_user(c, admin, "no-history", projects=[])
    _bind_project_role(user_nh["id"], proj_d["id"], no_hist_role["id"])
    conv_d, _ = _add_awaiting_turn(
        user_nh["id"],
        proj_d["id"],
        provider_id,
        _add_query(user_nh["id"], proj_d["id"]),
    )
    query_d = _add_query(
        user_nh["id"], proj_d["id"], status="succeeded", source="mcp", rows=rows_json
    )
    assert c.get("/api/v1/conversations", headers=_h(user_nh["token"])).json() == []
    assert (
        c.get(
            f"/api/v1/conversations/{conv_d}", headers=_h(user_nh["token"])
        ).status_code
        == 404
    )
    assert (
        c.get(f"/api/v1/queries/{query_d}", headers=_h(user_nh["token"])).status_code
        == 404
    )


def test_independent_sql_execute_download_and_share_permissions_rest_and_mcp(
    client, monkeypatch
):
    c, admin = client
    _install_runner(monkeypatch)
    submissions = _install_executor(monkeypatch)
    provider_id = _create_provider(c, admin)

    proj = _create_project(c, admin, "Scoped Perms WH", "warehouse")
    doc_proj = _create_project(c, admin, "Scoped Perms Doc", "document")

    role_sql = _create_role(
        c, admin, "SQL Only", ["project.read", "history.read_own", "sql.execute"]
    )
    role_dl = _create_role(
        c,
        admin,
        "Download Only",
        ["project.read", "history.read_own", "result.download"],
    )
    role_share = _create_role(
        c,
        admin,
        "Share Only",
        ["project.read", "history.read_own", "knowledge.query", "conversation.share"],
    )

    regular = _create_user(
        c,
        admin,
        "regular",
        projects=[{"project_id": proj["id"], "role": "member"}],
    )
    km = _create_user(c, admin, "maintainer", projects=[])
    _bind_platform_role(km["id"], "knowledge_maintainer")
    sql_user = _create_user(
        c,
        admin,
        "sql-user",
        projects=[{"project_id": proj["id"], "role": "member"}],
    )
    _bind_project_role(sql_user["id"], proj["id"], role_sql["id"])
    _bind_project_role(sql_user["id"], doc_proj["id"], role_sql["id"])

    dl_user = _create_user(
        c,
        admin,
        "dl-user",
        projects=[{"project_id": proj["id"], "role": "member"}],
    )
    _bind_project_role(dl_user["id"], proj["id"], role_dl["id"])

    share_user = _create_user(
        c,
        admin,
        "share-user",
        projects=[{"project_id": proj["id"], "role": "member"}],
    )
    _bind_project_role(share_user["id"], proj["id"], role_share["id"])

    for u in (regular, km, sql_user, dl_user, share_user):
        assert (
            c.put(
                "/api/v1/me/dtb-token",
                headers=_h(u["token"]),
                json={"token": f"dtb-{u['name']}"},
            ).status_code
            == 200
        )

    rows_json = json.dumps({"columns": ["id"], "data": [[7]]})

    # 1. Regular member and Knowledge Maintainer (no SQL/download/share grants) are rejected everywhere.
    for u in (regular, km):
        rest_plan_id = _add_query(u["id"], proj["id"])
        turn_plan_id = _add_query(u["id"], proj["id"])
        conv_id, turn_id = _add_awaiting_turn(
            u["id"], proj["id"], provider_id, turn_plan_id
        )
        mcp_plan_id = _add_query(u["id"], proj["id"])
        done_id = _add_query(
            u["id"], proj["id"], status="succeeded", source="mcp", rows=rows_json
        )

        # History read still works for both regular member and knowledge_maintainer.
        assert (
            c.get(
                f"/api/v1/conversations/{conv_id}", headers=_h(u["token"])
            ).status_code
            == 200
        )
        assert (
            c.get(f"/api/v1/queries/{done_id}", headers=_h(u["token"])).status_code
            == 200
        )

        # SQL plan, direct execute, conversation confirm, MCP propose/execute/sample all rejected.
        assert (
            c.post(
                f"/api/v1/queries/plan?project={proj['id']}",
                headers=_h(u["token"]),
                json={"sql": "SELECT id FROM shop.orders"},
            ).status_code
            == 403
        )
        assert (
            c.post(
                f"/api/v1/queries/{rest_plan_id}/execute",
                headers=_h(u["token"]),
                json={},
            ).status_code
            == 403
        )
        assert (
            c.post(
                f"/api/v1/conversations/{conv_id}/turns/{turn_id}/queries/{turn_plan_id}/execute",
                headers=_h(u["token"]),
            ).status_code
            == 403
        )
        # Direct REST download, download-links, and conversation share creation all rejected with 403.
        assert (
            c.get(
                f"/api/v1/queries/{done_id}/download", headers=_h(u["token"])
            ).status_code
            == 403
        )
        assert (
            c.post(
                f"/api/v1/queries/{done_id}/download-links", headers=_h(u["token"])
            ).status_code
            == 403
        )
        assert (
            c.post(
                f"/api/v1/conversations/{conv_id}/share", headers=_h(u["token"])
            ).status_code
            == 403
        )

        # MCP tools (for regular member; km hits MCP via direct context since km has no ProjectMember yet)
        if u is regular:
            for tool_name, args in (
                ("propose_query", {"sql": "SELECT id FROM shop.orders"}),
                ("execute_query", {"sql": "SELECT id FROM shop.orders"}),
                ("execute_query", {"confirmation_id": mcp_plan_id}),
                ("sample_table_data", {"table": "shop.orders", "columns": ["id"]}),
            ):
                res = _mcp_call(c, u["token"], tool_name, args, project=proj["id"])
                assert res.get("isError") is True, (tool_name, res)
                assert "Permission required" in res["structuredContent"]["message"]

    assert submissions == []
    audits = _audit_pairs()
    assert ("query", "rejected_403") in audits
    assert ("mcp", "rejected_403") in audits
    assert ("download", "rejected_403") in audits
    assert ("download_link_created", "rejected_403") in audits

    # 2. SQL-only user can plan, execute, confirm, MCP propose/execute/sample,
    #    but CANNOT download, mint download links, or share conversations.
    plan_resp = c.post(
        f"/api/v1/queries/plan?project={proj['id']}",
        headers=_h(sql_user["token"]),
        json={"sql": "SELECT id FROM shop.orders"},
    )
    assert plan_resp.status_code == 200, plan_resp.text
    sql_qid = plan_resp.json()["id"]
    exec_resp = c.post(
        f"/api/v1/queries/{sql_qid}/execute",
        headers=_h(sql_user["token"]),
        json={},
    )
    assert exec_resp.status_code == 200, exec_resp.text

    # Confirm in conversation works for SQL-only user
    conv_q = _add_query(sql_user["id"], proj["id"])
    sql_conv, sql_turn = _add_awaiting_turn(
        sql_user["id"], proj["id"], provider_id, conv_q
    )
    confirm_resp = c.post(
        f"/api/v1/conversations/{sql_conv}/turns/{sql_turn}/queries/{conv_q}/execute",
        headers=_h(sql_user["token"]),
    )
    assert confirm_resp.status_code == 200, confirm_resp.text

    # MCP propose_query, execute_query (returns empty download_urls!), and sample_table_data all work
    prop_res = _mcp_call(
        c,
        sql_user["token"],
        "propose_query",
        {"sql": "SELECT id FROM shop.orders"},
        project=proj["id"],
    )
    assert prop_res.get("isError") is not True, prop_res

    mcp_plan_res = _mcp_call(
        c,
        sql_user["token"],
        "execute_query",
        {"sql": "SELECT id FROM shop.orders"},
        project=proj["id"],
    )
    assert mcp_plan_res.get("isError") is not True, mcp_plan_res
    mcp_exec_res = _mcp_call(
        c,
        sql_user["token"],
        "execute_query",
        {"confirmation_id": mcp_plan_res["structuredContent"]["id"]},
        project=proj["id"],
    )
    assert mcp_exec_res.get("isError") is not True, mcp_exec_res
    # Without result.download, execute_query must NOT mint signed download links.
    assert mcp_exec_res["structuredContent"]["download_urls"] == {}

    sample_res = _mcp_call(
        c,
        sql_user["token"],
        "sample_table_data",
        {"table": "shop.orders", "columns": ["id"], "limit": 2},
        project=proj["id"],
    )
    assert sample_res.get("isError") is not True, sample_res
    assert sample_res["structuredContent"]["rows"] == [[1]]

    # SQL-only user is STILL rejected on download, download-links, and conversation share.
    assert (
        c.get(
            f"/api/v1/queries/{sql_qid}/download", headers=_h(sql_user["token"])
        ).status_code
        == 403
    )
    assert (
        c.post(
            f"/api/v1/queries/{sql_qid}/download-links", headers=_h(sql_user["token"])
        ).status_code
        == 403
    )
    assert (
        c.post(
            f"/api/v1/conversations/{sql_conv}/share", headers=_h(sql_user["token"])
        ).status_code
        == 403
    )

    # Document project type gate still rejects SQL-only user with 422.
    doc_plan = c.post(
        f"/api/v1/queries/plan?project={doc_proj['id']}",
        headers=_h(sql_user["token"]),
        json={"sql": "SELECT 1"},
    )
    assert doc_plan.status_code == 422, doc_plan.text
    assert "文档型项目" in doc_plan.text

    # 3. Download-only user can download & create links, but cannot plan/execute/sample/share.
    dl_done = _add_query(
        dl_user["id"], proj["id"], status="succeeded", source="mcp", rows=rows_json
    )
    dl_conv = _ask(c, dl_user["token"], provider_id, proj["id"], "dl conv")
    assert (
        c.post(
            f"/api/v1/queries/plan?project={proj['id']}",
            headers=_h(dl_user["token"]),
            json={"sql": "SELECT id FROM shop.orders"},
        ).status_code
        == 403
    )
    assert (
        c.post(
            f"/api/v1/conversations/{dl_conv}/share", headers=_h(dl_user["token"])
        ).status_code
        == 403
    )
    dl_direct = c.get(
        f"/api/v1/queries/{dl_done}/download", headers=_h(dl_user["token"])
    )
    assert dl_direct.status_code == 200, dl_direct.text
    dl_links = c.post(
        f"/api/v1/queries/{dl_done}/download-links", headers=_h(dl_user["token"])
    )
    assert dl_links.status_code == 200, dl_links.text
    assert c.get(dl_links.json()["csv"]).status_code == 200

    # 4. Share-only user can share conversations, but cannot plan/execute/download.
    share_done = _add_query(
        share_user["id"], proj["id"], status="succeeded", source="mcp", rows=rows_json
    )
    share_conv = _ask(c, share_user["token"], provider_id, proj["id"], "share conv")
    assert (
        c.post(
            f"/api/v1/queries/plan?project={proj['id']}",
            headers=_h(share_user["token"]),
            json={"sql": "SELECT id FROM shop.orders"},
        ).status_code
        == 403
    )
    assert (
        c.get(
            f"/api/v1/queries/{share_done}/download", headers=_h(share_user["token"])
        ).status_code
        == 403
    )
    created_share = c.post(
        f"/api/v1/conversations/{share_conv}/share", headers=_h(share_user["token"])
    )
    assert created_share.status_code == 200, created_share.text
    assert (
        c.get(f"/api/v1/shared/{created_share.json()['share_id']}").status_code == 200
    )


def test_signed_download_link_live_reauth_and_token_rotation(client, monkeypatch):
    from semantica_dataagent import query_api
    from semantica_dataagent.db import Project, sessions

    c, admin = client
    proj = _create_project(c, admin, "Signed Link Live", "warehouse")
    dl_role = _create_role(
        c,
        admin,
        "Downloader",
        ["project.read", "history.read_own", "result.download"],
    )
    user = _create_user(
        c,
        admin,
        "link-owner",
        projects=[{"project_id": proj["id"], "role": "member"}],
    )
    _bind_project_role(user["id"], proj["id"], dl_role["id"])

    qid = _add_query(
        user["id"],
        proj["id"],
        status="succeeded",
        source="mcp",
        rows=json.dumps({"columns": ["v"], "data": [[9]]}),
    )
    links = c.post(f"/api/v1/queries/{qid}/download-links", headers=_h(user["token"]))
    assert links.status_code == 200, links.text
    csv_link = links.json()["csv"]
    assert c.get(csv_link).status_code == 200

    # 1. Pure login token rotation preserves valid signed download link.
    rotated = c.post(
        f"/api/v1/admin/users/{user['id']}/reset-token",
        headers=_h(admin),
        json={"expected_credential_version": 1},
    )
    assert rotated.status_code == 200, rotated.text
    assert c.get("/api/v1/me", headers=_h(user["token"])).status_code == 401
    assert c.get("/api/v1/me", headers=_h(rotated.json()["token"])).status_code == 200
    assert c.get(csv_link).status_code == 200

    # 2. Live revocation of result.download immediately blocks signed link (403 + audit).
    revoked_perm = c.patch(
        f"/api/v1/admin/roles/{dl_role['id']}",
        headers=_h(admin),
        json={"permissions": ["project.read", "history.read_own"]},
    )
    assert revoked_perm.status_code == 200, revoked_perm.text
    denied = c.get(csv_link)
    assert denied.status_code == 403, denied.text
    assert ("download_link_used", "rejected_403") in _audit_pairs()

    # Re-grant result.download -> unexpired link works again.
    restored_perm = c.patch(
        f"/api/v1/admin/roles/{dl_role['id']}",
        headers=_h(admin),
        json={"permissions": ["project.read", "history.read_own", "result.download"]},
    )
    assert restored_perm.status_code == 200
    assert c.get(csv_link).status_code == 200

    # 3. Live removal from project immediately blocks signed link (404 + audit).
    assert (
        c.delete(
            f"/api/v1/projects/{proj['id']}/members/{user['id']}", headers=_h(admin)
        ).status_code
        == 204
    )
    _unbind_project_role(user["id"], proj["id"], dl_role["id"])
    assert c.get(csv_link).status_code == 404
    assert ("download_link_used", "rejected_404") in _audit_pairs()

    # Re-bind role -> works again.
    _bind_project_role(user["id"], proj["id"], dl_role["id"])
    assert c.get(csv_link).status_code == 200

    # 4. Disabling user immediately blocks signed link (even if legacy tokens table claims active/admin
    #    via raw SQL, and even if legacy tokens row is absent while User is active).
    from sqlalchemy import text

    with sessions().begin() as db:
        db.execute(text("DELETE FROM tokens WHERE id = :id"), {"id": user["id"]})
    assert c.get(csv_link).status_code == 200

    assert (
        c.post(
            f"/api/v1/admin/users/{user['id']}/disable", headers=_h(admin)
        ).status_code
        == 200
    )
    with sessions().begin() as db:
        db.execute(
            text("UPDATE tokens SET revoked = 0, role = 'admin' WHERE id = :id"),
            {"id": user["id"]},
        )
    assert c.get(csv_link).status_code == 404

    # Restoring user re-enables link; archiving project blocks it with 409.
    restored_user = c.post(
        f"/api/v1/admin/users/{user['id']}/restore",
        headers=_h(admin),
        json={"expected_credential_version": 2},
    )
    assert restored_user.status_code == 200, restored_user.text
    assert c.get(csv_link).status_code == 200

    assert (
        c.post(f"/api/v1/projects/{proj['id']}/archive", headers=_h(admin)).status_code
        == 200
    )
    archived_resp = c.get(csv_link)
    assert archived_resp.status_code == 409, archived_resp.text
    assert archived_resp.json()["detail"] == "项目已归档"
    assert ("download_link_used", "rejected_409") in _audit_pairs()

    # 5. Restoring project + advancing clock past TTL expires link (404).
    with sessions().begin() as db:
        db.get(Project, proj["id"]).status = "active"
    assert c.get(csv_link).status_code == 200
    future = query_api.time.time() + query_api.DOWNLOAD_LINK_TTL_SECONDS + 10
    with monkeypatch.context() as clock:
        clock.setattr(query_api.time, "time", lambda: future)
        assert c.get(csv_link).status_code == 404


def test_anonymous_share_live_reauth_and_token_rotation(client, monkeypatch):
    from semantica_dataagent.db import Project, sessions

    c, admin = client
    _install_runner(monkeypatch)
    provider_id = _create_provider(c, admin)
    proj = _create_project(c, admin, "Anonymous Share Live", "document")

    share_role = _create_role(
        c,
        admin,
        "Sharer",
        ["project.read", "history.read_own", "knowledge.query", "conversation.share"],
    )
    user = _create_user(
        c,
        admin,
        "share-owner",
        projects=[{"project_id": proj["id"], "role": "member"}],
    )
    _bind_project_role(user["id"], proj["id"], share_role["id"])

    conv_id = _ask(c, user["token"], provider_id, proj["id"], "shareable question")
    created = c.post(
        f"/api/v1/conversations/{conv_id}/share", headers=_h(user["token"])
    )
    assert created.status_code == 200, created.text
    share_id = created.json()["share_id"]
    public_url = f"/api/v1/shared/{share_id}"

    ok = c.get(public_url)
    assert ok.status_code == 200, ok.text
    assert ok.headers.get("cache-control") == "no-store"
    assert ok.headers.get("referrer-policy") == "no-referrer"

    # 1. Pure login token rotation preserves valid anonymous share.
    rotated = c.post(
        f"/api/v1/admin/users/{user['id']}/reset-token",
        headers=_h(admin),
        json={"expected_credential_version": 1},
    )
    assert rotated.status_code == 200, rotated.text
    assert c.get("/api/v1/me", headers=_h(user["token"])).status_code == 401
    assert c.get(public_url).status_code == 200

    # 2. Live revocation of conversation.share immediately invalidates anonymous share (404).
    assert (
        c.patch(
            f"/api/v1/admin/roles/{share_role['id']}",
            headers=_h(admin),
            json={
                "permissions": ["project.read", "history.read_own", "knowledge.query"]
            },
        ).status_code
        == 200
    )
    revoked_resp = c.get(public_url)
    assert revoked_resp.status_code == 404
    assert revoked_resp.json()["detail"] == "Shared conversation not found"
    assert revoked_resp.headers.get("cache-control") == "no-store"
    assert revoked_resp.headers.get("referrer-policy") == "no-referrer"

    # Re-grant conversation.share -> anonymous share works again.
    assert (
        c.patch(
            f"/api/v1/admin/roles/{share_role['id']}",
            headers=_h(admin),
            json={
                "permissions": [
                    "project.read",
                    "history.read_own",
                    "knowledge.query",
                    "conversation.share",
                ]
            },
        ).status_code
        == 200
    )
    assert c.get(public_url).status_code == 200

    # 3. Live removal from project immediately invalidates anonymous share (404).
    assert (
        c.delete(
            f"/api/v1/projects/{proj['id']}/members/{user['id']}", headers=_h(admin)
        ).status_code
        == 204
    )
    _unbind_project_role(user["id"], proj["id"], share_role["id"])
    assert c.get(public_url).status_code == 404

    # Re-bind role -> works again.
    _bind_project_role(user["id"], proj["id"], share_role["id"])
    assert c.get(public_url).status_code == 200

    # 4. Archived project keeps existing anonymous share accessible while blocking new share creation;
    #    revoking conversation.share on an archived project still invalidates it immediately.
    assert (
        c.post(f"/api/v1/projects/{proj['id']}/archive", headers=_h(admin)).status_code
        == 200
    )
    assert c.get(public_url).status_code == 200
    post_archived = c.post(
        f"/api/v1/conversations/{conv_id}/share",
        headers=_h(rotated.json()["token"]),
    )
    assert post_archived.status_code == 409
    assert post_archived.json()["detail"] == "项目已归档"
    assert (
        c.patch(
            f"/api/v1/admin/roles/{share_role['id']}",
            headers=_h(admin),
            json={
                "permissions": ["project.read", "history.read_own", "knowledge.query"]
            },
        ).status_code
        == 200
    )
    assert c.get(public_url).status_code == 404
    assert (
        c.patch(
            f"/api/v1/admin/roles/{share_role['id']}",
            headers=_h(admin),
            json={
                "permissions": [
                    "project.read",
                    "history.read_own",
                    "knowledge.query",
                    "conversation.share",
                ]
            },
        ).status_code
        == 200
    )
    assert c.get(public_url).status_code == 200

    # Deleting project immediately invalidates anonymous share (404).
    with sessions().begin() as db:
        db.get(Project, proj["id"]).status = "deleting"
    assert c.get(public_url).status_code == 404

    # Restore project to active -> works again (even with no legacy tokens row).
    from sqlalchemy import text

    with sessions().begin() as db:
        db.get(Project, proj["id"]).status = "active"
        db.execute(text("DELETE FROM tokens WHERE id = :id"), {"id": user["id"]})
    assert c.get(public_url).status_code == 200

    # 5. Disabling user immediately invalidates anonymous share (even if legacy tokens table claims active).
    assert (
        c.post(
            f"/api/v1/admin/users/{user['id']}/disable", headers=_h(admin)
        ).status_code
        == 200
    )
    with sessions().begin() as db:
        db.execute(
            text("UPDATE tokens SET revoked = 0, role = 'admin' WHERE id = :id"),
            {"id": user["id"]},
        )
    assert c.get(public_url).status_code == 404

    # Restoring user re-enables anonymous share.
    assert (
        c.post(
            f"/api/v1/admin/users/{user['id']}/restore",
            headers=_h(admin),
            json={"expected_credential_version": 2},
        ).status_code
        == 200
    )
    assert c.get(public_url).status_code == 200
