"""Builders for semantic override fixtures stored as model revisions."""

from pathlib import Path
from typing import Any


def seed_override_entries_locked(
    root: Path,
    document: dict[str, Any],
    *,
    commit_message: str | None = None,
) -> list[tuple[Path, Any]]:
    """Write *document* as revision entries while the source lock is held."""
    from semantica_dataagent import revisions, semantic_overrides

    changes = semantic_overrides.plan_override_changes(root, document, replace=True)
    if not changes:
        return []
    written = revisions.append_many_locked(
        root,
        changes,
        owner="overrides_adapter",
        commit_message=commit_message,
    )
    if commit_message is None:
        revisions.finish_batch(root)
    return written


def seed_override_entries(
    root: Path,
    document: dict[str, Any],
    *,
    commit: bool = False,
    author: str = "Test",
) -> None:
    """Write *document* as independently versioned ``model/overrides`` entries."""
    from semantica_dataagent import semantic_overrides, source_directory

    message = "Seed semantic overrides"
    with source_directory.repository(root) as locked:
        written = seed_override_entries_locked(
            locked, document, commit_message=message if commit else None
        )
        if commit and written:
            semantic_overrides.commit_override_changes(
                locked, written, message=message, author=author
            )


def run_build_and_collect(project_id: str, monkeypatch):
    """Run one full build against real source reads with storage side effects stubbed."""
    from contextlib import nullcontext

    from semantica_dataagent import knowledge, relationships, stages
    from semantica_dataagent.db import Build, sessions
    from semantica_dataagent.stage_contract import StageResult, StorageHandles

    read_settings = knowledge.settings

    def settings(project_id=None):
        values = dict(read_settings(project_id))
        values.setdefault("embedding_model", "test")
        values.setdefault("embedding_url", "http://localhost")
        values.setdefault("neo4j_uri", "bolt://localhost")
        values.setdefault("neo4j_user", "neo4j")
        values.setdefault("milvus_uri", "http://localhost")
        return values

    monkeypatch.setattr(knowledge, "settings", settings)
    monkeypatch.setattr(knowledge, "configured", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        knowledge,
        "get_filters",
        lambda: {
            "database_include": [],
            "database_exclude": [],
            "task_include": [],
            "task_exclude": [],
        },
    )
    monkeypatch.setattr(knowledge, "validate_records", lambda records: None)
    monkeypatch.setattr(
        knowledge,
        "build_storage",
        lambda values, stats=None: nullcontext(
            StorageHandles("new", None, None, values)
        ),
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda values: None)
    monkeypatch.setattr(knowledge, "read_vectors", lambda values: None)
    monkeypatch.setattr(knowledge, "prune_generations", lambda values: None)
    monkeypatch.setattr(knowledge, "delete_generation_data", lambda values: None)
    monkeypatch.setattr(relationships, "reconcile", lambda *args: None)
    observed = []

    def stage(records, generation, storage):
        observed.extend(records)
        return StageResult()

    monkeypatch.setattr(stages, "STAGES", [stage])
    with sessions().begin() as db:
        build = (
            db.query(Build)
            .filter(Build.project_id == project_id, Build.status == "running")
            .first()
        )
        if build is None:
            build = Build(
                status="running",
                started_at="2026-01-01T00:00:00+00:00",
                counts="{}",
                project_id=project_id,
            )
            db.add(build)
        build.build_type = "full"
        db.flush()
        build_id = build.id
    knowledge.run_build(build_id)
    with sessions()() as db:
        result = db.get(Build, build_id)
        assert result.status == "succeeded", result.error
    return observed
