"""Approval routing at the proposal boundary and persisted batch publication."""

import hashlib
import json
import os
import signal
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_auto_build import configure
from test_clarification import _requester, bound

from semantica_dataagent import auto_build, corrections, knowledge, project_context
from semantica_dataagent.build_queue import recover_interrupted_builds
from semantica_dataagent.cli import _migration_config
from semantica_dataagent.db import (
    Build,
    CorrectionBatchBuild,
    CorrectionProposal,
    GenerationPointer,
    KnowledgeGap,
    KnowledgeGeneration,
    Project,
    ProjectPendingBuild,
    ProjectSetting,
    Setting,
    sessions,
)
from semantica_dataagent.semantic_overrides import (
    commit_override_changes,
    load_overrides_file,
    normalize_structured_patch,
    write_override_document_locked,
)
from semantica_dataagent.source_directory import git, repository


@pytest.fixture
def approval(tmp_path, monkeypatch):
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
                "fields": [{"name": "amount"}, {"name": "total"}, {"name": "order_id"}],
            },
            {
                "database": "shop",
                "name": "orders",
                "fields": [{"name": "id"}],
            },
        ],
    )
    return root, _requester(token="ontology-submitter"), token


def set_project_switch(key, value, project_id="default"):
    with sessions().begin() as db:
        project_context.write_project_setting_value(db, project_id, key, value)


def set_limit(value):
    with sessions().begin() as db:
        db.merge(
            Setting(
                key=project_context.ONTOLOGY_AUTO_APPLY_BATCH_LIMIT_KEY,
                value=str(value),
            )
        )


def propose(requester, slug="completed_refund", entry=None, **kwargs):
    with bound(requester):
        return corrections.propose_in_project(
            "default",
            f"concept:{slug}",
            reason="新增退款口径术语",
            structured_patch={
                "version": 1,
                "concepts": {slug: entry if entry is not None else {"name": slug}},
            },
            **kwargs,
        )


def assert_manual(created):
    assert created["status"] == "pending"
    assert created["approval_origin"] is None
    assert created["approval_tier"] == "manual"
    assert created["auto_applied"] is False
    assert created["batch_id"] is None


def test_new_concept_is_committed_without_human_approval(approval):
    root, requester, _ = approval
    created = propose(requester, entry={"name": "已完成退款", "synonyms": ["退款完成"]})
    assert created["status"] == "auto_applied"
    assert created["approval_origin"] == "auto_l1"
    assert created["approval_tier"] == "auto"
    assert created["auto_applied"] is True
    assert created["batch_id"]
    assert git(root, "rev-parse", "HEAD").decode().strip() == created["commit_sha"]


@pytest.mark.parametrize("guard", ["disabled", "archived", "deleting"])
def test_project_guard_routes_valid_ontology_to_manual(approval, guard):
    _, requester, _ = approval
    if guard == "disabled":
        set_project_switch(project_context.ONTOLOGY_AUTO_APPLY_ENABLED_KEY, "false")
    else:
        with sessions().begin() as db:
            db.get(Project, "default").status = guard
    assert_manual(propose(requester))
    with pytest.raises(corrections.GateValidationError):
        propose(requester, entry={"name": ""})


def test_confirmed_knowledge_gap_always_requires_review(approval):
    _, requester, _ = approval
    with sessions().begin() as db:
        gap = KnowledgeGap(
            project_id="default",
            owner_id=requester.id,
            question="退款口径是什么",
            missing="退款概念",
            status="confirmed",
        )
        db.add(gap)
        db.flush()
        gap_id = gap.id
    assert_manual(propose(requester, knowledge_gap_id=gap_id))


def test_switch_is_project_scoped_and_global_limit_defaults_to_fifty(approval):
    set_project_switch(project_context.ONTOLOGY_AUTO_APPLY_ENABLED_KEY, "false")
    with sessions().begin() as db:
        db.add(
            ProjectSetting(
                project_id="another",
                key=project_context.ONTOLOGY_AUTO_APPLY_ENABLED_KEY,
                value="true",
            )
        )
        assert not project_context.ontology_auto_apply_enabled(db, "default")
        assert project_context.ontology_auto_apply_enabled(db, "another")
        assert project_context.ontology_auto_apply_batch_limit(db) == 50


METRIC = {
    "version": 1,
    "metrics": {
        "daily_refund": {
            "name": "daily_refund",
            "expression": "SUM(refunds.amount)",
            "tables": ["shop.refunds"],
        }
    },
}
RELATIONSHIP = {
    "version": 1,
    "relationships": {
        "refund_order": {
            "name": "refund_order",
            "from_database": "shop",
            "from_table": "refunds",
            "from_columns": ["order_id"],
            "to_database": "shop",
            "to_table": "orders",
            "to_columns": ["id"],
        }
    },
}


def test_new_metric_markdown_and_foreign_key_require_human_approval(approval):
    _, requester, _ = approval
    with sessions().begin() as db:
        db.add(
            ProjectSetting(
                project_id="default",
                key=project_context.CORRECTION_REQUIRE_REVIEW_KEY,
                value="false",
            )
        )
    with bound(requester):
        for target, patch in [
            ("metric:daily_refund", METRIC),
            ("relationship:refund_order", RELATIONSHIP),
        ]:
            assert_manual(
                corrections.propose_in_project(
                    "default", target, reason="新增退款口径", structured_patch=patch
                )
            )
        assert_manual(
            corrections.propose_in_project(
                "default",
                "document:knowledge/rules/refund.md",
                "# 退款口径\n",
                "补充退款文档",
            )
        )
    assert_manual(
        propose(requester, evidence={"chunk_ref": "document:rules/refund.md#1"})
    )


@pytest.mark.parametrize(
    "source_file", ["knowledge/rules/refund.md", "ossie/refunds.yaml"]
)
def test_synonym_append_uses_effective_concept_operation_and_provenance(
    approval, monkeypatch, source_file
):
    root, requester, _ = approval

    def execute(_store, query, _params):
        assert "SDAConcept" in query
        return [
            {
                "concept": {
                    "ref": "concept:completed_refund",
                    "source": "overrides",
                    "source_files": ["overrides/semantic_overrides.yaml", source_file],
                    "name": "已完成退款",
                    "synonyms": ["退款完成"],
                },
                "mappings": [],
            }
        ]

    monkeypatch.setattr(knowledge, "execute", execute)
    appended = propose(requester, entry={"synonyms": ["退款完成", "成功退款"]})
    if source_file.endswith(".md"):
        assert_manual(appended)
        assert not root.exists()
    else:
        assert appended["status"] == "auto_applied"
        doc, _ = load_overrides_file(root)
        assert doc["concepts"]["completed_refund"]["synonyms"] == [
            "退款完成",
            "成功退款",
        ]


def test_inferred_definition_edit_and_removal_require_review(approval):
    _, requester, _ = approval
    propose(
        requester, entry={"name": "已完成退款", "synonyms": ["退款完成", "成功退款"]}
    )
    for entry in (
        {"name": "退款已到账"},
        {"synonyms": []},
        {"synonyms": ["成功退款", "退款完成", "退款到账"]},
    ):
        result = propose(requester, entry=entry)
        assert_manual(result)
        assert result["gate_report"]["auto_apply_decision"] == {
            "row": 4,
            "action": "manual",
            "reason": "inferred_edit",
        }


def _approve_base_definition(approval):
    from semantica_dataagent.app import app

    _, requester, token = approval
    set_project_switch(project_context.ONTOLOGY_AUTO_APPLY_ENABLED_KEY, "false")
    created = propose(requester, entry={"name": "已完成退款"})
    client = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    response = client.post(f"/api/v1/corrections/{created['id']}/approve")
    assert response.status_code == 200, response.text
    set_project_switch(project_context.ONTOLOGY_AUTO_APPLY_ENABLED_KEY, "true")
    return response.json()


def test_approved_definition_description_can_apply_automatically(approval):
    previous = _approve_base_definition(approval)
    _, requester, _ = approval
    created = propose(requester, entry={"description": "退款资金到账后记为完成"})
    assert created["status"] == "auto_applied"
    report = created["gate_report"]
    assert report["auto_apply_decision"] == {
        "row": 5,
        "action": "auto",
        "reason": "unchanged_behavior",
    }
    [revision] = report["revisions"]
    assert revision["supersedes_rev"] == previous["gate_report"]["revisions"][0]["rev"]
    assert revision["generation"] is None
    assert "auto_review" not in report


def test_mapping_requires_one_known_endpoint_and_no_conflicting_term(approval):
    _, requester, _ = approval
    amount = {"ref": "field:shop.refunds.amount"}
    total = {"ref": "field:shop.refunds.total"}
    assert (
        propose(requester, entry={"name": "退款额", "maps_to": [amount]})["status"]
        == "auto_applied"
    )
    for slug, entry in [
        (
            "other_refund",
            {"name": "其他指标", "synonyms": ["退款额"], "maps_to": [total]},
        ),
        ("multiple", {"name": "营销退款", "maps_to": [amount, total]}),
        (
            "unknown",
            {"name": "客户补偿", "maps_to": [{"ref": "field:shop.refunds.missing"}]},
        ),
    ]:
        assert_manual(propose(requester, slug, entry))


def test_mapping_conflict_across_catalogs_requires_review(approval, monkeypatch):
    _, requester, _ = approval
    monkeypatch.setattr(
        knowledge,
        "describe",
        lambda **kw: [
            {
                "catalog": catalog,
                "database": "shop",
                "name": "refunds",
                "fields": [{"name": "amount"}],
            }
            for catalog in ("warehouse", "archive")
        ],
    )
    assert_manual(
        propose(
            requester,
            entry={"name": "退款额", "maps_to": [{"ref": "field:shop.refunds.amount"}]},
        )
    )
    assert (
        propose(
            requester,
            "approved_amount",
            {
                "name": "已审核退款额",
                "maps_to": [{"ref": "field:warehouse.shop.refunds.amount"}],
            },
        )["status"]
        == "auto_applied"
    )


def test_split_mixed_patch_stores_independently_reviewable_proposals(approval):
    from semantica_dataagent.app import app

    root, _, token = approval
    body = {
        "target": "metric:daily_refund",
        "reason": "补充退款概念及指标",
        "structured_patch": {
            **METRIC,
            "concepts": {"completed_refund": {"name": "已完成退款"}},
        },
        "reference_sql": "SELECT SUM(amount) FROM shop.refunds",
    }
    client = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    response = client.post("/api/v1/corrections", json=body)
    assert response.status_code == 201, response.text
    metric_id, concept_id = response.json()["proposal_ids"]
    assert metric_id == response.json()["proposal_id"]
    metric = client.get(f"/api/v1/corrections/{metric_id}").json()
    concept = client.get(f"/api/v1/corrections/{concept_id}").json()
    assert_manual(metric)
    assert (
        metric["structured_patch"]["metrics"]
        and not metric["structured_patch"]["concepts"]
    )
    assert concept["status"] == "auto_applied"
    assert (
        concept["structured_patch"]["concepts"]
        and not concept["structured_patch"]["metrics"]
    )
    assert "eval_candidate" not in concept["gate_report"]
    doc, _ = load_overrides_file(root)
    assert doc["concepts"] and not doc["metrics"]
    reviewed = client.post(f"/api/v1/corrections/{metric_id}/approve")
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["approval_origin"] == "human"
    assert not reviewed.json()["auto_applied"]


def test_split_accepts_concepts_when_metric_fails_l1(approval, monkeypatch):
    root, requester, _ = approval
    monkeypatch.setattr(knowledge, "describe", lambda **kw: [])
    with bound(requester):
        result = corrections.propose_in_project(
            "default",
            "metric:daily_refund",
            reason="补充退款概念及指标",
            structured_patch={
                **METRIC,
                "concepts": {"completed_refund": {"name": "已完成退款"}},
            },
        )
    assert result["status"] == "auto_applied"
    assert result["target"] == "concept:completed_refund"
    assert [part["target"] for part in result["rejected_parts"]] == [
        "metric:daily_refund"
    ]
    assert (
        load_overrides_file(root)[0]["concepts"]["completed_refund"]["name"]
        == "已完成退款"
    )
    with sessions()() as db:
        assert db.query(CorrectionProposal).count() == 1


def test_dupes_l1_and_cooldown_reject_without_creating_rows(approval):
    from semantica_dataagent.app import app

    _, requester, token = approval
    with pytest.raises(corrections.GateValidationError):
        propose(requester, entry={"name": ""})
    original = propose(requester)
    with pytest.raises(ValueError, match="does not change"):
        propose(requester)
    client = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    reverted = client.post(f"/api/v1/corrections/{original['id']}/revert")
    assert reverted.status_code == 200, reverted.text
    assert reverted.json()["status"] == "reverted"
    assert reverted.json()["approval_origin"] == "auto_l1"
    with pytest.raises(ValueError, match="cooldown"):
        propose(requester)
    set_project_switch(project_context.ONTOLOGY_AUTO_APPLY_ENABLED_KEY, "false")
    assert_manual(propose(requester, "refund_pending"))
    with pytest.raises(ValueError, match="duplicates"):
        propose(requester, "refund_pending")
    with sessions()() as db:
        assert db.query(CorrectionProposal).count() == 2


def test_rejected_proposal_with_new_markdown_evidence_can_be_retried(approval):
    from semantica_dataagent.app import app

    _, requester, token = approval
    evidence = {"chunk_ref": "document:rules/refund.md#1", "chunk_sha256": "original"}
    first = propose(requester, evidence=evidence)
    client = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    assert client.post(f"/api/v1/corrections/{first['id']}/reject").status_code == 200
    with pytest.raises(ValueError, match="cooldown"):
        propose(requester, evidence=evidence)
    assert_manual(propose(requester, evidence={**evidence, "chunk_sha256": "updated"}))


@pytest.mark.parametrize(
    ("source", "trust_source"),
    [
        ("discovery", corrections.trusted_discovery_source),
        ("evolution", corrections.trusted_evolution_source),
    ],
)
def test_quota_survives_debounce_window_for_the_same_run(
    approval, source, trust_source
):
    _, requester, _ = approval
    set_limit(1)
    now = datetime.now(UTC) + timedelta(minutes=2)
    run_key = f"{source}_run_id"
    with trust_source():
        first = propose(requester, source=source, evidence={run_key: "run-1"})
        assert first["status"] == "auto_applied"
        assert auto_build.process_due_pending_builds(now) == ["default"]
        assert_manual(
            propose(
                requester,
                "second",
                source=source,
                evidence={run_key: "run-1"},
            )
        )
        assert (
            propose(
                requester,
                "third",
                source=source,
                evidence={run_key: "run-2"},
            )["status"]
            == "auto_applied"
        )


def test_daily_quota_survives_separate_build_windows_without_run_evidence(
    approval, monkeypatch
):
    _, requester, _ = approval
    apply_time = datetime.now(UTC).replace(hour=12)

    class ApplyClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return apply_time.astimezone(tz)

    monkeypatch.setattr(corrections, "datetime", ApplyClock)
    set_limit(2)
    for slug in ("first_refund", "second_refund"):
        assert propose(requester, slug)["status"] == "auto_applied"
        assert auto_build.process_due_pending_builds(
            datetime.now(UTC) + timedelta(minutes=2)
        ) == ["default"]
        with sessions().begin() as db:
            db.query(Build).filter_by(status="queued").one().status = "succeeded"
    assert_manual(propose(requester, "third_refund"))
    apply_time += timedelta(days=1)
    assert propose(requester, "fourth_refund")["status"] == "auto_applied"


def test_daily_quota_counts_same_day_reverted_entries(approval):
    from semantica_dataagent.app import app

    _, requester, token = approval
    set_limit(1)
    first = propose(requester, "first_refund")
    assert first["status"] == "auto_applied"
    client = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    reverted = client.post(f"/api/v1/corrections/{first['id']}/revert")
    assert reverted.status_code == 200, reverted.text
    assert reverted.json()["status"] == "reverted"
    assert reverted.json()["auto_applied"] is False
    assert_manual(propose(requester, "second_refund"))


def test_single_patch_cannot_exceed_concept_quota(approval):
    _, requester, _ = approval
    set_limit(1)
    with bound(requester):
        result = corrections.propose_in_project(
            "default",
            "concept:refund",
            reason="多个退款概念",
            structured_patch={
                "version": 1,
                "concepts": {
                    "total_refund": {"name": "退款总额"},
                    "completed_refund": {"name": "已完成退款"},
                },
            },
        )
    assert_manual(result)


def test_thirty_automatic_corrections_share_one_persisted_build(approval):
    root, requester, _ = approval
    created = [propose(requester, f"refund_{n}") for n in range(30)]
    (batch_id,) = {item["batch_id"] for item in created}
    assert batch_id is not None
    now = datetime.now(UTC)
    with sessions()() as db:
        assert db.query(CorrectionBatchBuild).count() == db.query(Build).count() == 0
        assert db.get(ProjectPendingBuild, "default").correction_batch_id == batch_id
    assert auto_build.process_due_pending_builds(now) == []
    assert auto_build.process_due_pending_builds(now + timedelta(minutes=2)) == [
        "default"
    ]
    assert auto_build.process_due_pending_builds(now + timedelta(minutes=2)) == []
    with sessions()() as db:
        (association,) = db.query(CorrectionBatchBuild).all()
        (build,) = db.query(Build).all()
        assert association.batch_id == batch_id
        assert association.build_id == build.id
        assert association.proposal_ids == [item["id"] for item in created]
        assert build.build_type == "full"
    assert len(git(root, "log", "--format=%H").splitlines()) == 30


@pytest.mark.parametrize(
    "checkpoint", ["proposal", "write", "add", "commit", "finalize"]
)
@pytest.mark.parametrize("enabled", [True, False])
def test_auto_apply_recovers_same_batch_across_process_death(
    approval, checkpoint, enabled
):
    root, requester, _ = approval
    if not enabled:
        with sessions().begin() as db:
            db.add(
                ProjectSetting(
                    project_id="default", key=auto_build.AUTO_BUILD_KEY, value="false"
                )
            )
        assert not auto_build.auto_build_enabled("default")
    pid = os.fork()
    if pid == 0:

        def kill_after(operation):
            def checked(*args, **kwargs):
                operation(*args, **kwargs)
                os.kill(os.getpid(), signal.SIGKILL)

            return checked

        if checkpoint == "proposal":
            corrections._apply_auto_proposal = kill_after(lambda *_: None)
        elif checkpoint == "write":
            from semantica_dataagent import revisions

            revisions._write_revision = kill_after(revisions._write_revision)
        elif checkpoint == "finalize":
            corrections._finalize = kill_after(corrections._finalize)
        else:
            from semantica_dataagent import source_directory

            def crashing(real_git):
                def crashing_git(root, *args, **kwargs):
                    if args[0] == checkpoint:
                        return kill_after(real_git)(root, *args, **kwargs)
                    return real_git(root, *args, **kwargs)

                return crashing_git

            corrections.git = crashing(corrections.git)
            source_directory.git = crashing(source_directory.git)
        propose(requester)
        os._exit(2)
    _, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    with sessions()() as db:
        (proposal,) = db.query(CorrectionProposal).all()
        batch_id = proposal.batch_id
        proposal_id = proposal.id
    assert batch_id
    later = datetime.now(UTC) + timedelta(minutes=2)
    if checkpoint != "finalize":
        assert auto_build.process_due_pending_builds(later) == []
    corrections.recover_applying()
    corrections.recover_applying()
    if not enabled:
        assert auto_build.process_due_pending_builds(later) == []
        status = auto_build.source_status("default")
        assert status["error"] == "auto_build_disabled"
        assert status["due_in_seconds"] is None
        with sessions()() as db:
            assert (
                db.get(ProjectPendingBuild, "default").correction_batch_id == batch_id
            )
            assert db.query(Build).count() == 0
        with sessions().begin() as db:
            db.get(
                ProjectSetting, ("default", auto_build.AUTO_BUILD_KEY)
            ).value = "true"
    auto_build.process_due_pending_builds(later)
    auto_build.process_due_pending_builds(later)
    with sessions()() as db:
        proposal = db.get(CorrectionProposal, proposal_id)
        assert proposal.status == "auto_applied"
        assert proposal.batch_id == batch_id
        association = db.get(CorrectionBatchBuild, batch_id)
        assert association.proposal_ids == [proposal_id]
        assert db.query(Build).count() == 1
    assert git(root, "log", "--format=%s").decode().splitlines() == [
        f"Auto-apply correction {proposal_id}"
    ]


def test_interrupted_build_reuses_association_and_build_id(approval):
    _, requester, _ = approval
    created = propose(requester)
    later = datetime.now(UTC) + timedelta(minutes=2)
    auto_build.process_due_pending_builds(later)
    with sessions().begin() as db:
        link = db.get(CorrectionBatchBuild, created["batch_id"])
        build_id = link.build_id
        db.get(Build, build_id).status = "running"
    recover_interrupted_builds()
    assert auto_build.process_due_pending_builds(later) == ["default"]
    recover_interrupted_builds()
    assert auto_build.process_due_pending_builds(later) == []
    with sessions()() as db:
        assert db.get(Build, build_id).status == "queued"
        assert db.get(Build, build_id).error is None
        assert db.query(Build).count() == 1
        assert db.get(CorrectionBatchBuild, created["batch_id"]).build_id == build_id


def test_migration_preserves_history_and_has_one_head(tmp_path, monkeypatch):
    db_path = tmp_path / "app.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(db_path))
    config = _migration_config()
    head = ScriptDirectory.from_config(config).get_current_head()
    assert head is not None
    command.upgrade(config, "0063")
    with sqlite3.connect(db_path) as db:
        db.executemany(
            """INSERT INTO correction_proposals
            (id, owner_id, target, patch, original, diff, reason, status, created_at)
            VALUES (?, 'owner', 'document:historical', 'new', 'old', 'diff', 'reason', ?, '2026-12-01')""",
            [
                ("legacy-approved", "approved"),
                ("legacy-auto", "auto_applied"),
                ("legacy-pending", "pending"),
            ],
        )
    command.upgrade(config, "head")
    with sessions()() as db:
        history = {
            row.id: corrections.ProposalView.model_validate(row)
            for row in db.query(CorrectionProposal)
        }
        assert {row.approval_origin for row in history.values()} == {None}
        assert history["legacy-approved"].status == "approved"
        assert history["legacy-auto"].auto_applied
        assert history["legacy-auto"].approval_tier == "auto"
        assert history["legacy-pending"].batch_id is None
        assert db.query(CorrectionBatchBuild).count() == 0
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (head,)
        ]


def test_automatic_submission_records_the_adjudication(approval):
    _, requester, _ = approval
    result = propose(requester)
    decision = result["gate_report"]["auto_apply_decision"]
    assert decision == {"row": 3, "action": "auto", "reason": "validated_addition"}
    (record,) = result["gate_report"]["adjudications"]
    assert record["fact_ref"] == "concept:completed_refund"
    assert record["stage"] == "approval"
    assert record["winners"] == [f"proposal:{result['id']}"]
    assert record["rejected_reasons"] == {}


@pytest.mark.parametrize(
    ("facts", "row", "action", "reason"),
    [
        (
            {
                "red_line": True,
                "blocked": "write_locked",
                "addition": True,
                "machine_checked": True,
            },
            1,
            "reject",
            "red_line",
        ),
        (
            {"blocked": "write_locked", "addition": True, "machine_checked": True},
            2,
            "needs_review",
            "write_locked",
        ),
        ({"credibility": "conflicted"}, 2, "needs_review", "conflicted"),
        ({"credibility": "stale"}, 2, "needs_review", "stale"),
        ({"addition": True, "machine_checked": True}, 3, "auto", "validated_addition"),
        ({"credibility": "inferred"}, 4, "manual", "inferred_edit"),
        (
            {
                "credibility": "verified",
                "machine_checked": True,
                "assertions_preserved": True,
                "behavior_unchanged": True,
            },
            5,
            "auto",
            "unchanged_behavior",
        ),
        (
            {
                "credibility": "verified",
                "machine_checked": True,
                "behavior_unchanged": True,
            },
            5,
            "manual",
            "unchanged_behavior",
        ),
        (
            {
                "credibility": "verified",
                "machine_checked": True,
                "assertions_preserved": True,
                "behavior_assessed": True,
            },
            6,
            "auto",
            "changed_behavior",
        ),
        (
            {
                "credibility": "verified",
                "machine_checked": True,
                "assertions_preserved": True,
            },
            6,
            "manual",
            "changed_behavior",
        ),
        (
            {"sql_rewrite": True, "machine_checked": True, "regression_passed": True},
            7,
            "auto",
            "metric_regression",
        ),
        (
            {"sql_rewrite": True, "machine_checked": True},
            7,
            "manual",
            "metric_regression",
        ),
        ({"addition": True}, 8, "manual", "no_auto_rule"),
    ],
)
def test_decision_table(facts, row, action, reason):
    assert corrections.decide_auto_apply(**facts).as_dict() == {
        "row": row,
        "action": action,
        "reason": reason,
    }


def test_concurrent_automatic_changes_conflict(approval, monkeypatch):
    _approve_base_definition(approval)
    root, requester, _ = approval
    rendezvous = Barrier(2, timeout=15)
    read_published = corrections._published_concepts

    def published(project_id):
        if not rendezvous.broken and not release.is_set():
            rendezvous.wait()
            release.set()
        return read_published(project_id)

    from threading import Event

    release = Event()
    monkeypatch.setattr(corrections, "_published_concepts", published)

    def attempt(description):
        try:
            return propose(requester, entry={"description": description})
        except HTTPException as exc:
            assert exc.status_code == 409
            assert exc.detail["code"] == "review_window_conflict"
            return exc.detail

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(attempt, ["退款结果见资金流水", "退款结果见账单明细"])
        )
    [accepted] = [result for result in results if result.get("auto_applied")]
    [conflict] = [result for result in results if result.get("code")]
    with sessions()() as db:
        row = db.get(CorrectionProposal, conflict["proposal_ids"][0])
        assert row.status == "needs_review"
        assert row.batch_id is None
        assert row.commit_sha is None
    assert git(root, "rev-parse", "HEAD").decode().strip() == accepted["commit_sha"]


def test_review_window_begins_at_cutover(approval, monkeypatch):
    from test_entity_incremental_build import (
        _InMemoryGraph,
        _InMemoryVectors,
        _wire_stores,
    )

    root, requester, _ = approval
    _approve_base_definition(approval)
    with repository(root):
        path = root / "model/datasets/shop/refunds.yaml"
        path.parent.mkdir(parents=True)
        path.write_text(
            "table: {database: shop, name: refunds, comment: Refund facts}\nfields: []\n",
            encoding="utf-8",
        )
        git(root, "add", "--", str(path.relative_to(root)))
        git(root, "commit", "-m", "Add refunds table", author="tester")
    created = propose(requester, entry={"description": "按退款到账判定"})
    assert created["status"] == "auto_applied"
    [submitted_revision] = created["gate_report"]["revisions"]
    assert submitted_revision["section"] == "concepts"
    assert submitted_revision["key"] == "completed_refund"
    assert submitted_revision["generation"] is None
    assert "auto_review" not in created["gate_report"]
    auto_build.process_due_pending_builds(datetime.now(UTC) + timedelta(minutes=2))
    with sessions().begin() as db:
        build_id = db.get(CorrectionBatchBuild, created["batch_id"]).build_id
        db.get(Build, build_id).status = "running"
    store_settings = _wire_stores(
        monkeypatch, root, _InMemoryGraph(), _InMemoryVectors()
    )
    knowledge.run_build(build_id)
    with sessions()() as db:
        build = db.get(Build, build_id)
        assert build.status == "succeeded", build.error
        generation = (
            db.query(GenerationPointer).filter_by(project_id="default").one().generation
        )
        cutover = db.get(KnowledgeGeneration, generation).created_at
        proposal = db.get(CorrectionProposal, created["id"])
        report = corrections.ProposalView.model_validate(proposal).gate_report
        assert report["auto_review_generation"] == generation
        assert report["revisions"] == [{**submitted_revision, "generation": generation}]
        review = report["auto_review"]
        assert review["status"] == "pending_review"
        assert review["write_locked"] is True
        assert datetime.fromisoformat(
            review["review_started_at"]
        ) == datetime.fromisoformat(cutover)
        assert datetime.fromisoformat(
            review["review_deadline"]
        ) - datetime.fromisoformat(cutover) == timedelta(days=7)
    # The in-memory build stores materialize facts, but don't implement the
    # concept catalog aggregation used by the proposal boundary.
    store_settings["knowledge_generation"] = generation
    monkeypatch.setattr(corrections, "_published_concepts", lambda _: {})
    with pytest.raises(HTTPException) as conflict:
        propose(requester, entry={"description": "同键更新"})
    assert conflict.value.status_code == 409
    with sessions().begin() as db:
        proposal = db.get(CorrectionProposal, created["id"])
        report = json.loads(proposal.gate_report)
        report["auto_review"]["review_deadline"] = datetime.now(UTC).isoformat()
        proposal.gate_report = json.dumps(report)
    with sessions()() as db:
        proposal = corrections.ProposalView.model_validate(
            db.get(CorrectionProposal, created["id"])
        )
        assert proposal.gate_report["auto_review"]["status"] == "none"
        assert not proposal.gate_report["auto_review"]["write_locked"]


def test_failed_auto_write_releases_reserved_quota(approval, monkeypatch):
    _, requester, _ = approval
    set_limit(1)
    with monkeypatch.context() as fault:

        def fail_write(*args, **kwargs):
            raise OSError("injected write failure")

        fault.setattr(corrections, "write_override_document_locked", fail_write)
        failed = propose(requester, "failed_refund")
    assert failed["status"] == "needs_review"
    assert failed["batch_id"] is None
    assert failed["commit_sha"] is None
    assert propose(requester, "successful_refund")["auto_applied"]
    assert_manual(propose(requester, "over_quota"))


def test_verified_alias_addition_uses_effective_behavior_assessment(approval):
    _approve_base_definition(approval)
    _, requester, _ = approval
    created = propose(requester, entry={"synonyms": ["退款完成"]})
    assert created["status"] == "auto_applied"
    assert created["gate_report"]["auto_apply_decision"] == {
        "row": 6,
        "action": "auto",
        "reason": "changed_behavior",
    }


def test_admission_blockers_pause_automatic_correction(approval):
    root, requester, _ = approval
    result = propose(
        requester, extra_gate_report={"admission_blockers": ["empty_denominator"]}
    )
    assert result["status"] == "needs_review"
    assert result["gate_report"]["auto_apply_decision"] == {
        "row": 2,
        "action": "needs_review",
        "reason": "admission_blockers",
    }
    assert result["batch_id"] is None
    assert not root.exists()


def test_red_line_precedes_admission_and_candidate_evidence(approval):
    from semantica_dataagent.app import app

    _, requester, token = approval
    metric = {
        **METRIC["metrics"]["daily_refund"],
        "filters": ["refunds.amount > 0"],
    }
    patch = {"version": 1, "metrics": {"daily_refund": metric}}
    with bound(requester):
        previous = corrections.propose_in_project(
            "default",
            "metric:daily_refund",
            reason="限制退款范围",
            structured_patch=patch,
        )
    client = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    response = client.post(f"/api/v1/corrections/{previous['id']}/approve")
    assert response.status_code == 200, response.text
    with bound(requester):
        result = corrections.propose_in_project(
            "default",
            "metric:daily_refund",
            reason="更新退款指标",
            structured_patch=METRIC,
            extra_gate_report={"admission_blockers": ["empty_denominator"]},
        )
    assert_manual(result)
    assert result["gate_report"]["auto_apply_decision"] == {
        "row": 1,
        "action": "reject",
        "reason": "red_line",
    }


@pytest.mark.parametrize(
    ("matching_candidate", "quota", "expected_action", "expected_reason"),
    [
        (True, 50, "auto", "metric_regression"),
        (False, 50, "manual", "metric_regression"),
        (True, 0, "manual", "batch_quota"),
    ],
)
def test_metric_rewrite_requires_report_for_exact_candidate(
    approval, matching_candidate, quota, expected_action, expected_reason
):
    from semantica_dataagent.app import app

    root, requester, token = approval
    with bound(requester):
        previous = corrections.propose_in_project(
            "default", "metric:daily_refund", reason="现行口径", structured_patch=METRIC
        )
    client = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    approved = client.post(f"/api/v1/corrections/{previous['id']}/approve")
    assert approved.status_code == 200, approved.text
    base, _ = load_overrides_file(root)
    new_metric = {
        **METRIC["metrics"]["daily_refund"],
        "expression": "SUM(refunds.total)",
    }
    patch = normalize_structured_patch(
        {"version": 1, "metrics": {"daily_refund": new_metric}}
    )
    candidate = "cand_refund_metric"
    candidate_source = (
        project_context.candidate_generations_dir("default") / candidate / "source"
    )
    with repository(candidate_source):
        revisions = write_override_document_locked(
            candidate_source,
            patch if matching_candidate else normalize_structured_patch(METRIC),
            owner="approval",
            commit_message="Candidate metric definition",
            replace=False,
        )
        commit_override_changes(
            candidate_source,
            revisions,
            message="Candidate metric definition",
            author="tester",
        )
    with sessions().begin() as db:
        generation = corrections._published_generation(db, "default")
        db.add(
            KnowledgeGeneration(
                name=candidate,
                project_id="default",
                build_id=0,
                created_at=datetime.now(UTC).isoformat(),
            )
        )
    assessment = {
        "definition_digest": corrections._definition_digest(
            generation, "", patch, base
        ),
        "patch_sha256": hashlib.sha256(
            json.dumps(patch, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest(),
        "machine_checked": True,
        "constraints_preserved": True,
        "paired_report": {
            "release_gate": {
                "passed": True,
                "source": "candidate_double_read",
                "blockers": [],
            },
            "evidence": {
                "baseline_generation": generation,
                "candidate_generation": candidate,
            },
            "metadata": {"project": "default"},
        },
    }
    set_limit(quota)
    with bound(requester):
        created = corrections.propose_in_project(
            "default",
            "metric:daily_refund",
            reason="候选代回归验证计算变更",
            structured_patch=patch,
            extra_gate_report={"auto_apply_assessment": assessment},
        )
    assert created["gate_report"]["auto_apply_decision"] == {
        "row": 7,
        "action": expected_action,
        "reason": expected_reason,
    }
    assert created["status"] == (
        "auto_applied" if expected_action == "auto" else "pending"
    )
    assert "paired_report" not in created["gate_report"]["auto_apply_assessment"]
