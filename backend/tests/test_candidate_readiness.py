import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from semantica_dataagent import corrections, knowledge, revisions, upload_extraction
from semantica_dataagent.build_queue import recover_interrupted_builds
from semantica_dataagent.db import (
    Build,
    CorrectionProposal,
    DocumentExtractionJob,
    EntityHealthStatus,
    KnowledgeGeneration,
    Setting,
    generation_pointer,
    sessions,
)
from semantica_dataagent.migration_category_state import (
    category_states,
    update_category,
)
from semantica_dataagent.plan_gate import evaluate_plan_gate, project_revision
from semantica_dataagent.semantic_overrides import (
    override_entry_data,
    override_entry_path,
)
from semantica_dataagent.source_directory import git, repository
from sqlalchemy import select
from test_entity_incremental_build import (
    _InMemoryGraph,
    _InMemoryVectors,
    _run_build,
    _setup_db,
    _wire_stores,
)

DOC_PATH = "knowledge/metrics/sales.md"
ADDED_PATH = "knowledge/metrics/orders.md"
DOC_REF = "document:metrics/sales.md"
METRIC = "metric:sales"
DEMO = Path(__file__).resolve().parents[2] / "samples/demo"


def _commit(source):
    git(source, "add", "-A")
    git(source, "commit", "-m", "Document source", author="Test")


@pytest.fixture
def serving_build(tmp_path, monkeypatch):
    _setup_db(tmp_path, monkeypatch)
    source = tmp_path / "source"
    doc = source / DOC_PATH
    doc.parent.mkdir(parents=True)
    doc.write_bytes((DEMO / DOC_PATH).read_bytes())
    for name in ("tables.json", "fields.json"):
        (source / name).write_bytes((DEMO / name).read_bytes())
    with repository(source):
        _commit(source)
    with sessions().begin() as db:
        db.merge(Setting(key="source_directory", value=str(source)))
    settings = _wire_stores(monkeypatch, source, _InMemoryGraph(), _InMemoryVectors())
    first = _run_build(settings, "full")
    assert first["status"] == "succeeded", first["error"]
    return source, first["generation"]


def _set_category(state, serving):
    with sessions().begin() as db:
        update_category(
            db,
            "default",
            category_states(db, "default"),
            "metrics",
            state=state,
            generation=serving if state != "pending" else None,
            reason=state,
            actor="test",
        )


def _submit_build(build_type="full"):
    with sessions().begin() as db:
        row = Build(
            status="running",
            started_at="2026-12-09T00:00:00Z",
            build_type=build_type,
            counts="{}",
        )
        db.add(row)
        db.flush()
        return row.id


def _proposal(proposal_id, **fields):
    return CorrectionProposal(
        id=proposal_id,
        owner_id="test",
        target=METRIC,
        patch="",
        original="",
        diff="",
        reason="Source evidence",
        **fields,
    )


@pytest.mark.parametrize("state", ["adopted", "degraded", "pending"])
def test_build_readiness_uses_category_state_at_publication(serving_build, state):
    source, serving = serving_build
    section, key = "concepts", "sales"
    path = override_entry_path(section, key)
    revision = revisions.append(
        source,
        path,
        override_entry_data(section, key, {"name": "销售额"}),
        expected_rev=None,
        owner="approval",
    )
    metric_path = override_entry_path("metrics", "daily_refund")
    metric_revision = revisions.append(
        source,
        metric_path,
        override_entry_data(
            "metrics",
            "daily_refund",
            {
                "name": "daily_refund",
                "expression": "COUNT(refunds.id)",
                "dialect": "hive",
                "concept_ref": "sales",
                "tables": ["shop.refunds"],
            },
        ),
        expected_rev=None,
        owner="approval",
    )
    report = {
        "auto_apply_decision": {"action": "auto"},
        "revisions": [{"section": section, "key": key, "rev": revision.rev}],
    }
    with sessions().begin() as db:
        db.add(
            _proposal(
                "review",
                status="auto_applied",
                approval_tier="auto",
                gate_report=json.dumps(report),
            )
        )
    build_id = _submit_build("incremental")

    # A different category state was visible when the stores were written.
    knowledge.run_build(
        build_id, verify_projection=lambda *_: _set_category(state, serving)
    )

    with sessions()() as db:
        build = db.get(Build, build_id)
        assert build.status == "succeeded", build.error
        assert build.generation != serving
        assert DOC_PATH in json.loads(build.source_manifest)
        generation = db.get(KnowledgeGeneration, build.generation)
        assert generation.build_id == build_id
        assert generation.d1_marked is True
        review = json.loads(db.get(CorrectionProposal, "review").gate_report)
        current = generation_pointer(db).generation
        if state == "pending":
            assert current == build.generation
            assert build.go_live_settled is True
            assert review["auto_review_generation"] == build.generation
            assert review["auto_review"]["status"] == "pending_review"
        else:
            assert current == serving
            assert build.go_live_settled is False
            assert build.pending_auto_reviews == {
                path.stem: revision.rev,
                metric_path.stem: metric_revision.rev,
            }
            assert review == report


@pytest.mark.parametrize("exclusive", [True, False])
def test_deletion_affects_sql_only_when_published(
    serving_build, monkeypatch, exclusive
):
    source, serving = serving_build
    if exclusive:
        _set_category("adopted", serving)
    with sessions().begin() as db:
        db.add(
            _proposal(
                "doc-proposal",
                status="pending",
                gate_report=json.dumps(
                    {"evidence": {"trigger_evidence": {"document_ref": DOC_REF}}}
                ),
            )
        )
        plan_revision = project_revision(db, "default").token()
    (source / DOC_PATH).unlink()
    monkeypatch.setattr(
        knowledge, "evidence_owners", lambda *_: {DOC_REF: [{"owner_ref": METRIC}]}
    )
    build_id = _submit_build()
    knowledge.run_build(build_id)

    with sessions()() as db:
        build = db.get(Build, build_id)
        assert build.status == "succeeded", build.error
        assert json.loads(build.source_manifest) == {}
        assert [
            item["doc_ref"] for item in json.loads(build.document_changes)["deleted"]
        ] == [DOC_REF]
        proposal = db.get(CorrectionProposal, "doc-proposal")
        deprecation = db.scalar(
            select(CorrectionProposal).where(
                CorrectionProposal.source == corrections.DEPRECATION_SOURCE
            )
        )
        deletion = db.scalar(select(DocumentExtractionJob).filter_by(build_id=build_id))
        binding = SimpleNamespace(metric_ref=METRIC, version="serving-version")
        if exclusive:
            assert generation_pointer(db).generation == serving
            assert proposal.status == "pending"
            assert deprecation is None
            assert deletion is None
            assert db.get(EntityHealthStatus, ("default", METRIC)) is None
            evaluate_plan_gate(db, "default", [binding], plan_revision)
        else:
            assert generation_pointer(db).generation == build.generation
            assert proposal.status == "cancelled"
            assert deprecation.target == METRIC and deprecation.status == "pending"
            assert deletion.change_type == "D" and deletion.status == "skipped"
            with pytest.raises(HTTPException) as exc:
                evaluate_plan_gate(db, "default", [binding], plan_revision)
            assert exc.value.detail["code"] == "metric_stale"


def _kill_build_after_queue_flush(source, serving, build_id):
    register = upload_extraction.register_manifest_changes

    def kill_after_inserting(db, **kwargs):
        register(db, **kwargs)
        db.flush()
        os.kill(os.getpid(), signal.SIGKILL)

    with pytest.MonkeyPatch.context() as patch:
        _wire_stores(
            patch,
            Path(source),
            _InMemoryGraph(),
            _InMemoryVectors(),
            extra_settings={"knowledge_generation": serving},
        )
        patch.setattr(
            upload_extraction, "register_manifest_changes", kill_after_inserting
        )
        knowledge.run_build(int(build_id))


def test_retry_rolls_back_extraction_and_does_not_duplicate_readiness(serving_build):
    source, serving = serving_build
    _set_category("adopted", serving)
    (source / ADDED_PATH).write_bytes((DEMO / ADDED_PATH).read_bytes())
    with (source / DOC_PATH).open("ab") as doc:
        doc.write(b"\nUpdated sales definition.\n")
    _commit(source)
    build_id = _submit_build()
    process = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; from test_candidate_readiness import _kill_build_after_queue_flush; "
                "_kill_build_after_queue_flush(*sys.argv[1:])"
            ),
            str(source),
            serving,
            str(build_id),
        ],
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                [
                    str(Path(__file__).resolve().parent),
                    str(Path(__file__).resolve().parents[1] / "src"),
                ]
            ),
        },
        check=False,
        timeout=30,
    )
    assert process.returncode == -signal.SIGKILL
    recover_interrupted_builds()
    knowledge.cleanup_interrupted_generations()
    with sessions()() as db:
        failed = db.get(Build, build_id)
        assert failed.status == "failed"
        assert failed.error.endswith("; unpublished storage cleaned")
        assert failed.source_manifest is None
        assert not db.scalars(
            select(KnowledgeGeneration).filter_by(build_id=build_id)
        ).all()
        assert not db.scalars(
            select(DocumentExtractionJob).filter_by(build_id=build_id)
        ).all()
        assert generation_pointer(db).generation == serving

    knowledge.run_build(build_id)
    with sessions()() as db:
        build = db.get(Build, build_id)
        assert build.status == "succeeded", build.error
        candidate = build.generation
    knowledge.run_build(build_id)
    with sessions()() as db:
        assert generation_pointer(db).generation == serving
        assert db.get(Build, build_id).generation == candidate
        assert db.scalars(
            select(KnowledgeGeneration.name).filter_by(build_id=build_id)
        ).all() == [candidate]
        jobs = db.scalars(
            select(DocumentExtractionJob).filter_by(build_id=build_id)
        ).all()
        assert sorted((job.doc_path, job.change_type) for job in jobs) == [
            (ADDED_PATH, "A"),
            (DOC_PATH, "M"),
        ]
        assert {job.status for job in jobs} == {"queued"}
        assert {job.generation for job in jobs} == {candidate}


def test_recovery_keeps_extraction_bound_to_candidate(serving_build):
    source, serving = serving_build
    _set_category("degraded", serving)
    (source / ADDED_PATH).write_bytes((DEMO / ADDED_PATH).read_bytes())
    _commit(source)
    candidate_id = _submit_build()
    knowledge.run_build(candidate_id)
    newer_id = _submit_build()
    knowledge.run_build(newer_id)

    with sessions().begin() as db:
        job = db.scalar(select(DocumentExtractionJob).filter_by(build_id=candidate_id))
        assert job.status == "queued"
        candidate = job.generation
        assert db.get(Build, newer_id).generation != candidate
        job_id = job.id
        job.status = "failed"
        db.get(KnowledgeGeneration, candidate).deleting = True
    assert upload_extraction.recover("default", age_hours=24).queued == 0
    with sessions().begin() as db:
        job = db.get(DocumentExtractionJob, job_id)
        assert job.status == "failed" and job.generation == candidate
        db.get(KnowledgeGeneration, candidate).deleting = False
    assert upload_extraction.recover("default", age_hours=24).queued == 1
    with sessions()() as db:
        job = db.get(DocumentExtractionJob, job_id)
        assert job.status == "queued" and job.generation == candidate
