"""Write and read semantic overrides through the model revision store in e2e checks."""

from pathlib import Path
from typing import Any

MESSAGE = "e2e semantic overrides"
SECTIONS = ("tables", "fields", "relationships", "metrics", "concepts")


def read_overrides(root: Path) -> dict[str, Any]:
    from semantica_dataagent.semantic_overrides import load_overrides_file

    return load_overrides_file(root)[0]


def has_overrides(root: Path) -> bool:
    document = read_overrides(root)
    return any(document[section] for section in SECTIONS)


def replace_overrides(
    root: Path,
    document: dict[str, Any],
    *,
    message: str = MESSAGE,
    author: str = "e2e",
) -> None:
    from semantica_dataagent import semantic_overrides, source_directory

    with source_directory.repository(root) as locked:
        written = semantic_overrides.write_override_document_locked(
            locked,
            document,
            owner="overrides_adapter",
            commit_message=message,
            replace=True,
        )
        if written:
            semantic_overrides.commit_override_changes(
                locked, written, message=message, author=author
            )
