"""Read canonical records from files named after their entity type."""

import csv
import hashlib
import io
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import ClassVar

from jsonschema import Draft202012Validator, ValidationError, validate
from openpyxl import load_workbook

KINDS = {
    "tables": "table",
    "fields": "field",
    "tasks": "task",
    "lineage": "lineage",
    "column_lineage": "column_lineage",
    "dimension_values": "dimension_value",
    "documents": "document",
    "relationships": "relationship",
    "concepts": "concept",
    "metric_definitions": "metric_definition",
}
SCHEMAS = Path(__file__).resolve().parent / "schemas" / "v2"
if not SCHEMAS.exists():
    SCHEMAS = Path(__file__).resolve().parents[3] / "schemas" / "v2"
_EXCLUDED_ROOTS: ContextVar[tuple[Path, ...]] = ContextVar(
    "canonical_excluded_roots", default=()
)


@contextmanager
def exclude_directories(paths: tuple[Path, ...]):
    """Temporarily ignore directories owned by sibling enabled source adapters."""
    token = _EXCLUDED_ROOTS.set(paths)
    try:
        yield
    finally:
        _EXCLUDED_ROOTS.reset(token)


@dataclass(frozen=True)
class Record:
    kind: str
    data: dict
    source_file: str | None = None
    source_key: str | None = None
    source_files: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReadResult:
    records: list[Record]
    hashes: dict[str, str]
    stats: dict[str, int] = field(default_factory=dict)


@cache
def _load_schema_and_validator(kind: str) -> tuple[dict, Draft202012Validator]:
    schema = json.loads((SCHEMAS / f"{kind}.schema.json").read_text())
    return schema, Draft202012Validator(schema)


class CanonicalAdapter:
    id = "canonical"
    version = "1.0.0"
    display_name = "Canonical"
    project_types = ("warehouse",)
    parameters_schema: ClassVar[dict] = {
        "type": "object",
        "additionalProperties": False,
    }

    def read(self, directory: Path, parameters: dict) -> ReadResult:
        validate(parameters, self.parameters_schema)
        if not directory.is_dir():
            raise ValueError(f"Source directory does not exist: {directory}")
        records = []
        hashes = {}
        base_resolved = directory.resolve()
        excluded = tuple(path.resolve() for path in _EXCLUDED_ROOTS.get())
        for path in sorted(directory.rglob("*")):
            parts = path.relative_to(directory).parts
            if ".git" in parts or (
                parts and parts[0] in {"overrides", "dtb", "dimensions"}
            ):
                continue
            if not path.is_file() or path.suffix.lower() not in {
                ".json",
                ".csv",
                ".xlsx",
            }:
                continue
            resolved = path.resolve()
            if not resolved.is_relative_to(base_resolved):
                raise ValueError("Canonical file escapes source directory")
            if any(resolved.is_relative_to(root) for root in excluded):
                continue
            kind = KINDS.get(path.stem)
            if kind is None:
                raise ValueError(f"Unknown entity file: {path}")
            raw = path.read_bytes()
            hashes[str(path.relative_to(directory))] = hashlib.sha256(raw).hexdigest()
            try:
                if path.suffix.lower() == ".json":
                    rows = json.loads(raw)
                    if not isinstance(rows, list):
                        raise ValueError("Expected an array")
                elif path.suffix.lower() == ".csv":
                    rows = list(
                        csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
                    )
                else:
                    book = load_workbook(
                        io.BytesIO(raw), read_only=True, data_only=True
                    )
                    try:
                        data = iter(book.active.values)
                        headers = next(data)
                        rows = [dict(zip(headers, row, strict=True)) for row in data]
                    finally:
                        book.close()
                schema, validator = _load_schema_and_validator(kind)
                is_tabular = path.suffix.lower() in {".csv", ".xlsx"}
                optional_props = set(schema.get("properties", ())) - set(
                    schema.get("required", ())
                )
                for row in rows:
                    if is_tabular:
                        for key in list(row):
                            if key in optional_props and row[key] in (None, ""):
                                del row[key]
                    if kind == "field" and isinstance(row.get("partition"), str):
                        value = row["partition"].lower()
                        if value in {"true", "false"}:
                            row["partition"] = value == "true"
                    if is_tabular and kind == "relationship":
                        for col_key in ("from_columns", "to_columns"):
                            if isinstance(row.get(col_key), str):
                                row[col_key] = json.loads(row[col_key])
                    validator.validate(row)
                    records.append(
                        Record(kind, row, path.relative_to(directory).as_posix())
                    )
            except (ValueError, ValidationError, TypeError) as exc:
                raise ValueError(f"{path}: {exc}") from exc
        return ReadResult(records, hashes)
