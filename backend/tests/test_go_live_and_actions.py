"""Serving transitions and candidate lifecycle through the REST actions."""

import json
import signal
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from textwrap import dedent

import pytest
from semantica_dataagent import corrections, knowledge
from semantica_dataagent.db import (
    Build,
    ChangeImpactRun,
    CorrectionProposal,
    DocumentExtractionJob,
    EntityHealthStaleReason,
    EntityHealthStatus,
    KnowledgeGeneration,
    MigrationGenerationState,
    ProjectAudit,
    generation_pointer,
    sessions,
)
from semantica_dataagent.migration_category_state import category_states
from semantica_dataagent.semantic_overrides import override_entry_path
from sqlalchemy import select
from test_candidate_readiness import DOC_PATH, DOC_REF, METRIC, _proposal
from test_category_state_and_purpose import (
    CATEGORY,
    GEN,
    _adopt,
    serving,  # noqa: F401
)
from test_migration_scan_pages import (
    _freeze,
    scan_api,  # noqa: F401
)

DOC_DIGEST = sha256(
    (Path(__file__).resolve().parents[2] / "samples/demo" / DOC_PATH).read_bytes()
).hexdigest()
MANIFEST = {DOC_PATH: {"doc_ref": DOC_REF, "sha256": DOC_DIGEST}}
TRIGGER = {"evidence": {"trigger_evidence": {"document_ref": DOC_REF}}}


def _serving_source():
    with sessions().begin() as db:
        row = db.get(KnowledgeGeneration, GEN)
        db.get(Build, row.build_id).source_manifest = json.dumps(MANIFEST)
        db.add(
            _proposal("doc-pending", status="pending", gate_report=json.dumps(TRIGGER))
        )


def _generation(name, manifest, *, d1=True, settled=False, reviews=None):
    with sessions().begin() as db:
        build = Build(
            project_id="default",
            status="succeeded",
            started_at=datetime.now(UTC).isoformat(),
            counts="{}",
            generation=name,
            go_live_settled=settled,
            source_manifest=json.dumps(manifest) if manifest is not None else None,
            pending_auto_reviews=reviews,
        )
        db.add(build)
        db.flush()
        db.add(KnowledgeGeneration(name=name, build_id=build.id, d1_marked=d1))
        return build.id


def _switch(actions, name):
    client, headers, _ = actions
    return client.post(f"/api/v1/generations/{name}/switch", headers=headers)


def _release(actions):
    client, headers, _ = actions
    return client.post(
        f"/api/v1/migrations/categories/{CATEGORY}/release", headers=headers
    )


def _abandon(actions, name):
    client, headers, _ = actions
    return client.post(f"/api/v1/generations/{name}/abandon", headers=headers)


def _inflight(db):
    return db.get(CorrectionProposal, "doc-pending").status


def _deprecation(db):
    return db.scalar(
        select(CorrectionProposal).filter_by(source=corrections.DEPRECATION_SOURCE)
    )


@pytest.fixture
def manifest_actions(serving, monkeypatch):  # noqa: F811
    _serving_source()
    monkeypatch.setattr(
        knowledge,
        "evidence_owners",
        lambda _values, _generation, _project, refs: {
            ref: [{"owner_ref": METRIC}] for ref in refs
        },
    )
    return serving


@pytest.mark.parametrize("rollback", [False, True])
def test_removal_and_restoration_settle_each_serving_transition(
    manifest_actions, rollback
):
    removal = _generation("removal", {})
    if not rollback:
        _generation("restored", MANIFEST)
    assert _switch(manifest_actions, "removal").status_code == 200
    with sessions()() as db:
        assert _inflight(db) == "cancelled"
        assert _deprecation(db).status == "pending"
        health = db.get(EntityHealthStatus, ("default", METRIC))
        assert (health.status, health.stale_reason) == ("stale", "source_doc_deleted")
        event = db.scalar(select(DocumentExtractionJob).filter_by(build_id=removal))
        assert (event.change_type, event.doc_path, event.status) == (
            "D",
            DOC_PATH,
            "skipped",
        )

    target = GEN if rollback else "restored"
    assert _switch(manifest_actions, target).status_code == 200
    with sessions()() as db:
        assert generation_pointer(db).generation == target
        assert _inflight(db) == "cancelled"
        assert _deprecation(db).status == "superseded"
        health = db.get(EntityHealthStatus, ("default", METRIC))
        assert (health.status, health.stale_reason) == ("active", None)


def test_restoration_keeps_approved_deprecation_and_other_stale_reason(
    manifest_actions,
):
    _generation("removal", {})
    _generation("restored", MANIFEST)
    assert _switch(manifest_actions, "removal").status_code == 200
    with sessions().begin() as db:
        _deprecation(db).status = "approved"
        run = ChangeImpactRun(
            project_id="default",
            instance_id="impact",
            base_commit="older",
            head_commit="newer",
            status="completed",
        )
        db.add(run)
        db.flush()
        db.add(
            EntityHealthStaleReason(
                project_id="default",
                entity_ref=METRIC,
                impact_run_id=run.id,
                reason_type="schema_drift",
                broken_ref="field:shop.orders.amount",
            )
        )
    assert _switch(manifest_actions, "restored").status_code == 200
    with sessions()() as db:
        health = db.get(EntityHealthStatus, ("default", METRIC))
        assert (health.status, health.stale_reason) == ("stale", "schema_drift")
        assert _deprecation(db).status == "approved"
        assert _inflight(db) == "cancelled"


def test_rename_settles_old_path_and_records_metadata_event(manifest_actions):
    path = DOC_PATH.replace("sales.md", "sales-renamed.md")
    ref = DOC_REF.replace("sales.md", "sales-renamed.md")
    build_id = _generation("renamed", {path: {"doc_ref": ref, "sha256": DOC_DIGEST}})
    assert _switch(manifest_actions, "renamed").status_code == 200
    with sessions()() as db:
        event = db.scalar(select(DocumentExtractionJob).filter_by(build_id=build_id))
        assert (event.change_type, event.old_doc_path, event.doc_path) == (
            "R",
            DOC_PATH,
            path,
        )
        assert _inflight(db) == "cancelled"
        assert _deprecation(db).status == "pending"
    assert _switch(manifest_actions, GEN).status_code == 200
    with sessions()() as db:
        row = db.scalar(
            select(CorrectionProposal).filter_by(
                source=corrections.DEPRECATION_SOURCE, status="superseded"
            )
        )
        assert row is not None


def test_empty_candidate_review_mapping_closes_reverted_review(manifest_actions):
    candidate = _generation("reverted", {}, reviews={})
    review = {"status": "pending_review", "write_locked": True}
    report = {
        "auto_apply_decision": {"action": "auto"},
        "auto_review_generation": GEN,
        "auto_review": review,
    }
    with sessions().begin() as db:
        db.add(
            _proposal(
                "auto",
                status="reverted",
                approval_tier="auto",
                gate_report=json.dumps(report),
            )
        )
    assert _switch(manifest_actions, "reverted").status_code == 200
    with sessions()() as db:
        report = json.loads(db.get(CorrectionProposal, "auto").gate_report)
        assert report["auto_review_closed"] == review
        assert report["rollback_generation"] == "reverted"
        assert db.get(Build, candidate).go_live_settled


def test_skipped_and_unreadable_candidate_manifests_do_not_remove_documents(
    manifest_actions,
):
    skipped = _generation("skipped", {})
    newest = _generation("newest", MANIFEST)
    _generation("legacy", None)
    assert _switch(manifest_actions, "newest").status_code == 200
    assert _switch(manifest_actions, "legacy").status_code == 200
    with sessions()() as db:
        assert db.get(Build, newest).go_live_settled
        assert not db.get(Build, skipped).go_live_settled
        assert _inflight(db) == "pending"
        assert _deprecation(db) is None


def test_release_preserves_candidate_and_switch_settles_reviews_and_locks(
    manifest_actions,
):
    _adopt(manifest_actions)
    rev = {"section": "metrics", "key": "sales", "rev": "sales-revision"}
    candidate = _generation(
        "candidate",
        {},
        reviews={override_entry_path("metrics", "sales").stem: rev["rev"]},
    )
    report = {
        "auto_apply_decision": {"action": "auto"},
        "revisions": [rev],
        "unpublished_lock": {
            "revision_refs": [rev],
            "commit": "source-commit",
            "candidate_builds": [candidate],
        },
    }
    with sessions().begin() as db:
        db.add(
            _proposal(
                "auto",
                status="auto_applied",
                approval_tier="auto",
                gate_report=json.dumps(report),
            )
        )

    assert _switch(manifest_actions, "candidate").status_code == 409
    assert _release(manifest_actions).status_code == 200
    assert _release(manifest_actions).status_code == 409
    with sessions()() as db:
        assert generation_pointer(db).generation == GEN
        assert not db.get(Build, candidate).go_live_settled
        assert _inflight(db) == "pending"
        assert category_states(db, "default")[CATEGORY]["state"] == "pending"

    before = datetime.now(UTC)
    assert _switch(manifest_actions, "candidate").status_code == 200
    with sessions()() as db:
        build = db.get(Build, candidate)
        assert build.go_live_settled and build.pending_auto_reviews is None
        assert _inflight(db) == "cancelled"
        report = json.loads(db.get(CorrectionProposal, "auto").gate_report)
        assert "unpublished_lock" not in report
        assert db.scalar(
            select(ProjectAudit).filter_by(
                action="migration_unpublished_revisions_published"
            )
        )
        assert report["auto_review_generation"] == "candidate"
        review = report["auto_review"]
        start = datetime.fromisoformat(review["review_started_at"])
        assert before <= start <= datetime.now(UTC)
        assert datetime.fromisoformat(review["review_deadline"]) == start + timedelta(
            days=7
        )


def test_exclusive_adopt_goes_live_and_rechecks_claim_and_admission(
    manifest_actions, monkeypatch
):
    _adopt(manifest_actions)
    _generation("unmarked", {}, d1=False)
    candidate = _generation("adopt_candidate", {})
    snapshot, _ = _freeze("adopt_candidate")
    client, headers, _ = manifest_actions
    adopt = (client, headers, f"/api/v1/migrations/{snapshot}")
    monkeypatch.setattr(
        "semantica_dataagent.migration_category_state.admitted_categories",
        lambda *_: frozenset({"other"}),
    )
    response = client.post(
        f"{adopt[2]}/adopt", headers=headers, json={"category": "other"}
    )
    assert response.status_code == 409
    assert "An adopted category" in response.json()["detail"]
    assert _switch(manifest_actions, "unmarked").status_code == 409
    assert _abandon(manifest_actions, GEN).status_code == 409

    with sessions().begin() as db:
        db.get(KnowledgeGeneration, "adopt_candidate").deleting = True
    assert _switch(manifest_actions, "adopt_candidate").status_code == 409
    _adopt(adopt, expected=409)
    assert _abandon(manifest_actions, "adopt_candidate").status_code == 409
    with sessions().begin() as db:
        assert generation_pointer(db).generation == GEN
        assert not db.get(Build, candidate).go_live_settled
        db.get(KnowledgeGeneration, "adopt_candidate").deleting = False

    monkeypatch.setattr(
        "semantica_dataagent.migration_category_state.admitted_categories",
        lambda *_: frozenset({CATEGORY, "other"}),
    )
    response = client.post(
        f"{adopt[2]}/adopt", headers=headers, json={"category": "other"}
    )
    assert response.status_code == 200, response.text
    with sessions()() as db:
        assert generation_pointer(db).generation == "adopt_candidate"
        assert category_states(db, "default")["other"]["state"] == "adopted"
        assert db.get(Build, candidate).go_live_settled
        assert _inflight(db) == "cancelled"


def test_abandon_is_irreversible_and_keeps_unpublished_revision_locked(
    manifest_actions,
):
    candidate = _generation("discarded", {})
    snapshot, _ = _freeze("discarded")
    lock = {
        "revision_refs": [{"section": "metrics", "key": "sales", "rev": "unpublished"}],
        "commit": "source-commit",
        "candidate_builds": [candidate],
    }
    with sessions().begin() as db:
        db.add(
            _proposal(
                "auto",
                status="auto_applied",
                approval_tier="auto",
                gate_report=json.dumps({"unpublished_lock": lock}),
            )
        )
    assert _abandon(manifest_actions, "discarded").status_code == 204
    assert _abandon(manifest_actions, "discarded").status_code == 409
    assert _switch(manifest_actions, "discarded").status_code == 409
    client, headers, _ = manifest_actions
    _adopt((client, headers, f"/api/v1/migrations/{snapshot}"), expected=409)
    with sessions()() as db:
        assert generation_pointer(db).generation == GEN
        state = db.get(MigrationGenerationState, ("default", "discarded"))
        assert state.abandoned_at is not None
        assert db.scalar(
            select(ProjectAudit).filter_by(action="migration_generation_abandoned")
        )
        assert not db.get(Build, candidate).go_live_settled
        assert _inflight(db) == "pending"
        report = json.loads(db.get(CorrectionProposal, "auto").gate_report)
        assert report["unpublished_lock"] == {**lock, "candidate_builds": []}


def test_switch_failure_rolls_back_and_retry_settles_once(manifest_actions):
    candidate = _generation("retry", {})
    _, headers, _ = manifest_actions
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            dedent("""
                import json
                import os
                import signal
                import sys

                from fastapi.testclient import TestClient
                from semantica_dataagent import corrections, knowledge
                from semantica_dataagent.app import app
                from semantica_dataagent.db import CorrectionProposal, generation_pointer

                knowledge.evidence_owners = lambda _v, _g, _p, refs: {
                    ref: [{"owner_ref": sys.argv[2]}] for ref in refs
                }
                def kill_during_settlement(db, *_args):
                    db.flush()
                    assert generation_pointer(db).generation == "retry"
                    assert db.get(CorrectionProposal, "doc-pending").status == "cancelled"
                    os.kill(os.getpid(), signal.SIGKILL)

                corrections.publish_auto_reviews = kill_during_settlement
                headers = json.load(sys.stdin)
                response = TestClient(app).post(
                    "/api/v1/generations/retry/switch", headers=headers
                )
                print(response.status_code, response.text)
            """),
            "--",
            METRIC,
        ],
        check=False,
        input=json.dumps(headers),
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr
    with sessions()() as db:
        assert generation_pointer(db).generation == GEN
        assert _inflight(db) == "pending"
        assert _deprecation(db) is None
        assert not db.get(Build, candidate).go_live_settled
    assert _switch(manifest_actions, "retry").status_code == 200
    assert _switch(manifest_actions, "retry").status_code == 200
    with sessions()() as db:
        assert generation_pointer(db).generation == "retry"
        assert _inflight(db) == "cancelled"
        assert _deprecation(db).status == "pending"
        assert (
            len(
                db.scalars(
                    select(ProjectAudit).filter_by(action="source_document_deleted")
                ).all()
            )
            == 1
        )
        assert (
            len(
                db.scalars(
                    select(DocumentExtractionJob).filter_by(build_id=candidate)
                ).all()
            )
            == 1
        )
