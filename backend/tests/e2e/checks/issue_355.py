"""Evaluation command project parameter scopes agent MCP access (#355)."""

from __future__ import annotations

import json
import os
import uuid


def _tool_value(result):
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        if "result" in structured:
            return structured["result"]
        return structured
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return text
    return None


def _cleanup_project(ctx, project_id, name):
    ctx.rest.post(f"/api/v1/projects/{project_id}/archive")
    ctx.rest.post(f"/api/v1/projects/{project_id}/delete", json={"name": name})


def check_issue_355_eval_project_scopes_mcp(ctx):
    from semantica_dataagent.auth import Requester
    from semantica_dataagent.db import ProjectMember, sessions
    from semantica_dataagent.eval import remove_token, temporary_token
    from semantica_dataagent.mcp_project import MCPProjectRejection, resolve_mcp_project

    name = f"i355_{ctx.generation}_{uuid.uuid4().hex[:6]}"
    created = ctx.rest.post(
        "/api/v1/projects", json={"name": name, "type": "warehouse"}
    )
    ctx.require(
        created.status_code == 201,
        f"无法创建隔离项目: {created.status_code} {created.text[:300]}",
    )
    project = created.json()["id"]
    disabled = ctx.rest.put(
        f"/api/v1/projects/{project}/auto-build", json={"enabled": False}
    )
    ctx.require(disabled.status_code == 200, disabled.text)

    previous_db = os.environ.get("DATAAGENT_DB_PATH")
    os.environ["DATAAGENT_DB_PATH"] = str(ctx.runtime.db_path)
    token = token_id = None
    try:
        token, token_id = temporary_token(project)
        with sessions()() as db:
            member = db.get(ProjectMember, (project, token_id))
            ctx.require(
                member is not None and member.role == "member",
                f"临时令牌没有目标项目成员权限: {member}",
            )
            ctx.require(
                db.get(ProjectMember, ("default", token_id)) is None,
                "临时令牌不应再获得默认项目权限",
            )

        requester = Requester(id=token_id, role="user", token=token)
        ctx.require(
            resolve_mcp_project(requester, None, None) == project,
            "单项目令牌应默认解析到目标项目",
        )
        try:
            resolve_mcp_project(requester, None, "default")
        except MCPProjectRejection:
            pass
        else:
            raise AssertionError("临时令牌不应能访问默认项目")

        listed = ctx.rest.get(
            "/api/v1/projects", headers={"Authorization": f"Bearer {token}"}
        )
        ctx.require(listed.status_code == 200, listed.text)
        ids = [row["id"] for row in listed.json()]
        ctx.require(ids == [project], f"临时令牌可见项目不唯一: {ids}")

        session = ctx.open_mcp(token, project=project)
        value = _tool_value(session.call_tool("get_capabilities", {}, timeout=60))
        ctx.require(
            value["project"]["id"] == project,
            f"MCP 会话没有落在目标项目: {value.get('project')}",
        )
        visible = [row["id"] for row in value["projects"]]
        ctx.require(visible == [project], f"MCP 可见项目不唯一: {visible}")

        failure = None
        try:
            ctx.open_mcp(token, project="default")
        except RuntimeError as exc:
            failure = str(exc)
        ctx.require(failure is not None, "MCP 会话不应接受默认项目覆盖")
    finally:
        if token_id is not None:
            remove_token(token_id)
        if previous_db is None:
            os.environ.pop("DATAAGENT_DB_PATH", None)
        else:
            os.environ["DATAAGENT_DB_PATH"] = previous_db
        _cleanup_project(ctx, project, name)
