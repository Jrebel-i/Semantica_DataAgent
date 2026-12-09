"""Frozen migration obligations and atomic scan pages."""

from datetime import UTC, datetime
from hashlib import sha256

import pytest
from semantica_dataagent.db import (
    Base,
    CoverageScan,
    CoverageStatement,
    MigrationAdjudication,
    MigrationObligation,
    sessions,
)
from semantica_dataagent.migration_obligations import (
    obligation_can_be_collected,
    obligation_key,
)
from semantica_dataagent.migration_snapshots import freeze_snapshot
from sqlalchemy import select, text

DOC = "document:sales/example.md"
STATEMENT = "订单金额以支付金额为准。"
OTHER = "退款金额以到账金额为准。"


@pytest.fixture
def migration_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "migration.db"))
    Base.metadata.create_all(sessions().kw["bind"])


def _unit(ref, content=STATEMENT):
    return {
        "category": "sales",
        "doc_ref": DOC,
        "unit_ref": ref,
        "kind": "chunk",
        "fingerprint": sha256(content.encode()).hexdigest(),
    }


def _freeze(generation, *units):
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        snapshot = freeze_snapshot(db, "default", generation, ["sales"], [], units, "u")
        return snapshot.snapshot_id, snapshot.run_id


def _obligations(snapshot):
    with sessions()() as db:
        rows = db.scalars(select(MigrationObligation).filter_by(snapshot_id=snapshot))
        return {
            row.obligation_key: (row.status, row.resolved_by, row.origin_snapshot)
            for row in rows
        }


def _observe(
    generation, unit, section, statement, *, fingerprint=None, disposition="expressed"
):
    key = {
        "project_id": "default",
        "generation": generation,
        "doc_ref": DOC,
        "unit_ref": unit["unit_ref"],
    }
    with sessions().begin() as db:
        db.add(
            CoverageScan(**key, complete=True, observed_at_ns=10, manifest_version=2)
        )
        db.add(
            CoverageStatement(
                **key,
                category=unit["category"],
                disposition=disposition,
                statement_key=f"{section}:{statement}",
                evidence={
                    "section_ref": section,
                    "statement": statement,
                    "chunk_sha256": fingerprint or unit["fingerprint"],
                },
            )
        )


def _adjudication(key, ruling_id):
    return MigrationAdjudication(
        id=ruling_id,
        project_id="default",
        category="sales",
        kind="merged",
        doc_ref=DOC,
        obligation_key=key,
        reviewer_id="u",
        reason="合并",
        created_at=datetime.now(UTC),
        scope="project",
        active=True,
    )


def test_text_anchor_preserves_semantic_text():
    expected = sha256((DOC + "\0Café 退款 2.5%").encode()).hexdigest()
    assert obligation_key(DOC, "  2.3. Cafe\u0301\u3000退款 \n 2.5% ") == expected
    assert obligation_key(DOC, "7、Café 退款 2.5%") == expected
    assert obligation_key(DOC, "Café 退款 2.6%") != expected
    assert obligation_key(DOC + "-moved", "Café 退款 2.5%") != expected


def test_refreeze_retains_moved_deduplicated_and_missing_statements(migration_db):
    first, duplicate = _unit("chunk:1"), _unit("chunk:2")
    moved, drifted = _unit("chunk:3"), _unit("chunk:4")
    _observe("g1", first, "section:1", "1. " + STATEMENT)
    _observe("g1", duplicate, "section:1", STATEMENT)
    _observe("g2", moved, "section:8", "8、" + STATEMENT)
    _observe("g2", drifted, "section:8", OTHER, fingerprint="wrong")
    a, _ = _freeze("g1", first, duplicate)
    b, _ = _freeze("g2", moved, drifted)
    c, _ = _freeze("g2")
    assert (
        _obligations(a)
        == _obligations(b)
        == _obligations(c)
        == {obligation_key(DOC, STATEMENT): ("unsettled", None, a)}
    )


def test_freeze_keeps_outstanding_observations_of_removed_units_in_scope(migration_db):
    removed = _unit("chunk:removed")
    settled = _unit("chunk:settled", OTHER)
    unrelated = {**_unit("chunk:finance"), "category": "finance"}
    _observe("g", removed, "section:1", STATEMENT, disposition="deferred")
    _observe("g", settled, "section:1", OTHER)
    _observe("g", unrelated, "section:1", "其他范围", disposition="deferred")
    snapshot, _ = _freeze("g")
    assert _obligations(snapshot) == {
        obligation_key(DOC, STATEMENT): ("unsettled", None, snapshot),
    }


def test_freeze_settles_active_rulings_and_reopen_only_changes_new_snapshot(
    migration_db,
):
    first, second = _unit("chunk:1"), _unit("chunk:2", OTHER)
    _observe("g", first, "section:1", STATEMENT)
    _observe("g", second, "section:1", OTHER)
    a, _ = _freeze("g", first, second)
    one, two = obligation_key(DOC, STATEMENT), obligation_key(DOC, OTHER)
    with sessions().begin() as db:
        db.add_all([_adjudication(one, "one"), _adjudication(two, "two")])
        row = db.get(MigrationObligation, ("default", a, DOC, one))
        row.resolved_by = "one"
        row.status = "adjudicated"
    b, _ = _freeze("g")
    with sessions().begin() as db:
        db.get(MigrationAdjudication, "one").active = False
    c, _ = _freeze("g")
    assert _obligations(b) == {
        one: ("adjudicated", "one", a),
        two: ("adjudicated", "two", a),
    }
    assert _obligations(c) == {
        one: ("unsettled", None, a),
        two: ("adjudicated", "two", a),
    }


def test_obligation_collection_needs_window_and_retained_successor(migration_db):
    unit = _unit("chunk:1")
    _observe("g", unit, "section:1", STATEMENT)
    a, _ = _freeze("g", unit)
    key = ("default", a, DOC, obligation_key(DOC, STATEMENT))
    for _ in range(9):
        _freeze("g")
    with sessions()() as db:
        assert not obligation_can_be_collected(db, db.get(MigrationObligation, key))
    _freeze("g")
    with sessions().begin() as db:
        original = db.get(MigrationObligation, key)
        assert obligation_can_be_collected(db, original)
        for row in db.scalars(
            select(MigrationObligation).where(MigrationObligation.snapshot_id != a)
        ):
            db.delete(row)
        db.flush()
        assert not obligation_can_be_collected(db, original)


@pytest.fixture
def scan_api(tmp_path, monkeypatch):
    import subprocess
    import sys

    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient
    from semantica_dataagent import knowledge, knowledge_synthesizer
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import _migration_config, initialize
    from semantica_dataagent.db import Build, KnowledgeGeneration, Setting

    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("DATAAGENT_AGENT_MODE", "local")
    config = _migration_config()
    ini = tmp_path / "alembic.ini"
    ini.write_text(
        "[alembic]\n"
        f"script_location = {config.get_main_option('script_location')}\n"
        f"sqlalchemy.url = {config.get_main_option('sqlalchemy.url')}\n"
    )
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ini), "upgrade", "head"],
        check=True,
    )
    token = initialize()
    with sessions().begin() as db:
        build = Build(
            project_id="default",
            status="succeeded",
            started_at="2026-01-01T00:00:00Z",
            counts="{}",
            generation="scan_generation",
        )
        db.add(build)
        db.flush()
        db.add(KnowledgeGeneration(name="scan_generation", build_id=build.id))
        db.add(Setting(key="source_directory", value=str(source)))

    chunks = {}
    model_calls = []
    omit = set()

    class Graph:
        def execute_query(self, query, parameters):
            if "frozen_refs" in parameters:
                assert parameters["generation"] == "scan_generation"
                refs = parameters["frozen_refs"]
                assert isinstance(refs, list)
                rows = [chunks[ref] for ref in sorted(refs) if ref in chunks]
            elif parameters.get("target") == "concept:order":
                rows = [
                    {
                        "definition": {
                            "description": STATEMENT,
                            "definition_version": "v1",
                        }
                    }
                ]
            elif "AS chunk_content" in query:
                rows = [
                    {
                        "doc_ref": row["document_ref"],
                        "category": row["category"],
                        "unit_ref": row["chunk_ref"],
                        "chunk_content": row["content"],
                        "section_input": False,
                    }
                    for row in chunks.values()
                    if row["document_ref"] not in parameters["excluded_document_refs"]
                ]
            elif "collect(unit) AS units" in query:
                documents = {}
                for row in chunks.values():
                    category = row["category"]
                    if parameters["category"] not in (None, category):
                        continue
                    doc_ref = row["document_ref"]
                    document = documents.setdefault(
                        doc_ref, {"doc_ref": doc_ref, "category": category, "units": []}
                    )
                    document["units"].append(row["chunk_ref"])
                rows = list(documents.values())
            else:
                rows = []
            return {"success": True, "records": rows}

    def model(_provider, _prompt, payload):
        model_calls.append(payload["chunks"])
        return {
            "coverage_complete": True,
            "proposals": [
                {
                    "action": "noop",
                    "chunk_index": index,
                    **location,
                    "statement": content,
                    "target": "concept:order",
                    "definition_attribute": "description",
                    "definition_quote": STATEMENT,
                }
                for index, (content, location) in enumerate(
                    zip(payload["chunks"], payload["evidence_locations"], strict=True)
                )
                if content not in omit
            ],
        }

    monkeypatch.setattr(knowledge, "_read_graph", lambda _: Graph())
    monkeypatch.setattr(
        knowledge_synthesizer, "resolve_llm_provider", lambda *_, **__: object()
    )
    monkeypatch.setattr(knowledge_synthesizer, "invoke_llm_json", model)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, {"Authorization": f"Bearer {token}"}, chunks, model_calls, omit


def _add_chunk(chunks, ref, content):
    unit = _unit(ref, content)
    chunks[ref] = {
        "category": unit["category"],
        "document_ref": unit["doc_ref"],
        "chunk_ref": ref,
        "source_file": "knowledge/sales/example.md",
        "section": "订单口径",
        "section_ref": "section:" + ref.removeprefix("chunk:"),
        "content": content,
        "section_input": False,
        "document_safe": True,
    }
    return unit


def _scan_rows(snapshot):
    from semantica_dataagent.db import MigrationUnit

    with sessions()() as db:
        states = db.execute(
            select(MigrationUnit.scan_state, MigrationUnit.observed_at_ns)
            .filter_by(snapshot_id=snapshot)
            .order_by(MigrationUnit.id)
        ).all()
        counts = (
            len(db.scalars(select(CoverageScan)).all()),
            len(db.scalars(select(CoverageStatement)).all()),
        )
    return states, counts


def test_scan_page_api_rolls_back_and_resumes_without_replaying_done_page(
    scan_api, monkeypatch
):
    from semantica_dataagent import coverage
    from semantica_dataagent.storage_errors import StorageUnavailable

    client, headers, chunks, model_calls, _ = scan_api
    units = [_add_chunk(chunks, f"chunk:{i:02d}", STATEMENT) for i in range(20)]
    units += [
        _add_chunk(chunks, "chunk:20", OTHER),
        _add_chunk(chunks, "chunk:21", "2. " + OTHER),
    ]
    first, second = obligation_key(DOC, STATEMENT), obligation_key(DOC, OTHER)
    snapshot, run_id = _freeze("scan_generation", *units)
    path = f"/api/v1/migrations/{snapshot}"
    with sessions().begin() as db:
        db.add(_adjudication(second, "terminal"))
    scan = lambda **body: client.post(f"{path}/scan", headers=headers, json=body)
    assert client.post(f"{path}/scan", json={"run_id": run_id}).status_code == 401
    for payload, expected in (
        ({"name": "outsider", "projects": []}, 404),
        ({"name": "member"}, 403),
    ):
        created = client.post(
            "/api/v1/tokens",
            headers=headers,
            json={"role": "user", **payload},
        )
        assert created.status_code == 201, created.text
        denied = client.post(
            f"{path}/scan",
            headers={"Authorization": f"Bearer {created.json()['token']}"},
            json={"run_id": run_id},
        )
        assert denied.status_code == expected, denied.text
    assert scan(run_id=run_id, page=1).status_code == 409
    done = scan(run_id=run_id)
    assert done.status_code == 200, done.text
    assert done.json() == {"run_id": run_id, "next_page": 1}
    calls = len(model_calls)
    assert scan(run_id=run_id).json() == done.json()
    assert len(model_calls) == calls
    assert _obligations(snapshot) == {first: ("expressed", None, snapshot)}

    record_unit = coverage.record_unit
    written = []

    def fail_after_write(db, key, *args):
        accepted = record_unit(db, key, *args)
        assert accepted
        written.append(key["unit_ref"])
        if len(written) == 2:
            raise StorageUnavailable("injected after writing both units")
        return accepted

    with monkeypatch.context() as patch:
        patch.setattr(coverage, "record_unit", fail_after_write)
        failed = scan(run_id=run_id, page=1)
    assert failed.status_code == 503, failed.text
    assert sorted(written) == ["chunk:20", "chunk:21"]
    states, counts = _scan_rows(snapshot)
    assert [state for state, _ in states] == ["done"] * 20 + ["failed"] * 2
    assert [timestamp for _, timestamp in states[-2:]] == [None, None]
    assert counts == (20, 20)
    assert _obligations(snapshot) == {first: ("expressed", None, snapshot)}

    progress = client.get(f"{path}/status", headers=headers).json()
    assert progress["next_page"] == 1
    assert progress["run_id"] != run_id
    assert scan(run_id=run_id, page=1).status_code == 409
    retried = scan(run_id=progress["run_id"], page=1)
    assert retried.status_code == 200, retried.text
    assert retried.json()["next_page"] is None
    assert _scan_rows(snapshot)[1] == (22, 22)
    assert _obligations(snapshot) == {
        first: ("expressed", None, snapshot),
        second: ("adjudicated", "terminal", snapshot),
    }


def test_rescan_updates_evidence_and_keeps_missing_or_adjudicated_obligations(scan_api):
    client, headers, chunks, _, omit = scan_api
    first, second = obligation_key(DOC, STATEMENT), obligation_key(DOC, OTHER)
    units = [
        _add_chunk(chunks, "chunk:1", STATEMENT),
        _add_chunk(chunks, "chunk:2", OTHER),
    ]
    snapshot, run_id = _freeze("scan_generation", *units)
    path = f"/api/v1/migrations/{snapshot}/scan"
    with sessions().begin() as db:
        db.add(_adjudication(second, "terminal"))
    initial = client.post(path, headers=headers, json={"run_id": run_id})
    assert initial.status_code == 200, initial.text
    before, _ = _scan_rows(snapshot)
    with sessions().begin() as db:
        db.get(MigrationAdjudication, "terminal").active = False
    omit.add(STATEMENT)
    retry = client.post(path, headers=headers, json={"run_id": run_id, "restart": True})
    assert retry.status_code == 200, retry.text
    assert retry.json()["run_id"] != run_id
    after, counts = _scan_rows(snapshot)
    assert after[0][1] > before[0][1]
    assert after[1][1] > before[1][1]
    assert counts == (2, 1)
    assert _obligations(snapshot) == {
        first: ("unsettled", None, snapshot),
        second: ("adjudicated", "terminal", snapshot),
    }


def test_late_worker_cannot_commit_after_refreeze(scan_api, monkeypatch):
    from semantica_dataagent import knowledge_synthesizer

    client, headers, chunks, _, _ = scan_api
    unit = _add_chunk(chunks, "chunk:1", STATEMENT)
    snapshot, run_id = _freeze("scan_generation", unit)
    model = knowledge_synthesizer.invoke_llm_json

    def refreeze(*args):
        _freeze("scan_generation", unit)
        return model(*args)

    monkeypatch.setattr(knowledge_synthesizer, "invoke_llm_json", refreeze)
    response = client.post(
        f"/api/v1/migrations/{snapshot}/scan", headers=headers, json={"run_id": run_id}
    )
    assert response.status_code == 409, response.text
    assert _scan_rows(snapshot) == ([("pending", None)], (0, 0))
    assert _obligations(snapshot) == {}


def test_late_worker_cannot_commit_to_new_run_of_same_snapshot(scan_api, monkeypatch):
    from semantica_dataagent import knowledge_synthesizer

    client, headers, chunks, _, omit = scan_api
    unit = _add_chunk(chunks, "chunk:1", STATEMENT)
    snapshot, run_id = _freeze("scan_generation", unit)
    path = f"/api/v1/migrations/{snapshot}/scan"
    model = knowledge_synthesizer.invoke_llm_json

    def restart_during_extraction(*args):
        response = model(*args)
        monkeypatch.setattr(knowledge_synthesizer, "invoke_llm_json", model)
        omit.add(STATEMENT)
        restarted = client.post(
            path, headers=headers, json={"run_id": run_id, "restart": True}
        )
        assert restarted.status_code == 200, restarted.text
        return response

    monkeypatch.setattr(
        knowledge_synthesizer, "invoke_llm_json", restart_during_extraction
    )
    stale = client.post(path, headers=headers, json={"run_id": run_id})
    assert stale.status_code == 409, stale.text
    assert _scan_rows(snapshot)[1] == (1, 0)
    assert _obligations(snapshot) == {}


def test_fingerprint_mismatch_fails_page_before_model_call(scan_api):
    client, headers, chunks, model_calls, _ = scan_api
    unit = _add_chunk(chunks, "chunk:1", STATEMENT)
    snapshot, run_id = _freeze("scan_generation", unit)
    chunks["chunk:1"]["content"] = OTHER
    failed = client.post(
        f"/api/v1/migrations/{snapshot}/scan", headers=headers, json={"run_id": run_id}
    )
    assert failed.status_code == 503, failed.text
    assert model_calls == []
    assert _scan_rows(snapshot) == ([("failed", None)], (0, 0))


def test_intervening_newer_observation_survives_stale_page(scan_api, monkeypatch):
    import time

    from semantica_dataagent import coverage, knowledge_synthesizer

    client, headers, chunks, _, _ = scan_api
    unit = _add_chunk(chunks, "chunk:1", STATEMENT)
    snapshot, run_id = _freeze("scan_generation", unit)
    path = f"/api/v1/migrations/{snapshot}"
    model = knowledge_synthesizer.invoke_llm_json

    def record_newer(*args):
        coverage.record_batch(
            "default",
            "scan_generation",
            time.time_ns(),
            [
                (
                    chunks["chunk:1"],
                    [
                        {
                            "statement_key": "newer",
                            "disposition": "conflict",
                            "evidence": {
                                "statement": STATEMENT,
                                "chunk_sha256": unit["fingerprint"],
                            },
                        }
                    ],
                )
            ],
        )
        return model(*args)

    monkeypatch.setattr(knowledge_synthesizer, "invoke_llm_json", record_newer)
    stale = client.post(f"{path}/scan", headers=headers, json={"run_id": run_id})
    assert stale.status_code == 503, stale.text
    assert _obligations(snapshot) == {}
    assert _scan_rows(snapshot) == ([("failed", None)], (1, 1))
    with sessions()() as db:
        evidence = db.scalar(select(CoverageStatement))
        assert evidence.statement_key == "newer"
        assert evidence.disposition == "conflict"

    monkeypatch.setattr(knowledge_synthesizer, "invoke_llm_json", model)
    progress = client.get(f"{path}/status", headers=headers).json()
    retry = client.post(
        f"{path}/scan",
        headers=headers,
        json={"run_id": progress["run_id"], "page": progress["next_page"]},
    )
    assert retry.status_code == 200, retry.text
    assert _scan_rows(snapshot)[1] == (1, 1)
    assert _obligations(snapshot) == {
        obligation_key(DOC, STATEMENT): ("expressed", None, snapshot)
    }


def test_empty_manifest_scans_without_model_call(scan_api):
    client, headers, _, model_calls, _ = scan_api
    snapshot, run_id = _freeze("scan_generation")
    path = f"/api/v1/migrations/{snapshot}"
    response = client.post(f"{path}/scan", headers=headers, json={"run_id": run_id})
    assert response.status_code == 200, response.text
    assert response.json() == {"run_id": run_id, "next_page": None}
    assert client.get(f"{path}/status", headers=headers).json()["overall"] == "scanned"
    assert model_calls == []


def test_review_uses_only_published_noop_and_keeps_ruling_on_rescan(scan_api, tmp_path):
    import json

    from semantica_dataagent.db import (
        Build,
        GenerationPointer,
        KnowledgeGeneration,
        MigrationUnit,
        ProjectAudit,
        ProjectSetting,
    )
    from test_category_freeze import _freeze as freeze_category
    from test_category_freeze import _head, _upload

    client, headers, chunks, _, omit = scan_api
    _add_chunk(chunks, "chunk:verified", STATEMENT)
    _add_chunk(chunks, "chunk:pending", OTHER)
    with sessions().begin() as db:
        db.merge(ProjectSetting(project_id="default", key="auto_build", value="false"))
        db.merge(GenerationPointer(generation="scan_generation"))
    response = _upload(client, headers, "knowledge/sales", {"example.md": STATEMENT})
    assert response.status_code == 200, response.text
    head = _head(tmp_path / "source")
    with sessions().begin() as db:
        db.scalar(
            select(Build).filter_by(generation="scan_generation")
        ).source_commit = head
    lookup = "/api/v1/projects/default/migration-snapshot"
    assert client.get(lookup, headers=headers).json() == {"snapshot_id": None}
    response = freeze_category(client, headers, "sales", head)
    assert response.status_code == 200, response.text
    snapshot = client.get(lookup, headers=headers).json()["snapshot_id"]
    path = f"/api/v1/migrations/{snapshot}"
    run_id = client.get(f"{path}/status", headers=headers).json()["run_id"]
    verified = obligation_key(DOC, STATEMENT)
    pending = obligation_key(DOC, OTHER)

    def review(key, conclusion, **extra):
        return client.post(
            f"{path}/reviews",
            headers=headers,
            json={
                "doc_ref": DOC,
                "obligation_key": key,
                "conclusion": conclusion,
                "evidence": "对照已发布口径",
                **extra,
            },
        )

    def status():
        response = client.get(f"{path}/status", headers=headers)
        assert response.status_code == 200, response.text
        return response.json()["categories"][0]

    response = client.post(f"{path}/scan", headers=headers, json={"run_id": run_id})
    assert response.status_code == 200, response.text
    omit.add(OTHER)
    response = client.post(
        f"{path}/scan", headers=headers, json={"run_id": run_id, "restart": True}
    )
    assert response.status_code == 200, response.text
    run_id = response.json()["run_id"]
    assert status()["effective"] == {"total": 2, "expressed": 1, "unexpressed": 1}
    assert review(pending, "confirmed").status_code == 409
    with sessions().begin() as db:
        generation = db.get(KnowledgeGeneration, "scan_generation")
        build_id = generation.build_id
        generation.build_id = 0
    response = review(verified, "rejected")
    assert response.status_code == 409
    assert response.json()["detail"] == "Review requires a published target generation"
    with sessions().begin() as db:
        db.get(KnowledgeGeneration, "scan_generation").build_id = build_id
    assert review(verified, "rejected", resolved_by=None).status_code == 422
    assert status()["effective"]["expressed"] == 1
    response = review(verified, "rejected")
    assert response.status_code == 200, response.text
    assert status()["obligations"]["unsettled"] == 2
    assert not status()["status"]["all_expressed"]
    assert _obligations(snapshot)[verified][:2] == ("unsettled", None)
    response = client.get(f"{path}/obligations", headers=headers)
    assert response.status_code == 200, response.text
    by_key = {row["obligation_key"]: row for row in response.json()}
    assert by_key[verified]["review"] == {
        "conclusion": "rejected",
        "evidence": "对照已发布口径",
    }
    assert by_key[verified]["can_confirm"] is True
    assert by_key[pending]["can_confirm"] is False
    with sessions()() as db:
        unit = db.scalar(
            select(MigrationUnit).filter_by(
                snapshot_id=snapshot, unit_ref="chunk:verified"
            )
        )
        (observation,) = unit.observations
        assert observation["disposition"] == "expressed"
        assert observation["evidence"]["unit_fingerprint"] == unit.fingerprint
        assert observation["evidence"]["migration_review"] == by_key[verified]["review"]
    assert review(pending, "rejected").status_code == 200
    with sessions()() as db:
        audit = [
            json.loads(detail)
            for detail in db.scalars(
                select(ProjectAudit.detail).filter_by(
                    action="migration_obligation_review", project_id="default"
                )
            )
        ]
    assert {
        "snapshot_id": snapshot,
        "generation": "scan_generation",
        "doc_ref": DOC,
        "obligation_key": pending,
        "conclusion": "rejected",
        "evidence": "对照已发布口径",
    } in audit

    assert review(verified, "confirmed").status_code == 200
    assert status()["effective"]["expressed"] == 1
    assert _obligations(snapshot)[verified][:2] == ("expressed", None)
    assert review(verified, "withdrawn").status_code == 200
    assert status()["effective"]["expressed"] == 0

    ruling = client.post(
        f"{path}/adjudications",
        headers=headers,
        json={
            "kind": "merged",
            "category": "sales",
            "doc_ref": DOC,
            "obligation_key": verified,
            "reason": "已合并",
        },
    )
    assert ruling.status_code == 201, ruling.text
    binding = ruling.json()["id"]
    assert review(verified, "confirmed").status_code == 409
    assert review(verified, "withdrawn").status_code == 409
    response = client.post(
        f"{path}/scan", headers=headers, json={"run_id": run_id, "restart": True}
    )
    assert response.status_code == 200, response.text
    assert status()["adjudications"]["terminal"] == 1
    assert _obligations(snapshot)[verified][:2] == ("adjudicated", binding)


@pytest.fixture
def snapshot_generations(scan_api):
    from semantica_dataagent.db import GenerationPointer, KnowledgeGeneration

    client, headers, *_ = scan_api
    with sessions().begin() as db:
        db.merge(GenerationPointer(project_id="default", generation="scan_generation"))
        db.add_all(
            [
                KnowledgeGeneration(name="candidate", project_id="default", build_id=0),
                KnowledgeGeneration(name="empty", project_id="default", build_id=0),
                KnowledgeGeneration(
                    name="deleting", project_id="default", build_id=0, deleting=True
                ),
                KnowledgeGeneration(
                    name="unreadable", project_id="default", build_id=None
                ),
            ]
        )
    serving, _ = _freeze("scan_generation")
    candidate, _ = _freeze("candidate")
    return client, headers, serving, candidate


def test_active_snapshot_defaults_to_pointer_generation(snapshot_generations):
    client, headers, serving, _ = snapshot_generations
    response = client.get(
        "/api/v1/projects/default/migration-snapshot", headers=headers
    )
    assert response.status_code == 200
    assert response.json() == {"snapshot_id": serving}


def test_active_snapshot_selects_candidate_without_moving_pointer(snapshot_generations):
    from semantica_dataagent.db import generation_pointer

    client, headers, _, candidate = snapshot_generations
    response = client.get(
        "/api/v1/projects/default/migration-snapshot",
        headers=headers,
        params={"generation": "candidate"},
    )
    assert response.status_code == 200
    assert response.json() == {"snapshot_id": candidate}
    with sessions()() as db:
        assert generation_pointer(db, "default").generation == "scan_generation"


@pytest.mark.parametrize("generation", ["missing", "deleting", "unreadable"])
def test_active_snapshot_rejects_unreadable_generation(
    snapshot_generations, generation
):
    client, headers, *_ = snapshot_generations
    response = client.get(
        "/api/v1/projects/default/migration-snapshot",
        headers=headers,
        params={"generation": generation},
    )
    assert response.status_code == 409
    assert response.json() == {"detail": "Knowledge generation is not readable"}


@pytest.mark.parametrize("state", ["no_manifest", "superseded", "abandoned"])
def test_active_snapshot_returns_null_without_active_manifest(
    snapshot_generations, state
):
    from semantica_dataagent.db import MigrationManifest

    client, headers, *_ = snapshot_generations
    if state != "no_manifest":
        snapshot, _ = _freeze("empty")
        with sessions().begin() as db:
            db.get(MigrationManifest, snapshot).state = state
    response = client.get(
        "/api/v1/projects/default/migration-snapshot",
        headers=headers,
        params={"generation": "empty"},
    )
    assert response.status_code == 200
    assert response.json() == {"snapshot_id": None}
