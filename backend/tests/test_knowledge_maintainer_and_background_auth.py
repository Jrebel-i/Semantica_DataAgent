"""Integration tests for Ticket #515: Knowledge Maintainer, MCP/REST fine-grained auth,
live initiator re-checks in background runners, scoped non-login system principals,
and decoupling remaining business paths from the legacy ``tokens`` table.
"""

from __future__ import annotations

import base64
import io
import json
import sqlite3
import subprocess
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

DEFAULT = "default"


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATAAGENT_AGENT_MODE", "local")
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("DATAAGENT_DTB_CONFIG_DIR", str(tmp_path / "dtb"))
    monkeypatch.setenv("GATEWAY_AGENT_KEY", "fixture-history-key")
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    admin_token = initialize()
    with TestClient(app, base_url="http://127.0.0.1:8000") as test_client:
        yield test_client, admin_token, tmp_path


def _h(token: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", **extra}


def _mcp_headers(token: str, **extra: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Host": "localhost:8000",
        "Content-Type": "application/json",
        **extra,
    }


def _mcp_rpc(
    c: TestClient,
    token: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    project: str | None = None,
    project_header: str | None = None,
):
    headers = _mcp_headers(token)
    if project_header is not None:
        headers["X-Dataagent-Project"] = project_header
    path = "/mcp/"
    if project is not None:
        path += f"?project={project}"
    resp = c.post(
        path,
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "result" in body, body
    return body["result"]


def _mcp_call(
    c: TestClient,
    token: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    project: str | None = None,
    project_header: str | None = None,
):
    return _mcp_rpc(
        c,
        token,
        "tools/call",
        {"name": tool_name, "arguments": arguments or {}},
        project=project,
        project_header=project_header,
    )


def _create_project(
    c: TestClient, admin: str, name: str, project_type: str = "warehouse"
) -> dict:
    res = c.post(
        "/api/v1/projects",
        headers=_h(admin),
        json={"name": name, "type": project_type},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _create_user(
    c: TestClient,
    admin: str,
    name: str,
    *,
    role: str = "user",
    projects: list[dict] | None = None,
) -> dict:
    body: dict[str, Any] = {"name": name, "role": role}
    if projects is not None:
        body["projects"] = projects
    res = c.post("/api/v1/admin/users", headers=_h(admin), json=body)
    assert res.status_code == 201, res.text
    return res.json()


def _bind_role(user_id: str, role_id: str, project_id: str | None = None) -> None:
    from semantica_dataagent.db import (
        PlatformRoleBinding,
        ProjectRoleBinding,
        sessions,
    )

    with sessions().begin() as db:
        if project_id is None:
            db.add(PlatformRoleBinding(user_id=user_id, role_id=role_id))
        else:
            db.add(
                ProjectRoleBinding(
                    project_id=project_id, user_id=user_id, role_id=role_id
                )
            )


def _unbind_role(user_id: str, role_id: str, project_id: str | None = None) -> None:
    from semantica_dataagent.db import (
        PlatformRoleBinding,
        ProjectRoleBinding,
        sessions,
    )

    with sessions().begin() as db:
        if project_id is None:
            db.query(PlatformRoleBinding).filter_by(
                user_id=user_id, role_id=role_id
            ).delete()
        else:
            db.query(ProjectRoleBinding).filter_by(
                project_id=project_id, user_id=user_id, role_id=role_id
            ).delete()


def _create_custom_role(
    c: TestClient,
    admin: str,
    name: str,
    permissions: list[str],
    *,
    scope: str = "project",
    delegatable: bool = False,
) -> dict:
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


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _init_git_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Init",
            "-c",
            "user.email=init@example.com",
            "commit",
            "-qm",
            "initial",
        ],
        cwd=root,
        check=True,
    )
    return (
        subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root).decode().strip()
    )


def _skill_zip(name: str, secrets: list[str] | None = None) -> bytes:
    secret_lines = ""
    if secrets:
        items = "\n".join(f"  - {item}" for item in secrets)
        secret_lines = f"secrets:\n{items}\n"
    skill_md = (
        "---\n"
        f"name: {name}\n"
        "description: test skill\n"
        "project_types:\n"
        "  - warehouse\n"
        "  - document\n"
        f"{secret_lines}"
        "---\n\n"
        "# Body\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{name}/SKILL.md", skill_md)
    return buf.getvalue()


def test_knowledge_maintainer_discovers_all_projects_via_web_and_mcp(
    client, monkeypatch
):
    from semantica_dataagent import knowledge

    c, admin, _ = client
    wh = _create_project(c, admin, "Sales WH", "warehouse")
    doc = _create_project(c, admin, "Ops Docs", "document")
    arch = _create_project(c, admin, "Archived WH", "warehouse")
    assert (
        c.post(f"/api/v1/projects/{arch['id']}/archive", headers=_h(admin)).status_code
        == 200
    )

    km = _create_user(c, admin, "KnowledgeMaintainer", projects=[])
    _bind_role(km["id"], "knowledge_maintainer")

    # Web discovery lists all projects across the platform without ProjectMember rows.
    listed = c.get("/api/v1/projects", headers=_h(km["token"]))
    assert listed.status_code == 200, listed.text
    by_id = {row["id"]: row for row in listed.json()}
    assert {DEFAULT, wh["id"], doc["id"], arch["id"]} <= set(by_id)
    assert by_id[wh["id"]]["my_role"] == "member"
    assert by_id[doc["id"]]["my_role"] == "member"

    # MCP default discovery lands on default and lists every project in capabilities.
    caps = _mcp_call(c, km["token"], "get_capabilities")
    assert not caps.get("isError"), caps
    sc = caps["structuredContent"]
    assert sc["project"]["id"] == DEFAULT
    assert {row["id"] for row in sc["projects"]} == {
        DEFAULT,
        wh["id"],
        doc["id"],
        arch["id"],
    }
    # SQL tools are NOT exposed to Knowledge Maintainer by default.
    assert "propose_query" not in sc["tools"]
    assert "execute_query" not in sc["tools"]
    assert "sample_table_data" not in sc["tools"]
    assert "describe_tables" in sc["tools"]
    assert "search_knowledge" in sc["tools"]

    # Explicit MCP selection works on both warehouse and document projects.
    wh_caps = _mcp_call(c, km["token"], "get_capabilities", project=wh["id"])
    assert not wh_caps.get("isError"), wh_caps
    assert wh_caps["structuredContent"]["project"]["id"] == wh["id"]

    doc_caps = _mcp_call(c, km["token"], "get_capabilities", project_header=doc["id"])
    assert not doc_caps.get("isError"), doc_caps
    assert doc_caps["structuredContent"]["project"]["id"] == doc["id"]
    assert "describe_tables" not in doc_caps["structuredContent"]["tools"]
    assert "read_document" in doc_caps["structuredContent"]["tools"]

    # Archived project still rejects MCP access cleanly.
    arch_res = _mcp_call(c, km["token"], "get_capabilities", project=arch["id"])
    assert arch_res.get("isError") is True
    assert "项目已归档" in arch_res["structuredContent"]["message"]

    # Knowledge read endpoints work across projects.
    monkeypatch.setattr(knowledge, "describe", lambda **kwargs: [])
    monkeypatch.setattr(knowledge, "read_graph", lambda _v: object())
    monkeypatch.setattr(knowledge, "execute", lambda *args, **kwargs: [])
    for path in (
        f"/api/v1/tables?project={wh['id']}",
        f"/api/v1/categories?project={doc['id']}",
        f"/api/v1/builds?project={wh['id']}",
        f"/api/v1/generations?project={wh['id']}",
        f"/api/v1/historical-tickets?project={wh['id']}",
        f"/api/v1/eval-questions?project={wh['id']}",
        f"/api/v1/corrections?project={wh['id']}",
        f"/api/v1/knowledge-gaps?project={wh['id']}",
        f"/api/v1/skills/available?project={wh['id']}",
        f"/api/v1/skill?project={doc['id']}",
    ):
        resp = c.get(path, headers=_h(km["token"]))
        assert resp.status_code == 200, (path, resp.status_code, resp.text)

    # MCP gap reporting succeeds on active project.
    gap_res = _mcp_call(
        c,
        km["token"],
        "report_knowledge_gap",
        {"question": "What is active GMV?", "missing": "GMV rule doc"},
        project=wh["id"],
    )
    assert not gap_res.get("isError"), gap_res


def test_knowledge_maintainer_maintains_knowledge_builds_and_corrections_while_isolated(
    client, monkeypatch
):
    from semantica_dataagent import knowledge
    from semantica_dataagent.db import (
        Build,
        KnowledgeGap,
        KnowledgeGeneration,
        sessions,
    )

    c, admin, _ = client
    wh = _create_project(c, admin, "Maint WH", "warehouse")
    arch = _create_project(c, admin, "Maint Arch", "warehouse")

    km = _create_user(c, admin, "MaintainerAlice", projects=[])
    _bind_role(km["id"], "knowledge_maintainer")
    pm = _create_user(
        c, admin, "ProjMgrBob", projects=[{"project_id": wh["id"], "role": "admin"}]
    )
    member = _create_user(
        c, admin, "MemberCarol", projects=[{"project_id": wh["id"], "role": "member"}]
    )
    outsider = _create_user(c, admin, "OutsiderDave", projects=[])

    # 1. Source upload preview, upload, browse, history, diff on writable project.
    upload_body = {
        "category": "metrics",
        "files": [{"path": "gmv.md", "content_base64": _b64("# GMV\n\nold rule\n")}],
    }
    assert (
        c.post(
            "/api/v1/source/upload/preview",
            params={"project": wh["id"]},
            headers=_h(km["token"]),
            json=upload_body,
        ).status_code
        == 200
    )
    up = c.post(
        "/api/v1/source/upload",
        params={"project": wh["id"]},
        headers=_h(km["token"]),
        json=upload_body,
    )
    assert up.status_code == 200, up.text
    first_commit = up.json()["commit"]
    assert (
        c.get(
            "/api/v1/source/files",
            params={"project": wh["id"]},
            headers=_h(km["token"]),
        ).status_code
        == 200
    )
    assert (
        c.get(
            "/api/v1/source/file",
            params={"project": wh["id"], "path": "knowledge/metrics/gmv.md"},
            headers=_h(km["token"]),
        ).status_code
        == 200
    )
    hist = c.get(
        "/api/v1/source/history",
        params={"project": wh["id"], "path": "knowledge/metrics/gmv.md"},
        headers=_h(km["token"]),
    )
    assert hist.status_code == 200 and hist.json()[0]["author"] == "MaintainerAlice"

    # Pure project_manager and member are rejected (403); outsider gets 404.
    for tok, expected in (
        (pm["token"], 403),
        (member["token"], 403),
        (outsider["token"], 404),
    ):
        assert (
            c.post(
                "/api/v1/source/upload",
                params={"project": wh["id"]},
                headers=_h(tok),
                json=upload_body,
            ).status_code
            == expected
        )

    # 2. Trigger build & switch generation.
    b = c.post(
        "/api/v1/builds",
        params={"project": wh["id"]},
        headers=_h(km["token"]),
        json={"build_type": "full"},
    )
    assert b.status_code == 202, b.text
    assert b.json()["triggered_by"] == "MaintainerAlice"
    for tok, expected in (
        (pm["token"], 403),
        (member["token"], 403),
        (outsider["token"], 404),
    ):
        assert (
            c.post(
                "/api/v1/builds",
                params={"project": wh["id"]},
                headers=_h(tok),
                json={"build_type": "full"},
            ).status_code
            == expected
        )

    gen_name = f"{wh['id']}_v2"
    with sessions().begin() as db:
        build = Build(
            generation=gen_name,
            project_id=wh["id"],
            status="succeeded",
            started_at="2026-12-01T00:00:00Z",
            counts="{}",
        )
        db.add(build)
        db.flush()
        db.add(
            KnowledgeGeneration(name=gen_name, project_id=wh["id"], build_id=build.id)
        )
    sw = c.post(
        f"/api/v1/generations/{gen_name}/switch",
        params={"project": wh["id"]},
        headers=_h(km["token"]),
    )
    assert sw.status_code == 200, sw.text
    assert sw.json()["name"] == gen_name
    for tok, expected in (
        (pm["token"], 403),
        (member["token"], 403),
        (outsider["token"], 404),
    ):
        assert (
            c.post(
                f"/api/v1/generations/{gen_name}/switch",
                params={"project": wh["id"]},
                headers=_h(tok),
            ).status_code
            == expected
        )

    # 3. Corrections: submit as member, approve & revert as Knowledge Maintainer.
    monkeypatch.setattr(knowledge, "read_graph", lambda _v: object())
    monkeypatch.setattr(
        knowledge,
        "execute",
        lambda _s, _q, params: [
            {
                "node": {
                    "ref": params["ref"],
                    "source_file": "knowledge/metrics/gmv.md",
                    "content": "# GMV\n\nold rule\n",
                    "generated": False,
                }
            }
        ],
    )
    prop = c.post(
        "/api/v1/corrections",
        params={"project": wh["id"]},
        headers=_h(member["token"]),
        json={
            "target": "document:knowledge/metrics/gmv.md",
            "patch": "# GMV\n\nupdated rule\n",
            "reason": "clarify GMV",
        },
    )
    assert prop.status_code == 201, prop.text
    pid = prop.json()["proposal_id"]

    # Pure project_manager & member cannot approve; Knowledge Maintainer can approve & revert.
    assert (
        c.post(
            f"/api/v1/corrections/{pid}/approve",
            params={"project": wh["id"]},
            headers=_h(pm["token"]),
        ).status_code
        == 403
    )
    app_res = c.post(
        f"/api/v1/corrections/{pid}/approve",
        params={"project": wh["id"]},
        headers=_h(km["token"]),
    )
    assert app_res.status_code == 200, app_res.text
    assert app_res.json()["status"] == "approved"
    assert app_res.json()["commit_sha"] != first_commit

    rev_res = c.post(
        f"/api/v1/corrections/{pid}/revert",
        params={"project": wh["id"]},
        headers=_h(km["token"]),
    )
    assert rev_res.status_code == 200, rev_res.text
    assert rev_res.json()["status"] == "reverted"

    # Reject another proposal as Knowledge Maintainer.
    prop2 = c.post(
        "/api/v1/corrections",
        params={"project": wh["id"]},
        headers=_h(member["token"]),
        json={
            "target": "document:knowledge/metrics/gmv.md",
            "patch": "# GMV\n\nrejected rule\n",
            "reason": "test reject",
        },
    )
    assert prop2.status_code == 201, prop2.text
    rej = c.post(
        f"/api/v1/corrections/{prop2.json()['proposal_id']}/reject",
        params={"project": wh["id"]},
        headers=_h(km["token"]),
    )
    assert rej.status_code == 200 and rej.json()["status"] == "rejected"

    # 4. Knowledge gaps: can_review=True for KM, False for PM/member; KM reviews gap.
    with sessions().begin() as db:
        db.add(
            KnowledgeGap(
                id="gap-km-1",
                project_id=wh["id"],
                owner_id=member["id"],
                question="q",
                missing="m",
            )
        )
    km_gaps = c.get(
        "/api/v1/knowledge-gaps", params={"project": wh["id"]}, headers=_h(km["token"])
    ).json()
    assert km_gaps[0]["can_review"] is True
    pm_gaps = c.get(
        "/api/v1/knowledge-gaps", params={"project": wh["id"]}, headers=_h(pm["token"])
    ).json()
    assert pm_gaps[0]["can_review"] is False
    assert (
        c.post(
            "/api/v1/knowledge-gaps/gap-km-1/review",
            params={"project": wh["id"]},
            headers=_h(pm["token"]),
            json={"status": "confirmed"},
        ).status_code
        == 403
    )
    rev_gap = c.post(
        "/api/v1/knowledge-gaps/gap-km-1/review",
        params={"project": wh["id"]},
        headers=_h(km["token"]),
        json={"status": "confirmed"},
    )
    assert rev_gap.status_code == 200
    assert rev_gap.json()["reviewer_name"] == "MaintainerAlice"

    # 5. Historical tickets & eval questions CRUD as Knowledge Maintainer.
    ticket = c.post(
        "/api/v1/historical-tickets",
        params={"project": wh["id"]},
        headers=_h(km["token"]),
        json={
            "title": "订单营收统计",
            "caliber": "剔除取消单",
            "reference_sql": "SELECT dt, SUM(amount) FROM shop.orders GROUP BY dt",
            "dialect": "doris",
        },
    )
    assert ticket.status_code == 201, ticket.text
    slug = ticket.json()["slug"]
    assert (
        c.patch(
            f"/api/v1/historical-tickets/{slug}",
            params={"project": wh["id"]},
            headers=_h(km["token"]),
            json={"caliber": "剔除取消与退款单"},
        ).status_code
        == 200
    )
    assert (
        c.delete(
            f"/api/v1/historical-tickets/{slug}",
            params={"project": wh["id"]},
            headers=_h(km["token"]),
        ).status_code
        == 204
    )

    ev = c.post(
        "/api/v1/eval-questions",
        params={"project": wh["id"]},
        headers=_h(km["token"]),
        json={
            "question": "统计订单数",
            "caliber": "按天统计",
            "reference_sql": "SELECT dt, COUNT(*) FROM shop.orders GROUP BY dt",
            "expected_tables": ["shop.orders"],
            "expected_fields": ["shop.orders.dt"],
            "dialect": "doris",
        },
    )
    assert ev.status_code == 201, ev.text
    qid = ev.json()["id"]
    assert (
        c.patch(
            f"/api/v1/eval-questions/{qid}",
            params={"project": wh["id"]},
            headers=_h(km["token"]),
            json={"answer_confirmed": True},
        ).status_code
        == 200
    )
    assert (
        c.delete(
            f"/api/v1/eval-questions/{qid}",
            params={"project": wh["id"]},
            headers=_h(km["token"]),
        ).status_code
        == 204
    )

    # 6. Archived project blocks all knowledge write endpoints with 409.
    assert (
        c.post(f"/api/v1/projects/{arch['id']}/archive", headers=_h(admin)).status_code
        == 200
    )
    for method, url, body in (
        ("POST", f"/api/v1/source/upload?project={arch['id']}", upload_body),
        ("POST", f"/api/v1/builds?project={arch['id']}", {"build_type": "full"}),
        (
            "POST",
            f"/api/v1/generations/{arch['id']}_initial/switch?project={arch['id']}",
            None,
        ),
        (
            "POST",
            f"/api/v1/knowledge-gaps/missing/review?project={arch['id']}",
            {"status": "confirmed"},
        ),
        (
            "POST",
            f"/api/v1/corrections/missing/approve?project={arch['id']}",
            None,
        ),
    ):
        resp = c.request(method, url, headers=_h(km["token"]), json=body)
        assert resp.status_code == 409, (method, url, resp.status_code, resp.text)


def test_knowledge_maintainer_rejected_on_sensitive_management_endpoints(client):
    c, admin, _ = client
    wh = _create_project(c, admin, "Protected WH", "warehouse")
    km = _create_user(c, admin, "SensitiveCheckKM", projects=[])
    _bind_role(km["id"], "knowledge_maintainer")
    victim = _create_user(
        c, admin, "VictimUser", projects=[{"project_id": wh["id"], "role": "member"}]
    )

    forbidden_calls = [
        # User & token management
        ("GET", "/api/v1/admin/users", None),
        ("POST", "/api/v1/admin/users", {"name": "X", "role": "user"}),
        ("POST", f"/api/v1/admin/users/{victim['id']}/disable", None),
        (
            "POST",
            f"/api/v1/admin/users/{victim['id']}/reset-token",
            {"expected_credential_version": 1},
        ),
        ("GET", "/api/v1/tokens", None),
        ("POST", "/api/v1/tokens", {"name": "X", "role": "user"}),
        ("DELETE", f"/api/v1/tokens/{victim['id']}", None),
        # Role management
        ("GET", "/api/v1/admin/roles", None),
        (
            "POST",
            "/api/v1/admin/roles",
            {"name": "Hack", "scope": "project", "permissions": ["project.read"]},
        ),
        (
            "PATCH",
            "/api/v1/admin/roles/platform_user",
            {"permissions": ["project.read"]},
        ),
        # Platform settings / plugins / filters / providers / skills / audit
        ("GET", "/api/v1/settings", None),
        ("PUT", "/api/v1/settings", {"values": {"build_concurrency": "4"}}),
        ("GET", "/api/v1/plugins", None),
        ("PUT", "/api/v1/plugins/source/markdown", {"enabled": True, "parameters": {}}),
        ("GET", "/api/v1/filters", None),
        ("PUT", "/api/v1/filters", {"database_include": ["shop"]}),
        ("GET", "/api/v1/providers", None),
        ("GET", "/api/v1/agent-runners", None),
        ("GET", "/api/v1/agent-profiles", None),
        ("GET", "/api/v1/skills", None),
        ("POST", "/api/v1/eval-tokens", {"project_id": wh["id"]}),
        ("GET", "/api/v1/query-audit", None),
        # Project lifecycle & rename & member management & candidate directory
        ("POST", f"/api/v1/projects/{wh['id']}/archive", None),
        ("POST", f"/api/v1/projects/{wh['id']}/restore", None),
        ("POST", f"/api/v1/projects/{wh['id']}/delete", {"name": "Protected WH"}),
        ("PATCH", f"/api/v1/projects/{wh['id']}", {"name": "Hijacked"}),
        ("GET", f"/api/v1/projects/{wh['id']}/members", None),
        (
            "PUT",
            f"/api/v1/projects/{wh['id']}/members/{victim['id']}",
            {"role": "admin"},
        ),
        ("DELETE", f"/api/v1/projects/{wh['id']}/members/{victim['id']}", None),
        ("GET", "/api/v1/users", None),
        # Datasource connections/secrets & query executor
        (
            "POST",
            f"/api/v1/projects/{wh['id']}/pull-instances",
            {
                "id": "inst1",
                "plugin_id": "dtb",
                "display_name": "DTB",
                "enabled": True,
                "parameters": {},
            },
        ),
        (
            "PUT",
            f"/api/v1/projects/{wh['id']}/executors",
            {
                "executors": [
                    {"id": "dtb_ai_gateway", "enabled": True, "parameters": {}}
                ]
            },
        ),
        # Discovery & Evolution config/runs
        ("GET", f"/api/v1/projects/{wh['id']}/discovery-config", None),
        ("PUT", f"/api/v1/projects/{wh['id']}/discovery-config", {"lookback_days": 7}),
        ("POST", f"/api/v1/discovery/runs?project={wh['id']}", {}),
        ("POST", f"/api/v1/projects/{wh['id']}/discovery/runs", {}),
        ("GET", f"/api/v1/projects/{wh['id']}/evolution/config", None),
        ("PUT", f"/api/v1/projects/{wh['id']}/evolution/config", {"enabled": False}),
        ("POST", f"/api/v1/projects/{wh['id']}/evolution/runs", {}),
    ]
    for method, path, body in forbidden_calls:
        resp = c.request(method, path, headers=_h(km["token"]), json=body)
        assert resp.status_code == 403, (method, path, resp.status_code, resp.text)


def test_knowledge_maintainer_no_automatic_sql_execute_until_explicit_grant(
    client, monkeypatch
):
    from semantica_dataagent import knowledge, query_api, sql_validation
    from semantica_dataagent.db import sessions
    from semantica_dataagent.permissions import effective_permissions, evaluate

    c, admin, _ = client
    wh_a = _create_project(c, admin, "SQL Proj A", "warehouse")
    wh_b = _create_project(c, admin, "SQL Proj B", "warehouse")
    km = _create_user(c, admin, "KMNoSQL", projects=[])
    _bind_role(km["id"], "knowledge_maintainer")

    with sessions()() as db:
        assert "sql.execute" not in effective_permissions(db, km["id"], wh_a["id"])
        assert not evaluate(
            db, km["id"], "sql.execute", wh_a["id"], project_type="warehouse"
        ).allowed

    # MCP tools/list excludes SQL tools; direct MCP calls are rejected.
    listed_before = {
        t["name"]
        for t in _mcp_rpc(c, km["token"], "tools/list", project=wh_a["id"])["tools"]
    }
    assert {"propose_query", "execute_query", "sample_table_data"}.isdisjoint(
        listed_before
    )
    for tool_name, args in (
        ("propose_query", {"sql": "SELECT 1"}),
        ("execute_query", {"sql": "SELECT 1"}),
        ("sample_table_data", {"table": "shop.orders"}),
    ):
        res = _mcp_call(c, km["token"], tool_name, args, project=wh_a["id"])
        assert res.get("isError") is True, (tool_name, res)
        assert "Permission required" in res["structuredContent"]["message"]

    # Explicitly grant sql.execute ONLY on wh_a via a custom project role.
    sql_role = _create_custom_role(
        c, admin, "SQL Runner", ["project.read", "sql.execute"], scope="project"
    )
    _bind_role(km["id"], sql_role["id"], wh_a["id"])

    with sessions()() as db:
        assert evaluate(
            db, km["id"], "sql.execute", wh_a["id"], project_type="warehouse"
        ).allowed
        assert not evaluate(
            db, km["id"], "sql.execute", wh_b["id"], project_type="warehouse"
        ).allowed

    # Now wh_a exposes SQL tools and passes the permission gate, while wh_b still rejects.
    listed_after = {
        t["name"]
        for t in _mcp_rpc(c, km["token"], "tools/list", project=wh_a["id"])["tools"]
    }
    assert {"propose_query", "execute_query", "sample_table_data"} <= listed_after

    class _FakeExecutor:
        async def estimate(self, _sql):
            return {"partitions": 1, "rows": 10}

    class _FakePlugin:
        def bind(self, _cfg, _tok):
            return _FakeExecutor()

    monkeypatch.setattr(knowledge, "describe", lambda **kwargs: [])
    monkeypatch.setattr(
        sql_validation,
        "validate_sql",
        lambda sql, dialect="doris", **kwargs: {"status": "pass"},
    )
    monkeypatch.setattr(
        query_api,
        "_call_config",
        lambda _pid=None: (_FakePlugin(), {"row_limit": 100, "download_limit": 1000}),
    )

    ok_a = _mcp_call(
        c, km["token"], "propose_query", {"sql": "SELECT 1"}, project=wh_a["id"]
    )
    assert not ok_a.get("isError"), ok_a
    denied_b = _mcp_call(
        c, km["token"], "propose_query", {"sql": "SELECT 1"}, project=wh_b["id"]
    )
    assert denied_b.get("isError") is True
    assert "Permission required" in denied_b["structuredContent"]["message"]


def test_manual_discovery_run_rechecks_initiator_across_stages(client, monkeypatch):
    from semantica_dataagent import (
        discovery_executor,
        discovery_runner,
        fk_probing,
        knowledge,
        knowledge_synthesizer,
    )
    from semantica_dataagent.db import CorrectionProposal, DiscoveryRun, sessions
    from semantica_dataagent.discovery_executor import (
        QueryHistoryFetchResult,
        QueryHistoryRecord,
    )

    c, admin, _ = client
    wh = _create_project(c, admin, "Disc Auth WH", "warehouse")
    wh_other = _create_project(c, admin, "Disc Other WH", "warehouse")
    disc_role = _create_custom_role(
        c, admin, "Discovery Operator", ["project.read", "discovery.manage"]
    )
    operator = _create_user(c, admin, "DiscOperator", projects=[])
    _bind_role(operator["id"], disc_role["id"], wh["id"])

    # REST authorization: allowed on wh, rejected on wh_other.
    assert (
        c.get(
            f"/api/v1/projects/{wh['id']}/discovery-config",
            headers=_h(operator["token"]),
        ).status_code
        == 200
    )
    assert (
        c.get(
            f"/api/v1/projects/{wh_other['id']}/discovery-config",
            headers=_h(operator["token"]),
        ).status_code
        == 404
    )
    _bind_role(operator["id"], "platform_user", wh_other["id"])
    assert (
        c.get(
            f"/api/v1/projects/{wh_other['id']}/discovery-config",
            headers=_h(operator["token"]),
        ).status_code
        == 403
    )

    sample_tables = [
        {
            "database": "shop",
            "name": "orders",
            "comment": "orders",
            "fields": [
                {"name": "id", "type": "bigint", "comment": "id"},
                {"name": "user_id", "type": "bigint", "comment": "uid"},
            ],
        },
        {
            "database": "shop",
            "name": "users",
            "comment": "users",
            "fields": [{"name": "id", "type": "bigint", "comment": "id"}],
        },
    ]
    monkeypatch.setattr(knowledge, "describe", lambda **kwargs: sample_tables)
    monkeypatch.setattr(knowledge, "search", lambda *a, **kw: [])
    monkeypatch.setattr(
        discovery_executor,
        "resolve_executor_plugin",
        lambda project_id=None: (object(), {}),
    )

    # 1. Missing / nonexistent initiator stops at entry before query history fetch.
    fetch_calls = []

    async def fake_fetch(**kwargs):
        fetch_calls.append(kwargs)
        return QueryHistoryFetchResult(
            audit_id="a-empty",
            sql="SELECT 1",
            elapsed_ms=1,
            records=[],
            raw_row_count=0,
            stage_counts={},
        )

    monkeypatch.setattr(discovery_executor, "fetch_query_history", fake_fetch)

    missing_run = discovery_runner.create_discovery_run(
        wh["id"], owner_id="ghost-user-id", mine_query_history=True
    )
    discovery_runner.execute_discovery_run(missing_run["id"], owner_id="ghost-user-id")
    assert fetch_calls == []
    with sessions()() as db:
        row = db.get(DiscoveryRun, missing_run["id"])
        assert row.status == "failed"
        assert "不存在" in (row.error or "")

    # 2. Disabled initiator stops before execution.
    disabled_user = _create_user(c, admin, "DisabledDisc", projects=[])
    _bind_role(disabled_user["id"], disc_role["id"], wh["id"])
    dis_run = discovery_runner.create_discovery_run(
        wh["id"], owner_id=disabled_user["id"], mine_query_history=True
    )
    assert (
        c.post(
            f"/api/v1/admin/users/{disabled_user['id']}/disable", headers=_h(admin)
        ).status_code
        == 200
    )
    discovery_runner.execute_discovery_run(dis_run["id"], owner_id=disabled_user["id"])
    assert fetch_calls == []
    with sessions()() as db:
        row = db.get(DiscoveryRun, dis_run["id"])
        assert row.status == "failed"
        assert "停用" in (row.error or "")

    # 3. Mid-run permission revocation AFTER Stage 1 stops BEFORE Stage 2 LLM synthesis!
    llm_calls = []

    async def revoke_during_fetch(**kwargs):
        fetch_calls.append(kwargs)
        _unbind_role(operator["id"], disc_role["id"], wh["id"])
        return QueryHistoryFetchResult(
            audit_id="a-rev",
            sql="SELECT 1",
            elapsed_ms=1,
            records=[
                QueryHistoryRecord(
                    sql="SELECT id, user_id FROM shop.orders WHERE id = 1",
                    status="succeeded",
                    dialect="doris",
                    caller="u1",
                ),
                QueryHistoryRecord(
                    sql="SELECT id, user_id FROM shop.orders WHERE id = 2",
                    status="succeeded",
                    dialect="doris",
                    caller="u2",
                ),
            ],
            raw_row_count=2,
            stage_counts={"rows_fetched": {"count": 2, "of": 2}},
        )

    monkeypatch.setattr(discovery_executor, "fetch_query_history", revoke_during_fetch)
    monkeypatch.setattr(
        fk_probing,
        "probe_fk_candidates",
        lambda **kw: pytest.fail("FK probing must not run after revocation"),
    )

    def forbidden_llm(ctx):
        llm_calls.append(ctx)
        return {"proposals": []}

    mid_run = discovery_runner.create_discovery_run(
        wh["id"],
        owner_id=operator["id"],
        mine_query_history=True,
        overrides={"min_frequency": 1},
    )
    discovery_runner.execute_discovery_run(
        mid_run["id"], owner_id=operator["id"], llm_fn=forbidden_llm
    )
    assert len(fetch_calls) == 1
    assert llm_calls == []
    with sessions()() as db:
        row = db.get(DiscoveryRun, mid_run["id"])
        assert row.status == "failed"
        assert "discovery.manage" in (row.error or "")
        assert db.query(CorrectionProposal).filter_by(project_id=wh["id"]).count() == 0

    # 4. Mid-run user disable DURING LLM synthesis stops BEFORE persisting proposals!
    _bind_role(operator["id"], disc_role["id"], wh["id"])

    async def normal_fetch(**kwargs):
        return QueryHistoryFetchResult(
            audit_id="a-norm",
            sql="SELECT 1",
            elapsed_ms=1,
            records=[
                QueryHistoryRecord(
                    sql="SELECT id FROM shop.orders WHERE id = 1",
                    status="succeeded",
                    dialect="doris",
                    caller="u1",
                ),
            ],
            raw_row_count=1,
            stage_counts={"rows_fetched": {"count": 1, "of": 1}},
        )

    monkeypatch.setattr(discovery_executor, "fetch_query_history", normal_fetch)
    monkeypatch.setattr(
        knowledge_synthesizer,
        "synthesize_proposals",
        lambda **kwargs: (
            c.post(f"/api/v1/admin/users/{operator['id']}/disable", headers=_h(admin)),
            [
                knowledge_synthesizer.SynthesizedProposal(
                    target="table:shop.orders",
                    target_kind="override",
                    patch="",
                    structured_patch={
                        "version": 1,
                        "tables": {
                            "shop.orders": {
                                "database": "shop",
                                "name": "orders",
                                "instructions": "new note",
                            }
                        },
                    },
                    diff="+new",
                    gate_report={"passed": True, "checks": [], "errors": []},
                    resolved_path="overrides/semantic_overrides.yaml",
                    is_new_file=False,
                    used_llm=True,
                    reason="from discovery",
                )
            ],
        )[1],
    )
    llm_rev_run = discovery_runner.create_discovery_run(
        wh["id"],
        owner_id=operator["id"],
        mine_query_history=True,
        overrides={"min_frequency": 1},
    )
    discovery_runner.execute_discovery_run(llm_rev_run["id"], owner_id=operator["id"])
    with sessions()() as db:
        row = db.get(DiscoveryRun, llm_rev_run["id"])
        assert row.status == "failed"
        assert "停用" in (row.error or "")
        assert db.query(CorrectionProposal).filter_by(project_id=wh["id"]).count() == 0


def test_scheduled_discovery_uses_non_login_scoped_system_principal(
    client, monkeypatch
):
    from semantica_dataagent import discovery_executor, discovery_runner, knowledge
    from semantica_dataagent.db import (
        DiscoveryRun,
        ProjectDiscoveryConfig,
        User,
        sessions,
    )
    from semantica_dataagent.discovery_executor import QueryHistoryFetchResult
    from semantica_dataagent.discovery_scheduler import DiscoveryScheduler
    from semantica_dataagent.permissions import (
        SCHEDULED_DISCOVERY_PRINCIPAL_ID,
        SystemPrincipal,
        authorize_system_principal,
    )

    c, admin, _ = client
    wh_a = _create_project(c, admin, "Sched Disc A", "warehouse")
    wh_b = _create_project(c, admin, "Sched Disc B", "warehouse")

    # System principal has no User row and cannot authenticate via REST or MCP.
    with sessions()() as db:
        assert db.get(User, SCHEDULED_DISCOVERY_PRINCIPAL_ID) is None
    assert (
        c.get("/api/v1/me", headers=_h(SCHEDULED_DISCOVERY_PRINCIPAL_ID)).status_code
        == 401
    )
    assert c.get("/api/v1/me", headers=_h("")).status_code == 401

    slot = datetime(2026, 1, 5, 0, 30, tzinfo=UTC)
    with sessions().begin() as db:
        db.add(
            ProjectDiscoveryConfig(
                project_id=wh_a["id"],
                enabled=True,
                schedule_cron="30 8 * * *",
                created_at=slot - timedelta(days=1),
            )
        )
        db.add(
            ProjectDiscoveryConfig(
                project_id=wh_b["id"],
                enabled=True,
                schedule_cron="30 8 * * *",
                created_at=slot - timedelta(days=1),
            )
        )

    principal_a = SystemPrincipal(
        id=SCHEDULED_DISCOVERY_PRINCIPAL_ID,
        task="scheduled_discovery",
        project_id=wh_a["id"],
    )
    with sessions()() as db:
        assert authorize_system_principal(
            db, principal_a, project_id=wh_a["id"], task="scheduled_discovery"
        ).allowed
        assert not authorize_system_principal(
            db, principal_a, project_id=wh_b["id"], task="scheduled_discovery"
        ).allowed
        assert not authorize_system_principal(
            db, principal_a, project_id=wh_a["id"], task="scheduled_evolution"
        ).allowed

    # Run scheduled discovery for wh_a; verify disabling schedule mid-run blocks further stages.
    monkeypatch.setattr(
        knowledge,
        "describe",
        lambda **kwargs: [
            {
                "database": "shop",
                "name": "orders",
                "fields": [{"name": "id", "type": "bigint"}],
            }
        ],
    )
    monkeypatch.setattr(
        discovery_executor,
        "resolve_executor_plugin",
        lambda project_id=None: (object(), {}),
    )
    monkeypatch.setattr(
        discovery_runner,
        "_requester_for_owner",
        lambda *a, **kw: pytest.fail(
            "scheduled run must never use manual owner lookup"
        ),
    )

    async def ok_fetch(**kwargs):
        assert kwargs["owner_id"] == SCHEDULED_DISCOVERY_PRINCIPAL_ID
        assert kwargs["trigger_type"] == "scheduled"
        return QueryHistoryFetchResult(
            audit_id="a-sched",
            sql="SELECT 1",
            elapsed_ms=1,
            records=[],
            raw_row_count=0,
            stage_counts={},
        )

    monkeypatch.setattr(discovery_executor, "fetch_query_history", ok_fetch)
    claimed = DiscoveryScheduler().tick_once(now=slot, dispatch=False)
    assert len(claimed) == 2
    run_a_id = next(
        rid for rid in claimed if _get_discovery_run_project(rid) == wh_a["id"]
    )
    discovery_runner.execute_discovery_run(run_a_id, owner_id=None)
    with sessions()() as db:
        assert db.get(DiscoveryRun, run_a_id).status == "completed"

    # Disable schedule on wh_b before its claimed run executes -> blocked cleanly.
    run_b_id = next(rid for rid in claimed if rid != run_a_id)
    with sessions().begin() as db:
        db.get(ProjectDiscoveryConfig, wh_b["id"]).enabled = False
    discovery_runner.execute_discovery_run(run_b_id, owner_id=None)
    with sessions()() as db:
        row_b = db.get(DiscoveryRun, run_b_id)
        assert row_b.status == "failed"
        assert "未启用定时知识发现" in (row_b.error or "")


def _get_discovery_run_project(run_id: str) -> str:
    from semantica_dataagent.db import DiscoveryRun, sessions

    with sessions()() as db:
        return db.get(DiscoveryRun, run_id).project_id


def test_manual_and_scheduled_evolution_runs_enforce_live_auth_and_system_principal(
    client, monkeypatch
):
    from semantica_dataagent import evolution_runner, knowledge, project_context
    from semantica_dataagent.db import (
        CorrectionProposal,
        ProjectEvolutionConfig,
        User,
        sessions,
    )
    from semantica_dataagent.evolution_scheduler import EvolutionScheduler
    from semantica_dataagent.permissions import (
        SCHEDULED_EVOLUTION_PRINCIPAL_ID,
        SystemPrincipal,
        authorize_system_principal,
    )
    from semantica_dataagent.plugins import TraceBatch, TraceConversation, TraceMessage

    c, admin, _ = client
    proj_a = _create_project(c, admin, "Evo Auth A", "warehouse")
    proj_b = _create_project(c, admin, "Evo Auth B", "warehouse")
    _init_git_repo(
        project_context.project_source_directory(proj_a["id"]),
        {"knowledge/metrics/gmv.md": "# GMV\n\nold\n"},
    )
    _init_git_repo(
        project_context.project_source_directory(proj_b["id"]),
        {"knowledge/metrics/gmv.md": "# GMV\n\nold\n"},
    )
    docs = [
        {
            "ref": "document:metrics/gmv.md",
            "category": "metrics",
            "path": "gmv.md",
            "source_file": "knowledge/metrics/gmv.md",
            "title": "GMV",
            "content": "# GMV\n\nold\n",
        }
    ]
    monkeypatch.setattr(knowledge, "read_graph", lambda _v: object())
    monkeypatch.setattr(
        knowledge,
        "execute",
        lambda _s, q, p: (
            docs
            if "SDADocument" in q and "coalesce(d.generated" in q
            else [{"node": dict(docs[0])}]
            if p.get("ref") == "document:metrics/gmv.md"
            else []
        ),
    )
    monkeypatch.setattr(knowledge, "describe", lambda **kwargs: [])
    monkeypatch.setattr(knowledge, "search", lambda *a, **kw: [])

    evo_role = _create_custom_role(
        c, admin, "Evolution Operator", ["project.read", "evolution.manage"]
    )
    op = _create_user(c, admin, "EvoOp", projects=[])
    _bind_role(op["id"], evo_role["id"], proj_a["id"])
    _bind_role(op["id"], "platform_user", proj_b["id"])

    # REST check: allowed on proj_a, denied on proj_b.
    assert (
        c.get(
            f"/api/v1/projects/{proj_a['id']}/evolution/config",
            headers=_h(op["token"]),
        ).status_code
        == 200
    )
    assert (
        c.get(
            f"/api/v1/projects/{proj_b['id']}/evolution/config",
            headers=_h(op["token"]),
        ).status_code
        == 403
    )

    fetch_count = 0

    class _CountingSource:
        id = "fake-evo"

        def __init__(self, project_id: str, on_fetch=None):
            self._project_id = project_id
            self._on_fetch = on_fetch

        def fetch_traces_with_stats(self, query):
            nonlocal fetch_count
            fetch_count += 1
            if self._on_fetch:
                self._on_fetch()
            return TraceBatch(
                [
                    TraceConversation(
                        trace_id=f"tr-{fetch_count}",
                        project_id=self._project_id,
                        session_id="s1",
                        started_at=datetime(2026, 11, 24, 9, 0, tzinfo=UTC),
                        messages=[TraceMessage(role="user", content="更新 GMV 口径")],
                    )
                ],
                complete=True,
                trace_total=1,
            )

    t_now = datetime(2026, 11, 24, 10, 0, tzinfo=UTC)

    # 1. Missing initiator (created_by=None) fails immediately before fetching traces.
    res_missing = evolution_runner.run_evolution(
        proj_a["id"],
        trigger_type="manual",
        created_by=None,
        trace_source=_CountingSource(proj_a["id"]),
        now=t_now,
    )
    assert res_missing["status"] == "failed"
    assert res_missing["stop_reason"] == "initiator_missing"
    assert fetch_count == 0

    # 2. Revoking evolution.manage DURING fetch_traces stops BEFORE LLM synthesis!
    llm_called = False

    def fail_llm(_ctx):
        nonlocal llm_called
        llm_called = True
        return {"proposals": []}

    res_revoked = evolution_runner.run_evolution(
        proj_a["id"],
        trigger_type="manual",
        created_by=op["id"],
        trace_source=_CountingSource(
            proj_a["id"],
            on_fetch=lambda: _unbind_role(op["id"], evo_role["id"], proj_a["id"]),
        ),
        llm_fn=fail_llm,
        now=t_now,
    )
    assert res_revoked["status"] == "failed"
    assert res_revoked["stop_reason"] == "permission_revoked"
    assert llm_called is False
    with sessions()() as db:
        cfg = db.get(ProjectEvolutionConfig, proj_a["id"])
        assert cfg is None or cfg.last_trace_timestamp is None

    # 3. Disabling initiator DURING llm_fn stops BEFORE persisting proposals!
    _bind_role(op["id"], evo_role["id"], proj_a["id"])

    def disable_during_llm(_ctx):
        assert (
            c.post(
                f"/api/v1/admin/users/{op['id']}/disable", headers=_h(admin)
            ).status_code
            == 200
        )
        return {
            "proposals": [
                {
                    "route": "existing_document",
                    "target": "document:metrics/gmv.md",
                    "reason": "should be blocked",
                    "patch": "# GMV\n\nblocked\n",
                }
            ]
        }

    res_dis = evolution_runner.run_evolution(
        proj_a["id"],
        trigger_type="manual",
        created_by=op["id"],
        trace_source=_CountingSource(proj_a["id"]),
        llm_fn=disable_during_llm,
        now=t_now,
    )
    assert res_dis["status"] == "failed"
    assert res_dis["stop_reason"] == "initiator_disabled"
    with sessions()() as db:
        assert (
            db.query(CorrectionProposal).filter_by(project_id=proj_a["id"]).count() == 0
        )

    # 4. Scheduled evolution uses non-login SystemPrincipal scoped to configured project & task.
    with sessions()() as db:
        assert db.get(User, SCHEDULED_EVOLUTION_PRINCIPAL_ID) is None
    assert (
        c.get("/api/v1/me", headers=_h(SCHEDULED_EVOLUTION_PRINCIPAL_ID)).status_code
        == 401
    )

    slot = datetime(2026, 11, 24, 10, 0, tzinfo=UTC)
    with sessions().begin() as db:
        db.add(
            ProjectEvolutionConfig(
                project_id=proj_a["id"],
                enabled=True,
                schedule_cron="* * * * *",
                timezone="UTC",
                created_at=slot - timedelta(hours=1),
                updated_at=slot - timedelta(hours=1),
            )
        )
        db.add(
            ProjectEvolutionConfig(
                project_id=proj_b["id"],
                enabled=False,
                schedule_cron="* * * * *",
                timezone="UTC",
                created_at=slot - timedelta(hours=1),
                updated_at=slot - timedelta(hours=1),
            )
        )

    evo_principal = SystemPrincipal(
        id=SCHEDULED_EVOLUTION_PRINCIPAL_ID,
        task="scheduled_evolution",
        project_id=proj_a["id"],
    )
    with sessions()() as db:
        assert authorize_system_principal(
            db, evo_principal, project_id=proj_a["id"], task="scheduled_evolution"
        ).allowed
        assert not authorize_system_principal(
            db, evo_principal, project_id=proj_b["id"], task="scheduled_evolution"
        ).allowed
        assert not authorize_system_principal(
            db, evo_principal, project_id=proj_a["id"], task="scheduled_discovery"
        ).allowed

    started = EvolutionScheduler().tick_once(now=slot, dispatch=False)
    assert len(started) == 1

    observed_roles: list[str] = []
    orig_persist = evolution_runner._persist_evolution_proposal

    def spy_persist(**kwargs):
        observed_roles.append(kwargs["actor"].role)
        assert kwargs["actor"].id == SCHEDULED_EVOLUTION_PRINCIPAL_ID
        assert kwargs["actor"].token == ""
        return orig_persist(**kwargs)

    monkeypatch.setattr(evolution_runner, "_persist_evolution_proposal", spy_persist)

    sched_res = evolution_runner.execute_evolution_run(
        started[0],
        trace_source=_CountingSource(proj_a["id"]),
        llm_fn=lambda _ctx: {
            "proposals": [
                {
                    "route": "existing_document",
                    "target": "document:metrics/gmv.md",
                    "reason": "scheduled update",
                    "patch": "# GMV\n\nscheduled rule\n",
                }
            ]
        },
        now=slot,
    )
    assert sched_res["status"] == "succeeded", sched_res
    assert observed_roles == ["system"]
    with sessions()() as db:
        props = db.query(CorrectionProposal).filter_by(project_id=proj_a["id"]).all()
        assert len(props) == 1
        assert props[0].owner_id == SCHEDULED_EVOLUTION_PRINCIPAL_ID

    # Disabling scheduled evolution mid-run blocks it cleanly.
    blocked_sched = evolution_runner.run_evolution(
        proj_b["id"],
        trigger_type="scheduler",
        trace_source=_CountingSource(proj_b["id"]),
        now=slot,
    )
    assert blocked_sched["status"] == "failed"
    assert blocked_sched["stop_reason"] == "system_principal_blocked"


def test_legacy_token_table_decoupled_across_business_paths(client, monkeypatch):
    """Deleting legacy ``tokens`` mirror rows must NOT break User-backed business paths."""
    import os

    from semantica_dataagent import eval_questions, knowledge
    from semantica_dataagent.db import (
        Build,
        CorrectionProposal,
        KnowledgeGap,
        KnowledgeGeneration,
        generation_pointer,
        sessions,
    )

    c, admin, _ = client
    wh = _create_project(c, admin, "NoToken WH", "warehouse")

    km = _create_user(c, admin, "AuthorUser", projects=[])
    _bind_role(km["id"], "knowledge_maintainer")
    admin_me = c.get("/api/v1/me", headers=_h(admin)).json()

    # Rotate KM's token to verify post-rotation lookups also work cleanly from `users`.
    rotated = c.post(
        f"/api/v1/admin/users/{km['id']}/reset-token",
        headers=_h(admin),
        json={"expected_credential_version": 1},
    )
    assert rotated.status_code == 200, rotated.text
    old_km_token = km["token"]
    km_token = rotated.json()["token"]

    # Wipe the legacy `tokens` mirror table completely (raw SQL so ORM delete hook won't touch `users`).
    with sqlite3.connect(os.environ["DATAAGENT_DB_PATH"]) as conn:
        conn.execute("DELETE FROM tokens")
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM tokens").fetchone() == (0,)

    # 1. Source upload & build author lookups read `users`, not `tokens`.
    up = c.post(
        "/api/v1/source/upload",
        params={"project": wh["id"]},
        headers=_h(km_token),
        json={
            "category": "metrics",
            "files": [{"path": "rev.md", "content_base64": _b64("# Rev\n\nv1\n")}],
        },
    )
    assert up.status_code == 200, up.text
    hist = c.get(
        "/api/v1/source/history",
        params={"project": wh["id"], "path": "knowledge/metrics/rev.md"},
        headers=_h(km_token),
    )
    assert hist.status_code == 200 and hist.json()[0]["author"] == "AuthorUser"

    bld = c.post(
        "/api/v1/builds",
        params={"project": wh["id"]},
        headers=_h(km_token),
        json={"build_type": "full"},
    )
    assert bld.status_code == 202 and bld.json()["triggered_by"] == "AuthorUser"

    # 2. Corrections approve & revert read `users`.
    monkeypatch.setattr(knowledge, "read_graph", lambda _v: object())
    monkeypatch.setattr(
        knowledge,
        "execute",
        lambda _s, _q, params: [
            {
                "node": {
                    "ref": params["ref"],
                    "source_file": "knowledge/metrics/rev.md",
                    "content": "# Rev\n\nv1\n",
                    "generated": False,
                }
            }
        ],
    )
    prop = c.post(
        "/api/v1/corrections",
        params={"project": wh["id"]},
        headers=_h(km_token),
        json={
            "target": "document:knowledge/metrics/rev.md",
            "patch": "# Rev\n\nv2\n",
            "reason": "update",
        },
    )
    assert prop.status_code == 201, prop.text
    pid = prop.json()["proposal_id"]
    app_res = c.post(
        f"/api/v1/corrections/{pid}/approve",
        params={"project": wh["id"]},
        headers=_h(km_token),
    )
    assert app_res.status_code == 200, app_res.text
    assert (
        c.post(
            f"/api/v1/corrections/{pid}/revert",
            params={"project": wh["id"]},
            headers=_h(km_token),
        ).status_code
        == 200
    )

    # 3. Knowledge gap review (`project_audit.actor_name`) reads `users`.
    with sessions().begin() as db:
        db.add(
            KnowledgeGap(
                id="gap-no-tok",
                project_id=wh["id"],
                owner_id=km["id"],
                question="q",
                missing="m",
            )
        )
    gap_res = c.post(
        "/api/v1/knowledge-gaps/gap-no-tok/review",
        params={"project": wh["id"]},
        headers=_h(km_token),
        json={"status": "confirmed"},
    )
    assert (
        gap_res.status_code == 200 and gap_res.json()["reviewer_name"] == "AuthorUser"
    )

    # 4. Historical ticket CRUD reads `users` by stable user_id.
    with sessions().begin() as db:
        project_id = wh["id"]
        pointer = generation_pointer(db, project_id)
        build = Build(
            generation=pointer.generation,
            project_id=project_id,
            status="succeeded",
            started_at=datetime.now(UTC).isoformat(),
            counts="{}",
        )
        db.add(build)
        db.flush()
        db.get(KnowledgeGeneration, pointer.generation).build_id = build.id
    tkt = c.post(
        "/api/v1/historical-tickets",
        params={"project": wh["id"]},
        headers=_h(km_token),
        json={
            "title": "无旧令牌表工单",
            "caliber": "口径说明",
            "reference_sql": "SELECT id FROM shop.orders",
            "dialect": "doris",
        },
    )
    assert tkt.status_code == 201, tkt.text

    # 5. Skill admin write (`skill_api._begin_admin_write`) & skill personal identity
    # (`skill_catalog.require_personal_identity`) read `users` + role bindings!
    pkg = _skill_zip("no-token-skill", secrets=["MY_API_KEY"])
    up_skill = c.post(
        "/api/v1/skills",
        headers={**_h(admin), "Content-Type": "application/zip"},
        content=pkg,
    )
    assert up_skill.status_code == 201, up_skill.text
    en_skill = c.put(
        "/api/v1/skills/no-token-skill/enabled",
        headers=_h(admin),
        json={"enabled": True},
    )
    assert en_skill.status_code == 200, en_skill.text

    avail = c.get(
        "/api/v1/skills/available",
        params={"project": wh["id"]},
        headers=_h(km_token),
    )
    assert avail.status_code == 200, avail.text
    assert any(item["name"] == "no-token-skill" for item in avail.json())

    put_sec = c.put(
        "/api/v1/skills/no-token-skill/secrets/MY_API_KEY",
        params={"project": wh["id"]},
        headers=_h(km_token),
        json={"value": "secret-val"},
    )
    assert put_sec.status_code == 204, put_sec.text

    # Old rotated token fails personal identity verification.
    from fastapi import HTTPException

    from semantica_dataagent.auth import Requester
    from semantica_dataagent.skill_catalog import require_personal_identity

    with sessions()() as db, pytest.raises(HTTPException) as exc_info:
        require_personal_identity(
            db, Requester(id=km["id"], role="user", token=old_km_token)
        )
    assert exc_info.value.status_code == 404

    # 6. eval_questions.promote_correction_to_eval_question checks `permissions.evaluate`.
    with sessions().begin() as db:
        db.add(
            CorrectionProposal(
                id="prop-promo",
                project_id=wh["id"],
                owner_id=km["id"],
                target="document:metrics/rev.md",
                patch="p",
                original="o",
                diff="+p",
                reason="r",
                status="auto_applied",
                source="manual",
                gate_report=json.dumps(
                    {
                        "eval_candidate": {
                            "question": "营收口径统计",
                            "caliber": "按天汇总",
                            "reference_sql": "SELECT dt, SUM(amount) FROM shop.orders GROUP BY dt",
                            "dialect": "doris",
                        }
                    },
                    ensure_ascii=False,
                ),
            )
        )
    promoted = eval_questions.promote_correction_to_eval_question("prop-promo")
    assert promoted is not None
    assert promoted["answer_confirmed"] is True

    # 7. MCP telemetry lookup reads `users` (no crash/error with empty `tokens` table).
    caps = _mcp_call(c, km_token, "get_capabilities", project=wh["id"])
    assert not caps.get("isError"), caps
    assert admin_me["user_id"]
