"""Read canonical records from model aggregates and legacy entity files."""

import csv
import hashlib
import io
import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

import yaml
from jsonschema import Draft202012Validator, ValidationError, validate
from openpyxl import load_workbook
from referencing import Registry, Resource

from .provenance import validate_attribute_sources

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
MODEL_ROOT = "model"
REVISION_ROOT = Path(MODEL_ROOT, "revisions")
# Number of path components after model/ (including the kind directory).
MODEL_PATH_DEPTHS = {
    "datasets": 3,
    "metrics": 3,
    "concepts": 2,
    "knowledge": 3,
    "overrides": 2,
}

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
def _provenance_registry() -> Registry:
    schema = json.loads((SCHEMAS / "provenance.schema.json").read_bytes())
    return Registry().with_resource(schema["$id"], Resource.from_contents(schema))


@cache
def _load_schema_and_validator(kind: str) -> tuple[dict, Draft202012Validator]:
    schema = json.loads((SCHEMAS / f"{kind}.schema.json").read_text())
    return schema, Draft202012Validator(schema, registry=_provenance_registry())


def model_file_kind(path: Path) -> str:
    parts = path.parts
    kind = parts[1] if len(parts) > 1 else ""
    if (
        not parts
        or parts[0] != MODEL_ROOT
        or len(parts) - 1 != MODEL_PATH_DEPTHS.get(kind)
        or path.suffix != ".yaml"
        or any(part.startswith(".") or "\\" in part or "\x00" in part for part in parts)
    ):
        raise ValueError(f"{path}: invalid model aggregate path")
    return kind


if TYPE_CHECKING:
    from yaml import SafeLoader as _SafeYamlLoader
else:
    _SafeYamlLoader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class _ModelYamlLoader(_SafeYamlLoader):
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ValueError(f"Invalid or duplicate YAML key: {key!r}")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


@cache
def _model_validator(kind: str) -> Draft202012Validator:
    schema = json.loads((SCHEMAS / MODEL_ROOT / f"{kind}.schema.json").read_bytes())
    registry = _provenance_registry()
    for record_kind in (
        "table",
        "field",
        "metric_definition",
        "concept",
        "semantic_override",
    ):
        record_schema, _ = _load_schema_and_validator(record_kind)
        registry = registry.with_resource(
            record_schema["$id"], Resource.from_contents(record_schema)
        )
    return Draft202012Validator(schema, registry=registry)


def _table_identity(data: dict, name_key: str) -> tuple[str, str, str]:
    return data.get("catalog", ""), data["database"], data[name_key]


def _project_model(kind: str, data: dict, source: str) -> list[Record]:
    if kind == "overrides":
        return []
    if kind == "datasets":
        table = data["table"]
        for column in data["fields"]:
            if _table_identity(column, "table") != _table_identity(table, "name"):
                raise ValueError(
                    f"Field {column['name']!r} does not belong to the dataset table"
                )
        return [
            Record("table", table, source),
            *(Record("field", column, source) for column in data["fields"]),
        ]
    if kind == "metrics":
        return [
            Record("metric_definition", metric, source)
            for metric in (data["metric"], *data["variants"])
        ]
    if kind == "concepts":
        return [Record("concept", concept, source) for concept in data["concepts"]]
    return [
        Record(
            "document",
            {
                "category": MODEL_ROOT,
                "generated": True,
                "path": f"{data['id']}/{rule['id']}.md",
                "content": f"# {rule['kind']}: {rule['id']}\n\n{rule['content']}",
            },
            source,
            f"{source}/__derived__/{rule['id']}.md",
        )
        for rule in data["rules"]
    ]


def load_model_yaml(raw: bytes):
    return yaml.load(raw.decode("utf-8-sig"), Loader=_ModelYamlLoader)


def model_entry_identity(kind: str, data: dict):
    if kind == "datasets":
        return _table_identity(data["table"], "name")
    if kind == "metrics":
        return data["metric"]["ref"]
    return data["id"]


def validate_model_entry(kind: str, data: dict, source: str) -> list[Record]:
    try:
        _model_validator(kind).validate(data)
    except ValidationError as exc:
        raise ValueError(f"{source}: {exc.json_path}: {exc.message}") from exc
    projected = _project_model(kind, data, source)
    for record in projected:
        validate_attribute_sources(record.kind, record.data)
    return projected


def _model_files(directory: Path, *, excluded: Path | None = None) -> Iterator[Path]:
    for path in directory.iterdir():
        if path == excluded:
            continue
        if path.is_symlink():
            raise ValueError(f"{path}: symlinks are not supported in model/")
        if path.is_dir():
            yield from _model_files(path)
        elif path.is_file():
            yield path
        else:
            raise ValueError(f"{path}: expected a regular model file or directory")


def _read_model(directory: Path) -> ReadResult:
    from .revisions import active_entries, head_path

    root = directory / MODEL_ROOT
    if root.is_symlink():
        raise ValueError(f"{root}: expected a model directory")
    try:
        root.stat()
    except FileNotFoundError:
        return ReadResult([], {})
    records = []
    hashes = {}
    aggregate_ids: dict[tuple[str, str], str] = {}
    try:
        revisions = dict(active_entries(directory))
        sources = {
            path.relative_to(directory)
            for path in _model_files(root, excluded=directory / REVISION_ROOT)
        }
    except OSError as exc:
        raise ValueError(f"{root}: {exc}") from exc
    for relative in sorted(sources | revisions.keys()):
        path = directory / relative
        source = relative.as_posix()
        try:
            kind = model_file_kind(relative)
            revision = revisions.get(relative)
            if revision is None:
                raw = path.read_bytes()
                data = load_model_yaml(raw)
            else:
                source = head_path(relative).as_posix()
                data = revision.data
                raw = json.dumps(
                    [revision.metadata, data], ensure_ascii=False, sort_keys=True
                ).encode("utf-8")
            projected = validate_model_entry(kind, data, source)
            knowledge = []
            if kind == "knowledge":
                from .knowledge_refs import entries_for_model

                knowledge = entries_for_model(kind, data, revision)
            if kind in {"concepts", "knowledge", "overrides"}:
                key = kind, data["id"]
                if key in aggregate_ids:
                    raise ValueError(
                        f"Duplicate {kind} ID {key[1]!r}: {aggregate_ids[key]}"
                    )
                aggregate_ids[key] = source
            hashes[source] = hashlib.sha256(raw).hexdigest()
            for record in projected:
                if revision is not None:
                    record.data["revision"] = revision.metadata
                if knowledge:
                    match = next(
                        (
                            item
                            for item in knowledge
                            if item.get("document_ref")
                            == _document_ref(
                                record.data["category"], record.data["path"]
                            )
                        ),
                        None,
                    )
                    if match is not None:
                        record.data["knowledge"] = [match]
                if record.source_key:
                    content = record.data["content"]
                    if revision is not None:
                        content = f"{revision.rev}\n{content}"
                    hashes[record.source_key] = hashlib.sha256(
                        content.encode("utf-8")
                    ).hexdigest()
                records.append(record)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            raise ValueError(f"{path}: {exc}") from exc
    return ReadResult(records, hashes)


def _document_ref(category: str, path: str) -> str:
    from .markdown import doc_ref

    return doc_ref(category, path)


def _legacy_files(directory: Path) -> Iterator[Path]:
    def raise_error(error: OSError) -> None:
        raise error

    for root, directories, files in directory.walk(on_error=raise_error):
        ignored = {".git"}
        if root == directory:
            ignored.update(("overrides", "dtb", "dimensions", MODEL_ROOT))
        directories[:] = [name for name in directories if name not in ignored]
        yield from (root / name for name in files if name not in ignored)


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
        model = _read_model(directory)
        records, hashes = model.records, model.hashes
        base_resolved = directory.resolve()
        excluded = tuple(path.resolve() for path in _EXCLUDED_ROOTS.get())
        for path in sorted(_legacy_files(directory)):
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
                    validate_attribute_sources(kind, row)
                    records.append(
                        Record(kind, row, path.relative_to(directory).as_posix())
                    )
            except (ValueError, ValidationError, TypeError) as exc:
                raise ValueError(f"{path}: {exc}") from exc
        return ReadResult(records, hashes)
