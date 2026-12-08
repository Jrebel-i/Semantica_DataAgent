"""Proposal revision locks across Git, candidate builds and serving cutover."""

import json

import pytest
from fastapi.testclient import TestClient
from semantica_dataagent import corrections, knowledge, project_context, revisions
from semantica_dataagent.build_queue import build_queue
from semantica_dataagent.db import Build, CorrectionProposal, ProjectAudit, sessions
from semantica_dataagent.semantic_overrides import (
    commit_override_changes,
    override_entry_path,
    read_model_overrides_at,
)
from semantica_dataagent.source_directory import git, repository, upload
from sqlalchemy import select
from test_approval_tiering import approval, set_project_switch  # noqa: F401
from test_auto_build import payload
from test_candidate_readiness import DEMO, _set_category
from test_entity_incremental_build import _InMemoryGraph, _InMemoryVectors, _wire_stores

KEY = "completed_refund"
PATH = override_entry_path("concepts", KEY)


def _post(client, *, entry, status=201):
    result = client.post(
        "/api/v1/corrections",
        json={
            "target": f"concept:{KEY}",
            "reason": "补充退款判定口径",
            "structured_patch": {"version": 1, "concepts": {KEY: entry}},
        },
    )
    assert result.status_code == status, result.text
    return result.json()


def _report(client, proposal):
    response = client.get(f"/api/v1/corrections/{proposal['id']}")
    assert response.status_code == 200, response.text
    return response.json()["gate_report"]


def _assert_conflict(client, description):
    conflict = _post(client, entry={"description": description}, status=409)
    assert conflict["detail"]["code"] == "review_window_conflict"


def _run_queued(client, *, expected_id=None):
    bid = build_queue._claim()
    assert bid is not None
    if expected_id is not None:
        assert bid == expected_id
    knowledge.run_build(bid)
    result = client.get(f"/api/v1/builds/{bid}").json()
    assert result["status"] == "succeeded", result["error"]
    with sessions()() as db:
        result["generation"] = db.get(Build, bid).generation
    return result


def _build(client):
    queued = client.post("/api/v1/builds")
    assert queued.status_code == 202, queued.text
    return _run_queued(client, expected_id=queued.json()["id"])


@pytest.fixture
def revision_api(approval, monkeypatch):  # noqa: F811
    from semantica_dataagent.app import app

    root, _, token = approval
    monkeypatch.setattr(project_context, "wake_build_queue", lambda: None)
    client = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    disabled = client.put(
        "/api/v1/projects/default/auto-build", json={"enabled": False}
    )
    assert disabled.status_code == 200, disabled.text
    set_project_switch(project_context.ONTOLOGY_AUTO_APPLY_ENABLED_KEY, "false")
    base = _post(client, entry={"name": "已完成退款"})
    approved = client.post(f"/api/v1/corrections/{base['id']}/approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved", approved.text
    with repository(root):
        for name in ("tables.json", "fields.json"):
            (root / name).write_bytes((DEMO / name).read_bytes())
        git(root, "add", "tables.json", "fields.json")
        git(root, "commit", "-m", "Add source schema", author="test")
    settings = _wire_stores(monkeypatch, root, _InMemoryGraph(), _InMemoryVectors())
    # Without a full baseline the approved proposal's incremental job falls
    # back to full. The real runner materializes the approved definition.
    serving = _run_queued(client)
    settings["knowledge_generation"] = serving["generation"]
    monkeypatch.setattr(corrections, "_published_concepts", lambda _: {})
    set_project_switch(project_context.ONTOLOGY_AUTO_APPLY_ENABLED_KEY, "true")
    return client, root, settings


def _apply(client):
    result = _post(client, entry={"description": "按退款到账判定"})
    assert result["status"] == "auto_applied", result
    return result


def _revision(proposal):
    [revision] = proposal["gate_report"]["revisions"]
    return {key: revision[key] for key in ("section", "key", "rev")}


def _assert_unpublished(client, proposal, candidates):
    report = _report(client, proposal)
    assert report.get("unpublished_lock") == {
        "revision_refs": [_revision(proposal)],
        "commit": proposal["commit_sha"],
        "candidate_builds": candidates,
    }
    assert "auto_review" not in report


def _assert_build_ref(build, proposal):
    with sessions()() as db:
        row = db.get(Build, build["id"])
        assert row.pending_auto_reviews[PATH.stem] == _revision(proposal)["rev"]


def test_same_key_is_locked_before_a_candidate_exists(revision_api):
    client, root, _ = revision_api
    proposal = _apply(client)
    assert git(root, "rev-parse", "HEAD").decode().strip() == proposal["commit_sha"]
    _assert_unpublished(client, proposal, [])
    _assert_conflict(client, "改用资金流水")


def test_same_head_value_stays_locked_after_revision_changes(revision_api):
    client, root, _ = revision_api
    proposal = _apply(client)
    with repository(root):
        message = "Commit the same override value with a new revision"
        [new_revision] = revisions.append_many_locked(
            root,
            [(PATH, revisions.read(root, PATH).data)],
            owner="overrides_adapter",
            commit_message=message,
        )
        commit_override_changes(
            root, [(PATH, new_revision)], message=message, author="test"
        )
    assert new_revision.rev != _revision(proposal)["rev"]
    _assert_conflict(client, "改用资金流水")
    _assert_unpublished(client, proposal, [])


def test_recovery_creates_the_lock_after_git_commit(revision_api, monkeypatch):
    client, root, _ = revision_api

    def interrupt_finalization(*_args):
        raise RuntimeError("interrupted after Git commit")

    with monkeypatch.context() as fault:
        fault.setattr(corrections, "_finalize", interrupt_finalization)
        with pytest.raises(RuntimeError, match="interrupted after Git commit"):
            _apply(client)
    commit = git(root, "rev-parse", "HEAD").decode().strip()
    with sessions()() as db:
        row = db.scalar(select(CorrectionProposal).filter_by(status="applying"))
        proposal_id = row.id
    corrections.recover_applying(only_id=proposal_id)
    response = client.get(f"/api/v1/corrections/{proposal_id}")
    assert response.status_code == 200, response.text
    proposal = response.json()
    assert proposal["status"] == "auto_applied"
    assert proposal["commit_sha"] == commit
    _assert_unpublished(client, proposal, [])
    assert git(root, "rev-parse", "HEAD").decode().strip() == commit


def test_abandon_keeps_lock_and_next_candidate_publishes_it(revision_api):
    client, _, settings = revision_api
    _set_category("degraded", settings["knowledge_generation"])
    proposal = _apply(client)
    first = _build(client)
    _assert_build_ref(first, proposal)
    _assert_unpublished(client, proposal, [first["id"]])

    abandoned = client.post(f"/api/v1/generations/{first['generation']}/abandon")
    assert abandoned.status_code == 204, abandoned.text
    _assert_unpublished(client, proposal, [])
    _assert_conflict(client, "改用资金流水")

    second = _build(client)
    assert first["generation"] != second["generation"]
    _assert_build_ref(second, proposal)
    _assert_unpublished(client, proposal, [second["id"]])
    published = client.post(f"/api/v1/generations/{second['generation']}/switch")
    assert published.status_code == 200, published.text
    settings["knowledge_generation"] = published.json()["name"]

    report = _report(client, proposal)
    assert "unpublished_lock" not in report
    assert report["auto_review"]["status"] == "pending_review"
    assert report["auto_review"]["write_locked"] is True
    assert report["revisions"] == [
        {**proposal["gate_report"]["revisions"][0], "generation": second["generation"]}
    ]
    _assert_conflict(client, "改用资金流水")
    with sessions()() as db:
        assert db.get(Build, second["id"]).go_live_settled
        event = db.scalar(
            select(ProjectAudit).filter_by(
                action="migration_unpublished_revisions_published"
            )
        )
        assert json.loads(event.detail)["released"] == [_revision(proposal)]


def test_retention_claim_drops_only_the_expired_candidate(revision_api):
    # _wire_stores replaces pruning to keep generations available to callers.
    client, _, settings = revision_api
    _set_category("degraded", settings["knowledge_generation"])
    proposal = _apply(client)
    first, second = _build(client), _build(client)
    _assert_unpublished(client, proposal, [first["id"], second["id"]])
    values = {**knowledge.settings(), "generation_retention": "2"}
    _prune_generations(values)
    _assert_unpublished(client, proposal, [second["id"]])
    _assert_conflict(client, "改用资金流水")


_prune_generations = knowledge.prune_generations


def test_go_live_without_revision_keeps_the_head_locked(revision_api):
    client, _, settings = revision_api
    _set_category("degraded", settings["knowledge_generation"])
    older = _build(client)
    proposal = _apply(client)
    published = client.post(f"/api/v1/generations/{older['generation']}/switch")
    assert published.status_code == 200, published.text
    settings["knowledge_generation"] = published.json()["name"]
    report = _report(client, proposal)
    assert report["unpublished_lock"]["revision_refs"] == [_revision(proposal)]
    assert report["auto_review"]["status"] == "none"
    _assert_conflict(client, "改用资金流水")


def test_withdrawn_revision_leaves_head_and_unlocks(revision_api):
    client, root, _ = revision_api
    proposal = _apply(client)
    _assert_conflict(client, "改用资金流水")
    reverted = client.post(f"/api/v1/corrections/{proposal['id']}/revert")
    assert reverted.status_code == 200, reverted.text
    assert reverted.json()["status"] == "reverted"
    assert revisions.read(root, PATH).rev != _revision(proposal)["rev"]
    assert "unpublished_lock" not in _report(client, proposal)
    assert (
        _post(client, entry={"description": "改用资金流水"})["status"] == "auto_applied"
    )


def _override_files(root, proposal, description):
    entry = read_model_overrides_at(root, proposal["commit_sha"])["concepts"][KEY]
    if description is not None:
        entry["description"] = description
    return {
        "refund.yaml": json.dumps({"version": 1, "concepts": {KEY: entry}}).encode()
    }


def _upload(client, files):
    response = client.post(
        "/api/v1/source/upload",
        json={
            "target": "model/overrides",
            "files": [
                {"path": name, "content_base64": payload(data.decode())}
                for name, data in files.items()
            ],
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["commit"]


def test_manual_override_invalidates_lock_and_prevents_withdrawal(revision_api):
    client, root, _ = revision_api
    proposal = _apply(client)
    _upload(client, _override_files(root, proposal, None))
    _assert_unpublished(client, proposal, [])
    _assert_conflict(client, "改用资金流水")

    commit = _upload(client, _override_files(root, proposal, "人工复核退款口径"))
    assert "unpublished_lock" not in _report(client, proposal)
    with sessions()() as db:
        event = db.scalar(
            select(ProjectAudit).filter_by(
                action="migration_unpublished_revisions_invalidated"
            )
        )
        assert json.loads(event.detail) == {
            "proposal_id": proposal["id"],
            "commit": commit,
            "reason": "head_overwritten",
            "released": [_revision(proposal)],
        }
    revert = client.post(f"/api/v1/corrections/{proposal['id']}/revert")
    assert revert.status_code == 409, revert.text
    assert "结构化回滚冲突" in revert.json()["detail"]
    assert (
        _post(client, entry={"description": "改用资金流水"})["status"] == "auto_applied"
    )


def test_submission_rechecks_head_after_unreconciled_commit(revision_api):
    client, root, _ = revision_api
    proposal = _apply(client)
    files = _override_files(root, proposal, "恢复前已有人工覆盖")
    with repository(root):
        upload(root, "model/overrides", files, False, "test")
    assert (
        _post(client, entry={"description": "改用资金流水"})["status"] == "auto_applied"
    )
    assert "unpublished_lock" not in _report(client, proposal)


def test_existing_unpublished_proposal_keeps_its_lock(revision_api):
    client, _, _ = revision_api
    proposal = _apply(client)
    with sessions().begin() as db:
        row = db.get(CorrectionProposal, proposal["id"])
        report = json.loads(row.gate_report)
        del report["unpublished_lock"]
        del report["unpublished_lock_initialized"]
        row.gate_report = json.dumps(report)
    _assert_conflict(client, "改用资金流水")
    _assert_unpublished(client, proposal, [])


def test_application_rechecks_a_lock_restored_after_submission(
    revision_api, monkeypatch
):
    client, root, _ = revision_api
    proposal = _apply(client)
    with sessions().begin() as db:
        row = db.get(CorrectionProposal, proposal["id"])
        report = json.loads(row.gate_report)
        original_lock = report.pop("unpublished_lock")
        row.gate_report = json.dumps(report)

    apply_auto = corrections._apply_auto_proposal

    def restore_then_apply(proposal_id, author):
        with sessions().begin() as db:
            row = db.get(CorrectionProposal, proposal["id"])
            report = json.loads(row.gate_report)
            report["unpublished_lock"] = original_lock
            row.gate_report = json.dumps(report)
        return apply_auto(proposal_id, author)

    monkeypatch.setattr(corrections, "_apply_auto_proposal", restore_then_apply)
    blocked = _post(client, entry={"description": "改用资金流水"})
    assert blocked["status"] == "needs_review"
    assert (
        blocked["gate_report"]["auto_apply_decision"]["reason"]
        == "review_window_conflict"
    )
    assert git(root, "rev-parse", "HEAD").decode().strip() == proposal["commit_sha"]
