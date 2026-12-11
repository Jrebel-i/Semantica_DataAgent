"""Persisted extraction from published Markdown uploads."""

import contextlib

import pytest
from fastapi.testclient import TestClient
from test_auto_build import configure, configure_upload_window, headers, payload, upload
from test_document_shape import DICTIONARY, FAQ, METRICS, NARRATIVE, POLICY


def test_upload_is_pending_when_automatic_build_is_disabled(tmp_path, monkeypatch):
    from semantica_dataagent.app import app
    from semantica_dataagent.db import ProjectSetting, sessions

    auth = headers(configure(tmp_path, monkeypatch))
    with TestClient(app, headers=auth) as client:
        configure_upload_window(client, tmp_path)
        with sessions().begin() as db:
            db.merge(
                ProjectSetting(project_id="default", key="auto_build", value="false")
            )
        response = upload(client, auth, "default", "definitions.md", "# Revenue\n")
        assert response.status_code == 200
        status = client.get("/api/v1/documents/extraction-jobs", headers=auth)
        assert status.status_code == 200
        (job,) = status.json()
        assert job["status"] == "pending"
        assert job["doc_path"] == "knowledge/auto/path/definitions.md/definitions.md"
        assert job["source_commit"] == response.json()["commit"]


def _publish(
    root, serial, *, build_type="incremental", batch_id=None, status="succeeded"
):
    import hashlib
    import json
    from datetime import UTC, datetime

    from semantica_dataagent.db import (
        Build,
        CorrectionBatchBuild,
        GenerationPointer,
        KnowledgeGeneration,
        generation_pointer,
        sessions,
    )
    from semantica_dataagent.source_directory import git

    now = datetime.now(UTC).isoformat()
    generation = f"published_{serial}"
    commit = git(root, "rev-parse", "HEAD").decode().strip()
    paths = git(root, "ls-tree", "-rz", "--name-only", commit).decode().split("\0")
    hashes = {
        path: hashlib.sha256(git(root, "show", f"{commit}:{path}")).hexdigest()
        for path in paths
        if path
    }
    with sessions().begin() as db:
        build = Build(
            project_id="default",
            status=status,
            started_at=now,
            counts="{}",
            build_type=build_type,
            source_commit=commit,
            generation=generation,
            source_hashes=json.dumps(hashes),
        )
        db.add(build)
        db.flush()
        if status == "succeeded":
            db.add(
                KnowledgeGeneration(
                    name=generation,
                    project_id="default",
                    build_id=build.id,
                    created_at=now,
                )
            )
            pointer = generation_pointer(db, "default")
            if pointer is None:
                db.add(GenerationPointer(project_id="default", generation=generation))
            else:
                pointer.generation = generation
        if batch_id is not None:
            db.merge(
                CorrectionBatchBuild(
                    batch_id=batch_id, build_id=build.id, proposal_ids=[]
                )
            )
    return generation


def _start(tmp_path, monkeypatch, *, disable_auto_build=True):
    from test_auto_build import pause_build_queue

    from semantica_dataagent import auto_build, upload_extraction
    from semantica_dataagent.app import app
    from semantica_dataagent.db import ProjectSetting, sessions

    pause_build_queue(monkeypatch)
    monkeypatch.setattr(auto_build.pending_build_scheduler, "start", lambda: None)

    async def paused(stop):
        await stop.wait()

    monkeypatch.setattr(upload_extraction, "run_worker", paused)
    auth = headers(configure(tmp_path, monkeypatch))
    if disable_auto_build:
        with sessions().begin() as db:
            db.merge(
                ProjectSetting(project_id="default", key="auto_build", value="false")
            )
    return TestClient(app, headers=auth), auth


def _jobs(client):
    response = client.get("/api/v1/documents/extraction-jobs")
    assert response.status_code == 200, response.text
    return {job["doc_path"]: job for job in response.json()}


def test_full_then_incremental_and_recover_only_published_content(
    tmp_path, monkeypatch
):
    from semantica_dataagent import upload_extraction

    client, auth = _start(tmp_path, monkeypatch)
    with client:
        configure_upload_window(client, tmp_path)
        root = tmp_path / "sources"
        assert upload(client, auth, "default", "a.md", "A").status_code == 200
        assert upload(client, auth, "default", "b.md", "B").status_code == 200
        assert upload_extraction.post_build_hook() == 0
        generation = _publish(root, 1, build_type="full")
        assert upload_extraction.post_build_hook() == 2
        assert {job["generation"] for job in _jobs(client).values()} == {generation}

        assert upload(client, auth, "default", "c.md", "C").status_code == 200
        assert upload(client, auth, "default", "d.md", "D").status_code == 200
        _publish(root, 2)
        assert upload_extraction.post_build_hook() == 1
        assert {
            path.rsplit("/", 1)[-1]
            for path, job in _jobs(client).items()
            if job["status"] == "pending"
        } == {"c.md"}
        endpoint = "/api/v1/documents/extraction-jobs/recover"
        assert client.post(endpoint).json() == {"queued": 0}
        result = client.put(
            "/api/v1/settings",
            json={
                "values": {upload_extraction.RECOVERY_AGE_KEY: "0"},
            },
        )
        assert result.status_code == 200, result.text
        assert client.post(endpoint, params={"age_hours": 24}).json() == {"queued": 0}
        assert client.post(endpoint, params={"age_hours": 0}).json() == {"queued": 1}
        assert client.post(endpoint).json() == {"queued": 0}
        for invalid in (-1, "NaN", "inf", 8761):
            assert (
                client.post(endpoint, params={"age_hours": invalid}).status_code == 422
            )
        assert client.post(endpoint, params={"project": "missing"}).status_code in (
            403,
            404,
        )
        private = client.post(
            "/api/v1/projects", json={"name": "Private", "type": "document"}
        )
        assert private.status_code == 201, private.text
        member = client.post(
            "/api/v1/admin/users",
            json={
                "name": "Member",
                "role": "user",
                "projects": [{"project_id": "default", "role": "member"}],
            },
        )
        assert member.status_code == 201, member.text
        member_headers = headers(member.json()["token"])
        params = {"project": private.json()["id"]}
        assert client.get(
            endpoint.removesuffix("/recover"), headers=member_headers, params=params
        ).status_code in (403, 404)
        assert client.post(
            endpoint, headers=member_headers, params={**params, "age_hours": 0}
        ).status_code in (403, 404)
        assert client.post(
            endpoint, headers=member_headers, params={"age_hours": 0}
        ).status_code in (403, 404)
        assert client.post(endpoint, headers=member_headers).status_code in (403, 404)


def test_registration_failure_and_git_journal_replay_are_idempotent(
    tmp_path, monkeypatch
):
    from semantica_dataagent import auto_build, upload_extraction
    from semantica_dataagent.db import User, sessions

    client, auth = _start(tmp_path, monkeypatch)
    with client:
        configure_upload_window(client, tmp_path)

        def fail(*args, **kwargs):
            raise RuntimeError("simulated persistence failure")

        with monkeypatch.context() as patch:
            patch.setattr(auto_build, "request_upload_build", fail)
            patch.setattr(upload_extraction, "_record_hashes", fail)
            response = upload(client, auth, "default", "retry.md", "retry")
        assert response.status_code == 200
        assert _jobs(client) == {}
        upload_extraction.reconcile_project("default")
        path = "knowledge/auto/path/retry.md/retry.md"
        job = _jobs(client)[path]
        assert (job["stage"], job["status"]) == ("build", "pending")
        with sessions()() as db:
            owner = db.query(User).filter_by(role="admin").first().id
        upload_extraction.record_upload(
            "default", job["source_commit"], {path: b"retry"}, owner
        )
        assert len(_jobs(client)) == 1


def test_batch_window_requires_its_published_build(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from semantica_dataagent import auto_build, upload_extraction
    from semantica_dataagent.db import CorrectionProposal, sessions

    client, auth = _start(tmp_path, monkeypatch, disable_auto_build=False)
    with client:
        configure_upload_window(client, tmp_path)
        root = tmp_path / "sources"
        with sessions().begin() as db:
            batch = auto_build.reserve_correction_batch(db, "default", "correction")
            db.add(
                CorrectionProposal(
                    id="auto",
                    project_id="default",
                    owner_id="owner",
                    target="concept:test",
                    patch="patch",
                    original="",
                    diff="",
                    reason="reason",
                    status="auto_applied",
                    auto_applied=True,
                    batch_id=batch,
                )
            )
        assert upload(client, auth, "default", "batch.md", "batch").status_code == 200
        auto_build.process_due_pending_builds(datetime.now(UTC))
        (job,) = _jobs(client).values()
        assert job["batch_id"] == batch
        _publish(root, 1, build_type="full")
        assert upload_extraction.post_build_hook() == 0
        _publish(root, 2, batch_id=batch, status="failed")
        assert upload_extraction.post_build_hook() == 0
        _publish(root, 3, batch_id=batch)
        assert upload_extraction.post_build_hook() == 1


def _mock_extraction_graph(
    monkeypatch, doc_path, *, crash=False, unsafe=False, page_size=1, document=None
):
    """Use the real extractor and corrections with a deterministic graph/model boundary."""
    import os

    from semantica_dataagent import (
        corrections,
        discovery_doc_source,
        knowledge,
        knowledge_synthesizer,
    )
    from semantica_dataagent.discovery_api import _read_discovery_config
    from semantica_dataagent.semantic_overrides import GateReport

    assert _read_discovery_config("default")
    monkeypatch.setattr(
        knowledge,
        "describe",
        lambda **kwargs: (
            [{"ref": "table:shop.orders", "fields": [{"name": "order_id"}]}]
            if document is not None
            else []
        ),
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda *args: object())

    recovery_queries = (
        "MATCH (m:SDAReconciliationBackfill",
        "MATCH (c:SDAConcept",
        "MATCH (n:SDAEntity",
        "MATCH (owner:SDAEntity",
        "MATCH (e:SDAEvidence",
        "MATCH (d:SDADocument {generation:$generation, ref:$doc_ref})",
    )

    def execute(graph, query, parameters):
        # Only the upload's chunk reader carries extraction data. Classify it
        # first so recovery lookups cannot bypass the exact parameter checks.
        if "source_file:$doc_path" in query:
            assert parameters["doc_path"] == doc_path
            assert parameters["limit"] == page_size + 1
            assert parameters["cursor"] in (None, "chunk:000")
            return [
                {
                    "document_ref": "document:auto/definitions.md",
                    "chunk_ref": f"chunk:{index:03}",
                    "section": f"Section {index}",
                    "content": (
                        document
                        if document is not None
                        else "Revenue definitions. Contact owner@example.com."
                    ),
                    "document_safe": not unsafe,
                    **(
                        {
                            "shape_text": document,
                            "category": "operations",
                            "section_ref": "section:" + f"{index:064x}",
                        }
                        if document is not None
                        else {}
                    ),
                }
                for index in range(1 if document is not None else 2)
                if parameters["cursor"] is None or index == 1
            ]
        # Crash replay reconciles against generation context this fake does not
        # model. Empty rows are deterministic; anything unknown stays loud.
        if document is not None and "MATCH (c:SDAConcept" in query:
            return [{"ref": "concept:orders", "name": "订单"}]
        if any(marker in query for marker in recovery_queries):
            return []
        raise AssertionError(f"unexpected knowledge query: {query!r}")

    monkeypatch.setattr(knowledge, "execute", execute)
    monkeypatch.setattr(
        knowledge_synthesizer, "resolve_llm_provider", lambda *args, **kwargs: {}
    )
    calls = []

    def model(provider, prompt, payload, **kwargs):
        assert "owner@example.com" not in str(payload)
        calls.append(payload)
        return {
            "proposals": [
                {
                    "chunk_index": 0,
                    "reason": "From document",
                    "structured_patch": {
                        "version": 1,
                        "concepts": {
                            f"concept-{index:02}": {"name": f"Name {index}"}
                            for index in range(22)
                        },
                    },
                }
            ]
        }

    monkeypatch.setattr(knowledge_synthesizer, "invoke_llm_json", model)
    monkeypatch.setattr(
        discovery_doc_source, "run_l1_gate", lambda **kwargs: GateReport(passed=True)
    )
    monkeypatch.setattr(
        corrections, "run_l1_gate", lambda **kwargs: GateReport(passed=True)
    )
    monkeypatch.setattr(corrections, "_ontology_mapping_schema", lambda *args: {})
    if crash:
        propose = corrections.propose_in_project

        def stop_after_first_proposal(*args, **kwargs):
            propose(*args, **kwargs)
            os._exit(77)

        monkeypatch.setattr(
            corrections, "propose_in_project", stop_after_first_proposal
        )
    return calls


@pytest.mark.parametrize(
    ("body", "shape", "route", "calls", "targets"),
    [
        (
            DICTIONARY,
            "data_dictionary",
            "markdown_tables",
            [],
            {"field:shop.orders.order_id", "field:shop.orders.created_at"},
        ),
        (
            METRICS.replace("| concept_ref |", "| concept_ref | 描述 |")
            .replace("| --- |\n| 订单数", "| --- | --- |\n| 订单数")
            .replace("| orders |", "| orders | 数据来自订单表 |"),
            "metric_list",
            "markdown_tables+llm_semantics",
            ["metric"],
            {"metric:order_count"},
        ),
        (POLICY, "policy", "llm_reconciliation", ["reconcile"], set()),
        (NARRATIVE, "narrative", "llm_reconciliation", ["reconcile"], set()),
        (FAQ, "faq", "no_slot", [], set()),
        ("备忘。", "narrative", "llm_reconciliation", ["classify", "reconcile"], set()),
    ],
)
def test_upload_worker_routes_by_document_shape(
    tmp_path,
    monkeypatch,
    body,
    shape,
    route,
    calls,
    targets,
):
    import json

    from semantica_dataagent import (
        document_shape,
        knowledge_synthesizer,
        project_context,
        upload_extraction,
    )
    from semantica_dataagent.db import (
        CorrectionProposal,
        CoverageStatement,
        DocumentExtractionWatermark,
        ProjectSetting,
        sessions,
    )

    client, auth = _start(tmp_path, monkeypatch)
    with client:
        configure_upload_window(client, tmp_path)
        assert (
            upload(client, auth, "default", "definitions.md", body).status_code == 200
        )
        with sessions().begin() as db:
            db.merge(
                ProjectSetting(
                    project_id="default",
                    key=project_context.DISCOVERY_DOC_SOURCE_MAX_CHUNKS_KEY,
                    value="1",
                )
            )
        _publish(tmp_path / "sources", 1, build_type="full")
        assert upload_extraction.post_build_hook() == 1
        (path,) = _jobs(client)
        _mock_extraction_graph(monkeypatch, path, document=body)
        observed = []

        def model(_provider, prompt, payload, **_kwargs):
            if prompt == document_shape.SHAPE_PROMPT:
                observed.append("classify")
                raise RuntimeError("classifier unavailable")
            if "rows" in payload:
                observed.append("metric")
                return {
                    "proposals": [
                        {
                            "row": 0,
                            "description": "来自订单表",
                            "expression": "1",
                        }
                    ]
                }
            observed.append("reconcile")
            return {"proposals": []}

        monkeypatch.setattr(knowledge_synthesizer, "invoke_llm_json", model)
        if shape in {"data_dictionary", "faq"}:
            monkeypatch.setattr(
                knowledge_synthesizer,
                "resolve_llm_provider",
                lambda *args, **kwargs: None,
            )
        assert upload_extraction.work_once()
        job = _jobs(client)[path]
        assert job["status"] == "succeeded", job["message"]
        assert f"shape={shape}, route={route}" in job["message"]
        assert observed == calls
        if body == "备忘。":
            assert "method=fallback, features=classifier_failed" in job["message"]
        with sessions()() as db:
            proposals = db.query(CorrectionProposal).all()
            assert {proposal.target for proposal in proposals} == targets
            assert all(proposal.source == "discovery" for proposal in proposals)
            for proposal in proposals:
                report = json.loads(proposal.gate_report)
                hard_gates = report["hard_gates"]
                for name in ("anchor", "numeric"):
                    assert hard_gates[name]["status"] == "exempt"
                for name in ("structure", "reference"):
                    assert hard_gates[name]["passed"] is True
                    assert "status" not in hard_gates[name]
                if route.startswith("markdown_tables"):
                    assert report["fidelity"]["status"] == "exempt"
                else:
                    assert report["fidelity"]["status"] == "skipped"
            if shape == "metric_list":
                (proposal,) = proposals
                entry = json.loads(proposal.structured_patch)["metrics"]["order_count"]
                assert entry["expression"] == "COUNT(order_id)"
                assert entry["description"] == "全部订单\n来自订单表"
            records = db.query(CoverageStatement).all()
            if shape == "faq":
                (record,) = records
                assert record.disposition == "no_slot"
                assert record.evidence["reason"] == "FAQ 形态，无结构化承载"
                (mark,) = db.query(DocumentExtractionWatermark).all()
                assert mark.disposition == [
                    {"decision": "no_slot", "reason": record.evidence["reason"]}
                ]
            else:
                assert records == []


def test_worker_pages_and_replays_after_process_exit(tmp_path, monkeypatch):
    import subprocess
    import sys
    from pathlib import Path

    from semantica_dataagent import project_context, upload_extraction
    from semantica_dataagent.db import (
        CorrectionProposal,
        DocumentExtractionWatermark,
        ProjectSetting,
        sessions,
    )

    client, auth = _start(tmp_path, monkeypatch)
    with client:
        configure_upload_window(client, tmp_path)
        root = tmp_path / "sources"
        assert (
            upload(client, auth, "default", "definitions.md", "definitions").status_code
            == 200
        )
        with sessions().begin() as db:
            db.merge(
                ProjectSetting(
                    project_id="default",
                    key=project_context.DISCOVERY_DOC_SOURCE_MAX_CHUNKS_KEY,
                    value="1",
                )
            )
        _publish(root, 1, build_type="full")
        assert upload_extraction.post_build_hook() == 1
        (path,) = _jobs(client)
        script = """
import sys
from pytest import MonkeyPatch
sys.path.insert(0, sys.argv[1])
from test_upload_extraction import _mock_extraction_graph
from semantica_dataagent.upload_extraction import work_once
_mock_extraction_graph(MonkeyPatch(), sys.argv[2], crash=True)
work_once()
"""
        process = subprocess.run(
            [sys.executable, "-c", script, str(Path(__file__).parent), path],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert process.returncode == 77, (process.stdout, process.stderr)
        assert _jobs(client)[path]["status"] == "running"
        with sessions()() as db:
            (first,) = db.query(CorrectionProposal).all()
            original = first.id
            assert not db.query(DocumentExtractionWatermark).all()

        calls = _mock_extraction_graph(monkeypatch, path)
        assert upload_extraction.work_once()
        assert calls == [], "the interrupted batch must be replayed from SQLite"
        assert _jobs(client)[path]["status"] == "queued"
        with sessions()() as db:
            assert db.query(CorrectionProposal).count() == 20
            assert db.get(CorrectionProposal, original)
        assert upload_extraction.work_once()
        assert calls == [], "the document budget also applies to later pages"
        assert _jobs(client)[path]["status"] == "succeeded"
        with sessions()() as db:
            assert db.query(CorrectionProposal).count() == 20
            marks = db.query(DocumentExtractionWatermark).all()
            assert len(marks) == 2
            assert {mark.chunk_ref for mark in marks} == {"chunk:000", "chunk:001"}
            assert {mark.section for mark in marks} == {"Section 0", "Section 1"}
            assert len({mark.chunk_sha256 for mark in marks}) == 1
            assert {mark.doc_path for mark in marks} == {path}
            first_mark = next(mark for mark in marks if mark.chunk_ref == "chunk:000")
            assert original in {
                entry["proposal_id"] for entry in first_mark.disposition
            }


def test_worker_skips_document_before_sending_any_chunk(tmp_path, monkeypatch):
    from semantica_dataagent import project_context, upload_extraction
    from semantica_dataagent.db import ProjectSetting, sessions

    client, auth = _start(tmp_path, monkeypatch)
    with client:
        configure_upload_window(client, tmp_path)
        assert upload(client, auth, "default", "unsafe.md", "secret").status_code == 200
        with sessions().begin() as db:
            db.merge(
                ProjectSetting(
                    project_id="default",
                    key=project_context.DISCOVERY_DOC_SOURCE_MAX_CHUNKS_KEY,
                    value="1",
                )
            )
        _publish(tmp_path / "sources", 1, build_type="full")
        assert upload_extraction.post_build_hook() == 1
        (path,) = _jobs(client)
        calls = _mock_extraction_graph(monkeypatch, path, unsafe=True)
        assert upload_extraction.work_once()
        assert _jobs(client)[path]["status"] == "skipped"
        assert calls == []


def test_empty_database_has_one_migration_head_and_unique_chunk_identity(
    tmp_path, monkeypatch
):
    import sqlite3

    import pytest
    from alembic.script import ScriptDirectory

    from semantica_dataagent.cli import _migration_config

    configure(tmp_path, monkeypatch)
    heads = ScriptDirectory.from_config(_migration_config()).get_heads()
    assert len(heads) == 1, heads
    (head,) = heads
    with sqlite3.connect(tmp_path / "app.db") as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (head,)
        ]
        insert = """
            INSERT INTO document_extraction_watermarks
              (project_id, doc_path, chunk_ref, section, chunk_sha256,
               content_version, disposition)
            VALUES (?, ?, ?, 'section', 'same-body', 'version', '[]')
        """
        identity = ("default", "a.md", "chunk1")
        db.execute(insert, identity)
        db.execute(insert, ("default", "b.md", "chunk1"))
        db.execute(insert, ("default", "a.md", "chunk2"))
        db.execute(insert, ("another", "a.md", "chunk1"))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(insert, identity)
        columns = {
            row[1]
            for row in db.execute("PRAGMA table_info(document_extraction_watermarks)")
        }
        assert "generation" not in columns
        triggers = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        }
        assert "delete_generation_document_extraction_watermarks" not in triggers
        assert db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='conflict_records'"
        ).fetchone() == ("conflict_records",)


def test_watermark_is_scoped_by_chunk_content_not_generation(tmp_path, monkeypatch):
    from sqlalchemy import delete
    from test_auto_build import configure

    from semantica_dataagent.db import DocumentExtractionWatermark, sessions
    from semantica_dataagent.upload_extraction import watermark_processed

    configure(tmp_path, monkeypatch)
    chunk = {
        "chunk_ref": "chunk:001",
        "section": "退款",
        "chunk_sha256": "sha-v1",
        "upload_content_version": "version-1",
        "upload_generation": "published_1",
    }
    other = {
        "chunk_ref": "chunk:002",
        "section": "退款",
        "chunk_sha256": "sha-v1",
        "upload_content_version": "version-1",
        "upload_generation": "published_1",
    }
    with sessions().begin() as db:
        db.add(
            DocumentExtractionWatermark(
                project_id="default",
                doc_path="knowledge/refund.md",
                chunk_ref=chunk["chunk_ref"],
                section=chunk["section"],
                chunk_sha256=chunk["chunk_sha256"],
                content_version=chunk["upload_content_version"],
                disposition=[],
            )
        )
        db.add(
            DocumentExtractionWatermark(
                project_id="default",
                doc_path="knowledge/refund.md",
                chunk_ref=other["chunk_ref"],
                section=other["section"],
                chunk_sha256=other["chunk_sha256"],
                content_version=other["upload_content_version"],
                disposition=[],
            )
        )
    with sessions()() as db:
        assert watermark_processed(db, "default", "knowledge/refund.md", chunk)
        assert watermark_processed(
            db,
            "default",
            "knowledge/refund.md",
            {**chunk, "upload_generation": "published_2"},
        )
        assert not watermark_processed(
            db,
            "default",
            "knowledge/refund.md",
            {**chunk, "upload_content_version": "version-2"},
        )
        assert watermark_processed(db, "default", "knowledge/refund.md", other)
        assert not watermark_processed(
            db,
            "default",
            "knowledge/refund.md",
            {**other, "chunk_sha256": "sha-v2"},
        )
    with sessions().begin() as db:
        db.execute(delete(DocumentExtractionWatermark))
    with sessions()() as db:
        assert not watermark_processed(db, "default", "knowledge/refund.md", chunk)


def test_retrigger_document_clears_watermarks_and_queues_a_job(tmp_path, monkeypatch):
    from semantica_dataagent import upload_extraction
    from semantica_dataagent.db import DocumentExtractionWatermark, sessions

    client, auth = _start(tmp_path, monkeypatch)
    with client:
        configure_upload_window(client, tmp_path)
        assert upload(client, auth, "default", "retry.md", "retry").status_code == 200
        assert upload_extraction.post_build_hook() == 0
        _publish(tmp_path / "sources", 1, build_type="full")
        assert upload_extraction.post_build_hook() == 1
        (job,) = _jobs(client).values()
        with sessions().begin() as db:
            db.add(
                DocumentExtractionWatermark(
                    project_id="default",
                    doc_path=job["doc_path"],
                    chunk_ref="chunk:001",
                    section="retry",
                    chunk_sha256="sha",
                    content_version="v1",
                    disposition=[],
                )
            )

        queued = upload_extraction.retrigger_document(
            "default", job["doc_path"], "tester"
        )
        assert queued.doc_path == job["doc_path"]
        assert queued.status == "queued"
        with sessions()() as db:
            assert (
                db.get(
                    DocumentExtractionWatermark,
                    ("default", job["doc_path"], "chunk:001"),
                )
                is None
            )


def test_failed_page_can_be_recovered_without_reupload(tmp_path, monkeypatch):
    from semantica_dataagent import (
        knowledge_synthesizer,
        project_context,
        upload_extraction,
    )
    from semantica_dataagent.db import (
        DocumentExtractionWatermark,
        ProjectSetting,
        sessions,
    )

    client, auth = _start(tmp_path, monkeypatch)
    with client:
        configure_upload_window(client, tmp_path)
        assert upload(client, auth, "default", "retry.md", "retry").status_code == 200
        with sessions().begin() as db:
            db.merge(
                ProjectSetting(
                    project_id="default",
                    key=project_context.DISCOVERY_DOC_SOURCE_MAX_CHUNKS_KEY,
                    value="2",
                )
            )
            db.merge(
                ProjectSetting(
                    project_id="default",
                    key=project_context.DISCOVERY_DOC_SOURCE_MAX_CHARS_KEY,
                    value="30",
                )
            )
        _publish(tmp_path / "sources", 1, build_type="full")
        assert upload_extraction.post_build_hook() == 1
        (path,) = _jobs(client)
        _mock_extraction_graph(monkeypatch, path, page_size=2)
        attempts = []

        def fail_first_batch(*args, **kwargs):
            attempts.append(args)

        with monkeypatch.context() as patch:
            patch.setattr(knowledge_synthesizer, "invoke_llm_json", fail_first_batch)
            assert upload_extraction.work_once()
        # The batch is re-asked once with the failure diagnostic before the page
        # is marked failed, so a single failed batch costs two provider calls.
        assert len(attempts) == 2
        job = _jobs(client)[path]
        assert (job["status"], job["stage"]) == ("failed", "extraction")
        with sessions()() as db:
            assert db.query(DocumentExtractionWatermark).count() == 0
        assert upload(client, auth, "default", "retry.md", "changed").status_code == 200
        _publish(tmp_path / "sources", 2)
        assert client.post("/api/v1/documents/extraction-jobs/recover").json() == {
            "queued": 1
        }
        assert _jobs(client)[path]["generation"] == "published_1"
        assert upload_extraction.work_once()
        assert _jobs(client)[path]["status"] == "succeeded"


def _publish_generated(root, serial, content):
    import json

    from semantica_dataagent import knowledge
    from semantica_dataagent.canonical import Record
    from semantica_dataagent.db import Build, sessions

    generation = _publish(root, serial)
    with sessions().begin() as db:
        build = db.query(Build).filter_by(generation=generation).one()
        record = Record(
            "document",
            {
                "category": "auto",
                "path": "metrics.md",
                "content": content,
                "generated": True,
            },
            "overrides/semantic_overrides.yaml",
            "knowledge/auto/path/metrics.md/metrics.md",
        )
        build.generated_origin_manifest = json.dumps(
            knowledge.generated_origin_manifest([record], build.id)
        )
    return generation


def test_generated_copy_is_skipped_until_the_project_publishes_new_bytes(
    tmp_path, monkeypatch, caplog
):
    from hashlib import sha256

    from semantica_dataagent import knowledge, upload_extraction
    from semantica_dataagent.db import Project, sessions

    client, auth = _start(tmp_path, monkeypatch)
    with client:
        configure_upload_window(client, tmp_path)
        assert upload(client, auth, "default", "seed.md", "# Seed").status_code == 200
        root = tmp_path / "sources"
        generation = _publish_generated(root, 1, "# Generated\n")

        with sessions().begin() as db:
            db.add(Project(id="other", name="Other", type="warehouse"))
        assert knowledge.published_generated_origins("other", generation) == {}
        documents = {"knowledge/auto/copy.md": b"# Generated\n"}
        assert upload_extraction.filter_generated_upload(
            "other", documents, "owner"
        ) == (
            documents,
            [],
        )

        response = upload(client, auth, "default", "copy.md", "# Generated\r\n")
        assert response.status_code == 200
        copy_path = "knowledge/auto/path/copy.md/copy.md"
        assert response.json()["skipped_generated"] == [copy_path]
        assert response.json()["message"] == "派生附件已跳过"
        assert response.json()["commit"] is None
        assert not (root / copy_path).exists()
        assert set(_jobs(client)) == {"knowledge/auto/path/seed.md/seed.md"}

        caplog.set_level("INFO", logger="semantica_dataagent.audit")
        response = upload(client, auth, "default", "metrics.md", "# Edited\n")
        assert response.status_code == 200
        (audit,) = [
            record.audit for record in caplog.records if hasattr(record, "audit")
        ]
        edited_path = "knowledge/auto/path/metrics.md/metrics.md"
        assert audit["action"] == "generated_document_path_reused"
        assert audit["target_id"] == "default"
        assert audit["details"] == {
            "path_sha256": sha256(edited_path.encode()).hexdigest()
        }
        assert set(_jobs(client)) == {
            "knowledge/auto/path/seed.md/seed.md",
            edited_path,
        }

        _publish_generated(root, 2, "# Updated\n")
        response = upload(client, auth, "default", "old.md", "# Generated\n")
        assert response.status_code == 200
        assert set(_jobs(client)) == {
            "knowledge/auto/path/seed.md/seed.md",
            edited_path,
            "knowledge/auto/path/old.md/old.md",
        }


def test_legacy_journal_filters_verified_git_blobs(tmp_path, monkeypatch):
    import hashlib
    import json

    from semantica_dataagent import knowledge, source_directory, upload_extraction
    from semantica_dataagent.db import Build, User, sessions
    from semantica_dataagent.storage_errors import StorageUnavailable

    client, auth = _start(tmp_path, monkeypatch)
    with client:
        configure_upload_window(client, tmp_path)
        assert upload(client, auth, "default", "seed.md", "# Seed").status_code == 200
        root = tmp_path / "sources"
        generation = _publish_generated(root, 1, "# Generated\n")
        source_key = "knowledge/auto/index.md"
        other_key = "knowledge/other/index.md"
        generated_keys = [source_key, other_key]
        with sessions().begin() as db:
            user = db.query(User).filter_by(role="admin").one()
            requester_id, author = user.id, user.name
            build = db.query(Build).filter_by(generation=generation).one()
            build.generated_files = json.dumps(generated_keys)
            build.generated_origin_manifest = None
        target = "knowledge/auto"
        files = {
            "legacy-copy.md": b"\xef\xbb\xbf# Generated\r\n",
            "manual.md": b"# Handwritten",
        }
        journal = root / ".git" / upload_extraction._UPLOAD_JOURNAL
        journal.write_text(
            json.dumps(
                {
                    "parent": source_directory.git(root, "rev-parse", "HEAD")
                    .decode()
                    .strip(),
                    "project_id": "default",
                    "requester_id": requester_id,
                    "author": author,
                    "subject_prefix": "上传知识类 auto：",
                    "documents": {
                        f"{target}/{name}": hashlib.sha256(content).hexdigest()
                        for name, content in files.items()
                    },
                }
            )
        )
        commit = source_directory.upload(root, target, files, False, author)

        monkeypatch.setattr(knowledge, "read_graph", lambda values: object())

        def read_documents(graph, query, params):
            assert params == {
                "generation": generation,
                "generated_keys": generated_keys,
            }
            return [
                {
                    "category": "auto",
                    "path": "index.md",
                    "generated": True,
                    "source_key": source_key,
                    "source_file": "knowledge/auto/orders.md",
                    "content": "# Generated\n",
                },
                {
                    "category": "other",
                    "path": "index.md",
                    "generated": True,
                    "source_key": other_key,
                    "source_file": "knowledge/other/orders.md",
                    "content": "# Other index\n",
                },
            ]

        def fail_read(*args):
            raise StorageUnavailable("simulated graph failure")

        with monkeypatch.context() as patch:
            patch.setattr(knowledge, "execute", fail_read)
            with pytest.raises(StorageUnavailable):
                upload_extraction.reconcile_project("default")
        assert set(json.loads(journal.read_text())["documents"]) == {
            f"{target}/legacy-copy.md",
            f"{target}/manual.md",
        }

        with monkeypatch.context() as patch:
            patch.setattr(knowledge, "execute", lambda *args: read_documents(*args)[:1])
            with pytest.raises(
                StorageUnavailable, match="Published generated documents"
            ):
                upload_extraction.reconcile_project("default")
        with sessions()() as db:
            build = db.query(Build).filter_by(generation=generation).one()
            assert build.generated_origin_manifest is None

        def fail_registration(*args, **kwargs):
            raise RuntimeError("simulated registration failure")

        with monkeypatch.context() as patch:
            patch.setattr(knowledge, "execute", read_documents)
            patch.setattr(upload_extraction, "_record_hashes", fail_registration)
            with pytest.raises(RuntimeError, match="simulated registration failure"):
                upload_extraction.reconcile_project("default")
        saved = json.loads(journal.read_text())
        assert saved["generated_origins_checked"] is True
        assert set(saved["documents"]) == {f"{target}/manual.md"}
        # A later publication must not reclassify the verified, persisted intent.
        _publish_generated(root, 2, "# Handwritten")
        upload_extraction.reconcile_project("default")
        upload_extraction.reconcile_project("default")
        jobs = _jobs(client)
        assert set(jobs) == {
            "knowledge/auto/path/seed.md/seed.md",
            f"{target}/manual.md",
        }
        assert jobs[f"{target}/manual.md"]["source_commit"] == commit
        assert not journal.exists()


def test_prepare_failure_fallback_uses_filtered_documents(tmp_path, monkeypatch):
    from semantica_dataagent import upload_extraction

    client, auth = _start(tmp_path, monkeypatch)
    with client:
        configure_upload_window(client, tmp_path)
        assert upload(client, auth, "default", "seed.md", "# Seed").status_code == 200
        _publish_generated(tmp_path / "sources", 1, "# Generated\n")

        def fail(*args):
            raise OSError("journal write failed")

        monkeypatch.setattr(upload_extraction, "prepare_upload", fail)
        response = client.post(
            "/api/v1/source/upload",
            json={
                "category": "auto",
                "files": [
                    {"path": "copy.md", "content_base64": payload("# Generated\n")},
                    {"path": "manual.md", "content_base64": payload("# Handwritten")},
                ],
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["skipped_generated"] == ["knowledge/auto/copy.md"]
        assert set(_jobs(client)) == {
            "knowledge/auto/path/seed.md/seed.md",
            "knowledge/auto/manual.md",
        }


def test_replacement_preserves_existing_handwritten_file_when_copy_is_skipped(
    tmp_path, monkeypatch
):
    client, _ = _start(tmp_path, monkeypatch)
    with client:
        configure_upload_window(client, tmp_path)

        def put(files, **kwargs):
            return client.post(
                "/api/v1/source/upload",
                json={
                    "category": "auto",
                    "files": [
                        {"path": name, "content_base64": payload(content)}
                        for name, content in files.items()
                    ],
                    **kwargs,
                },
            )

        first = put({"manual.md": "# Original", "obsolete.md": "# Obsolete"})
        assert first.status_code == 200, first.text
        root = tmp_path / "sources"
        _publish_generated(root, 1, "# Generated")
        category = root / "knowledge" / "auto"
        skipped = put({"manual.md": "# Generated"}, replace=True)
        assert skipped.status_code == 200, skipped.text
        assert skipped.json()["commit"] is None
        assert {path.name for path in category.iterdir()} == {
            "manual.md",
            "obsolete.md",
        }

        replaced = put({"manual.md": "# Generated", "new.md": "# New"}, replace=True)
        assert replaced.status_code == 200, replaced.text
        assert replaced.json()["skipped_generated"] == ["knowledge/auto/manual.md"]
        assert {path.name for path in category.iterdir()} == {"manual.md", "new.md"}
        assert (category / "manual.md").read_text() == "# Original"
        assert (
            _jobs(client)["knowledge/auto/manual.md"]["source_commit"]
            == first.json()["commit"]
        )


import pytest


def _git_source(path):
    import subprocess

    path.mkdir(parents=True, exist_ok=True)
    (path / "README.md").write_text("# Source\n", encoding="utf-8")
    for args in (
        ["git", "init", "-q"],
        ["git", "add", "README.md"],
        [
            "git",
            "-c",
            "user.name=Init",
            "-c",
            "user.email=init@example.com",
            "commit",
            "-qm",
            "initial commit",
        ],
    ):
        subprocess.run(args, cwd=path, check=True)


@contextlib.contextmanager
def _start_upload(
    tmp_path, monkeypatch, text="\n\nRevenue is the total paid amount.\n"
):
    from semantica_dataagent import source_directory, upload_extraction
    from test_auto_build import configure_upload_window, upload

    monkeypatch.setattr(source_directory, "PROJECT_ROOT", tmp_path / "application")
    _git_source(tmp_path / "sources")
    client, auth = _start(tmp_path, monkeypatch)
    with client:
        configure_upload_window(client, tmp_path)
        response = upload(client, auth, "default", "definitions.md", text)
        assert response.status_code == 200, response.text
        _publish(tmp_path / "sources", 1, build_type="full")
        assert upload_extraction.post_build_hook() == 1
        (path,) = _jobs(client)
        yield client, auth, path


def _mock_conversion(
    monkeypatch,
    doc_path,
    respond,
    *,
    chunks=None,
    definitions=None,
    known_concepts=(),
    tables=(),
):
    """Drive one upload page through the real extractor with deterministic reads."""
    from semantica_dataagent import (
        corrections,
        discovery_doc_source,
        knowledge,
        knowledge_synthesizer,
    )
    from semantica_dataagent.semantic_overrides import GateReport

    chunks = list(
        chunks
        or [
            {
                "document_ref": "document:auto/definitions.md",
                "chunk_ref": "chunk:000",
                "section": "Revenue",
                "section_ref": "section:revenue",
                "content": "Revenue is the total paid amount.",
                "document_safe": True,
            }
        ]
    )
    definitions = dict(definitions or {})
    known = [dict(item) for item in known_concepts]
    monkeypatch.setattr(knowledge, "describe", lambda **kwargs: list(tables))
    monkeypatch.setattr(knowledge, "read_graph", lambda *args: object())
    recovery_queries = (
        "MATCH (m:SDAReconciliationBackfill",
        "MATCH (c:SDAConcept",
        "MATCH (n:SDAEntity",
        "MATCH (owner:SDAEntity",
        "MATCH (e:SDAEvidence",
        "MATCH (d:SDADocument {generation:$generation, ref:$doc_ref})",
    )

    def execute(graph, query, parameters):
        if "source_file:$doc_path" in query:
            assert parameters["doc_path"] == doc_path
            if parameters.get("cursor") not in (None, "chunk:000"):
                return []
            return [dict(chunk) for chunk in chunks]
        if "RETURN c.ref AS ref, c.name AS name" in query:
            return known
        if "AS definition" in query:
            definition = definitions.get(parameters.get("target"))
            return [{"definition": dict(definition)}] if definition else []
        if any(marker in query for marker in recovery_queries):
            return []
        if "MATCH (c:SDAConcept {generation:$generation})" in query:
            return []
        raise AssertionError(f"unexpected knowledge query: {query!r}")

    monkeypatch.setattr(knowledge, "execute", execute)
    monkeypatch.setattr(
        knowledge_synthesizer, "resolve_llm_provider", lambda *args, **kwargs: {}
    )
    calls = []

    def invoke(provider, prompt, payload, **kwargs):
        calls.append({"provider": provider, "prompt": prompt, "payload": payload})
        return respond(prompt, payload, len(calls) - 1)

    monkeypatch.setattr(knowledge_synthesizer, "invoke_llm_json", invoke)
    monkeypatch.setattr(
        discovery_doc_source, "run_l1_gate", lambda **kwargs: GateReport(passed=True)
    )
    monkeypatch.setattr(
        corrections, "run_l1_gate", lambda **kwargs: GateReport(passed=True)
    )
    monkeypatch.setattr(corrections, "_ontology_mapping_schema", lambda *args: {})
    return calls


def _create_proposal(item):
    return {"proposals": [{"chunk_index": 0, "reason": "From document", **item}]}


def _created_concept(
    quote, *, description=None, doc_ref="document:auto/definitions.md"
):
    entry = {"name": "收入"}
    if description is not None:
        entry["description"] = description
    return {
        "action": "create",
        "chunk_index": 0,
        "doc_ref": doc_ref,
        "section_ref": "section:revenue",
        "statement": quote,
        "source_quote": quote,
        "structured_patch": {"version": 1, "concepts": {"revenue": entry}},
    }


def _configure_fidelity_verifier(
    *, provider_id="verifier", model="glm-5.3-flash#claude"
):
    from semantica_dataagent import project_context
    from semantica_dataagent.db import ProjectSetting, sessions

    with sessions().begin() as db:
        db.merge(
            ProjectSetting(
                project_id="default",
                key=project_context.FIDELITY_PROVIDER_ID_KEY,
                value=provider_id,
            )
        )
        db.merge(
            ProjectSetting(
                project_id="default",
                key=project_context.FIDELITY_MODEL_KEY,
                value=model,
            )
        )


def _independent_provider_resolver(monkeypatch):
    from semantica_dataagent import knowledge_synthesizer

    def resolve(project_id, *, source_type="manual", provider_id=None, model=None):
        if provider_id == "verifier":
            return {
                "id": "verifier",
                "name": "verifier",
                "model": model or "glm-5.3-flash#claude",
                "base_url": "http://verifier.invalid",
                "type": "openai-completions",
                "api_key": "",
            }
        return {
            "id": "generator",
            "name": "generator",
            "model": "deepseek-v4.1-flash-0.4#claude",
            "base_url": "http://generator.invalid",
            "type": "openai-completions",
            "api_key": "",
        }

    monkeypatch.setattr(knowledge_synthesizer, "resolve_llm_provider", resolve)


def _is_fidelity_prompt(prompt):
    from semantica_dataagent import fidelity_gate

    return prompt in fidelity_gate.TICKET_PROMPTS.values()


def test_upload_candidate_passing_all_gates_auto_applies(tmp_path, monkeypatch):
    import json

    from semantica_dataagent import gates
    from semantica_dataagent.db import CorrectionProposal, sessions

    quote = "Revenue is the total paid amount."
    with _start_upload(tmp_path, monkeypatch) as (client, _, path):
        _mock_conversion(
            monkeypatch,
            path,
            lambda prompt, payload, index: _create_proposal(_created_concept(quote)),
        )
        from semantica_dataagent import upload_extraction

        assert upload_extraction.work_once()
        job = _jobs(client)[path]
        assert job["status"] == "succeeded", job
        with sessions()() as db:
            proposals = db.query(CorrectionProposal).all()
            assert [row.target for row in proposals] == ["concept:revenue"]
            row = proposals[0]
            assert (row.status, row.approval_tier) == ("auto_applied", "auto")
            report = json.loads(row.gate_report)
            hard = report["hard_gates"]
            assert set(gates.HARD_GATES) <= set(hard)
            assert all(hard[name]["passed"] for name in gates.HARD_GATES)
            assert report["auto_apply_decision"]["reason"] == "validated_addition"
            assert report["fidelity"] == {
                "status": "skipped",
                "reason": "provider_unconfigured",
                "tickets": [],
            }
            assert not report.get("build_deferred")


def test_upload_fidelity_three_tickets_pass_and_are_metered(tmp_path, monkeypatch):
    import json

    from semantica_dataagent import (
        discovery_doc_source,
        fidelity_gate,
        upload_extraction,
    )
    from semantica_dataagent.db import CorrectionProposal, sessions
    from semantica_dataagent.knowledge_synthesizer import LLMJsonResult

    quote = "Revenue is the total paid amount."
    with _start_upload(tmp_path, monkeypatch) as (_, _, path):

        def respond(prompt, payload, index):
            if prompt in fidelity_gate.TICKET_PROMPTS.values():
                return LLMJsonResult(
                    {
                        "verdict": "pass",
                        "evidence": "Revenue is the total paid amount.",
                    },
                    meta={"input_tokens": 10, "output_tokens": 2},
                )
            return _create_proposal(_created_concept(quote))

        calls = _mock_conversion(monkeypatch, path, respond)
        _configure_fidelity_verifier()
        _independent_provider_resolver(monkeypatch)
        real = discovery_doc_source.run_document_source
        captured = {}

        def capture(*args, **kwargs):
            result = real(*args, **kwargs)
            captured["result"] = result
            return result

        monkeypatch.setattr(discovery_doc_source, "run_document_source", capture)
        assert upload_extraction.work_once()

        fidelity_calls = [call for call in calls if _is_fidelity_prompt(call["prompt"])]
        assert len(fidelity_calls) == 3
        for call in fidelity_calls:
            assert call["provider"]["id"] == "verifier"
            assert set(call["payload"]) == {
                "entry",
                "source_quote",
                "source_context",
            }
            serialized = json.dumps(call["payload"], ensure_ascii=False)
            for forbidden in ("action", "reason", "difference"):
                assert f'"{forbidden}"' not in serialized
        assert captured["result"].counts["doc_llm_input_tokens"]["count"] == 30
        assert captured["result"].counts["doc_llm_output_tokens"]["count"] == 6
        with sessions()() as db:
            (row,) = db.query(CorrectionProposal).all()
            assert (row.status, row.approval_tier) == ("auto_applied", "auto")
            report = json.loads(row.gate_report)
            fidelity = report["fidelity"]
            assert fidelity["status"] == "passed"
            assert fidelity["model"] == "glm-5.3-flash#claude"
            assert fidelity["generator"]["model"] == "deepseek-v4.1-flash-0.4#claude"
            assert len(fidelity["tickets"]) == 3
            for ticket in fidelity["tickets"]:
                assert set(ticket) >= {
                    "ticket",
                    "verdict",
                    "evidence",
                    "model",
                    "prompt_version",
                }
                assert ticket["verdict"] == "pass"
                assert ticket["evidence"]
                assert ticket["model"] == "glm-5.3-flash#claude"


def test_upload_fidelity_failure_repairs_only_that_item(tmp_path, monkeypatch):
    import json

    from semantica_dataagent import fidelity_gate, upload_extraction
    from semantica_dataagent.db import CorrectionProposal, sessions

    quote = "Revenue is the total paid amount."
    bad = _created_concept(
        quote, description="收入是扣除退款后的净额，与已支付总额不一致"
    )
    fixed = _created_concept(
        quote, description="收入是订单已支付总额，与原文口径保持一致"
    )
    repairs = []

    def respond(prompt, payload, index):
        if "repair" in payload:
            repairs.append(payload["repair"]["reason"])
            return {"done": True, "proposal": fixed}
        if _is_fidelity_prompt(prompt):
            entry = payload["entry"]
            if (
                prompt == fidelity_gate.TICKET_PROMPTS[fidelity_gate.TICKET_FORWARD]
                and entry.get("description")
                == "收入是扣除退款后的净额，与已支付总额不一致"
            ):
                return {"verdict": "fail", "evidence": ""}
            return {"verdict": "pass", "evidence": "条目各字段均可在原文找到依据"}
        return _create_proposal(bad)

    with _start_upload(tmp_path, monkeypatch) as (_, _, path):
        calls = _mock_conversion(monkeypatch, path, respond)
        _configure_fidelity_verifier()
        _independent_provider_resolver(monkeypatch)
        assert upload_extraction.work_once()

        assert repairs
        assert repairs[0]["code"] == "fidelity_mismatch"
        assert "forward" in repairs[0]["detail"]
        verifier_calls = [call for call in calls if _is_fidelity_prompt(call["prompt"])]
        assert len(verifier_calls) == 6
        assert all(call["provider"]["id"] == "verifier" for call in verifier_calls)
        with sessions()() as db:
            (row,) = db.query(CorrectionProposal).all()
            assert row.status == "auto_applied"
            patch = json.loads(row.structured_patch)
            assert (
                patch["concepts"]["revenue"]["description"]
                == "收入是订单已支付总额，与原文口径保持一致"
            )
            report = json.loads(row.gate_report)
            assert report["fidelity"]["status"] == "passed"


@pytest.mark.parametrize(
    ("content", "item", "fixed"),
    [
        (
            "Revenue is the total paid amount.",
            _created_concept("Revenue is total income."),
            _created_concept("Revenue is the total paid amount."),
        ),
        (
            "退款窗口为 30 天，超过七天无理由政策要求的上限。",
            _created_concept(
                "退款窗口为 30 天，超过七天无理由政策要求的上限。",
                description="退款窗口为 31 天，超过七天无理由政策要求的上限。",
            ),
            _created_concept(
                "退款窗口为 30 天，超过七天无理由政策要求的上限。",
                description="退款窗口为 30 天，超过七天无理由政策要求的上限。",
            ),
        ),
    ],
    ids=["anchor-rewrite", "numeric-mismatch"],
)
def test_upload_gate_failure_is_repaired_before_auto_apply(
    tmp_path, monkeypatch, content, item, fixed
):
    from semantica_dataagent.db import CorrectionProposal, sessions

    chunk = {
        "document_ref": "document:auto/definitions.md",
        "chunk_ref": "chunk:000",
        "section": "Revenue",
        "section_ref": "section:revenue",
        "content": content,
        "document_safe": True,
    }

    def respond(prompt, payload, index):
        if "repair" in payload:
            # The repair prompt ships the failed item and the source chunk.
            assert payload["repair"]["proposal"]["structured_patch"]
            assert payload["chunks"] == [content]
            return {"done": True, "proposal": fixed}
        return _create_proposal(item)

    with _start_upload(tmp_path, monkeypatch) as (_, _, path):
        calls = _mock_conversion(monkeypatch, path, respond, chunks=[chunk], tables=())
        from semantica_dataagent import upload_extraction

        assert upload_extraction.work_once()
        assert len(calls) == 2, calls
        with sessions()() as db:
            (row,) = db.query(CorrectionProposal).all()
            assert row.status == "auto_applied"
            assert row.target == "concept:revenue"


def test_upload_gate_failure_after_two_repairs_is_rejected_and_counted(
    tmp_path, monkeypatch
):
    from semantica_dataagent import discovery_doc_source, upload_extraction
    from semantica_dataagent.db import CorrectionProposal, sessions

    bad = _created_concept("Revenue is total income.")

    def respond(prompt, payload, index):
        if "repair" in payload:
            return {"done": True, "proposal": bad}
        return _create_proposal(bad)

    with _start_upload(tmp_path, monkeypatch) as (client, _, path):
        calls = _mock_conversion(monkeypatch, path, respond)
        real = discovery_doc_source.run_document_source
        captured = {}

        def capture(*args, **kwargs):
            result = real(*args, **kwargs)
            captured["result"] = result
            return result

        monkeypatch.setattr(discovery_doc_source, "run_document_source", capture)
        assert upload_extraction.work_once()
        assert len(calls) == 3, calls
        result = captured["result"]
        assert result.counts["doc_gate_rejections"]["count"] == 1
        assert "未通过确定性门禁已拒收：concept:revenue" in result.message
        assert [draft.decision for draft in result.drafts] == ["rejected"]
        assert result.drafts[0].reason.startswith("anchor_not_found")
        job = _jobs(client)[path]
        assert job["status"] == "failed", job
        assert "deferred_item" in job["message"]
        with sessions()() as db:
            assert db.query(CorrectionProposal).count() == 0


def test_upload_metric_reference_failure_is_repaired_to_pending(tmp_path, monkeypatch):
    import json

    from semantica_dataagent.db import CorrectionProposal, sessions

    quote = "付费订单数按订单编号去重统计。"
    chunk = {
        "document_ref": "document:auto/definitions.md",
        "chunk_ref": "chunk:000",
        "section": "Revenue",
        "section_ref": "section:revenue",
        "content": quote,
        "document_safe": True,
    }
    entry = {
        "name": "付费订单数",
        "expression": "COUNT(*)",
        "table": "shop.dwd_orders",
        "dialect": "doris",
    }

    def item(concept_ref):
        patch = {**entry}
        if concept_ref is not None:
            patch["concept_ref"] = concept_ref
        return {
            "action": "create",
            "chunk_index": 0,
            "doc_ref": "document:auto/definitions.md",
            "section_ref": "section:revenue",
            "statement": quote,
            "source_quote": quote,
            "structured_patch": {"version": 1, "metrics": {"paid_orders": patch}},
        }

    def respond(prompt, payload, index):
        if "repair" in payload:
            return {"done": True, "proposal": item("orders")}
        return _create_proposal(item(None))

    with _start_upload(tmp_path, monkeypatch) as (_, _, path):
        calls = _mock_conversion(
            monkeypatch,
            path,
            respond,
            chunks=[chunk],
            known_concepts=[{"ref": "concept:orders", "name": "订单"}],
            tables=[{"ref": "table:shop.dwd_orders", "fields": [{"name": "order_id"}]}],
        )
        from semantica_dataagent import upload_extraction

        assert upload_extraction.work_once()
        assert len(calls) == 2, calls
        with sessions()() as db:
            (row,) = db.query(CorrectionProposal).all()
            assert row.target == "metric:paid_orders"
            assert (row.status, row.approval_tier) == ("pending", "manual")
            report = json.loads(row.gate_report)
            assert report["hard_gates"]["reference"]["passed"] is True


def test_upload_metric_without_physical_schema_is_rejected_and_listed(
    tmp_path, monkeypatch
):
    from semantica_dataagent.db import CorrectionProposal, sessions

    quote = "Revenue is the total paid amount."
    metric = {
        "action": "create",
        "doc_ref": "document:auto/definitions.md",
        "section_ref": "section:revenue",
        "statement": quote,
        "source_quote": quote,
        "structured_patch": {
            "version": 1,
            "metrics": {
                "paid_orders": {
                    "name": "付费订单数",
                    "expression": "COUNT(*)",
                    "table": "shop.dwd_orders",
                    "dialect": "doris",
                    "concept_ref": "orders",
                }
            },
        },
    }

    with _start_upload(tmp_path, monkeypatch) as (client, _, path):
        _mock_conversion(
            monkeypatch,
            path,
            lambda prompt, payload, index: _create_proposal(metric),
            known_concepts=[{"ref": "concept:orders", "name": "订单"}],
            tables=(),
        )
        from semantica_dataagent import upload_extraction

        assert upload_extraction.work_once()
        job = _jobs(client)[path]
        assert job["status"] == "succeeded", job
        assert "指标缺物理结构被拒：metric:paid_orders" in job["message"]
        with sessions()() as db:
            assert db.query(CorrectionProposal).count() == 0


def test_upload_metric_expression_update_is_delayed_for_review(tmp_path, monkeypatch):
    import json

    from semantica_dataagent.db import CorrectionProposal, sessions

    chunk = {
        "document_ref": "document:auto/definitions.md",
        "chunk_ref": "chunk:000",
        "section": "Revenue",
        "section_ref": "section:revenue",
        "content": "付费订单数按订单编号去重统计。",
        "document_safe": True,
    }
    definition = {
        "name": "付费订单数",
        "expression": "COUNT(*)",
        "table": "shop.dwd_orders",
        "dialect": "doris",
        "concept_ref": "orders",
    }
    update = {
        "action": "update",
        "doc_ref": "document:auto/definitions.md",
        "section_ref": "section:revenue",
        "statement": "付费订单数按订单编号去重统计。",
        "source_quote": "付费订单数按订单编号去重统计。",
        "difference": {
            "expression": {
                "document": "付费订单数按订单编号去重统计。",
                "current": "COUNT(*)",
                "suggested": "COUNT(DISTINCT order_id)",
            }
        },
        "structured_patch": {
            "version": 1,
            "metrics": {
                "paid_orders": {
                    **definition,
                    "expression": "COUNT(DISTINCT order_id)",
                }
            },
        },
    }

    with _start_upload(tmp_path, monkeypatch) as (client, _, path):
        _mock_conversion(
            monkeypatch,
            path,
            lambda prompt, payload, index: _create_proposal(update),
            chunks=[chunk],
            definitions={"metric:paid_orders": definition},
            known_concepts=[{"ref": "concept:orders", "name": "订单"}],
            tables=[{"ref": "table:shop.dwd_orders", "fields": [{"name": "order_id"}]}],
        )
        from semantica_dataagent import upload_extraction

        assert upload_extraction.work_once()
        job = _jobs(client)[path]
        assert job["status"] == "succeeded", job
        with sessions()() as db:
            (row,) = db.query(CorrectionProposal).all()
            assert row.target == "metric:paid_orders"
            assert (row.status, row.approval_tier) == ("pending", "manual")
            report = json.loads(row.gate_report)
            assert report["change_gate"]["delayed"] is True
            assert any(
                detail["reason"] == "downstream_dependency"
                for detail in report["change_gate"]["details"]
            )
            assert not report.get("build_deferred")
        from test_auto_build import build_rows

        assert [row[2] for row in build_rows()] == ["full"]
