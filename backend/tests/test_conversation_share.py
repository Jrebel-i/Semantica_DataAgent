"""Public read-only conversation sharing, authorization, redaction, and cleanup."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from semantica_dataagent.agent_runner import DONE, AgentEvent
from semantica_dataagent.agent_types import QUERY_PLAN, TOOL_START

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_AGENT_ROOT", str(tmp_path / "agents"))
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    token = initialize()
    with TestClient(app) as test_client:
        test_client.put(
            "/api/v1/me/llm-key",
            headers=_headers(token),
            json={"api_key": "test-personal-llm-key"},
        )
        yield test_client, token


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _provider(c: TestClient, admin: str, *, vision: bool = True) -> dict:
    resp = c.post(
        "/api/v1/providers",
        headers=_headers(admin),
        json={
            "name": "Local gateway",
            "base_url": "http://127.0.0.1:3425",
            "models": ["model-a"],
            "model_capabilities": {
                "model-a": {"description": "", "vision": vision, "effort_levels": []}
            },
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


class _SequenceRunner:
    def __init__(self, events_by_call: list[list[AgentEvent]]):
        self.agent_id = "pi"
        self.events_by_call = list(events_by_call)
        self.calls = 0

    def available(self) -> bool:
        return True

    async def run(self, _request):
        idx = min(self.calls, len(self.events_by_call) - 1)
        self.calls += 1
        for event in self.events_by_call[idx]:
            yield event


def _install_runner(monkeypatch, events_by_call: list[list[AgentEvent]]):
    from semantica_dataagent import agent_runner

    runner = _SequenceRunner(events_by_call)
    monkeypatch.setitem(agent_runner.RUNNERS, "pi", runner)
    return runner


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
    question: str,
    *,
    conversation_id: str | None = None,
    project: str | None = None,
) -> str:
    payload: dict[str, object] = {
        "question": question,
        "agent": "pi",
        "provider_id": provider_id,
        "model": "model-a",
    }
    if conversation_id is not None:
        payload["conversation_id"] = conversation_id
    if project is not None:
        payload["project"] = project
    resp = c.post("/api/v1/conversations/ask", headers=_headers(token), json=payload)
    assert resp.status_code == 200, resp.text
    return _conversation_id_from_sse(resp.text)


def test_share_lifecycle_idempotency_revoke_rotate_and_view_flags(client, monkeypatch):
    c, admin = client
    provider = _provider(c, admin)
    _install_runner(
        monkeypatch,
        [
            [
                AgentEvent(
                    DONE,
                    {
                        "text": "回答 A",
                        "sql": [{"sql": "SELECT 1", "dialect": "doris"}],
                        "citations": [{"title": "Doc 1"}],
                    },
                )
            ]
        ],
    )
    conv_shared = _ask(c, admin, provider["id"], "第一个问题")
    conv_other = _ask(c, admin, provider["id"], "第二个问题")

    # Initially unshared everywhere, and share_id never leaks in ConversationView
    status0 = c.get(
        f"/api/v1/conversations/{conv_shared}/share", headers=_headers(admin)
    )
    assert status0.status_code == 200, status0.text
    assert status0.json() == {
        "shared": False,
        "share_id": None,
        "share_path": None,
        "created_at": None,
    }

    listed_before = c.get("/api/v1/conversations", headers=_headers(admin)).json()
    assert all(
        row["shared"] is False and "share_id" not in row for row in listed_before
    )

    detail_before = c.get(
        f"/api/v1/conversations/{conv_shared}", headers=_headers(admin)
    ).json()
    assert detail_before["shared"] is False
    assert "share_id" not in detail_before

    # Create share
    created = c.post(
        f"/api/v1/conversations/{conv_shared}/share", headers=_headers(admin)
    )
    assert created.status_code == 200, created.text
    created_data = created.json()
    assert created_data["shared"] is True
    share_id = created_data["share_id"]
    assert isinstance(share_id, str) and re.fullmatch(
        r"^[A-Za-z0-9_-]{16,128}$", share_id
    )
    assert created_data["share_path"] == f"/share/{share_id}"
    assert created_data["created_at"]

    # Idempotent repeat POST returns exact same share
    repeated = c.post(
        f"/api/v1/conversations/{conv_shared}/share", headers=_headers(admin)
    )
    assert repeated.status_code == 200, repeated.text
    assert repeated.json() == created_data

    fetched = c.get(
        f"/api/v1/conversations/{conv_shared}/share", headers=_headers(admin)
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.json() == created_data

    # Conversation list, detail, and patch reflect shared=True without leaking share_id
    listed_after = {
        row["id"]: row
        for row in c.get("/api/v1/conversations", headers=_headers(admin)).json()
    }
    assert listed_after[conv_shared]["shared"] is True
    assert listed_after[conv_other]["shared"] is False
    assert "share_id" not in listed_after[conv_shared]

    detail_after = c.get(
        f"/api/v1/conversations/{conv_shared}", headers=_headers(admin)
    ).json()
    assert detail_after["shared"] is True
    assert "share_id" not in detail_after

    patched = c.patch(
        f"/api/v1/conversations/{conv_shared}",
        headers=_headers(admin),
        json={"title": "重命名后的分享会话"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["shared"] is True
    assert "share_id" not in patched.json()

    # Revoke share
    revoked = c.delete(
        f"/api/v1/conversations/{conv_shared}/share", headers=_headers(admin)
    )
    assert revoked.status_code == 204, revoked.text
    # Idempotent DELETE
    revoked_again = c.delete(
        f"/api/v1/conversations/{conv_shared}/share", headers=_headers(admin)
    )
    assert revoked_again.status_code == 204

    assert c.get(
        f"/api/v1/conversations/{conv_shared}/share", headers=_headers(admin)
    ).json() == {
        "shared": False,
        "share_id": None,
        "share_path": None,
        "created_at": None,
    }
    assert c.get(f"/api/v1/shared/{share_id}").status_code == 404

    listed_revoked = {
        row["id"]: row
        for row in c.get("/api/v1/conversations", headers=_headers(admin)).json()
    }
    assert listed_revoked[conv_shared]["shared"] is False

    # Recreating rotates share_id; old link stays dead
    recreated = c.post(
        f"/api/v1/conversations/{conv_shared}/share", headers=_headers(admin)
    )
    assert recreated.status_code == 200, recreated.text
    new_share_id = recreated.json()["share_id"]
    assert new_share_id and new_share_id != share_id
    assert c.get(f"/api/v1/shared/{share_id}").status_code == 404
    assert c.get(f"/api/v1/shared/{new_share_id}").status_code == 200


def test_public_shared_view_allowlist_headers_attachments_and_plan_sql(
    client, monkeypatch
):
    c, admin = client
    provider = _provider(c, admin, vision=True)
    _install_runner(
        monkeypatch,
        [
            [
                AgentEvent(
                    TOOL_START,
                    {"name": "describe_tables", "input": {"names": ["shop.orders"]}},
                ),
                AgentEvent(
                    DONE,
                    {
                        "text": "附件分析完成",
                        "sql": [
                            {
                                "sql": "SELECT COUNT(*) FROM shop.orders",
                                "dialect": "doris",
                            }
                        ],
                        "citations": [{"ref": "table:shop.orders", "label": "orders"}],
                    },
                ),
            ],
            [
                AgentEvent(
                    QUERY_PLAN,
                    {
                        "id": "plan-1",
                        "sql": "SELECT user_id FROM shop.orders LIMIT 10",
                        "estimated_rows": 10,
                    },
                )
            ],
        ],
    )

    resp = c.post(
        "/api/v1/conversations/ask-with-attachments",
        headers=_headers(admin),
        data={
            "question": "帮我看图和表",
            "agent": "pi",
            "provider_id": provider["id"],
            "model": "model-a",
        },
        files=[
            ("attachments", ("chart.png", PNG, "image/png")),
            ("attachments", ("notes.txt", b"memo", "text/plain")),
        ],
    )
    assert resp.status_code == 200, resp.text
    conv_id = _conversation_id_from_sse(resp.text)

    # Second turn stops on query_plan (no DONE event)
    _ask(c, admin, provider["id"], "生成执行计划", conversation_id=conv_id)

    share_resp = c.post(
        f"/api/v1/conversations/{conv_id}/share", headers=_headers(admin)
    )
    assert share_resp.status_code == 200, share_resp.text
    share_id = share_resp.json()["share_id"]

    # Unauthenticated GET (no Authorization header)
    public = c.get(f"/api/v1/shared/{share_id}")
    assert public.status_code == 200, public.text
    assert public.headers.get("cache-control") == "no-store"
    assert public.headers.get("referrer-policy") == "no-referrer"

    body = public.json()
    assert set(body.keys()) == {
        "share_id",
        "conversation_id",
        "title",
        "project_name",
        "model",
        "created_at",
        "updated_at",
        "shared_at",
        "turns",
    }
    forbidden_top = {
        "owner_id",
        "provider_id",
        "agent_profile_id",
        "ticket_proposal_id",
        "eval_question_id",
        "resumable",
        "pinned",
        "archived",
        "project_id",
    }
    assert forbidden_top.isdisjoint(body.keys())
    assert body["share_id"] == share_id
    assert body["conversation_id"] == conv_id
    assert body["project_name"] == "业务数据"
    assert body["model"] == "model-a"

    assert len(body["turns"]) == 2
    expected_turn_keys = {
        "id",
        "sequence",
        "question",
        "skill_name",
        "attachments",
        "status",
        "answer",
        "sql",
        "citations",
        "error",
        "started_at",
        "finished_at",
        "events",
    }
    forbidden_turn = {
        "owner_id",
        "provider_id",
        "model",
        "effort",
        "agent_profile_id",
        "ticket_proposal_id",
        "ticket_proposal_status",
        "eval_question_id",
        "eval_answer_confirmed",
        "has_validated_sql",
        "feedback_accurate",
        "resumable",
        "pinned",
        "archived",
    }
    for turn in body["turns"]:
        assert set(turn.keys()) == expected_turn_keys
        assert forbidden_turn.isdisjoint(turn.keys())

    turn1, turn2 = body["turns"]
    assert turn1["attachments"] == [
        {
            "name": "chart.png",
            "size": len(PNG),
            "mime_type": "image/png",
            "is_image": True,
        },
        {
            "name": "notes.txt",
            "size": 4,
            "mime_type": "text/plain",
            "is_image": False,
        },
    ]
    assert all("path" not in item for item in turn1["attachments"])
    assert turn1["answer"] == "附件分析完成"
    assert turn1["sql"] == [
        {"sql": "SELECT COUNT(*) FROM shop.orders", "dialect": "doris"}
    ]
    assert turn1["citations"] == [{"ref": "table:shop.orders", "label": "orders"}]
    assert any(evt["type"] == TOOL_START for evt in turn1["events"])

    assert turn2["attachments"] == []
    assert turn2["status"] == "awaiting_confirmation"
    assert turn2["sql"] == [
        {"sql": "SELECT user_id FROM shop.orders LIMIT 10", "dialect": "doris"}
    ]


def test_shared_endpoint_rejects_invalid_and_missing_share_ids(client):
    c, _ = client
    invalid_or_missing = [
        "short",
        "a" * 129,
        "a" * 16 + "!",
        "a" * 16 + "$",
        "nonexistent_share_id_1234",
    ]
    for candidate in invalid_or_missing:
        resp = c.get(f"/api/v1/shared/{candidate}")
        assert resp.status_code == 404, (candidate, resp.text)
        assert resp.json()["detail"] == "Shared conversation not found"
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.headers.get("referrer-policy") == "no-referrer"


def test_share_management_enforces_ownership_and_project_membership(
    client, monkeypatch
):
    c, admin = client
    provider = _provider(c, admin)
    _install_runner(
        monkeypatch,
        [[AgentEvent(DONE, {"text": "ok", "sql": [], "citations": []})]],
    )
    project = c.post(
        "/api/v1/projects",
        headers=_headers(admin),
        json={"name": "Share Scope Docs", "type": "document"},
    ).json()
    owner_user = c.post(
        "/api/v1/tokens",
        headers=_headers(admin),
        json={
            "name": "owner-user",
            "role": "user",
            "projects": [{"project_id": project["id"], "role": "member"}],
        },
    ).json()
    c.put(
        "/api/v1/me/llm-key",
        headers=_headers(owner_user["token"]),
        json={"api_key": "test-personal-llm-key"},
    )
    other_user = c.post(
        "/api/v1/tokens",
        headers=_headers(admin),
        json={
            "name": "other-user",
            "role": "user",
            "projects": [{"project_id": project["id"], "role": "member"}],
        },
    ).json()
    c.put(
        "/api/v1/me/llm-key",
        headers=_headers(other_user["token"]),
        json={"api_key": "test-personal-llm-key"},
    )

    conv_id = _ask(
        c,
        owner_user["token"],
        provider["id"],
        "项目内问题",
        project=project["id"],
    )

    # Non-owner (both regular member and system admin) gets 404 on GET/POST/DELETE
    for non_owner_token in (other_user["token"], admin):
        assert (
            c.get(
                f"/api/v1/conversations/{conv_id}/share",
                headers=_headers(non_owner_token),
            ).status_code
            == 404
        )
        assert (
            c.post(
                f"/api/v1/conversations/{conv_id}/share",
                headers=_headers(non_owner_token),
            ).status_code
            == 404
        )
        assert (
            c.delete(
                f"/api/v1/conversations/{conv_id}/share",
                headers=_headers(non_owner_token),
            ).status_code
            == 404
        )

    # Missing conversation also returns 404
    assert (
        c.post(
            "/api/v1/conversations/missing-conv/share",
            headers=_headers(owner_user["token"]),
        ).status_code
        == 404
    )

    # Remove owner from project -> GET/POST/DELETE share endpoints all return 404
    removed = c.delete(
        f"/api/v1/projects/{project['id']}/members/{owner_user['id']}",
        headers=_headers(admin),
    )
    assert removed.status_code == 204
    assert (
        c.post(
            f"/api/v1/conversations/{conv_id}/share",
            headers=_headers(owner_user["token"]),
        ).status_code
        == 404
    )
    assert (
        c.get(
            f"/api/v1/conversations/{conv_id}/share",
            headers=_headers(owner_user["token"]),
        ).status_code
        == 404
    )
    assert (
        c.delete(
            f"/api/v1/conversations/{conv_id}/share",
            headers=_headers(owner_user["token"]),
        ).status_code
        == 404
    )


def test_archived_and_deleting_project_share_rules(client, monkeypatch):
    from semantica_dataagent.db import Project, sessions

    c, admin = client
    provider = _provider(c, admin)
    _install_runner(
        monkeypatch,
        [[AgentEvent(DONE, {"text": "ok", "sql": [], "citations": []})]],
    )
    project = c.post(
        "/api/v1/projects",
        headers=_headers(admin),
        json={"name": "Archive Share Docs", "type": "document"},
    ).json()

    conv_shared = _ask(c, admin, provider["id"], "已分享对话", project=project["id"])
    conv_unshared = _ask(c, admin, provider["id"], "未分享对话", project=project["id"])

    share_id = c.post(
        f"/api/v1/conversations/{conv_shared}/share", headers=_headers(admin)
    ).json()["share_id"]

    archived = c.post(
        f"/api/v1/projects/{project['id']}/archive", headers=_headers(admin)
    )
    assert archived.status_code == 200

    # Archived project rejects POST with 409 项目已归档
    for cid in (conv_shared, conv_unshared):
        post_resp = c.post(
            f"/api/v1/conversations/{cid}/share", headers=_headers(admin)
        )
        assert post_resp.status_code == 409, post_resp.text
        assert post_resp.json()["detail"] == "项目已归档"

    # GET/DELETE and existing public share still work on archived projects
    get_resp = c.get(
        f"/api/v1/conversations/{conv_shared}/share", headers=_headers(admin)
    )
    assert get_resp.status_code == 200
    assert get_resp.json()["shared"] is True
    assert c.get(f"/api/v1/shared/{share_id}").status_code == 200

    del_resp = c.delete(
        f"/api/v1/conversations/{conv_shared}/share", headers=_headers(admin)
    )
    assert del_resp.status_code == 204
    assert c.get(f"/api/v1/shared/{share_id}").status_code == 404

    # Deleting project immediately blocks public share with 404
    deleting_project = c.post(
        "/api/v1/projects",
        headers=_headers(admin),
        json={"name": "Deleting Share Docs", "type": "document"},
    ).json()
    conv_deleting = _ask(
        c, admin, provider["id"], "删除中项目对话", project=deleting_project["id"]
    )
    deleting_share_id = c.post(
        f"/api/v1/conversations/{conv_deleting}/share", headers=_headers(admin)
    ).json()["share_id"]
    assert c.get(f"/api/v1/shared/{deleting_share_id}").status_code == 200

    with sessions().begin() as db:
        proj_row = db.get(Project, deleting_project["id"])
        proj_row.status = "deleting"

    deleting_resp = c.get(f"/api/v1/shared/{deleting_share_id}")
    assert deleting_resp.status_code == 404
    assert deleting_resp.json()["detail"] == "Shared conversation not found"


def test_revoked_owner_token_and_deleted_conversation_invalidate_share(
    client, monkeypatch
):
    from semantica_dataagent.db import ConversationShare, ProjectRoleBinding, sessions

    c, admin = client
    provider = _provider(c, admin)
    _install_runner(
        monkeypatch,
        [[AgentEvent(DONE, {"text": "ok", "sql": [], "citations": []})]],
    )
    share_role = c.post(
        "/api/v1/admin/roles",
        headers=_headers(admin),
        json={
            "name": "ShareGrant",
            "scope": "project",
            "delegatable": True,
            "permissions": ["conversation.share"],
        },
    )
    assert share_role.status_code == 201, share_role.text
    share_role_id = share_role.json()["id"]
    user_a = c.post(
        "/api/v1/tokens",
        headers=_headers(admin),
        json={"name": "share-user-a", "role": "user"},
    ).json()
    c.put(
        "/api/v1/me/llm-key",
        headers=_headers(user_a["token"]),
        json={"api_key": "test-personal-llm-key"},
    )
    user_b = c.post(
        "/api/v1/tokens",
        headers=_headers(admin),
        json={"name": "share-user-b", "role": "user"},
    ).json()
    c.put(
        "/api/v1/me/llm-key",
        headers=_headers(user_b["token"]),
        json={"api_key": "test-personal-llm-key"},
    )
    with sessions().begin() as db:
        for uid in (user_a["id"], user_b["id"]):
            db.add(
                ProjectRoleBinding(
                    project_id="default",
                    user_id=uid,
                    role_id=share_role_id,
                    granted_by=None,
                )
            )

    conv_a = _ask(c, user_a["token"], provider["id"], "用户A对话")
    share_a = c.post(
        f"/api/v1/conversations/{conv_a}/share", headers=_headers(user_a["token"])
    ).json()["share_id"]
    assert c.get(f"/api/v1/shared/{share_a}").status_code == 200

    # Revoking owner token invalidates public share immediately (404)
    revoked = c.delete(f"/api/v1/tokens/{user_a['id']}", headers=_headers(admin))
    assert revoked.status_code == 204
    resp_a = c.get(f"/api/v1/shared/{share_a}")
    assert resp_a.status_code == 404
    assert resp_a.json()["detail"] == "Shared conversation not found"

    # Deleting conversation deletes ConversationShare row and invalidates public share
    conv_b = _ask(c, user_b["token"], provider["id"], "用户B对话")
    share_b = c.post(
        f"/api/v1/conversations/{conv_b}/share", headers=_headers(user_b["token"])
    ).json()["share_id"]
    assert c.get(f"/api/v1/shared/{share_b}").status_code == 200

    deleted = c.delete(
        f"/api/v1/conversations/{conv_b}", headers=_headers(user_b["token"])
    )
    assert deleted.status_code == 204
    resp_b = c.get(f"/api/v1/shared/{share_b}")
    assert resp_b.status_code == 404
    assert resp_b.json()["detail"] == "Shared conversation not found"
    with sessions()() as db:
        assert db.get(ConversationShare, share_b) is None


def test_access_log_redacts_share_and_shared_paths():
    from semantica_dataagent.app import _RedactDownloadAccess

    access_logger = logging.getLogger("uvicorn.access")
    assert any(isinstance(f, _RedactDownloadAccess) for f in access_logger.filters)

    redactor = _RedactDownloadAccess()

    def _filtered_path(raw_path: str) -> str:
        record = logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg='%s - "%s %s HTTP/%s" %d',
            args=("127.0.0.1:1234", "GET", raw_path, "1.1", 200),
            exc_info=None,
        )
        assert redactor.filter(record) is True
        return record.args[2]

    assert (
        _filtered_path("/api/v1/shared/secretToken123456")
        == "/api/v1/shared/[redacted]"
    )
    assert (
        _filtered_path("/api/v1/shared/secretToken123456?foo=bar")
        == "/api/v1/shared/[redacted]"
    )
    assert _filtered_path("/share/secretToken123456") == "/share/[redacted]"
    assert _filtered_path("/share/secretToken123456?view=1") == "/share/[redacted]"
    assert (
        _filtered_path("/api/v1/queries/q1/download-link/csv/123/sig")
        == "/api/v1/queries/q1/download-link/[redacted]"
    )
    # Share management endpoint path contains no secret token and remains intact
    assert (
        _filtered_path("/api/v1/conversations/conv-123/share")
        == "/api/v1/conversations/conv-123/share"
    )
