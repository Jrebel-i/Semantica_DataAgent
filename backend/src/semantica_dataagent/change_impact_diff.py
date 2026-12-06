"""Normalize committed pull artifacts and compare table, field and task changes."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from . import knowledge
from .ossie_source import OssieAdapter
from .refs import bounded_ref
from .semantic_overrides import dtb_metric_hash
from .source_directory import git, safe, safe_name

SQL_TIMEOUT_SECONDS = 3
TableKey = tuple[str, str, str]
FieldType = tuple[str, bool]
_INTEGERS = {"tinyint": 0, "smallint": 1, "int": 2, "integer": 2, "bigint": 3}
_TYPE_ALIASES = {"integer": "int", "bool": "boolean", "long": "bigint"}


@dataclass
class Snapshot:
    tables: dict[TableKey, dict[str, FieldType]] = field(default_factory=dict)
    tasks: dict[str, dict] = field(default_factory=dict)
    metric_hashes: dict[str, str] = field(default_factory=dict)

    def field_tables(self) -> dict[str, str]:
        return {
            _field_ref(key, name): _table_ref(key)
            for key, fields in self.tables.items()
            for name in fields
        }


@dataclass(frozen=True)
class Change:
    kind: str
    ref: str
    table_ref: str | None = None
    before: str | bool | None = None
    after: str | bool | None = None
    candidates: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    reason: str | None = None


def _table_ref(key: TableKey) -> str:
    catalog, database, name = key
    return knowledge.reference(
        "table", {"catalog": catalog, "database": database, "name": name}
    )


def _field_ref(key: TableKey, name: str) -> str:
    catalog, database, table = key
    return knowledge.reference(
        "field",
        {"catalog": catalog, "database": database, "table": table, "name": name},
    )


def _table_key(data: dict, table: str) -> TableKey:
    return data.get("catalog") or "", data["database"], table


def read_snapshot(root: Path, commit: str, instance_id: str) -> Snapshot:
    """Normalize just one instance's committed blobs with the build adapter."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise ValueError("Invalid snapshot commit")
    model_dir = f"ossie/{instance_id}"
    tasks_path = f"pulls/{instance_id}/tasks.json"
    entries = git(root, "ls-tree", "-r", "-z", commit, "--", model_dir, tasks_path)
    result = Snapshot()
    with TemporaryDirectory(prefix="sda-impact-") as temp:
        temp_root = Path(temp)
        for entry in entries.split(b"\0"):
            if not entry:
                continue
            metadata, raw_path = entry.split(b"\t", 1)
            mode, kind, blob = metadata.split()
            path = raw_path.decode()
            if kind != b"blob" or mode not in (b"100644", b"100755"):
                raise ValueError("Invalid artifact in snapshot")
            if path == tasks_path:
                tasks = json.loads(git(root, "cat-file", "blob", blob.decode()))
                if not isinstance(tasks, list):
                    raise ValueError("Invalid task snapshot")
                for task in tasks:
                    if (
                        not isinstance(task, dict)
                        or not isinstance(task.get("name"), str)
                        or not isinstance(task.get("sql"), str)
                        or any(
                            task.get(key) is not None and not isinstance(task[key], str)
                            for key in ("type", "dialect")
                        )
                    ):
                        raise ValueError("Invalid task artifact")
                    ref = bounded_ref("task:" + quote(task["name"], safe=""))
                    if ref in result.tasks:
                        raise ValueError("Duplicate task in snapshot")
                    result.tasks[ref] = task
            elif Path(path).suffix.lower() in {".yaml", ".yml", ".json"}:
                local_path = safe(temp_root, safe_name(path))
                local_path.parent.mkdir(parents=True, exist_ok=True)
                local_path.write_bytes(git(root, "cat-file", "blob", blob.decode()))
        for record in OssieAdapter().read(temp_root, {"path": model_dir}).records:
            data = record.data
            if record.kind == "metric_definition":
                result.metric_hashes[data["ref"]] = dtb_metric_hash(data)
            elif record.kind == "table":
                result.tables.setdefault(_table_key(data, data["name"]), {})
            elif record.kind == "field":
                result.tables[_table_key(data, data["table"])][data["name"]] = (
                    data["type"],
                    data["partition"],
                )
    return result


def _type_name(raw: str) -> str:
    name = re.sub(r"\s+", "", raw.lower())
    return _TYPE_ALIASES.get(name, name)


def _widens(old: str, new: str) -> bool:
    if old in _INTEGERS and new in _INTEGERS:
        return _INTEGERS[old] < _INTEGERS[new]
    if (old, new) == ("float", "double"):
        return True
    old_decimal = re.fullmatch(r"decimal\((\d+),(\d+)\)", old)
    new_decimal = re.fullmatch(r"decimal\((\d+),(\d+)\)", new)
    if old_decimal and new_decimal:
        old_precision, old_scale = map(int, old_decimal.groups())
        new_precision, new_scale = map(int, new_decimal.groups())
        return (
            new_scale >= old_scale
            and new_precision - new_scale >= old_precision - old_scale
        )
    old_text = re.fullmatch(r"(?:var)?char\((\d+)\)", old)
    new_text = re.fullmatch(r"varchar\((\d+)\)", new)
    return bool(
        old_text
        and (new == "string" or new_text and int(old_text[1]) <= int(new_text[1]))
    )


def _schema_changes(old: Snapshot, new: Snapshot) -> list[Change]:
    changes = []
    added_tables = new.tables.keys() - old.tables.keys()
    added_per_schema = defaultdict(list)
    for key in sorted(added_tables):
        added_per_schema[key[:2]].append(key)

    for key in sorted(old.tables.keys() | new.tables.keys()):
        table_ref = _table_ref(key)
        before, after = old.tables.get(key), new.tables.get(key)
        if before is None:
            changes.append(Change("table_added", table_ref))
        if after is None:
            candidates = []
            for candidate in added_per_schema[key[:2]]:
                new_names = new.tables[candidate].keys()
                assert before is not None
                union = before.keys() | new_names
                if union and 10 * len(before.keys() & new_names) >= 7 * len(union):
                    candidates.append(_table_ref(candidate))
            changes.append(
                Change("table_deleted", table_ref, candidates=tuple(candidates))
            )

        old_fields, new_fields = before or {}, after or {}
        added = sorted(new_fields.keys() - old_fields.keys())
        for name in sorted(old_fields.keys() | new_fields.keys()):
            ref = _field_ref(key, name)
            if name not in old_fields:
                changes.append(Change("field_added", ref, table_ref))
                continue
            old_type, old_partition = old_fields[name]
            old_type = _type_name(old_type)
            if name not in new_fields:
                field_candidates = tuple(
                    _field_ref(key, candidate)
                    for candidate in added
                    if old_type == _type_name(new_fields[candidate][0])
                    and old_partition == new_fields[candidate][1]
                )
                changes.append(
                    Change("field_deleted", ref, table_ref, candidates=field_candidates)
                )
                continue
            new_type, new_partition = new_fields[name]
            new_type = _type_name(new_type)
            if old_type != new_type:
                kind = (
                    "compatible_widening"
                    if _widens(old_type, new_type)
                    else "incompatible_change"
                )
                changes.append(Change(kind, ref, table_ref, old_type, new_type))
            if old_partition != new_partition:
                changes.append(
                    Change(
                        "partition_changed",
                        ref,
                        table_ref,
                        old_partition,
                        new_partition,
                    )
                )
    return changes


# Keep tokenization under the same deadline as AST comparison.
_SQL_FINGERPRINT_WORKER = """
import json
import sys

from sqlglot import tokenize

from semantica_dataagent.change_impact_sql import fingerprint

task = json.load(sys.stdin)
result = fingerprint(task)
if "ast" in result:
    tokens = tokenize(task["sql"], read=result["dialect"])
    result["comments"] = [comment for token in tokens for comment in token.comments]
print(json.dumps(result))
"""


def _fingerprint(task: dict) -> dict:
    try:
        output = subprocess.run(
            [sys.executable, "-c", _SQL_FINGERPRINT_WORKER],
            input=json.dumps(task),
            text=True,
            capture_output=True,
            check=True,
            timeout=SQL_TIMEOUT_SECONDS,
        )
        return json.loads(output.stdout)
    except subprocess.TimeoutExpired:
        return {"reason": "timeout"}
    except (subprocess.SubprocessError, ValueError, OSError, IndexError) as exc:
        return {"reason": type(exc).__name__}


def _resolve_outputs(names: set[TableKey], tables: set[TableKey]) -> tuple[str, ...]:
    by_database: dict[tuple[str, str], set[TableKey]] = defaultdict(set)
    by_name: dict[str, set[TableKey]] = defaultdict(set)
    for location in tables:
        by_database[location[1:]].add(location)
        by_name[location[2]].add(location)
    refs = set()
    for name in names:
        catalog, database, table = name
        if name in tables:
            refs.add(_table_ref(name))
            continue
        if catalog:
            continue
        matches = by_database[database, table] if database else by_name[table]
        if len(matches) == 1:
            refs.add(_table_ref(next(iter(matches))))
    return tuple(sorted(refs))


def diff_snapshots(old: Snapshot, new: Snapshot) -> list[Change]:
    changes = _schema_changes(old, new)
    table_keys = old.tables.keys() | new.tables.keys()
    for ref in sorted(old.tasks.keys() | new.tasks.keys()):
        before, after = old.tasks.get(ref), new.tasks.get(ref)
        if before is None:
            changes.append(Change("task_added", ref))
            continue
        if after is None:
            parsed = _fingerprint(before)
            outputs = _resolve_outputs(
                {tuple(output) for output in parsed.get("outputs", ())}, table_keys
            )
            changes.append(
                Change(
                    "task_deleted", ref, outputs=outputs, reason=parsed.get("reason")
                )
            )
            continue
        if all(before.get(key) == after.get(key) for key in ("sql", "dialect", "type")):
            continue
        prior, current = _fingerprint(before), _fingerprint(after)
        outputs = _resolve_outputs(
            {
                tuple(output)
                for parsed in (prior, current)
                for output in parsed.get("outputs", ())
            },
            table_keys,
        )
        if reason := prior.get("reason") or current.get("reason"):
            old_hash = hashlib.sha256(before["sql"].encode()).hexdigest()
            new_hash = hashlib.sha256(after["sql"].encode()).hexdigest()
            if (
                old_hash != new_hash
                or before.get("dialect") != after.get("dialect")
                or before.get("type") != after.get("type")
            ):
                changes.append(
                    Change(
                        "task_sql_unconfirmed",
                        ref,
                        before=old_hash,
                        after=new_hash,
                        outputs=outputs,
                        reason=reason,
                    )
                )
        elif prior["ast"] != current["ast"] or prior["dialect"] != current["dialect"]:
            changes.append(
                Change(
                    "task_logic_changed",
                    ref,
                    before=prior["ast"],
                    after=current["ast"],
                    outputs=outputs,
                )
            )
        elif before["sql"] != after["sql"]:
            kind = (
                "comment_only"
                if prior.get("comments") != current.get("comments")
                else "formatting_only"
            )
            changes.append(Change(kind, ref))
    return changes
