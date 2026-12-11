"""Corrections and knowledge gaps stay inside their project."""

from __future__ import annotations

import os
import signal
import subprocess
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient


def configure(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    from semantica_dataagent.cli import initialize

    return initialize()


def upload(client, headers, project, name, content):
    import base64

    response = client.post(
        "/api/v1/source/upload",
        params={"project": project},
        headers=headers,
        json={
            "target": "knowledge/metrics",
            "files": [
                {
                    "path": name,
                    "content_base64": base64.b64encode(content.encode()).decode(),
                }
            ],
        },
    )
    assert response.status_code == 200, response.text


def project_source_a_and_b(tmp_path):
    from semantica_dataagent.project_api import create_project_record

    a = create_project_record("Correction A", "document")
    b = create_project_record("Correction B", "document")
    return a, b


def proposal_target_evidence(monkeypatch):
    from semantica_dataagent import knowledge

    def execute(_store, _query, parameters):
        project = parameters["generation"].split("_", 1)[0]
        return [
            {
                "node": {
                    "content": f"before-{project}\n",
                    "source_file": f"knowledge/metrics/{project}.md",
                }
            }
        ]

    monkeypatch.setattr(
        knowledge, "existing_refs", lambda refs, project_id=None: set(refs)
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda values: object())
    monkeypatch.setattr(knowledge, "execute", execute)


def test_approval_writes_only_the_projects_source_and_build(tmp_path, monkeypatch):
    from semantica_dataagent.app import app

    token = configure(tmp_path, monkeypatch)
    a, b = project_source_a_and_b(tmp_path)
    headers = {"Authorization": f"Bearer {token}"}
    proposal_target_evidence(monkeypatch)
    with TestClient(app, headers=headers) as client:
        for project in (a, b):
            assert (
                client.put(
                    f"/api/v1/projects/{project.id}/auto-build",
                    headers=headers,
                    json={"enabled": False},
                ).status_code
                == 200
            )
        upload(client, headers, a.id, f"{a.id}.md", f"before-{a.id}\n")
        upload(client, headers, b.id, f"{b.id}.md", f"before-{b.id}\n")
        before_b = subprocess.check_output(
            [
                "git",
                "-C",
                str(tmp_path / "projects" / b.id / "source"),
                "rev-parse",
                "HEAD",
            ],
            text=True,
        ).strip()
        created = client.post(
            "/api/v1/corrections",
            params={"project": a.id},
            json={
                "target": f"document:metrics/{a.id}.md",
                "patch": f"after-{a.id}\n",
                "reason": "fix",
            },
        )
        assert created.status_code == 201, created.text
        proposal = created.json()["proposal_id"]
        assert client.get("/api/v1/corrections").json() == []
        listed = client.get("/api/v1/corrections", params={"project": a.id}).json()
        assert [row["id"] for row in listed] == [proposal]
        assert (
            client.get(
                f"/api/v1/corrections/{proposal}", params={"project": b.id}
            ).status_code
            == 404
        )

        approved = client.post(
            f"/api/v1/corrections/{proposal}/approve", params={"project": a.id}
        )
        assert approved.status_code == 200, approved.text
        root_a = tmp_path / "projects" / a.id / "source"
        root_b = tmp_path / "projects" / b.id / "source"
        assert (
            root_a / f"knowledge/metrics/{a.id}.md"
        ).read_text() == f"after-{a.id}\n"
        assert (
            root_b / f"knowledge/metrics/{b.id}.md"
        ).read_text() == f"before-{b.id}\n"
        assert (
            subprocess.check_output(
                ["git", "-C", str(root_b), "rev-parse", "HEAD"], text=True
            ).strip()
            == before_b
        )
        builds_a = client.get("/api/v1/builds", params={"project": a.id}).json()
        builds_b = client.get("/api/v1/builds", params={"project": b.id}).json()
        assert any(row["build_type"] == "incremental" for row in builds_a), builds_a
        assert builds_b == [], builds_b


def test_only_project_or_system_admins_can_review(tmp_path, monkeypatch):
    from semantica_dataagent.app import app
    from semantica_dataagent.db import ProjectMember, sessions

    token = configure(tmp_path, monkeypatch)
    a, b = project_source_a_and_b(tmp_path)
    proposal_target_evidence(monkeypatch)
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app, headers=headers) as client:
        upload(client, headers, a.id, f"{a.id}.md", f"before-{a.id}\n")
        created = client.post(
            "/api/v1/corrections",
            params={"project": a.id},
            json={
                "target": f"document:metrics/{a.id}.md",
                "patch": f"after-{a.id}\n",
                "reason": "fix",
            },
        ).json()
        proposal = created["proposal_id"]
        member = client.post(
            "/api/v1/tokens", json={"name": "project member", "role": "user"}
        ).json()
        project_admin = client.post(
            "/api/v1/tokens", json={"name": "project reviewer", "role": "user"}
        ).json()
        other_admin = client.post(
            "/api/v1/tokens", json={"name": "other project admin", "role": "user"}
        ).json()
        from semantica_dataagent.db import ProjectRoleBinding

        reviewer_role = client.post(
            "/api/v1/admin/roles",
            json={
                "name": "Project Reviewer",
                "scope": "project",
                "delegatable": False,
                "permissions": ["project.read", "correction.review"],
            },
        ).json()
        with sessions().begin() as db:
            db.add(ProjectMember(project_id=a.id, token_id=member["id"], role="member"))
            db.add(
                ProjectRoleBinding(
                    project_id=a.id,
                    user_id=project_admin["id"],
                    role_id=reviewer_role["id"],
                )
            )
            db.add(
                ProjectRoleBinding(
                    project_id=b.id,
                    user_id=other_admin["id"],
                    role_id=reviewer_role["id"],
                )
            )
        member_headers = {"Authorization": f"Bearer {member['token']}"}
        admin_headers = {"Authorization": f"Bearer {project_admin['token']}"}
        other_headers = {"Authorization": f"Bearer {other_admin['token']}"}
        denied = client.post(
            f"/api/v1/corrections/{proposal}/approve",
            params={"project": a.id},
            headers=member_headers,
        )
        assert denied.status_code == 403, denied.text
        missing = client.post(
            f"/api/v1/corrections/{proposal}/approve",
            params={"project": a.id},
            headers=other_headers,
        )
        assert missing.status_code == 404, missing.text
        approved = client.post(
            f"/api/v1/corrections/{proposal}/approve",
            params={"project": a.id},
            headers=admin_headers,
        )
        assert approved.status_code == 200, approved.text


def test_knowledge_gaps_are_listed_per_project(tmp_path, monkeypatch):
    from semantica_dataagent.app import app
    from semantica_dataagent.db import KnowledgeGap, sessions

    token = configure(tmp_path, monkeypatch)
    a, _ = project_source_a_and_b(tmp_path)
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app, headers=headers) as client, sessions().begin() as db:
        db.add(
            KnowledgeGap(
                id="gap-a",
                project_id=a.id,
                owner_id="someone",
                question="project question",
                missing="project answer",
            )
        )
    with TestClient(app, headers=headers) as client:
        assert client.get("/api/v1/knowledge-gaps").json() == []
        rows = client.get("/api/v1/knowledge-gaps", params={"project": a.id}).json()
        assert [row["id"] for row in rows] == ["gap-a"]


def _seed_source(root, target, content):
    from semantica_dataagent.source_directory import git, relative, safe

    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "--quiet")
    path = safe(root, relative(target))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    git(root, "add", "--", target)
    git(root, "commit", "--quiet", "-m", "seed", author="seed")


@pytest.mark.parametrize("crash_at", ["precheck", "write", "add", "commit", "finalize"])
def test_interrupted_project_approval_recovers_only_that_project(
    tmp_path, monkeypatch, crash_at
):
    from semantica_dataagent import corrections, knowledge, project_context
    from semantica_dataagent.auth import Requester
    from semantica_dataagent.db import Build, CorrectionProposal, sessions

    token = configure(tmp_path, monkeypatch)
    a, b = project_source_a_and_b(tmp_path)
    root_a = tmp_path / "projects" / a.id / "source"
    root_b = tmp_path / "projects" / b.id / "source"
    _seed_source(root_a, f"knowledge/metrics/{a.id}.md", "before-a\n")
    _seed_source(root_b, f"knowledge/metrics/{b.id}.md", "before-b\n")
    before_b = subprocess.check_output(
        ["git", "-C", str(root_b), "rev-parse", "HEAD"], text=True
    ).strip()
    from semantica_dataagent.mcp_context import bind_mcp_context

    with sessions().begin() as db:
        from semantica_dataagent.auth import digest
        from semantica_dataagent.db import User

        row = db.query(User).filter_by(credential_digest=digest(token)).one()
        reviewer = Requester(id=row.id, role="admin", token=token)
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(
        knowledge,
        "execute",
        lambda *args: [
            {
                "node": {
                    "source_file": f"knowledge/metrics/{a.id}.md",
                    "content": "before-a\n",
                }
            }
        ],
    )
    proposal = "project-recovery-" + crash_at
    with bind_mcp_context(reviewer), sessions().begin() as db:
        db.add(
            CorrectionProposal(
                id=proposal,
                source_directory=str(root_a),
                expected_digest=corrections._definition_digest(
                    project_context.current_project(a.id).generation,
                    f"knowledge/metrics/{a.id}.md",
                    None,
                    "before-a\n",
                ),
                project_id=a.id,
                owner_id=reviewer.id,
                target=f"document:metrics/{a.id}.md",
                patch="after-a\n",
                original_patch="after-a\n",
                original="before-a\n",
                diff="diff",
                reason="reason",
                status="pending",
            )
        )

    pid = os.fork()
    if pid == 0:
        if crash_at == "precheck":

            def die_before_lock(_directory):
                os.kill(os.getpid(), signal.SIGKILL)

            corrections.repository = die_before_lock
        real_write = corrections._atomic_write
        real_git = corrections.git
        real_finalize = corrections._finalize

        def write_then_die(*args):
            result = real_write(*args)
            if crash_at == "write":
                os.kill(os.getpid(), signal.SIGKILL)
            return result

        def git_then_die(root, *args, **kwargs):
            result = real_git(root, *args, **kwargs)
            if args and args[0] == crash_at:
                os.kill(os.getpid(), signal.SIGKILL)
            return result

        def finalize_then_die(*args):
            real_finalize(*args)
            os.kill(os.getpid(), signal.SIGKILL)

        corrections._atomic_write = write_then_die
        corrections.git = git_then_die
        if crash_at == "finalize":
            corrections._finalize = finalize_then_die
        corrections.approve(
            proposal,
            SimpleNamespace(project_id=a.id),
            reviewer,
        )
        os._exit(2)
    _, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL

    corrections.recover_applying()
    corrections.recover_applying()

    with sessions()() as db:
        row = db.get(CorrectionProposal, proposal)
        expected = "approved" if crash_at in {"commit", "finalize"} else "pending"
        assert row.status == expected
        builds_a = db.query(Build).filter_by(project_id=a.id).all()
        builds_b = db.query(Build).filter_by(project_id=b.id).all()
        assert len(builds_a) == (1 if expected == "approved" else 0)
        assert builds_b == []
    commits_a = subprocess.check_output(
        ["git", "-C", str(root_a), "log", "--format=%s"], text=True
    )
    assert commits_a.count("Approve correction " + proposal) == (
        1 if expected == "approved" else 0
    )
    assert (
        subprocess.check_output(
            ["git", "-C", str(root_b), "rev-parse", "HEAD"], text=True
        ).strip()
        == before_b
    )
    assert (root_a / f"knowledge/metrics/{a.id}.md").read_text() == (
        "after-a\n" if expected == "approved" else "before-a\n"
    )
    assert (root_b / f"knowledge/metrics/{b.id}.md").read_text() == "before-b\n"


def test_project_all_sources_default_pending_and_expose_unified_evidence(
    tmp_path, monkeypatch
):
    from semantica_dataagent import corrections, knowledge, mcp_context, project_context
    from semantica_dataagent.app import app
    from semantica_dataagent.auth import Requester
    from semantica_dataagent.db import User, digest, sessions

    token = configure(tmp_path, monkeypatch)
    a, _ = project_source_a_and_b(tmp_path)
    headers = {"Authorization": f"Bearer {token}"}
    monkeypatch.setattr(knowledge, "existing_refs", lambda refs, project_id=None: set())
    monkeypatch.setattr(knowledge, "read_graph", lambda values: object())
    monkeypatch.setattr(knowledge, "execute", lambda *args: [])
    monkeypatch.setattr(project_context, "wake_build_queue", lambda: None)

    with sessions()() as db:
        admin_id = (
            db.query(User).filter_by(credential_digest=digest(token)).one_or_none().id
        )

    with TestClient(app, headers=headers) as client:
        # 1) Manual new document proposal via REST -> strictly pending with unified evidence
        manual_res = client.post(
            "/api/v1/corrections",
            params={"project": a.id},
            json={
                "target": "document:knowledge/guides/manual_faq.md",
                "target_kind": "document",
                "patch": "# 手工 FAQ\n\n内容。\n",
                "reason": "手工新增常见问题",
                "evidence": {"question": "如何定义净收入？"},
            },
        )
        assert manual_res.status_code == 201, manual_res.text
        m_prop = manual_res.json()
        assert m_prop["status"] == "pending"
        assert m_prop["is_new_file"] is True
        assert m_prop["evidence"]["source_type"] == "manual"
        assert m_prop["evidence"]["summary_reason"] == "手工新增常见问题"
        assert m_prop["evidence"]["trigger_evidence"]["question"] == "如何定义净收入？"

        # 2) Evolution & Discovery proposals strictly enter pending with unified evidence
        with mcp_context.bind_mcp_context(
            Requester(id=admin_id, role="admin", token=token, project_id=a.id),
            project_id=a.id,
        ):
            with corrections.trusted_evolution_source():
                evo_prop = corrections.propose_in_project(
                    a.id,
                    "document:knowledge/evolution/trace_rule.md",
                    "# Trace 演化规则\n\n说明。\n",
                    "从对话回溯中归纳的新规则",
                    source="evolution",
                    target_kind="document",
                    extra_gate_report={
                        "provenance": {"evolution_run_id": "run-1", "trace_ids": ["t1"]}
                    },
                )
            with corrections.trusted_discovery_source():
                disc_prop = corrections.propose_in_project(
                    a.id,
                    "document:knowledge/discovery/sql_pattern.md",
                    "# 高频 SQL 模式\n\n说明。\n",
                    "历史查询高频模式归纳",
                    source="discovery",
                    target_kind="document",
                    extra_gate_report={
                        "discovery_evidence": {
                            "run_id": "disc-1",
                            "query_history_frequency": 9,
                        }
                    },
                )

        assert evo_prop["status"] == "pending"
        assert evo_prop["evidence"]["source_type"] == "evolution"
        assert evo_prop["evidence"]["trigger_evidence"]["evolution_run_id"] == "run-1"
        assert disc_prop["status"] == "pending"
        assert disc_prop["evidence"]["source_type"] == "discovery"
        assert disc_prop["evidence"]["trigger_evidence"]["query_history_frequency"] == 9

        # List & Get endpoints preserve unified evidence & is_new_file
        listed = client.get("/api/v1/corrections", params={"project": a.id}).json()
        by_id = {item["id"]: item for item in listed}
        for pid in (m_prop["id"], evo_prop["id"], disc_prop["id"]):
            assert by_id[pid]["status"] == "pending"
            assert by_id[pid]["is_new_file"] is True
            assert by_id[pid]["evidence"]["source_type"] in {
                "manual",
                "evolution",
                "discovery",
            }


@pytest.mark.parametrize("second_attribute", ["description", "synonyms"])
def test_approval_compares_only_the_written_concept_attributes(
    tmp_path, monkeypatch, second_attribute
):
    from semantica_dataagent.app import app

    token = configure(tmp_path, monkeypatch)
    from semantica_dataagent.project_api import create_project_record

    project = create_project_record("Orders", "warehouse")
    params = {"project": project.id}
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        ids = []
        for attribute, value in [
            ("description", "首先批准的定义"),
            (
                second_attribute,
                "后到的定义" if second_attribute == "description" else ["订单量"],
            ),
        ]:
            response = client.post(
                "/api/v1/corrections",
                params=params,
                json={
                    "target": "concept:orders",
                    "reason": "核对订单口径",
                    "structured_patch": {"concepts": {"orders": {attribute: value}}},
                },
            )
            assert response.status_code == 201, response.text
            ids.append(response.json()["proposal_id"])
        first, second = [
            client.post(f"/api/v1/corrections/{pid}/approve", params=params)
            for pid in ids
        ]
        assert first.json()["status"] == "approved", first.text
        expected = "needs_review" if second_attribute == "description" else "approved"
        assert second.json()["status"] == expected, second.text
        stored = client.get(f"/api/v1/corrections/{ids[1]}", params=params)
        assert stored.json()["status"] == expected


def test_append_evidence_preserves_the_list_while_replacement_clears_it(
    tmp_path, monkeypatch
):
    from semantica_dataagent.app import app
    from semantica_dataagent.project_api import create_project_record
    from semantica_dataagent.semantic_overrides import load_overrides_file

    token = configure(tmp_path, monkeypatch)
    project = create_project_record("Evidence Orders", "warehouse")
    root = tmp_path / "projects" / project.id / "source"
    params = {"project": project.id}
    first = {"attribute": "description", "doc_ref": "document:metrics/first.md"}
    second = {"attribute": "description", "doc_ref": "document:metrics/second.md"}
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:

        def submit(rows, **operations):
            response = client.post(
                "/api/v1/corrections",
                params=params,
                json={
                    "target": "concept:orders",
                    "reason": "核对来源",
                    "structured_patch": {"concepts": {"orders": {"evidence": rows}}},
                    **operations,
                },
            )
            assert response.status_code == 201, response.text
            return response.json()["id"]

        def approve(proposal_id):
            response = client.post(
                f"/api/v1/corrections/{proposal_id}/approve", params=params
            )
            assert response.status_code == 200, response.text
            return response.json()["status"]

        assert approve(submit([first])) == "approved"
        replace = submit([])
        assert approve(submit([second], append_evidence=True)) == "approved"
        assert load_overrides_file(root)[0]["concepts"]["orders"]["evidence"] == [
            first,
            second,
        ]
        assert approve(replace) == "needs_review"
        assert approve(submit([])) == "approved"
        assert load_overrides_file(root)[0]["concepts"]["orders"]["evidence"] == []


def _disable_auto_build(client, headers, project_id):
    response = client.put(
        f"/api/v1/projects/{project_id}/auto-build",
        headers=headers,
        json={"enabled": False},
    )
    assert response.status_code == 200, response.text


def _submit_concept(client, headers, project_id, slug, description):
    response = client.post(
        "/api/v1/corrections",
        params={"project": project_id},
        json={
            "target": f"concept:{slug}",
            "reason": "项目隔离核对",
            "structured_patch": {"concepts": {slug: {"description": description}}},
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _approve(client, headers, project_id, proposal_id):
    return client.post(
        f"/api/v1/corrections/{proposal_id}/approve",
        params={"project": project_id},
        headers=headers,
    )


def test_same_slug_and_document_path_stay_isolated_between_projects(
    tmp_path, monkeypatch
):
    from semantica_dataagent.app import app
    from semantica_dataagent.discovery_plans import ensure_plan
    from semantica_dataagent.project_api import create_project_record
    from semantica_dataagent.semantic_overrides import load_overrides_file

    token = configure(tmp_path, monkeypatch)
    a = create_project_record("Isolation A", "warehouse")
    b = create_project_record("Isolation B", "warehouse")
    headers = {"Authorization": f"Bearer {token}"}
    doc_ref = "document:metrics/orders.md"
    with TestClient(app, headers=headers) as client:
        for project in (a, b):
            _disable_auto_build(client, headers, project.id)
        proposal_a = _submit_concept(client, headers, a.id, "orders", "甲项目订单口径")
        proposal_b = _submit_concept(client, headers, b.id, "orders", "乙项目订单口径")
        assert (
            client.get(
                f"/api/v1/corrections/{proposal_a}", params={"project": b.id}
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/api/v1/corrections/{proposal_b}", params={"project": a.id}
            ).status_code
            == 404
        )

        plan_a = ensure_plan(a.id, "default", "issue-637", doc_ref)
        plan_b = ensure_plan(b.id, "default", "issue-637", doc_ref)
        assert (
            client.get(
                f"/api/v1/discovery/plans/{plan_a}", params={"project": b.id}
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/api/v1/discovery/plans/{plan_b}", params={"project": a.id}
            ).status_code
            == 404
        )

        approved = _approve(client, headers, a.id, proposal_a)
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "approved"
        root_a = tmp_path / "projects" / a.id / "source"
        root_b = tmp_path / "projects" / b.id / "source"
        assert (
            load_overrides_file(root_a)[0]["concepts"]["orders"]["description"]
            == "甲项目订单口径"
        )
        assert load_overrides_file(root_b)[0]["concepts"] == {}
        still_pending = client.get(
            f"/api/v1/corrections/{proposal_b}", params={"project": b.id}
        )
        assert still_pending.json()["status"] == "pending"


def test_batch_approval_classifies_stale_targets_instead_of_silently_passing(
    tmp_path, monkeypatch
):
    from semantica_dataagent import corrections, discovery_plans, project_context
    from semantica_dataagent.app import app
    from semantica_dataagent.auth import Requester, digest
    from semantica_dataagent.db import User, sessions
    from semantica_dataagent.mcp_context import bind_mcp_context
    from semantica_dataagent.project_api import create_project_record
    from semantica_dataagent.semantic_overrides import load_overrides_file

    token = configure(tmp_path, monkeypatch)
    project = create_project_record("Batch Isolation", "warehouse")
    headers = {"Authorization": f"Bearer {token}"}
    doc_ref = "document:metrics/orders.md"
    scope = project_context.current_project(project.id)
    plan = discovery_plans.ensure_plan(
        project.id, scope.generation, "issue-637-batch", doc_ref
    )
    with sessions()() as db:
        user = db.query(User).filter_by(credential_digest=digest(token)).one()
        actor = Requester(id=user.id, role="admin", token=token)
    with bind_mcp_context(actor), corrections.trusted_discovery_source():
        stale = corrections.propose_in_project(
            project.id,
            "concept:orders",
            reason="计划内订单口径",
            source="discovery",
            plan_id=plan,
            structured_patch={
                "concepts": {"orders": {"description": "计划内订单口径"}}
            },
        )["proposal_id"]
        fresh = corrections.propose_in_project(
            project.id,
            "concept:eligible",
            reason="计划内有效口径",
            source="discovery",
            plan_id=plan,
            structured_patch={
                "concepts": {"eligible": {"description": "计划内有效口径"}}
            },
        )["proposal_id"]

    with TestClient(app, headers=headers) as client:
        _disable_auto_build(client, headers, project.id)
        outside = _submit_concept(client, headers, project.id, "orders", "计划外口径")
        assert _approve(client, headers, project.id, outside).json()["status"] == (
            "approved"
        )
        result = client.post(
            f"/api/v1/discovery/plans/{plan}/approve", params={"project": project.id}
        )
        assert result.status_code == 200, result.text
        body = result.json()
        assert body["approved_ids"] == [fresh], body
        assert body["needs_review_ids"] == [stale], body
        assert set(body["errors"]) == {stale}, body
        assert body["errors"][stale]["status_code"] == 409, body
        assert body["plan"]["counts"]["needs_review"] == 1, body
        assert _approve(client, headers, project.id, stale).status_code == 409
        root = tmp_path / "projects" / project.id / "source"
        assert (
            load_overrides_file(root)[0]["concepts"]["eligible"]["description"]
            == "计划内有效口径"
        )


def test_revoked_reviewer_cannot_replay_or_approve_again(tmp_path, monkeypatch):
    from semantica_dataagent.app import app
    from semantica_dataagent.db import ProjectRoleBinding, sessions
    from semantica_dataagent.project_api import create_project_record

    token = configure(tmp_path, monkeypatch)
    project = create_project_record("Revoked Reviewer", "warehouse")
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app, headers=headers) as client:
        _disable_auto_build(client, headers, project.id)
        first = _submit_concept(client, headers, project.id, "orders", "被撤销后重放")
        second = _submit_concept(client, headers, project.id, "refund", "撤权后新提案")
        reviewer = client.post(
            "/api/v1/tokens", json={"name": "Replay reviewer", "role": "user"}
        ).json()
        role = client.post(
            "/api/v1/admin/roles",
            json={
                "name": "Replay project reviewer",
                "scope": "project",
                "delegatable": False,
                "permissions": ["project.read", "correction.review"],
            },
        ).json()
        with sessions().begin() as db:
            db.add(
                ProjectRoleBinding(
                    project_id=project.id,
                    user_id=reviewer["id"],
                    role_id=role["id"],
                )
            )
        reviewer_headers = {"Authorization": f"Bearer {reviewer['token']}"}
        payload = {
            "patch": "version: 1\nconcepts:\n  orders: {description: 被撤销后重放}\n"
        }
        approved = _approve_with_body(
            client, reviewer_headers, project.id, first, payload
        )
        assert approved.json()["status"] == "approved", approved.text
        with sessions().begin() as db:
            db.query(ProjectRoleBinding).filter_by(
                project_id=project.id,
                user_id=reviewer["id"],
                role_id=role["id"],
            ).delete()
        replay = _approve_with_body(
            client, reviewer_headers, project.id, first, payload
        )
        assert replay.status_code in {403, 404}, replay.text
        fresh = _approve(client, reviewer_headers, project.id, second)
        assert fresh.status_code in {403, 404}, fresh.text

        # Bypass the route dependency to prove the approval path itself
        # re-checks the current reviewer permission under the write lock.
        from fastapi import HTTPException
        from semantica_dataagent import corrections
        from semantica_dataagent.auth import Requester

        requester = Requester(reviewer["id"], "user", reviewer["token"])
        try:
            corrections._approve_proposal(second, project.id, requester, None)
        except HTTPException as exc:
            assert exc.status_code in {403, 404}, exc.detail
        else:
            raise AssertionError("revoked reviewer approved without the route guard")


def _approve_with_body(client, headers, project_id, proposal_id, body):
    return client.post(
        f"/api/v1/corrections/{proposal_id}/approve",
        params={"project": project_id},
        headers=headers,
        json=body,
    )


def test_stale_generation_plan_and_approval_are_rejected(tmp_path, monkeypatch):
    from semantica_dataagent import project_context
    from semantica_dataagent.app import app
    from semantica_dataagent.db import (
        GenerationPointer,
        KnowledgeGeneration,
        sessions,
    )
    from semantica_dataagent.discovery_plans import ensure_plan
    from semantica_dataagent.project_api import create_project_record

    token = configure(tmp_path, monkeypatch)
    project = create_project_record("Generation Isolation", "warehouse")
    headers = {"Authorization": f"Bearer {token}"}
    doc_ref = "document:metrics/orders.md"
    generation = project_context.current_project(project.id).generation
    with TestClient(app, headers=headers) as client:
        _disable_auto_build(client, headers, project.id)
        proposal = _submit_concept(client, headers, project.id, "orders", "旧代口径")
        plan = ensure_plan(project.id, generation, "issue-637-generation", doc_ref)
        with sessions().begin() as db:
            db.add(
                KnowledgeGeneration(
                    name="expired_generation",
                    project_id=project.id,
                    created_at="2026-01-01T00:00:00Z",
                )
            )
        expired = client.get(
            "/api/v1/coverage",
            params={"project": project.id, "generation": "expired_generation"},
        )
        assert expired.status_code == 404, expired.text

        with sessions().begin() as db:
            pointer = db.query(GenerationPointer).filter_by(project_id=project.id).one()
            pointer.generation = "gen_new"
        assert (
            client.get(
                f"/api/v1/discovery/plans/{plan}", params={"project": project.id}
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/discovery/plans/{plan}/approve",
                params={"project": project.id},
            ).status_code
            == 404
        )
        stale = _approve(client, headers, project.id, proposal)
        assert stale.status_code == 200, stale.text
        body = stale.json()
        assert body["status"] == "needs_review", body
        assert body["gate_report"]["approval_conflict"], body


def test_normal_approval_during_extraction_keeps_shared_base(tmp_path, monkeypatch):
    """#962 D4: extraction and approval share "published generation + overrides".

    A normal approval that lands while a document extraction session is still
    open only rewrites the attributes it touches.  A pending extraction proposal
    for another attribute of the same concept must still apply instead of being
    flushed to needs_review by an approval-basis mismatch.
    """
    from semantica_dataagent.app import app
    from semantica_dataagent.project_api import create_project_record

    token = configure(tmp_path, monkeypatch)
    project = create_project_record("Extraction Baseline", "warehouse")
    params = {"project": project.id}
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(app, headers=headers) as client:
        _disable_auto_build(client, headers, project.id)

        def submit(attributes):
            response = client.post(
                "/api/v1/corrections",
                params=params,
                json={
                    "target": "concept:orders",
                    "reason": "抽取期间同键审批",
                    "structured_patch": {"concepts": {"orders": attributes}},
                },
            )
            assert response.status_code == 201, response.text
            return response.json()["id"]

        extraction = submit(
            {"description": "抽取产出的订单口径描述，覆盖全部订单记录。"}
        )
        concurrent = submit({"synonyms": ["订单量", "单量"]})

        approved_concurrent = _approve(client, headers, project.id, concurrent)
        assert approved_concurrent.status_code == 200, approved_concurrent.text
        assert approved_concurrent.json()["status"] == "approved"

        approved_extraction = _approve(client, headers, project.id, extraction)
        assert approved_extraction.status_code == 200, approved_extraction.text
        body = approved_extraction.json()
        assert body["status"] == "approved", body
        assert not body["gate_report"].get("approval_conflict"), body
