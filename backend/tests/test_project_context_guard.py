"""Guard the single project-context entry point for project-scoped reads."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src" / "semantica_dataagent"
ENTRY = SOURCE_ROOT / "project_context.py"
MIGRATIONS = SOURCE_ROOT / "migrations"

PROJECT_SETTING_KEYS = {
    "knowledge_generation",
    "source_directory",
    "generation_retention",
    "schedule_interval_seconds",
    "dimension_value_limit",
}
STORAGE_PREFIX = "sda_"
BUILD_QUEUE_NAMES = {"enqueue_build", "add_queued_build"}

# Exact literals that contain the storage prefix but never name storage.
ALLOWED_PREFIX_LITERALS = {
    # Session cookie, session token and personal service-account token.
    ("auth_api.py", "sda_session"),
    ("auth_api.py", "sda_sess_"),
    ("auth_api.py", "sda_sa_"),
    # sqlglot-only synthetic catalog; see task_stage._UNQUALIFIED_CATALOG_PREFIX.
    ("task_stage.py", "__sda_unqualified__"),
    # Dropped during the one-time constraint rename; never created under this name.
    ("discovery_context.py", "sda_reconciliation_backfill_key"),
}


def _allowed(path: Path) -> bool:
    return path == ENTRY or MIGRATIONS in path.parents


def _string_values(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        return [
            item.value
            for item in node.values
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        ]
    return []


def _violations(path: Path, source: str) -> list[str]:
    tree = ast.parse(source, filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        for value in _string_values(node):
            if value in PROJECT_SETTING_KEYS:
                found.append(
                    f"{path.name}:{node.lineno}: direct project setting {value!r}"
                )
            if (
                STORAGE_PREFIX in value
                and (path.name, value) not in ALLOWED_PREFIX_LITERALS
            ):
                found.append(
                    f"{path.name}:{node.lineno}: direct storage prefix {value!r}"
                )
            if value == "SDA":
                found.append(
                    f"{path.name}:{node.lineno}: direct label prefix {value!r}"
                )
        if isinstance(node, ast.Name) and node.id == "PluginConfig":
            found.append(f"{path.name}:{node.lineno}: direct PluginConfig access")
        if isinstance(node, ast.Attribute) and node.attr == "PluginConfig":
            found.append(f"{path.name}:{node.lineno}: direct PluginConfig access")
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "PluginConfig":
                    found.append(
                        f"{path.name}:{node.lineno}: direct PluginConfig import"
                    )
        if isinstance(node, ast.ImportFrom) and node.module in {
            "build_queue",
            ".build_queue",
        }:
            for alias in node.names:
                if alias.name in BUILD_QUEUE_NAMES:
                    found.append(
                        f"{path.name}:{node.lineno}: direct build queue read "
                        f"{alias.name}"
                    )
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "enqueue"
            and isinstance(node.value, ast.Name)
            and node.value.id == "build_queue"
        ):
            found.append(f"{path.name}:{node.lineno}: direct build_queue.enqueue")
    return found


def scan(root: Path = SOURCE_ROOT) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if _allowed(path):
            continue
        found.extend(_violations(path, path.read_text(encoding="utf-8")))
    return found


def test_project_level_reads_only_use_the_context_entry():
    violations = scan()
    assert not violations, "\n".join(violations)


def test_guard_allows_only_the_known_non_storage_literals(tmp_path: Path):
    allowed = tmp_path / "task_stage.py"
    assert not _violations(allowed, 'prefix = "__sda_unqualified__"\n')
    assert not _violations(
        tmp_path / "discovery_context.py",
        'legacy = "sda_reconciliation_backfill_key"\n',
    )
    assert _violations(allowed, 'prefix = "sda_reconciliation_backfill_key"\n')
    assert _violations(tmp_path / "other.py", 'prefix = "__sda_unqualified__"\n')

    auth = tmp_path / "auth_api.py"
    for literal in ("sda_session", "sda_sess_", "sda_sa_"):
        assert not _violations(auth, f"prefix = {literal!r}")
        assert _violations(auth, f"prefix = {literal + 'knowledge'!r}")
        assert _violations(tmp_path / "other.py", f"prefix = {literal!r}")


@pytest.mark.parametrize(
    "source",
    [
        'value = values["knowledge_generation"]\n',
        'value = values["source_directory"]\n',
        'collection = "sda_" + generation\n',
        'path = Path("sda_knowledge")\n',
        'label = f"SDA{kind}"\n',
        "row = db.query(PluginConfig).all()\n",
        "from .build_queue import enqueue_build\n",
        "build_queue.enqueue()\n",
    ],
)
def test_guard_detects_new_direct_reads(tmp_path: Path, source: str):
    path = tmp_path / "violation.py"
    path.write_text(source, encoding="utf-8")
    assert _violations(path, source)
