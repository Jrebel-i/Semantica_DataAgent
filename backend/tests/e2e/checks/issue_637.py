"""Approval races against the live REST service, SQLite, and Git."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from semantica_dataagent import corrections, discovery_plans, project_context
from semantica_dataagent.auth import Requester
from semantica_dataagent.db import ProjectRoleBinding, sessions
from semantica_dataagent.mcp_context import bind_mcp_context


def exercise_approvals(rest, token):
    """Use independent authenticated requests and durable proposal/source state."""
    from semantica_dataagent.project_api import create_project_record
    from semantica_dataagent.semantic_overrides import load_overrides_file

    owner = rest.get("/api/v1/me")
    owner.raise_for_status()
    actor = Requester(owner.json()["user_id"], "admin", token)
    a = create_project_record("Issue 637 A", "warehouse").id
    b = create_project_record("Issue 637 B", "warehouse").id
    a_scope = project_context.current_project(a)
    b_scope = project_context.current_project(b)
    doc_ref = "document:metrics/orders.md"

    def submit(project, description, slug="orders"):
        response = rest.post(
            "/api/v1/corrections",
            params={"project": project},
            json={
                "target": f"concept:{slug}",
                "reason": "核对订单口径",
                "structured_patch": {"concepts": {slug: {"description": description}}},
            },
        )
        response.raise_for_status()
        return response.json()["id"]

    def approve(project, proposal_id, **kwargs):
        return rest.post(
            f"/api/v1/corrections/{proposal_id}/approve",
            params={"project": project},
            **kwargs,
        )

    first = submit(a, "甲口径一")
    second = submit(a, "甲口径二")
    other = submit(b, "乙口径")
    assert approve(b, first).status_code == 404
    assert (
        rest.get(f"/api/v1/corrections/{other}", params={"project": a}).status_code
        == 404
    )

    barrier = Barrier(2)

    def race(proposal_id):
        barrier.wait(timeout=10)
        response = approve(a, proposal_id)
        response.raise_for_status()
        return response.json()

    with ThreadPoolExecutor(max_workers=2) as workers:
        responses = list(workers.map(race, [first, second]))
    by_status = {row["status"]: row for row in responses}
    assert set(by_status) == {"approved", "needs_review"}, responses
    winner = by_status["approved"]
    assert winner["commit_sha"] and by_status["needs_review"]["commit_sha"] is None
    a_root = Path(a_scope.source_directory_value)
    b_root = Path(b_scope.source_directory_value)
    assert (
        load_overrides_file(a_root)[0]["concepts"]["orders"]
        == winner["structured_patch"]["concepts"]["orders"]
    )
    assert load_overrides_file(b_root)[0]["concepts"] == {}
    assert approve(b, other).json()["status"] == "approved"
    assert (
        load_overrides_file(b_root)[0]["concepts"]["orders"]["description"] == "乙口径"
    )

    plan = discovery_plans.ensure_plan(a, a_scope.generation, "issue-637", doc_ref)
    other_plan = discovery_plans.ensure_plan(
        b, b_scope.generation, "issue-637", doc_ref
    )
    plan_url = f"/api/v1/discovery/plans/{plan}"
    assert rest.get(plan_url, params={"project": b}).status_code == 404
    assert (
        rest.get(
            f"/api/v1/discovery/plans/{other_plan}", params={"project": b}
        ).status_code
        == 200
    )

    with bind_mcp_context(actor), corrections.trusted_discovery_source():
        children = {}
        for slug, description in (
            ("orders", "对账订单"),
            ("eligible", "有效待批准项"),
            ("reviewed", "逐项批准"),
        ):
            child = corrections.propose_in_project(
                a,
                f"concept:{slug}",
                reason="对账计划",
                source="discovery",
                plan_id=plan,
                structured_patch={"concepts": {slug: {"description": description}}},
            )
            children[slug] = child["proposal_id"]
    assert approve(a, children["reviewed"]).json()["status"] == "approved"
    assert approve(a, submit(a, "计划以外的新定义")).json()["status"] == "approved"
    result = rest.post(plan_url + "/approve", params={"project": a})
    result.raise_for_status()
    batch = result.json()
    assert batch["approved_ids"] == [children["eligible"]], batch
    assert batch["needs_review_ids"] == [children["orders"]], batch
    assert set(batch["errors"]) == {children["orders"]}, batch
    assert batch["plan"]["counts"] == {"needs_review": 1, "approved": 2}, batch
    assert approve(a, children["orders"]).status_code == 409

    user = rest.post(
        "/api/v1/tokens", json={"name": "Issue 637 reviewer", "role": "user"}
    )
    user.raise_for_status()
    role = rest.post(
        "/api/v1/admin/roles",
        json={
            "name": "Issue 637 project reviewer",
            "scope": "project",
            "delegatable": False,
            "permissions": ["project.read", "correction.review"],
        },
    )
    role.raise_for_status()
    user_id = user.json()["id"]
    role_id = role.json()["id"]
    with sessions().begin() as db:
        db.add(ProjectRoleBinding(project_id=a, user_id=user_id, role_id=role_id))
    headers = {"Authorization": f"Bearer {user.json()['token']}"}
    payload = {"patch": "version: 1\nconcepts:\n  replay: {description: 重放口径}\n"}
    proposal_id = submit(a, "重放口径", "replay")
    assert (
        approve(a, proposal_id, headers=headers, json=payload).json()["status"]
        == "approved"
    )
    with sessions().begin() as db:
        db.query(ProjectRoleBinding).filter_by(
            project_id=a, user_id=user_id, role_id=role_id
        ).delete()
    denied = approve(a, proposal_id, headers=headers, json=payload)
    assert denied.status_code in {403, 404}, denied.text
    return {
        "race": sorted(by_status),
        "batch": batch["plan"]["counts"],
        "replay": denied.status_code,
    }


def check_approval_isolation(ctx):
    server = ctx.runtime.server
    assert server is not None
    env = dict(
        entry.split(b"=", 1)
        for entry in Path(f"/proc/{server.pid}/environ").read_bytes().split(b"\0")
        if b"=" in entry
    )
    with patch.dict(
        os.environ,
        {
            "DATAAGENT_DB_PATH": str(ctx.runtime.db_path),
            "DATAAGENT_ENCRYPTION_KEY": os.fsdecode(env[b"DATAAGENT_ENCRYPTION_KEY"]),
        },
    ):
        return exercise_approvals(ctx.rest, ctx.token)


def test_issue_637_real_sqlite_and_git(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "db"))
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    token = initialize()
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        exercise_approvals(client, token)
