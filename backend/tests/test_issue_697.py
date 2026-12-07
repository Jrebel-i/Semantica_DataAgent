"""Coverage denominator, narrative ratio, and complete-scan round rules."""

from collections.abc import Iterator

import pytest

from semantica_dataagent import coverage


def _manifest(count: int, kept: int = 0) -> dict:
    return {
        "metrics": {
            f"k{index}": "kept_in_doc" if index < kept else "expressed"
            for index in range(count)
        }
    }


def test_deleted_documents_do_not_shrink_the_stored_denominator():
    summary = coverage.summarize({}, {}, _manifest(5, kept=1))["metrics"]

    assert summary.denominator == 5
    assert summary.counts.expressed == 4
    assert summary.counts.kept_in_doc == 1
    assert summary.reconciled_statement_ratio == 0.8
    assert summary.narrative_ratio == 0.2
    assert not summary.narrative_limit_exceeded
    assert summary.admission_blockers == []


def test_current_observations_update_dispositions_without_dropping_manifest_entries():
    report = coverage.summarize(
        {"document:metrics/live.md": ("metrics", ["unit"])},
        {("document:metrics/live.md", "unit"): [("k1", "conflict")]},
        _manifest(3),
    )

    assert report["metrics"].denominator == 3
    assert report["metrics"].counts.conflict == 1
    assert report["metrics"].counts.expressed == 2


def test_narrative_ratio_above_twenty_percent_blocks_admission():
    summary = coverage.summarize({}, {}, _manifest(5, kept=2))["metrics"]

    assert summary.narrative_ratio == 0.4
    assert summary.narrative_limit_exceeded
    assert summary.admission_blockers == [coverage.NARRATIVE_LIMIT_BLOCKER]


def test_empty_denominator_never_produces_a_passing_conclusion():
    report = coverage.summarize({"document:guides/quiet.md": ("guides", ["quiet"])}, {})
    summary = report["guides"]

    assert summary.denominator == 0
    assert summary.reconciled_statement_ratio is None
    assert summary.narrative_ratio is None
    assert not summary.narrative_limit_exceeded
    assert summary.admission_blockers == [coverage.EMPTY_DENOMINATOR_BLOCKER]


def test_manifest_version_tracks_the_fixed_statement_list():
    assert coverage.statement_manifest_version({"statements": {}}) is None
    first = coverage.statement_manifest_version({"statements": _manifest(3)})
    reordered = coverage.statement_manifest_version(
        {
            "statements": {
                "metrics": dict(reversed(list(_manifest(3)["metrics"].items())))
            }
        }
    )
    changed = coverage.statement_manifest_version({"statements": _manifest(4)})

    assert first is not None and len(first) == 16
    assert first == reordered
    assert first != changed


@pytest.fixture
def database(tmp_path, monkeypatch) -> Iterator[None]:
    from cryptography.fernet import Fernet

    from semantica_dataagent.cli import initialize

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "coverage.db"))
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    initialize()
    yield


def _active_generation(name: str = "test-generation") -> None:
    from semantica_dataagent.db import (
        Build,
        GenerationPointer,
        KnowledgeGeneration,
        generation_pointer,
        sessions,
    )

    with sessions().begin() as db:
        pointer = generation_pointer(db, "default")
        if pointer is None:
            db.add(GenerationPointer(project_id="default", generation=name))
        else:
            pointer.generation = name
        build = Build(
            project_id="default",
            status="succeeded",
            started_at="2026-01-01T00:00:00Z",
            counts="{}",
            generation=name,
            source_commit="abc123",
        )
        db.add(build)
        db.flush()
        db.add(KnowledgeGeneration(name=name, project_id="default", build_id=build.id))


def _chunk(document_ref: str, unit_ref: str) -> dict:
    return {
        "document_ref": document_ref,
        "chunk_ref": unit_ref,
        "category": "metrics",
    }


def _statements(*keys: str) -> list[dict]:
    return [
        {"statement_key": key, "disposition": "expressed", "evidence": {}}
        for key in keys
    ]


def test_record_batch_keeps_invalidated_statements_and_counts_only_complete_rounds(
    database,
):
    from semantica_dataagent.db import sessions

    _active_generation()
    first = _chunk("document:metrics/a.md", "u1")
    second = _chunk("document:metrics/a.md", "u2")
    coverage.record_batch(
        "default",
        "test-generation",
        1,
        [(first, _statements("k1")), (second, _statements("k2"))],
        round_id="complete",
    )
    coverage.record_batch(
        "default",
        "test-generation",
        2,
        [(first, None), (second, _statements("k2"))],
        round_id="partial",
    )

    with sessions()() as db:
        manifest = coverage._read_statement_manifest(db, "default")

    assert set(manifest["statements"]["metrics"]) == {"k1", "k2"}
    assert (
        coverage.complete_scan_rounds(
            manifest,
            {
                ("document:metrics/a.md", "u1"),
                ("document:metrics/a.md", "u2"),
            },
        )
        == 1
    )
    assert (
        coverage.complete_scan_rounds(manifest, {("document:metrics/a.md", "u1")}) == 1
    )
