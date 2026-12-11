"""Structured semantic rollback and revert journal recovery."""

from __future__ import annotations

import json
import os
import signal

import pytest
from fastapi.testclient import TestClient
from test_approval_tiering import configure, set_project_switch
from test_clarification import _requester, bound

from semantica_dataagent import (
    corrections,
    knowledge,
    project_context,
    proposal_suppression,
)
from semantica_dataagent.app import app
from semantica_dataagent.db import CorrectionProposal, sessions
from semantica_dataagent.semantic_overrides import load_overrides_file
from semantica_dataagent.source_directory import git

SAME_EVIDENCE = {
    "query_history_frequency": 10,
    "distinct_callers": 2,
    "sql_clusters": [
        {
            "fingerprint": "refund-template",
            "tables": ["shop.refunds"],
            "execution_count": 10,
            "distinct_callers": 2,
        }
    ],
}


@pytest.fixture
def rollback_env(tmp_path, monkeypatch):
    token = configure(tmp_path, monkeypatch)
    root = tmp_path / "source"
    set_project_switch(project_context.SOURCE_DIRECTORY_KEY, str(root))
    monkeypatch.setattr(
        knowledge,
        "describe",
        lambda **kw: [
            {
                "database": "shop",
                "name": "refunds",
                "fields": [{"name": "amount"}, {"name": "order_id"}],
            }
        ],
    )
    requester = _requester(token="semantic-rollback")
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        yield root, requester, client


def propose_concept(
    requester,
    slug: str,
    *,
    entry: dict | None = None,
    evidence: dict | None = None,
) -> dict:
    with bound(requester):
        return corrections.propose_in_project(
            "default",
            f"concept:{slug}",
            reason=f"新增概念 {slug}",
            structured_patch={
                "version": 1,
                "concepts": {slug: entry if entry is not None else {"name": slug}},
            },
            evidence=evidence,
        )


def revert(client: TestClient, proposal_id: str):
    return client.post(f"/api/v1/corrections/{proposal_id}/revert")


def test_auto_applied_concept_is_structurally_reverted_and_suppressed(rollback_env):
    root, requester, client = rollback_env
    created = propose_concept(
        requester,
        "completed_refund",
        entry={"name": "已完成退款", "synonyms": ["退款完成"]},
        evidence=SAME_EVIDENCE,
    )
    assert created["status"] == "auto_applied"
    original_commit = created["commit_sha"]
    doc, _ = load_overrides_file(root)
    assert "completed_refund" in doc["concepts"]

    response = revert(client, created["id"])
    assert response.status_code == 200, response.text
    reverted = response.json()
    assert reverted["status"] == "reverted"
    assert reverted["auto_applied"] is False
    assert reverted["revert_commit_sha"]
    assert reverted["revert_commit_sha"] != original_commit
    doc, _ = load_overrides_file(root)
    assert "completed_refund" not in doc["concepts"]
    assert not (root / "overrides" / "semantic_overrides.yaml").exists()
    assert (
        f"This reverts commit {original_commit}."
        in git(
            root, "show", "-s", "--format=%B", reverted["revert_commit_sha"]
        ).decode()
    )

    with sessions()() as db:
        row = db.get(CorrectionProposal, created["id"])
        gate = json.loads(row.gate_report)
        marker = gate["proposal_suppression"]
        assert marker["proposal_id"] == created["id"]
        assert marker["mode"] == "structured"
        assert marker["status"] == "reverted"
        assert proposal_suppression.blocks_retry(
            row,
            SAME_EVIDENCE,
            structured_patch={
                "version": 1,
                "concepts": {"completed_refund": {"name": "已完成退款"}},
            },
        )


def test_revert_document_contributions_removes_only_that_document(rollback_env):
    root, requester, client = rollback_env
    doc_a = "document:docs/orders.md"
    doc_b = "document:docs/payments.md"
    created = propose_concept(
        requester,
        "orders_only",
        entry={
            "name": "订单数",
            "evidence": [{"attribute": "name", "doc_ref": doc_a}],
        },
        evidence=SAME_EVIDENCE,
    )
    assert (
        client.post(f"/api/v1/corrections/{created['id']}/approve").status_code == 200
    )
    created = propose_concept(
        requester,
        "shared",
        entry={
            "name": "共享口径",
            "evidence": [
                {"attribute": "name", "doc_ref": doc_a},
                {"attribute": "name", "doc_ref": doc_b},
            ],
        },
        evidence=SAME_EVIDENCE,
    )
    assert (
        client.post(f"/api/v1/corrections/{created['id']}/approve").status_code == 200
    )
    created = propose_concept(
        requester,
        "payments_only",
        entry={
            "name": "支付数",
            "evidence": [{"attribute": "name", "doc_ref": doc_b}],
        },
        evidence=SAME_EVIDENCE,
    )
    assert (
        client.post(f"/api/v1/corrections/{created['id']}/approve").status_code == 200
    )

    response = client.post(
        f"/api/v1/projects/default/documents/{doc_a}/revert-contributions"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["reverted"] == [{"section": "concepts", "key": "orders_only"}]
    assert body["skipped"] == [
        {
            "section": "concepts",
            "key": "shared",
            "reason": "modified_by_other_document",
            "references": [doc_b],
        }
    ]
    assert body["commit_sha"]
    document, _ = load_overrides_file(root)
    assert "orders_only" not in document["concepts"]
    assert "shared" in document["concepts"]
    assert "payments_only" in document["concepts"]


def test_revert_document_contributions_requires_review_permission(rollback_env):
    _, _, client = rollback_env
    import secrets

    from semantica_dataagent.db import ProjectMember, User, digest, sessions

    token = secrets.token_urlsafe(24)
    with sessions().begin() as db:
        member = User(
            credential_digest=digest(token), name="document-revert-reader", role="user"
        )
        db.add(member)
        db.flush()
        db.add(ProjectMember(project_id="default", token_id=member.id, role="member"))
    response = client.post(
        "/api/v1/projects/default/documents/document:docs/orders.md/revert-contributions",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 403, response.text


def test_same_key_changed_later_returns_conflict(rollback_env):
    root, requester, client = rollback_env
    first = propose_concept(requester, "completed_refund", entry={"name": "已完成退款"})
    assert first["status"] == "auto_applied"
    second = propose_concept(
        requester, "completed_refund", entry={"name": "退款已到账"}
    )
    assert second["status"] == "pending"
    approved = client.post(f"/api/v1/corrections/{second['id']}/approve")
    assert approved.status_code == 200, approved.text

    response = revert(client, first["id"])
    assert response.status_code == 409, response.text
    assert "completed_refund" in response.json()["detail"]
    assert "管理员手工处理" in response.json()["detail"]
    doc, _ = load_overrides_file(root)
    assert doc["concepts"]["completed_refund"]["name"] == "退款已到账"
    with sessions()() as db:
        assert db.get(CorrectionProposal, first["id"]).status == "auto_applied"


def test_adjacent_key_edit_is_preserved(rollback_env):
    root, requester, client = rollback_env
    first = propose_concept(requester, "refund_added", entry={"name": "新增退款"})
    assert first["status"] == "auto_applied"
    set_project_switch(project_context.ONTOLOGY_AUTO_APPLY_ENABLED_KEY, "false")
    second = propose_concept(requester, "refund_manual", entry={"name": "人工退款"})
    assert second["status"] == "pending"
    approved = client.post(f"/api/v1/corrections/{second['id']}/approve")
    assert approved.status_code == 200, approved.text

    response = revert(client, first["id"])
    assert response.status_code == 200, response.text
    doc, _ = load_overrides_file(root)
    assert "refund_added" not in doc["concepts"]
    assert doc["concepts"]["refund_manual"]["name"] == "人工退款"
    assert git(root, "status", "--porcelain").decode().strip() == ""


def test_concept_referenced_by_effective_metric_cannot_be_deleted(
    rollback_env, monkeypatch
):
    root, requester, client = rollback_env
    created = propose_concept(requester, "refund_linked", entry={"name": "退款关联"})
    assert created["status"] == "auto_applied"

    def execute(_store, query, params):
        if "SDAMetricDefinition" in query:
            assert params["refs"] == ["concept:refund_linked"]
            return [{"ref": "metric:daily_refund"}]
        return []

    monkeypatch.setattr(knowledge, "execute", execute)
    blocked = revert(client, created["id"])
    assert blocked.status_code == 409, blocked.text
    assert "metric:daily_refund" in blocked.json()["detail"]
    assert "refund_linked" in load_overrides_file(root)[0]["concepts"]

    monkeypatch.setattr(knowledge, "execute", lambda *args: [])
    retried = revert(client, created["id"])
    assert retried.status_code == 200, retried.text
    assert "refund_linked" not in load_overrides_file(root)[0]["concepts"]


def test_unreadable_graph_refuses_concept_deletion(rollback_env, monkeypatch):
    root, requester, client = rollback_env
    created = propose_concept(
        requester, "unreadable_refund", entry={"name": "未知引用"}
    )
    assert created["status"] == "auto_applied"

    def unavailable(*_args, **_kwargs):
        raise knowledge.StorageUnavailable("graph down")

    monkeypatch.setattr(knowledge, "execute", unavailable)
    blocked = revert(client, created["id"])
    assert blocked.status_code == 409, blocked.text
    assert "无法读取" in blocked.json()["detail"]
    assert "unreadable_refund" in load_overrides_file(root)[0]["concepts"]
    with sessions()() as db:
        assert db.get(CorrectionProposal, created["id"]).status == "auto_applied"


def test_structured_revert_recovers_after_commit_before_finalize(tmp_path, monkeypatch):
    configure(tmp_path, monkeypatch)
    root = tmp_path / "source"
    set_project_switch(project_context.SOURCE_DIRECTORY_KEY, str(root))
    monkeypatch.setattr(
        knowledge,
        "describe",
        lambda **kw: [
            {
                "database": "shop",
                "name": "refunds",
                "fields": [{"name": "amount"}, {"name": "order_id"}],
            }
        ],
    )
    requester = _requester(token="semantic-rollback-crash")
    created = propose_concept(requester, "crash_refund", entry={"name": "宕机退款"})
    assert created["status"] == "auto_applied"

    pid = os.fork()
    if pid == 0:

        def kill_before_finalize(*_args, **_kwargs):
            os.kill(os.getpid(), signal.SIGKILL)

        corrections._finalize_revert = kill_before_finalize
        scope = project_context.current_project("default")
        corrections.revert(created["id"], scope=scope, requester=requester)
        os._exit(2)

    _, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    with sessions()() as db:
        assert db.get(CorrectionProposal, created["id"]).status == "reverting"
    assert (root / ".git" / f"dataagent-revert-{created['id']}.json").is_file()

    corrections.recover_reverting()
    corrections.recover_reverting()
    with sessions()() as db:
        row = db.get(CorrectionProposal, created["id"])
        assert row.status == "reverted"
        assert row.auto_applied is False
        assert row.revert_commit_sha
        assert (
            json.loads(row.gate_report)["proposal_suppression"]["mode"] == "structured"
        )
    assert "crash_refund" not in load_overrides_file(root)[0]["concepts"]
    assert not (root / "overrides" / "semantic_overrides.yaml").exists()
    assert not (root / ".git" / f"dataagent-revert-{created['id']}.json").exists()
    revert_commits = (
        git(
            root,
            "log",
            "--format=%H",
            "--fixed-strings",
            "--grep",
            f"This reverts commit {created['commit_sha']}.",
        )
        .decode()
        .splitlines()
    )
    assert len(revert_commits) == 1


def test_non_structured_document_still_uses_git_revert(rollback_env):
    root, _, client = rollback_env
    response = client.post(
        "/api/v1/corrections",
        json={
            "target": "document:knowledge/rules/refund.md",
            "target_kind": "document",
            "patch": "# 退款口径\n\n仅统计已完成退款。\n",
            "reason": "补充退款口径",
        },
    )
    assert response.status_code == 201, response.text
    proposal = response.json()
    approved = client.post(f"/api/v1/corrections/{proposal['id']}/approve")
    assert approved.status_code == 200, approved.text
    assert (root / "knowledge" / "rules" / "refund.md").is_file()

    reverted = revert(client, proposal["id"])
    assert reverted.status_code == 200, reverted.text
    assert reverted.json()["status"] == "reverted"
    assert not (root / "knowledge" / "rules" / "refund.md").exists()
    assert git(root, "log", "-1", "--format=%s").decode().startswith('Revert "')


def test_suppression_marker_preserves_unparseable_gate_report(rollback_env):
    _, requester, _ = rollback_env
    with sessions().begin() as db:
        row = CorrectionProposal(
            owner_id=requester.id,
            target="concept:damaged",
            target_kind="override",
            patch="",
            original="",
            diff="",
            reason="测试损坏 gate_report",
            status="reverted",
            gate_report="{",
        )
        db.add(row)
        db.flush()
        proposal_suppression.write_revert_entry(db, row.id, mode="structured")
        gate = json.loads(row.gate_report)
        assert gate["_unparsed_gate_report"] == "{"
        assert gate["proposal_suppression"]["mode"] == "structured"


def test_reverse_dependencies_record_manual_rollback(rollback_env, monkeypatch):
    _, requester, client = rollback_env
    created = propose_concept(requester, "refund_dependent", entry={"name": "退款约束"})
    monkeypatch.setattr(
        knowledge, "execute", lambda *args: [{"ref": "metric:refund_amount"}]
    )
    blocked = revert(client, created["id"])
    assert blocked.status_code == 409
    with sessions()() as db:
        row = db.get(CorrectionProposal, created["id"])
        assert row.status == "auto_applied"
        assert json.loads(row.gate_report)["rollback_review"] == {
            "action": "needs_review",
            "reason": "reverse_dependencies",
            "dependencies": ["metric:refund_amount"],
        }
