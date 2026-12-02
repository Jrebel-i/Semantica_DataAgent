"""Evaluation command project parameter scopes agent MCP access (#355, updated for #513)."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path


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


def _server_encryption_key(ctx):
    """Read the key the serve subprocess uses without hard-coding it."""
    server = getattr(ctx.runtime, "server", None)
    ctx.require(server is not None and server.pid, "serve process is not running")
    path = Path(f"/proc/{server.pid}/environ")
    ctx.require(path.is_file(), f"cannot read service environment: {path}")
    values = {}
    for item in path.read_bytes().split(b"\0"):
        if b"=" not in item:
            continue
        key, value = item.split(b"=", 1)
        values[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    key = values.get("DATAAGENT_ENCRYPTION_KEY")
    ctx.require(key, "service environment is missing DATAAGENT_ENCRYPTION_KEY")
    return key


def check_issue_355_eval_project_scopes_mcp(ctx):
    from semantica_dataagent.db import EvalCredential, Token, User, sessions
    from semantica_dataagent.eval import issue_eval_credential, revoke_eval_credential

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
    previous_key = os.environ.get("DATAAGENT_ENCRYPTION_KEY")
    token = cred_id = None
    try:
        os.environ["DATAAGENT_DB_PATH"] = str(ctx.runtime.db_path)
        os.environ["DATAAGENT_ENCRYPTION_KEY"] = _server_encryption_key(ctx)
        with sessions()() as db:
            users_before = db.query(User).count()
            tokens_before = db.query(Token).count()
        token, cred_id = issue_eval_credential(project)
        with sessions()() as db:
            ctx.require(
                db.query(User).count() == users_before
                and db.query(Token).count() == tokens_before,
                "专用评测凭据不得写入 users 或 tokens 表",
            )
            row = db.query(EvalCredential).filter_by(id=cred_id).one_or_none()
            ctx.require(
                row is not None and row.project_id == project,
                f"专用评测凭据未绑定目标项目: {row}",
            )

        rest_projects = ctx.rest.get(
            "/api/v1/projects", headers={"Authorization": f"Bearer {token}"}
        )
        ctx.require(
            rest_projects.status_code == 401,
            f"专用评测凭据在普通 REST 登录入口必须返回 401: {rest_projects.status_code}",
        )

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
            denied = ctx.open_mcp(token, project="default")
            result = denied.call_tool("get_capabilities", {}, timeout=60)
            if not getattr(result, "isError", False):
                failure = "MCP 会话不应接受默认项目覆盖"
        except RuntimeError as exc:
            failure = str(exc)
        ctx.require(failure is None, failure or "MCP 会话不应接受默认项目覆盖")
    finally:
        if cred_id is not None:
            revoke_eval_credential(cred_id)
        if previous_db is None:
            os.environ.pop("DATAAGENT_DB_PATH", None)
        else:
            os.environ["DATAAGENT_DB_PATH"] = previous_db
        if previous_key is None:
            os.environ.pop("DATAAGENT_ENCRYPTION_KEY", None)
        else:
            os.environ["DATAAGENT_ENCRYPTION_KEY"] = previous_key
        _cleanup_project(ctx, project, name)
