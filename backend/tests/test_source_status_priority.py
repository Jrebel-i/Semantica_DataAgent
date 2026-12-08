"""Source status and upload progress across candidate publication and go-live."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from semantica_dataagent import auto_build, knowledge
from semantica_dataagent.app import app
from semantica_dataagent.db import (
    Build,
    CorrectionBatchBuild,
    DocumentExtractionJob,
    KnowledgeGeneration,
    sessions,
)
from semantica_dataagent.source_directory import git, repository
from sqlalchemy import select
from test_auto_build import build_rows, configure, headers, pending_due, upload
from test_candidate_readiness import DEMO, DOC_PATH, _commit, _set_category
from test_entity_incremental_build import (
    _InMemoryGraph,
    _InMemoryVectors,
    _run_build,
    _wire_stores,
)

STATUS = "/api/v1/projects/default/source-status"
SWITCH = "/api/v1/projects/default/auto-build"
JOBS = "/api/v1/documents/extraction-jobs"


@pytest.fixture
def source_project(tmp_path, monkeypatch):
    token = configure(tmp_path, monkeypatch)
    source = tmp_path / "source"
    doc = source / DOC_PATH
    doc.parent.mkdir(parents=True)
    doc.write_bytes((DEMO / DOC_PATH).read_bytes())
    for name in ("tables.json", "fields.json"):
        (source / name).write_bytes((DEMO / name).read_bytes())
    with repository(source):
        _commit(source)
    settings = _wire_stores(monkeypatch, source, _InMemoryGraph(), _InMemoryVectors())
    # Keep the background queue stopped so the test can run builds explicitly.
    client = TestClient(app, headers=headers(token))
    assert (
        client.put(
            "/api/v1/settings", json={"values": {"source_directory": str(source)}}
        ).status_code
        == 200
    )
    return client, source, settings


def _get(client, path, **params):
    response = client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _head(source):
    return git(source, "rev-parse", "HEAD").decode().strip()


def _build(settings, build_type="full"):
    result = _run_build(settings, build_type)
    assert result["status"] == "succeeded", result["error"]
    return result


@pytest.mark.parametrize("same_commit", [False, True])
def test_abandoned_head_build_and_same_commit_rebuild(source_project, same_commit):
    client, source, settings = source_project
    h0 = _head(source)
    serving = _build(settings)
    _set_category("degraded", serving["generation"])
    if not same_commit:
        doc = source / DOC_PATH
        doc.write_bytes(doc.read_bytes() + b"\nUpdated definition.\n")
        _commit(source)
    head = _head(source)
    candidate = _build(settings)
    status = _get(client, STATUS)
    assert status["state"] == ("effective" if same_commit else "candidate_ready")
    assert status["serving_commit"] == h0
    assert status["candidate_commit"] == head
    assert status["candidate_pending"] is True
    builds = {row["id"]: row for row in _get(client, "/api/v1/builds")}
    assert builds[serving["id"]]["live"] is True
    assert builds[serving["id"]]["go_live_settled"] is True
    assert builds[candidate["id"]]["generation"] == candidate["generation"]
    assert builds[candidate["id"]]["live"] is False
    assert builds[candidate["id"]]["go_live_settled"] is False

    matrix = _get(client, "/api/v1/projects/default/category-freezes")
    assert matrix["build"]["effective_source_commit"] == h0

    response = client.post(f"/api/v1/generations/{candidate['generation']}/abandon")
    assert response.status_code == 204, response.text
    status = _get(client, STATUS)
    assert status["state"] == ("effective" if same_commit else "pending")
    assert status["source_commit"] == head
    assert status["serving_commit"] == h0
    assert status["candidate_commit"] is None
    assert status["candidate_pending"] is False


def test_candidate_selection_excludes_older_settled_and_claimed_builds(source_project):
    client, source, settings = source_project
    old = _build(settings)
    doc = source / DOC_PATH
    doc.write_bytes(doc.read_bytes() + b"\nNew definition.\n")
    _commit(source)
    serving = _build(settings)
    _set_category("degraded", serving["generation"])
    candidate = _build(settings)
    with sessions().begin() as db:
        db.get(KnowledgeGeneration, candidate["generation"]).deleting = True
    status = _get(client, STATUS)
    assert status["state"] == "effective"
    assert status["candidate_commit"] is None
    assert status["candidate_pending"] is False

    response = client.post(f"/api/v1/generations/{old['generation']}/switch")
    assert response.status_code == 200, response.text
    status = _get(client, STATUS)
    assert status["state"] == "pending"
    assert status["candidate_commit"] is None
    assert status["candidate_pending"] is False


def test_held_batch_resumes_and_failed_upload_preserves_error(
    source_project, monkeypatch
):
    client, source, settings = source_project
    assert _get(client, STATUS)["state"] == "unknown"
    _build(settings)
    h0 = _head(source)

    monkeypatch.setattr(knowledge, "describe", lambda **_: [])
    assert client.put(SWITCH, json={"enabled": False}).status_code == 200
    response = client.post(
        "/api/v1/corrections",
        json={
            "target": "concept:completed_refund",
            "reason": "新增退款口径术语",
            "structured_patch": {
                "version": 1,
                "concepts": {"completed_refund": {"name": "已完成退款"}},
            },
        },
    )
    assert response.status_code == 201, response.text
    batch_id = response.json()["batch_id"]
    later = pending_due() + timedelta(seconds=1)
    assert auto_build.process_due_pending_builds(later) == []
    status = _get(client, STATUS)
    assert status["state"] == "pending"
    assert status["due_in_seconds"] is None
    assert status["error"] == "auto_build_disabled"

    assert client.put(SWITCH, json={"enabled": True}).status_code == 200
    commit = upload(
        client,
        {"Authorization": client.headers["authorization"]},
        "default",
        "new.md",
        "# New definitions\n",
    )
    assert commit.status_code == 200, commit.text
    assert auto_build.process_due_pending_builds(
        pending_due() + timedelta(seconds=1)
    ) == ["default"]
    build_id = build_rows()[-1][0]
    assert _get(client, STATUS)["state"] == "pending"
    with sessions().begin() as db:
        assert db.get(CorrectionBatchBuild, batch_id).build_id == build_id
        db.get(Build, build_id).status = "running"
    assert _get(client, STATUS)["state"] == "building"

    def fail_projection(*_):
        raise ValueError("projection failed")

    knowledge.run_build(build_id, verify_projection=fail_projection)
    status = _get(client, STATUS)
    assert status["state"] == "failed"
    assert status["last_build_id"] == build_id
    assert status["error"] == "projection failed"
    assert status["serving_commit"] == h0


def test_two_uploads_covered_by_one_build_complete_when_it_goes_live(
    source_project, monkeypatch
):
    client, source, settings = source_project
    serving = _build(settings)
    _set_category("degraded", serving["generation"])
    auth = {"Authorization": client.headers["authorization"]}
    commits = []
    for path in ("orders.md", "refunds.md"):
        response = upload(client, auth, "default", path, f"# {path}\nDefinition\n")
        assert response.status_code == 200, response.text
        commits.append(response.json()["commit"])
    assert commits[0] != commits[1] == _head(source)
    assert auto_build.process_due_pending_builds(
        pending_due() + timedelta(seconds=1)
    ) == ["default"]
    assert len(build_rows()) == 2
    build_id = build_rows()[-1][0]
    with sessions().begin() as db:
        db.get(Build, build_id).status = "running"
    knowledge.run_build(build_id)
    build = _get(client, f"/api/v1/builds/{build_id}")
    assert build["status"] == "succeeded", build
    assert build["source_commit"] == commits[1]

    def check_jobs(expected):
        for commit in commits:
            (job,) = _get(client, JOBS, source_commit=commit)
            assert job["source_commit"] == commit
            assert job["build_id"] == build_id
            assert job["generation"] == build["generation"]
            assert job["build_state"] == expected

    check_jobs("candidate_ready")
    response = client.post(f"/api/v1/generations/{build['generation']}/switch")
    assert response.status_code == 200, response.text
    check_jobs("effective")
    live = _get(client, f"/api/v1/builds/{build_id}")
    assert live["live"] is True
    assert live["go_live_settled"] is True

    monkeypatch.setattr(knowledge, "evidence_owners", lambda *_: {})
    response = client.post(f"/api/v1/generations/{serving['generation']}/switch")
    assert response.status_code == 200, response.text
    check_jobs("effective")
    assert _get(client, STATUS)["candidate_pending"] is False
    previous = _get(client, f"/api/v1/builds/{build_id}")
    assert previous["live"] is False
    assert previous["go_live_settled"] is True

    # Old extraction jobs stored only the generation, which may be pruned.
    with sessions().begin() as db:
        job = db.scalar(
            select(DocumentExtractionJob).filter_by(source_commit=commits[0])
        )
        job.build_id = None
        db.delete(db.get(KnowledgeGeneration, build["generation"]))
    (legacy_job,) = _get(client, JOBS, source_commit=commits[0])
    assert legacy_job["build_state"] == "effective"
