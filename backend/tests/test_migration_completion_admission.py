"""Completion criteria for a frozen category."""

import json
import time
from pathlib import Path
from types import SimpleNamespace as Row

import pytest
from semantica_dataagent import coverage, migration_obligations, retrieval_gate
from semantica_dataagent.db import (
    CoverageScan,
    CoverageStatement,
    GenerationPointer,
    MigrationManifest,
    MigrationUnit,
    ProjectSetting,
    Setting,
    generation_pointer,
    sessions,
)
from sqlalchemy import select
from test_category_freeze import _freeze as freeze_category
from test_category_freeze import _head, _upload
from test_migration_scan_pages import (
    DOC,
    OTHER,
    STATEMENT,
    _add_chunk,
    _freeze,
    scan_api,  # noqa: F401
)


def test_completion_requires_expressed_or_bound_obligations_and_complete_scan():
    calculate = getattr(migration_obligations, "completion_criteria", None)
    assert calculate is not None, "category completion criteria are unavailable"
    unit = Row(kind="chunk", scan_state="done", doc_ref="doc", unit_ref="u")
    obligation = Row(
        doc_ref="doc", obligation_key="key", status="unsettled", resolved_by=None
    )
    result = calculate([unit], [obligation], set(), set(), False)
    assert result == {
        "scan_complete": True,
        "all_expressed": False,
        "empty_category": False,
        "all_settled": False,
    }
    result = calculate([unit], [obligation], set(), {("doc", "key")}, False)
    assert result["all_expressed"] and result["all_settled"]
    obligation.resolved_by = "ruling"
    result = calculate([unit], [obligation], set(), set(), True)
    assert (
        not result["all_expressed"]
        and result["empty_category"]
        and result["all_settled"]
    )
    unit.scan_state = "pending"
    result = calculate([unit], [obligation], set(), set(), True)
    assert (
        not result["scan_complete"]
        and not result["empty_category"]
        and not result["all_settled"]
    )
    result = calculate([unit], [obligation], {("doc", "u")}, set(), True)
    assert result["scan_complete"] and result["empty_category"]


def test_completion_excludes_only_bindings_and_never_trusts_cached_status():
    calculate = migration_obligations.completion_criteria
    rows = [
        Row(doc_ref="doc", obligation_key="one", status="expressed", resolved_by=None),
        Row(
            doc_ref="doc", obligation_key="two", status="adjudicated", resolved_by=None
        ),
    ]
    result = calculate([], rows, set(), {("doc", "one")}, False)
    assert not result["all_expressed"] and not result["all_settled"]
    rows[1].resolved_by = "ruling"
    result = calculate([], rows, set(), {("doc", "one")}, False)
    assert result["all_expressed"] and result["all_settled"]
    assert not result["empty_category"]


def test_empty_category_needs_ruling_and_ignores_non_scannable_units():
    calculate = migration_obligations.completion_criteria
    ignored = Row(kind="no_unit", scan_state="pending", doc_ref="doc", unit_ref=None)
    assert not calculate([ignored], [], set(), set(), False)["empty_category"]
    result = calculate([ignored], [], set(), set(), True)
    assert (
        result["scan_complete"] and result["empty_category"] and result["all_settled"]
    )
    assert not result["all_expressed"]


COMPLETE = {
    "scan_complete": True,
    "all_expressed": True,
    "empty_category": False,
    "all_settled": True,
}
EMPTY = {**COMPLETE, "all_expressed": False, "empty_category": True}
BOTH = ["empty_denominator", "unscanned_or_incomplete"]


@pytest.mark.parametrize(
    ("criteria", "blockers", "missing", "unscanned", "state", "reasons"),
    [
        (COMPLETE, [], [], [], "frozen", []),
        (
            {**COMPLETE, "scan_complete": False},
            [],
            [],
            [],
            "frozen",
            ["completion_incomplete"],
        ),
        (
            {**COMPLETE, "all_expressed": False},
            [],
            [],
            [],
            "frozen",
            ["completion_incomplete"],
        ),
        (
            {**COMPLETE, "all_settled": False},
            [],
            [],
            [],
            "frozen",
            ["completion_incomplete"],
        ),
        (COMPLETE, ["empty_denominator"], [], [], "frozen", ["empty_denominator"]),
        (EMPTY, ["empty_denominator"], [], [], "frozen", []),
        (
            COMPLETE,
            ["unscanned_or_incomplete"],
            [],
            ["no_unit", "out_of_scope", "hash_semantic"],
            "frozen",
            [],
        ),
        (
            COMPLETE,
            ["unscanned_or_incomplete"],
            [("doc", "unit")],
            ["no_unit"],
            "frozen",
            ["unscanned_or_incomplete"],
        ),
        (
            COMPLETE,
            ["unscanned_or_incomplete"],
            [],
            ["unknown"],
            "frozen",
            ["unscanned_or_incomplete"],
        ),
        (EMPTY, BOTH, [], ["no_unit"], "structured_authority", []),
        (EMPTY, BOTH, [], ["unknown"], "frozen", ["unscanned_or_incomplete"]),
        (COMPLETE, BOTH, [], ["no_unit"], "frozen", ["empty_denominator"]),
        (COMPLETE, BOTH, [], ["unknown"], "frozen", BOTH),
        (COMPLETE, ["missing_evidence"], [], [], "frozen", ["missing_evidence"]),
        (COMPLETE, ["stale_overrides"], [], [], "frozen", ["stale_overrides"]),
        (COMPLETE, ["drifted_sections"], [], [], "frozen", ["drifted_sections"]),
        (COMPLETE, ["unattributed"], [], [], "frozen", ["unattributed"]),
        (COMPLETE, [], [], [], "structured_authority", []),
        (COMPLETE, [], [], [], "document_authority", ["source_not_frozen"]),
        (COMPLETE, [], [], [], None, ["source_not_frozen"]),
    ],
)
def test_admission_truth_table(criteria, blockers, missing, unscanned, state, reasons):
    assert (
        retrieval_gate.migration_admission_reasons(
            criteria, blockers, missing, unscanned, state
        )
        == reasons
    )


def _status(client, headers, snapshot):
    response = client.get(f"/api/v1/migrations/{snapshot}/status", headers=headers)
    assert response.status_code == 200, response.text
    status = response.json()
    assert len(status["categories"]) == 1
    return status, status["categories"][0]


def _write_snapshot(client, headers, snapshot, action, body):
    return client.post(
        f"/api/v1/migrations/{snapshot}/{action}", headers=headers, json=body
    )


def _record(chunk, fingerprint, statement, *, disposition="expressed"):
    return {
        "statement_key": f"{chunk['section_ref']}:{statement}",
        "disposition": disposition,
        "evidence": {
            "section_ref": chunk["section_ref"],
            "statement": statement,
            "chunk_sha256": fingerprint,
        },
    }


def test_rest_freeze_scan_adjudicate_and_rescan(scan_api, monkeypatch):  # noqa: F811
    from semantica_dataagent import knowledge, knowledge_synthesizer, source_freeze
    from semantica_dataagent.source_directory import git

    client, headers, chunks, _, omit = scan_api
    good = _add_chunk(chunks, "chunk:1", STATEMENT)
    _add_chunk(chunks, "chunk:2", OTHER)
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: object())
    with sessions().begin() as db:
        root = db.get(Setting, "source_directory").value
        pointer = generation_pointer(db)
        if pointer is None:
            db.add(
                GenerationPointer(project_id="default", generation="scan_generation")
            )
        else:
            pointer.generation = "scan_generation"
        db.merge(ProjectSetting(project_id="default", key="auto_build", value="false"))
    # This is a separate source repository even when the temporary test DB is
    # kept inside a developer worktree.
    git(root, "init", "--quiet")
    uploaded = _upload(
        client, headers, "knowledge/sales", {"example.md": STATEMENT + "\n" + OTHER}
    )
    assert uploaded.status_code == 200, uploaded.text
    frozen = freeze_category(client, headers, "sales", _head(Path(root)))
    assert frozen.status_code == 200, frozen.text
    with sessions()() as db:
        snapshot = db.scalar(
            select(MigrationManifest.snapshot_id).filter_by(
                generation="scan_generation", state="frozen"
            )
        )
    status, sales = _status(client, headers, snapshot)
    assert status["overall"] == "frozen"
    assert sales["status"] == {
        "scan_complete": False,
        "all_expressed": False,
        "empty_category": False,
        "all_settled": False,
        "freeze_state": "frozen",
        "admitted": False,
    }
    assert sales["input"]["by_scan_state"] == {"pending": 2}
    assert (
        _upload(client, headers, "knowledge/sales", {"blocked.md": OTHER}).status_code
        == 409
    )

    model = knowledge_synthesizer.invoke_llm_json

    def defer_other(*args):
        response = model(*args)
        for proposal in response["proposals"]:
            if proposal["statement"] == OTHER:
                proposal["action"] = "defer"
        return response

    monkeypatch.setattr(knowledge_synthesizer, "invoke_llm_json", defer_other)
    scanned = _write_snapshot(
        client, headers, snapshot, "scan", {"run_id": status["run_id"]}
    )
    assert scanned.status_code == 200, scanned.text
    status, sales = _status(client, headers, snapshot)
    assert sales["status"]["scan_complete"]
    assert not sales["status"]["all_expressed"] and not sales["status"]["all_settled"]
    assert sales["effective"] == {"total": 2, "expressed": 1, "unexpressed": 1}

    # The stable second statement persists through repeated extraction misses.
    omit.add(OTHER)
    for _ in range(2):
        rescanned = _write_snapshot(
            client,
            headers,
            snapshot,
            "scan",
            {"run_id": status["run_id"], "restart": True},
        )
        assert rescanned.status_code == 200, rescanned.text
        status, sales = _status(client, headers, snapshot)
        assert sales["effective"] == {"total": 2, "expressed": 1, "unexpressed": 1}
        assert "completion_incomplete" in sales["blockers"]

    adjudicated = _write_snapshot(
        client,
        headers,
        snapshot,
        "adjudications",
        {
            "kind": "revoked",
            "category": "sales",
            "doc_ref": DOC,
            "obligation_key": migration_obligations.obligation_key(DOC, OTHER),
            "reason": "旧口径已撤回",
        },
    )
    assert adjudicated.status_code == 201, adjudicated.text
    status, sales = _status(client, headers, snapshot)
    assert status["overall"] == "admitted"
    assert sales["status"] == {**COMPLETE, "freeze_state": "frozen", "admitted": True}
    assert sales["obligations"] == {"total": 2, "settled": 2, "unsettled": 0}
    assert sales["effective"] == {"total": 1, "expressed": 1, "unexpressed": 0}
    assert sales["adjudications"]["terminal"] == 1

    # A newer ordinary scan overwrites even same-fingerprint evidence for the unit.
    chunk = chunks["chunk:1"]
    coverage.record_batch(
        "default",
        "scan_generation",
        time.time_ns(),
        [
            (
                chunk,
                [
                    _record(
                        chunk, good["fingerprint"], STATEMENT, disposition="conflict"
                    )
                ],
            )
        ],
    )
    live = client.get("/api/v1/coverage", headers=headers)
    assert live.status_code == 200, live.text
    assert live.json()["categories"]["sales"]["counts"]["conflict"] == 1
    assert _status(client, headers, snapshot)[1]["effective"] == sales["effective"]
    assert _status(client, headers, snapshot)[1]["status"]["admitted"]

    # Reopening a terminal ruling leaves the already-bound snapshot settled.
    ruling = adjudicated.json()["id"]
    reopened = _write_snapshot(
        client,
        headers,
        snapshot,
        f"adjudications/{ruling}/reopen",
        {"reason": "新代重新核实"},
    )
    assert reopened.status_code == 200, reopened.text
    assert _status(client, headers, snapshot)[1]["adjudications"]["terminal"] == 1

    with sessions().begin() as db:
        record = db.get(ProjectSetting, ("default", source_freeze.CATEGORY_FREEZE_KEY))
        raw = json.loads(record.value)
        raw["categories"]["sales"]["state"] = "structured_authority"
        record.value = json.dumps(raw)
    assert _status(client, headers, snapshot)[1]["status"] == {
        **COMPLETE,
        "freeze_state": "structured_authority",
        "admitted": True,
    }
    with sessions().begin() as db:
        db.get(
            ProjectSetting, ("default", source_freeze.CATEGORY_FREEZE_KEY)
        ).value = "{broken"
    status, sales = _status(client, headers, snapshot)
    assert (
        not sales["status"]["admitted"]
        and "source_freeze_read_failed" in sales["blockers"]
    )
    with sessions().begin() as db:
        db.delete(
            db.get(ProjectSetting, ("default", source_freeze.CATEGORY_FREEZE_KEY))
        )
    status, sales = _status(client, headers, snapshot)
    assert sales["status"]["freeze_state"] == "document_authority"
    assert not sales["status"]["admitted"]

    # Refreezing without these units preserves each unbound source obligation,
    # including the previously reopened one, under its original category.
    chunks.clear()
    newer, _ = _freeze("scan_generation")
    empty_ruling = _write_snapshot(
        client,
        headers,
        newer,
        "adjudications",
        {
            "kind": "empty_category",
            "category": "sales",
            "reason": "复核空分类",
        },
    )
    assert empty_ruling.status_code == 201, empty_ruling.text
    _, sales = _status(client, headers, newer)
    assert sales["adjudications"]["empty_category"] == 1
    assert sales["effective"] == {"total": 2, "expressed": 0, "unexpressed": 2}
    assert not sales["status"]["empty_category"]


def test_frozen_observations_require_matching_fingerprint_and_watermark(scan_api):  # noqa: F811
    client, headers, chunks, _, _ = scan_api
    matching = _add_chunk(chunks, "chunk:match", STATEMENT)
    bad_hash = _add_chunk(chunks, "chunk:hash", OTHER)
    after_freeze = _add_chunk(chunks, "chunk:time", "新陈述")
    chunk = chunks["chunk:match"]
    coverage.record_batch(
        "default",
        "scan_generation",
        1,
        [
            (chunk, [_record(chunk, matching["fingerprint"], STATEMENT)]),
            (
                chunks["chunk:hash"],
                [
                    _record(
                        chunks["chunk:hash"], bad_hash["fingerprint"] + "wrong", OTHER
                    )
                ],
            ),
        ],
    )
    late_chunk = chunks["chunk:time"]
    coverage.record_batch(
        "default",
        "scan_generation",
        time.time_ns() + 10**12,
        [(late_chunk, [_record(late_chunk, after_freeze["fingerprint"], "新陈述")])],
    )

    snapshot, _ = _freeze("scan_generation", matching, bad_hash, after_freeze)
    _, detail = _status(client, headers, snapshot)
    assert detail["effective"] == {"total": 1, "expressed": 1, "unexpressed": 0}
    assert not detail["status"]["scan_complete"]
    assert detail["status"]["all_expressed"]


def test_legacy_coverage_and_snapshot_require_rescan(scan_api):  # noqa: F811
    client, headers, chunks, _, _ = scan_api
    unit = _add_chunk(chunks, "chunk:1", STATEMENT)
    row_key = {
        "project_id": "default",
        "generation": "scan_generation",
        "doc_ref": DOC,
        "unit_ref": "chunk:1",
    }
    legacy = _record(
        chunks["chunk:1"], unit["fingerprint"], OTHER, disposition="kept_in_doc"
    )
    with sessions().begin() as db:
        db.add(CoverageScan(**row_key, complete=True, observed_at_ns=1))
        db.add(CoverageStatement(**row_key, category="sales", **legacy))
        db.add(
            ProjectSetting(
                project_id="default",
                key=coverage.STATEMENT_MANIFEST_KEY,
                value=json.dumps(
                    {
                        "schema_version": 1,
                        "statements": {"sales": {"entry": {"disposition": "no_slot"}}},
                    }
                ),
            )
        )
    url = "/api/v1/coverage?generation=scan_generation&category=sales"
    response = client.get(url, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["categories"]["sales"]["denominator"] == 0
    assert response.json()["statement_manifest_version"] is None

    snapshot, run_id = _freeze("scan_generation", unit)
    _, fresh = _status(client, headers, snapshot)
    assert fresh["obligations"]["total"] == 0
    with sessions().begin() as db:
        # Represent a snapshot written before the observation columns existed.
        manifest = db.get(MigrationManifest, snapshot)
        manifest.observation_watermarks = None
        manifest.state = "scanned"
        db.scalar(
            select(MigrationUnit).filter_by(snapshot_id=snapshot)
        ).scan_state = "done"
    status, legacy_status = _status(client, headers, snapshot)
    assert status["snapshot_rescan_required"] is True
    assert status["next_page"] == 0
    assert "snapshot_rescan_required" in legacy_status["blockers"]
    assert (
        _write_snapshot(
            client, headers, snapshot, "scan", {"run_id": run_id}
        ).status_code
        == 409
    )
    response = _write_snapshot(
        client, headers, snapshot, "scan", {"run_id": run_id, "restart": True}
    )
    assert response.status_code == 200, response.text
    _, fresh = _status(client, headers, snapshot)
    assert "snapshot_rescan_required" not in fresh["blockers"]
    assert fresh["status"]["all_expressed"]
    assert fresh["effective"] == {"total": 1, "expressed": 1, "unexpressed": 0}
    display = client.get(url, headers=headers)
    assert display.status_code == 200, display.text
    assert display.json()["categories"]["sales"]["counts"] == {
        "expressed": 1,
        "no_slot": 0,
        "kept_in_doc": 0,
        "deferred": 0,
        "conflict": 0,
    }


def test_upgrade_0083_keeps_legacy_rows_and_backfills_known_category(
    tmp_path, monkeypatch
):
    import sqlite3
    from contextlib import closing

    from alembic import command
    from alembic.script import ScriptDirectory
    from semantica_dataagent.cli import _migration_config, migrate_database

    path = tmp_path / "previous.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(path))
    config = _migration_config()
    command.upgrade(config, "0083")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            INSERT INTO migration_manifests
                (snapshot_id, project_id, generation, snapshot_hash, snapshot_at_ns,
                 categories, exclusions, run_id, created_by, state)
            VALUES ('legacy', 'default', 'g', 'hash', 1, '["sales"]', '[]',
                    'run', 'reviewer', 'scanned');

            INSERT INTO migration_units
                (project_id, snapshot_id, category, doc_ref, unit_ref, kind, fingerprint,
                 scan_state, observed_at_ns)
            VALUES ('default', 'legacy', 'sales', 'document:sales/example.md',
                    'chunk:1', 'chunk', 'fingerprint', 'done', 1);

            INSERT INTO migration_obligations
                (project_id, snapshot_id, doc_ref, obligation_key, origin_snapshot,
                 status, resolved_by)
            VALUES ('default', 'legacy', 'document:sales/example.md', 'known',
                    'legacy', 'adjudicated', 'rule'),
                   ('default', 'legacy', 'document:removed.md', 'removed',
                    'legacy', 'unsettled', NULL);

            INSERT INTO coverage_scans (project_id, generation, doc_ref, unit_ref)
            VALUES ('default', 'g', 'document:sales/example.md', 'chunk:1');
        """)
        before = {
            name: sorted(db.execute(f'SELECT * FROM "{name}"').fetchall(), key=repr)
            for (name,) in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name != 'alembic_version'"
            )
        }

    migration = migrate_database()
    assert (migration.before, migration.after) == ("0083", "0084")
    assert ScriptDirectory.from_config(config).get_heads() == ["0084"]
    assert migration.backup is not None and migration.backup.is_file()
    assert migrate_database().backup is None

    with closing(sqlite3.connect(path)) as db:
        for name, rows in before.items():
            upgraded = db.execute(f'SELECT * FROM "{name}"')
            original_width = len(rows[0]) if rows else len(upgraded.description)
            assert sorted((row[:original_width] for row in upgraded), key=repr) == rows
        assert db.execute(
            "SELECT obligation_key, category, resolved_by FROM migration_obligations ORDER BY obligation_key"
        ).fetchall() == [("known", "sales", "rule"), ("removed", None, None)]
        assert db.execute("SELECT manifest_version FROM coverage_scans").fetchone() == (
            None,
        )
    with closing(sqlite3.connect(migration.backup)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0083",
        )


def test_previous_generation_observation_does_not_express_inherited_obligation(
    scan_api,  # noqa: F811
):
    client, headers, chunks, _, _ = scan_api
    unit = _add_chunk(chunks, "chunk:1", STATEMENT)
    chunk = chunks["chunk:1"]
    coverage.record_batch(
        "default",
        "scan_generation",
        1,
        [(chunk, [_record(chunk, unit["fingerprint"], STATEMENT)])],
    )
    first, _ = _freeze("scan_generation", unit)
    inherited, _ = _freeze("next_generation", unit)

    _, original = _status(client, headers, first)
    _, target = _status(client, headers, inherited)
    assert original["status"]["all_expressed"]
    assert target["effective"] == {"total": 1, "expressed": 0, "unexpressed": 1}
    assert not target["status"]["all_expressed"]


def test_empty_category_ruling_expires_on_refreeze(scan_api):  # noqa: F811
    client, headers, _, _, _ = scan_api
    snapshot, _ = _freeze("scan_generation")
    ruling = _write_snapshot(
        client,
        headers,
        snapshot,
        "adjudications",
        {"kind": "empty_category", "category": "sales", "reason": "确认无有效义务"},
    )
    assert ruling.status_code == 201, ruling.text
    assert _status(client, headers, snapshot)[1]["status"]["empty_category"]
    newer, _ = _freeze("scan_generation")
    assert not _status(client, headers, snapshot)[1]["status"]["empty_category"]
    assert not _status(client, headers, newer)[1]["status"]["empty_category"]


def test_hash_waiver_preserves_expression_already_observed(scan_api):  # noqa: F811
    client, headers, chunks, _, _ = scan_api
    unit = _add_chunk(chunks, "chunk:1", STATEMENT)
    snapshot, run_id = _freeze("scan_generation", unit)
    scanned = _write_snapshot(client, headers, snapshot, "scan", {"run_id": run_id})
    assert scanned.status_code == 200, scanned.text

    ruling = _write_snapshot(
        client,
        headers,
        snapshot,
        "adjudications",
        {
            "kind": "hash_semantic",
            "category": "sales",
            "doc_ref": DOC,
            "unit_ref": "chunk:1",
            "reason": "哈希变化不影响语义",
        },
    )
    assert ruling.status_code == 201, ruling.text
    _, sales = _status(client, headers, snapshot)
    assert sales["adjudications"]["hash_semantic"] == 1
    assert sales["effective"] == {"total": 1, "expressed": 1, "unexpressed": 0}
    assert sales["status"]["all_expressed"] and sales["status"]["all_settled"]
