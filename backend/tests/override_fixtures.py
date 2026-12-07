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
