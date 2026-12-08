"""Frozen migration obligations and atomic scan pages."""

from datetime import UTC, datetime
from hashlib import sha256

import pytest
from sqlalchemy import select, text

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


def _observe(generation, unit, section, statement, *, fingerprint=None):
    key = dict(
        project_id="default",
        generation=generation,
        doc_ref=DOC,
        unit_ref=unit["unit_ref"],
    )
    with sessions().begin() as db:
        db.add(CoverageScan(**key, complete=True, observed_at_ns=10))
        db.add(
            CoverageStatement(
                **key,
                category="sales",
                disposition="expressed",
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
