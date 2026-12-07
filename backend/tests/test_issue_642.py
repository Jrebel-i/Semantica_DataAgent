"""Issue #642: published manifest changes and document lifecycle events."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest


def _entry(doc_ref: str, digest: str) -> dict[str, str]:
    return {"doc_ref": doc_ref, "sha256": digest}


def test_manifest_classifies_added_modified_deleted_and_unique_rename():
    from semantica_dataagent.knowledge import classify_document_changes

    previous = {
        "knowledge/cat/keep.md": _entry("document:cat/keep.md", "keep"),
        "knowledge/cat/edit.md": _entry("document:cat/edit.md", "old"),
        "knowledge/cat/old.md": _entry("document:cat/old.md", "rename-me"),
        "knowledge/cat/gone.md": _entry("document:cat/gone.md", "gone"),
    }
    current = {
        "knowledge/cat/keep.md": _entry("document:cat/keep.md", "keep"),
        "knowledge/cat/edit.md": _entry("document:cat/edit.md", "new"),
        "knowledge/cat/added.md": _entry("document:cat/added.md", "added"),
        "knowledge/cat/new.md": _entry("document:cat/new.md", "rename-me"),
    }

    changes = classify_document_changes(previous, current)

    assert [event["source_file"] for event in changes["added"]] == [
        "knowledge/cat/added.md"
    ]
    assert [event["source_file"] for event in changes["modified"]] == [
        "knowledge/cat/edit.md"
    ]
    assert [event["source_file"] for event in changes["deleted"]] == [
        "knowledge/cat/gone.md"
    ]
    assert changes["renamed"] == [
        {
            "change_type": "R",
            "source_file": "knowledge/cat/new.md",
            "doc_ref": "document:cat/new.md",
            "sha256": "rename-me",
            "old_source_file": "knowledge/cat/old.md",
            "old_doc_ref": "document:cat/old.md",
        }
    ]


@pytest.mark.parametrize(
    ("previous", "current"),
    [
        (
            {
                "knowledge/cat/old.md": _entry("document:cat/old.md", "h1"),
                "knowledge/cat/copy.md": _entry("document:cat/copy.md", "h1"),
            },
            {
                "knowledge/cat/new.md": _entry("document:cat/new.md", "h1"),
                "knowledge/cat/copy.md": _entry("document:cat/copy.md", "h1"),
            },
        ),
        (
            {"knowledge/cat/old.md": _entry("document:cat/old.md", "h1")},
            {
                "knowledge/cat/new.md": _entry("document:cat/new.md", "h1"),
                "knowledge/cat/copy.md": _entry("document:cat/copy.md", "h1"),
            },
        ),
        (
            {"knowledge/cat/old.md": _entry("document:cat/old.md", "h1")},
            {"knowledge/cat/new.md": _entry("document:cat/new.md", "h2")},
        ),
    ],
)
def test_rename_is_rejected_for_copies_or_content_changes(previous, current):
    from semantica_dataagent.knowledge import classify_document_changes

    changes = classify_document_changes(previous, current)

    assert changes["renamed"] == []
    assert changes["added"]
    assert changes["deleted"]


def test_first_publication_is_a_baseline_without_deletions():
    from semantica_dataagent.knowledge import classify_document_changes

    current = {
        "knowledge/cat/a.md": _entry("document:cat/a.md", "a"),
        "knowledge/cat/b.md": _entry("document:cat/b.md", "b"),
    }

    changes = classify_document_changes(None, current, baseline=True)

    assert [event["source_file"] for event in changes["added"]] == [
        "knowledge/cat/a.md",
        "knowledge/cat/b.md",
    ]
    assert changes["deleted"] == []
    assert changes["renamed"] == []
    assert changes["deletion_skip_reason"] == "baseline"


def test_untrusted_deletions_and_renames_are_skipped():
    from semantica_dataagent.knowledge import classify_document_changes

    previous = {
        "knowledge/cat/a.md": _entry("document:cat/a.md", "same"),
        "knowledge/cat/b.md": _entry("document:cat/b.md", "b"),
    }
    current = {
        "knowledge/other/a.md": _entry("document:other/a.md", "same"),
        "knowledge/cat/b.md": _entry("document:cat/b.md", "b"),
    }

    changes = classify_document_changes(previous, current, deletions_trusted=False)

    assert changes["deleted"] == []
    assert changes["renamed"] == []
    assert changes["added"][0]["source_file"] == "knowledge/other/a.md"
    assert changes["deletion_skip_reason"] == "untrusted_reader_or_config"


def test_unreadable_previous_manifest_is_unknown_not_empty():
    from semantica_dataagent.knowledge import (
        _UNKNOWN_MANIFEST,
        _previous_document_manifest,
        classify_document_changes,
    )

    previous = {
        "source_hashes": json.dumps({"knowledge/cat/a.md": "a"}),
        "generated_files": "not-json",
    }

    assert _previous_document_manifest(previous, []) is _UNKNOWN_MANIFEST

    changes = classify_document_changes(
        {},
        {"knowledge/cat/a.md": _entry("document:cat/a.md", "a")},
        deletions_trusted=False,
        manifest_unknown=True,
    )

    assert changes["added"] == []
    assert changes["deleted"] == []
    assert changes["renamed"] == []
    assert changes["deletion_skip_reason"] == "unreadable_previous_manifest"


def test_manifest_ignores_generated_indexes_and_non_markdown():
    from semantica_dataagent import knowledge
    from semantica_dataagent.canonical import Record

    records = [
        Record(
            "document",
            {"category": "cat", "path": "a.md", "content": "# A\n"},
            "knowledge/cat/a.md",
        ),
        Record(
            "document",
            {"category": "cat", "path": "index.md", "content": "", "generated": True},
            "knowledge/cat/a.md",
            source_key="knowledge/cat/index.md",
        ),
        Record(
            "document",
            {"category": "cat", "path": "generated.md", "content": ""},
            "overrides/__derived__/cat/generated.md",
            source_key="overrides/__derived__/cat/generated.md",
        ),
        Record(
            "document",
            {"category": "cat", "path": "rows.json", "content": ""},
            "knowledge/cat/rows.json",
        ),
    ]
    hashes = {
        "knowledge/cat/a.md": "a",
        "knowledge/cat/index.md": "idx",
        "overrides/__derived__/cat/generated.md": "gen",
        "knowledge/cat/rows.json": "json",
    }

    manifest = knowledge.document_manifest(
        records,
        hashes,
        {"knowledge/cat/index.md", "overrides/__derived__/cat/generated.md"},
    )

    assert manifest == {
        "knowledge/cat/a.md": {
            "doc_ref": "document:cat/a.md",
            "sha256": "a",
        }
    }


def test_rename_rewrite_updates_references_and_evidence_only():
    from semantica_dataagent.canonical import Record
    from semantica_dataagent.knowledge import rewrite_document_refs

    concept = Record(
        "concept",
        {
            "ref": "concept:orders",
            "name": "订单",
            "references": ["document:cat/old.md", "document:cat/keep.md"],
            "evidence": [
                {"attribute": "description", "doc_ref": "document:cat/old.md"}
            ],
        },
    )
    metric = Record(
        "metric_definition",
        {
            "ref": "metric:orders",
            "evidence": [{"attribute": "expression", "doc_ref": "document:cat/old.md"}],
        },
    )

    rewritten = rewrite_document_refs(
        [concept, metric],
        {
            "document:cat/old.md": "document:cat/mid.md",
            "document:cat/mid.md": "document:cat/new.md",
        },
    )

    assert rewritten[0].data["references"] == [
        "document:cat/new.md",
        "document:cat/keep.md",
    ]
    assert rewritten[0].data["evidence"][0]["doc_ref"] == "document:cat/new.md"
    assert rewritten[1].data["evidence"][0]["doc_ref"] == "document:cat/new.md"


def test_manifest_jobs_use_build_event_identity_and_metadata_is_not_extracted(
    tmp_path, monkeypatch
):
    from test_auto_build import configure

    from semantica_dataagent import upload_extraction
    from semantica_dataagent.db import Build, DocumentExtractionJob, User, sessions

    configure(tmp_path, monkeypatch)
    with sessions().begin() as db:
        actor = db.query(User).filter_by(role="admin").one()
        actor_id = actor.id
        build = Build(
            project_id="default",
            status="succeeded",
            started_at=datetime.now(UTC).isoformat(),
            counts="{}",
            build_type="incremental",
            generation="gen-1",
            source_commit="commit-1",
            triggered_by=actor.id,
        )
        db.add(build)
        db.flush()
        build_id = build.id

    changes = {
        "added": [
            {
                "change_type": "A",
                "source_file": "knowledge/cat/a.md",
                "doc_ref": "document:cat/a.md",
                "sha256": "a",
            }
        ],
        "modified": [
            {
                "change_type": "M",
                "source_file": "knowledge/cat/m.md",
                "doc_ref": "document:cat/m.md",
                "sha256": "m",
            }
        ],
        "renamed": [
            {
                "change_type": "R",
                "source_file": "knowledge/cat/new.md",
                "doc_ref": "document:cat/new.md",
                "sha256": "r",
                "old_source_file": "knowledge/cat/old.md",
                "old_doc_ref": "document:cat/old.md",
            }
        ],
        "deleted": [
            {
                "change_type": "D",
                "source_file": "knowledge/cat/gone.md",
                "doc_ref": "document:cat/gone.md",
                "sha256": "d",
            }
        ],
    }
    with sessions().begin() as db:
        assert (
            upload_extraction.register_manifest_changes(
                db,
                project_id="default",
                build_id=build_id,
                changes=changes,
                requester_id=actor_id,
            )
            == 4
        )
    with sessions().begin() as db:
        assert (
            upload_extraction.register_manifest_changes(
                db,
                project_id="default",
                build_id=build_id,
                changes=changes,
                requester_id=actor_id,
            )
            == 0
        )
        rows = {
            row.change_type: {
                "event_key": row.event_key,
                "status": row.status,
                "old_doc_path": row.old_doc_path,
            }
            for row in db.query(DocumentExtractionJob)
            .filter_by(project_id="default")
            .all()
        }
    assert set(rows) == {"A", "M", "R", "D"}
    assert (
        rows["A"]["event_key"]
        == rows["M"]["event_key"]
        == rows["R"]["event_key"]
        == rows["D"]["event_key"]
        == f"build:{build_id}"
    )
    assert rows["A"]["status"] == rows["M"]["status"] == "pending"
    assert rows["R"]["status"] == rows["D"]["status"] == "skipped"
    assert rows["R"]["old_doc_path"] == "knowledge/cat/old.md"
    assert rows["D"]["old_doc_path"] == "knowledge/cat/gone.md"


def test_migration_0072_has_event_identity_and_change_metadata(tmp_path, monkeypatch):
    import sqlite3

    from alembic import command
    from alembic.script import ScriptDirectory
    from test_auto_build import configure

    from semantica_dataagent.cli import _migration_config

    configure(tmp_path, monkeypatch)
    config = _migration_config()
    heads = ScriptDirectory.from_config(config).get_heads()
    assert len(heads) == 1
    assert heads == [ScriptDirectory.from_config(config).get_current_head()]
    assert heads != ["0071"]
    command.downgrade(config, "0071")
    command.upgrade(config, "head")

    with sqlite3.connect(tmp_path / "app.db") as db:
        columns = {
            row[1] for row in db.execute("PRAGMA table_info(document_extraction_jobs)")
        }
        assert {
            "build_id",
            "event_key",
            "change_type",
            "old_doc_path",
        } <= columns
        now = datetime.now(UTC).isoformat()
        insert = """
            INSERT INTO document_extraction_jobs
              (project_id, source_commit, build_id, event_key, doc_path,
               document_sha256, change_type, old_doc_path, status, requester_id,
               build_requested, model_batches, created_at, updated_at)
            VALUES ('default', 'c', 1, 'build:1', ?, 'h', 'A', NULL, 'pending',
                    'u', 0, '{}', ?, ?)
        """
        db.execute(insert, ("knowledge/cat/a.md", now, now))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(insert, ("knowledge/cat/a.md", now, now))


def test_source_deletion_cancels_inflight_and_creates_soft_deprecation(
    tmp_path, monkeypatch
):
    from test_auto_build import configure

    from semantica_dataagent import corrections
    from semantica_dataagent.db import (
        CorrectionProposal,
        EntityHealthStatus,
        sessions,
    )

    configure(tmp_path, monkeypatch)
    hint = {"document_ref": "document:cat/gone.md", "chunk_sha256": "x"}
    with sessions().begin() as db:
        db.add(
            CorrectionProposal(
                id="inflight",
                project_id="default",
                owner_id="owner",
                source="discovery",
                target_kind="override",
                target="concept:orders",
                patch="",
                original="",
                diff="",
                reason="pending",
                status="pending",
                gate_report=json.dumps({"evidence": {"trigger_evidence": hint}}),
            )
        )

    created = corrections.record_source_deletions(
        project_id="default",
        build_id=7,
        actor_id="owner",
        deleted=[
            {
                "doc_ref": "document:cat/gone.md",
                "source_file": "knowledge/cat/gone.md",
                "owners": [
                    {
                        "owner_ref": "concept:orders",
                        "owner_kind": "concept",
                        "name": "订单",
                    }
                ],
            }
        ],
    )

    assert created == 1
    with sessions()() as db:
        pending = db.get(CorrectionProposal, "inflight")
        assert pending.status == "cancelled"
        deprecations = (
            db.query(CorrectionProposal)
            .filter_by(project_id="default", status="pending")
            .filter(CorrectionProposal.id != "inflight")
            .all()
        )
        assert len(deprecations) == 1
        proposal = deprecations[0]
        assert proposal.target == "concept:orders"
        assert proposal.approval_tier == "manual"
        assert (
            json.loads(proposal.structured_patch)["concepts"]["orders"]["deprecated"]
            is True
        )
        report = json.loads(proposal.gate_report)
        assert report["evidence"]["trigger_evidence"]["change_type"] == "D"
        health = db.get(EntityHealthStatus, ("default", "concept:orders"))
        assert (health.status, health.stale_reason) == (
            "stale",
            "source_doc_deleted",
        )


def test_soft_deprecation_fields_survive_override_materialization(
    tmp_path, monkeypatch
):
    from test_auto_build import configure

    from semantica_dataagent.canonical import Record
    from semantica_dataagent.semantic_overrides import apply_overrides_detailed

    configure(tmp_path, monkeypatch)
    from override_fixtures import seed_override_entries

    seed_override_entries(
        tmp_path,
        {
            "version": 1,
            "concepts": {
                "orders": {
                    "name": "订单",
                    "deprecated": True,
                    "deprecated_reason": "source_doc_deleted",
                }
            },
            "metrics": {
                "order-count": {
                    "name": "订单数",
                    "expression": "COUNT(*)",
                    "dialect": "hive",
                    "concept_ref": "orders",
                    "deprecated": True,
                    "deprecated_reason": "source_doc_deleted",
                }
            },
        },
    )
    records = [
        Record(
            "concept",
            {"ref": "concept:orders", "name": "订单"},
            "concepts.json",
            "concepts.json",
            ("concepts.json",),
        ),
        Record(
            "metric_definition",
            {
                "ref": "metric:order-count",
                "name": "订单数",
                "expression": "COUNT(*)",
                "dialect": "hive",
                "concept_ref": "concept:orders",
            },
            "metric_definitions.json",
            "metric_definitions.json",
            ("metric_definitions.json",),
        ),
    ]

    result = apply_overrides_detailed(records, "default", source_dir=tmp_path)

    by_ref = {
        record.data["ref"]: record.data
        for record in result.records
        if "ref" in record.data
    }
    assert by_ref["concept:orders"]["deprecated"] is True
    assert by_ref["metric:order-count"]["deprecated"] is True
    assert by_ref["metric:order-count"]["deprecated_reason"] == "source_doc_deleted"


def test_migration_0072_round_trips_existing_jobs(tmp_path, monkeypatch):
    import sqlite3

    from alembic import command
    from alembic.script import ScriptDirectory
    from test_auto_build import configure

    from semantica_dataagent.cli import _migration_config

    configure(tmp_path, monkeypatch)
    config = _migration_config()
    command.downgrade(config, "0071")
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(tmp_path / "app.db") as db:
        db.execute(
            """INSERT INTO conversations
               (id, owner_id, title, agent, provider_id, model, created_at,
                updated_at, project_id)
               VALUES ('conv-642', 'owner', 'seed', 'agent', 'provider',
                       'model', ?, ?, 'default')""",
            (now, now),
        )
        db.execute(
            """INSERT INTO correction_proposals
               (id, owner_id, target, patch, original, diff, reason, status,
                created_at, project_id)
               VALUES ('proposal-642', 'owner', 'table:shop.orders', '', '',
                       '', 'seed', 'pending', ?, 'default')""",
            (now,),
        )
        db.execute(
            """INSERT INTO builds
               (status, started_at, counts, build_type, source_commit,
                generation, source_hashes, project_id)
               VALUES ('succeeded', ?, '{}', 'full', 'seed-commit',
                       'seed-generation', '{}', 'default')""",
            (now,),
        )
        db.execute("INSERT INTO settings (key, value) VALUES ('issue642.seed', '1')")
        db.execute(
            """INSERT INTO generation_pointer (project_id, generation)
               VALUES ('default', 'seed-generation')"""
        )
        db.execute(
            """INSERT INTO document_extraction_jobs
               (id, project_id, source_commit, doc_path, document_sha256, status,
                requester_id, build_requested, batch_id, generation, cursor,
                model_batches, created_at, updated_at, message)
               VALUES (9, 'default', 'abc123', 'knowledge/cat/a.md', 'digest',
                       'pending', 'user', 0, NULL, 'gen', NULL, '{}', ?, ?, NULL)""",
            (now, now),
        )

    seeded_tables = (
        "users",
        "conversations",
        "correction_proposals",
        "builds",
        "settings",
        "generation_pointer",
    )
    with sqlite3.connect(tmp_path / "app.db") as db:
        columns = {
            table: [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
            for table in seeded_tables
        }

    def snapshot():
        with sqlite3.connect(tmp_path / "app.db") as db:
            return {
                table: db.execute(
                    f"SELECT {', '.join(cols)} FROM {table} ORDER BY rowid"
                ).fetchall()
                for table, cols in columns.items()
            }

    before = snapshot()
    assert len(ScriptDirectory.from_config(config).get_heads()) == 1
    command.upgrade(config, "head")
    assert len(ScriptDirectory.from_config(config).get_heads()) == 1
    assert snapshot() == before
    with sqlite3.connect(tmp_path / "app.db") as db:
        row = db.execute(
            """SELECT source_commit, build_id, event_key, change_type, old_doc_path
               FROM document_extraction_jobs WHERE id = 9"""
        ).fetchone()
    assert row == ("abc123", None, "commit:abc123", "A", None)

    command.downgrade(config, "0071")
    assert snapshot() == before
    with sqlite3.connect(tmp_path / "app.db") as db:
        row = db.execute(
            """SELECT source_commit, doc_path FROM document_extraction_jobs
               WHERE id = 9"""
        ).fetchone()
    assert row == ("abc123", "knowledge/cat/a.md")
