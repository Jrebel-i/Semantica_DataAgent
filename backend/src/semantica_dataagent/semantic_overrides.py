"""Git-backed structured semantic overrides, L1 static validation, and SQLite migration."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import re
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cached_property, lru_cache
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import unquote
from uuid import uuid4

import sqlglot
import yaml
from jsonschema import Draft202012Validator
from pydantic import BaseModel, Field
from sqlglot import exp

from .adjudications import (
    OVERRIDE_SELECTORS,
    Adjudication,
    Candidate,
    override_attributes,
    override_fact_refs,
)
from .canonical import Record
from .db import MetadataOverride, sessions
from .knowledge_refs import (
    entries_from_data,
    entry_for_override,
)
from .provenance import (
    DESCRIPTIVE_ATTRIBUTES,
    FACT_KINDS,
    attribute_sources,
    fact_values,
    finalize_fact,
    mark_override,
    override_source,
    validate_attribute_sources,
)
from .relationship_identity import relationship_ref

logger = logging.getLogger(__name__)

OVERRIDE_RELATIVE_PATH = "model/overrides"
_LEGACY_OVERRIDE_DIR = "overrides"
_LEGACY_OVERRIDE_STEM = "semantic_overrides"
_LEGACY_OVERRIDE_SUFFIX = ".yaml"
OVERRIDE_METRICS_DOC_PATH = "overrides/semantic_overrides/metrics.md"
OVERRIDE_METRICS_CATEGORY = "语义覆盖指标"
OVERRIDE_METRICS_SOURCE_KEY = (
    f"overrides/__derived__/{OVERRIDE_METRICS_CATEGORY}/metrics.md"
)
LEGACY_MIGRATION_AUTHOR = "系统迁移"

_SECTION_KEYS = ("tables", "fields", "relationships", "metrics", "concepts")
_SLUG_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]*")
_METRIC_DEFINITION_DIALECTS = frozenset({"hive", "spark", "doris"})

_DIALECT_MAP: dict[str | None, str | None] = {
    None: None,
    "": None,
    "hive": "hive",
    "spark": "spark",
    "doris": "doris",
    "OSSIE_SQL_2026": "spark",
    "ANSI_SQL": None,
}

_FORBIDDEN_SQL_NODES = tuple(
    node
    for node in (
        getattr(exp, "Drop", None),
        getattr(exp, "Delete", None),
        getattr(exp, "Insert", None),
        getattr(exp, "Update", None),
        getattr(exp, "Create", None),
        getattr(exp, "Alter", None),
        getattr(exp, "Merge", None),
        getattr(exp, "Command", None),
        getattr(exp, "TruncateTable", None),
        getattr(exp, "Pragma", None),
    )
    if node is not None
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "api_key",
        re.compile(
            r"\b(?:sk-(?:ant-)?[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})"
        ),
    ),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("bearer_token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]{12,}")),
    (
        "credential_assignment",
        re.compile(
            r"(?i)\b(?:password|passwd|pwd|secret|api_key|apikey|access_key|secret_key|auth_token|private_key)\b\s*[:=]\s*['\"]?[^\s'\"]{4,}"
        ),
    ),
    (
        "connection_string",
        # Try each scheme-character run once. Preserve any characters before its first letter.
        re.compile(
            r"(?<![a-z0-9+.-])(?P<scheme_prefix>[0-9+.-]*+)"
            r"[a-z][a-z0-9+.-]*+://[^:\s/@]+:[^@\s/@]+@"
        ),
    ),
)

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above)\s+(?:instructions|prompts?|rules?)\b"
    ),
    re.compile(
        r"(?i)\b(?:override|bypass)\s+(?:the\s+)?system\s+(?:prompt|instructions|rules?)\b"
    ),
    re.compile(r"(?i)(?:<\|im_start\|>|<\|system\|>|\[INST\]|<<SYS>>)"),
    re.compile(
        r"(?:忽略|无视|跳过|覆盖)(?:之前|以前|上述|以上|全部|所有)+(?:的)?(?:指令|提示词?|规则|约束|系统设定)"
    ),
    re.compile(r"(?:泄露|输出|打印|返回)(?:系统提示词?|全部密钥|密码|环境变量)"),
)


def scrub_untrusted_text(value: str) -> str:
    """Redact credentials/secrets and neutralize prompt-injection directives in text."""
    cleaned = str(value or "")
    for kind, pattern in _SECRET_PATTERNS:
        replacement = (
            r"\g<scheme_prefix>[REDACTED]"
            if kind == "connection_string"
            else "[REDACTED]"
        )
        cleaned = pattern.sub(replacement, cleaned)
    for pattern in _INJECTION_PATTERNS:
        cleaned = pattern.sub("[FILTERED]", cleaned)
    return cleaned


_PRIVATE_KEY_LABEL = r"[A-Z0-9 ]*PRIVATE KEY"
DOCUMENT_PRIVATE_KEY_PATTERN = rf"(?is).*-----(?:BEGIN|END) {_PRIVATE_KEY_LABEL}-----.*"
_DOCUMENT_PRIVATE_KEY_BLOCK = re.compile(
    rf"-----BEGIN ({_PRIVATE_KEY_LABEL})-----.*?(?:-----END \1-----|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_DOCUMENT_BASIC_AUTH = re.compile(r"\bBasic[ \t]+([A-Za-z0-9+/]{8,}={0,2})")
_DOCUMENT_CREDENTIAL_KEY = (
    r"(?:[A-Za-z0-9]+[-_])*(?:password|passwd|pwd|secret|token|"
    r"api[-_]?key|access[-_]?key(?:[-_]id)?|private[-_]?key|client[-_]?secret|"
    r"credential|signature|sig)"
)
_DOCUMENT_CREDENTIALS = (
    re.compile(
        r"""(?i)\bauthorization["']?[ \t]*[:=][ \t]*["']?"""
        r"(?:basic|bearer)[ \t]+[A-Za-z0-9._~+/=-]+"
    ),
    re.compile(r"(?<![A-Za-z0-9_-])eyJ[\w-]+\.[\w-]+\.[\w-]+", re.ASCII),
    re.compile(rf"""(?i)(?<=[?&]){_DOCUMENT_CREDENTIAL_KEY}=[^&\s"']+"""),
    re.compile(
        rf"""(?i)(?<![A-Za-z0-9_-]){_DOCUMENT_CREDENTIAL_KEY}["']?[ \t]*[:=][ \t]*"""
        r"""(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|[^\s"']+)"""
    ),
)
# ASCII identifier boundaries still allow matches next to Chinese prose.
_NUMBER_START = r"(?<![A-Za-z0-9_])(?<![A-Za-z0-9_][.-])"
_NUMBER_END = r"(?![A-Za-z0-9_]|\.[0-9])"
_DOCUMENT_PERSONAL_INFO = (
    re.compile(
        r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@"
        r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
        r"[A-Za-z]{2,63}(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
    ),
    re.compile(
        rf"{_NUMBER_START}(?:(?:\+?86)[ -]?)?1[3-9][0-9](?:[ -]?[0-9]{{4}}){{2}}{_NUMBER_END}"
    ),
    re.compile(
        rf"{_NUMBER_START}[1-9][0-9]{{5}}(?:18|19|20)[0-9]{{2}}"
        rf"(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])[0-9]{{3}}[0-9Xx]{_NUMBER_END}"
    ),
)


def _scrub_basic_auth(match: re.Match[str]) -> str:
    # An unlabelled Basic scheme needs a base64 user:password pair to distinguish prose.
    try:
        decoded = base64.b64decode(match[1], validate=True)
    except binascii.Error:
        return match[0]
    return "[REDACTED]" if b":" in decoded else match[0]


def scrub_document_model_text(value: str) -> str:
    """Redact document draft input before any model payload truncation."""
    cleaned = _DOCUMENT_PRIVATE_KEY_BLOCK.sub("[REDACTED]", str(value or ""))
    cleaned = _DOCUMENT_BASIC_AUTH.sub(_scrub_basic_auth, cleaned)
    for pattern in (*_DOCUMENT_CREDENTIALS, *_DOCUMENT_PERSONAL_INFO):
        cleaned = pattern.sub("[REDACTED]", cleaned)
    return scrub_untrusted_text(cleaned)


@dataclass(frozen=True)
class OverrideApplyResult:
    """Result of overlaying structured semantic overrides onto build records."""

    records: list[Record]
    stale_overrides: list[dict[str, str]] = field(default_factory=list)
    adjudications: list[Adjudication] = field(default_factory=list)
    applied_count: int = 0
    materialized_metrics: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class GateReport:
    """Result of running L1 deterministic validation checks on a correction."""

    passed: bool
    checks: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize gate results for database persistence and API responses."""
        return {
            "passed": self.passed,
            "checks": list(self.checks),
            "errors": list(self.errors),
        }


class GateValidationError(ValueError):
    """Raised when a proposal fails L1 deterministic static validation."""

    def __init__(self, report: GateReport):
        self.report = report
        super().__init__("; ".join(report.errors) or "L1 static validation failed")


@dataclass
class _SchemaIndex:
    """In-memory index of physical tables and their column names in a generation."""

    tables: dict[tuple[str, str, str], set[str]] = field(default_factory=dict)
    by_db_table: dict[tuple[str, str], list[tuple[str, str, str]]] = field(
        default_factory=dict
    )
    by_name: dict[str, list[tuple[str, str, str]]] = field(default_factory=dict)

    @classmethod
    def from_records(cls, records: list[Record]) -> _SchemaIndex:
        index = cls()
        for record in records:
            if record.kind == "table":
                key = (
                    _norm_cat(record.data.get("catalog")),
                    record.data["database"],
                    record.data["name"],
                )
                index._register_table(key)
        for record in records:
            if record.kind == "field":
                key = (
                    _norm_cat(record.data.get("catalog")),
                    record.data["database"],
                    record.data["table"],
                )
                index._register_table(key)
                index.tables[key].add(record.data["name"])
        return index

    @classmethod
    def from_described(cls, tables: list[dict[str, Any]]) -> _SchemaIndex:
        index = cls()
        for table in tables:
            key = (
                _norm_cat(table.get("catalog")),
                str(table.get("database") or ""),
                str(table.get("name") or ""),
            )
            index._register_table(key)
            for col in table.get("fields") or ():
                cname = str(col.get("name") or "")
                if cname:
                    index.tables[key].add(cname)
        return index

    @classmethod
    def from_entity_hashes(cls, hashes: Mapping[str, str]) -> _SchemaIndex:
        index = cls()
        for ref in hashes:
            if not ref.startswith("table:"):
                continue
            parts = tuple(unquote(part) for part in ref[len("table:") :].split("."))
            if len(parts) == 3:
                index._register_table((parts[0], parts[1], parts[2]))
            elif len(parts) == 2:
                index._register_table(("", parts[0], parts[1]))
        return index

    @cached_property
    def dependency_refs(self) -> set[str]:
        from .knowledge import reference
        from .refs import bounded_ref

        refs = set()
        for (catalog, database, table), columns in self.tables.items():
            scope = {"catalog": catalog, "database": database}
            refs.add(bounded_ref(reference("table", {**scope, "name": table})))
            refs.update(
                bounded_ref(
                    reference("field", {**scope, "table": table, "name": column})
                )
                for column in columns
            )
        return refs

    def _register_table(self, key: tuple[str, str, str]) -> None:
        if key not in self.tables:
            self.tables[key] = set()
            self.by_db_table.setdefault((key[1], key[2]), []).append(key)
            self.by_name.setdefault(key[2], []).append(key)

    def match_table(
        self, catalog: str | None, database: str, name: str
    ) -> list[tuple[str, str, str]]:
        cat = _norm_cat(catalog)
        if cat:
            key = (cat, database, name)
            return [key] if key in self.tables else []
        candidates = self.by_db_table.get((database, name), [])
        empty = [c for c in candidates if c[0] == ""]
        return empty or list(candidates)

    def candidates(
        self, catalog: str | None, database: str | None, name: str
    ) -> list[tuple[str, str, str]]:
        if _norm_cat(catalog):
            return self.match_table(catalog, database or "", name)
        if database:
            return list(self.by_db_table.get((database, name), []))
        return list(self.by_name.get(name, []))

    def resolve_table_ref(self, ref: str) -> list[tuple[str, str, str]]:
        parts = [p.strip() for p in ref.split(".") if p.strip()]
        if len(parts) == 3:
            return self.match_table(parts[0], parts[1], parts[2])
        if len(parts) == 2:
            return self.match_table(None, parts[0], parts[1])
        if len(parts) == 1:
            return list(self.by_name.get(parts[0], []))
        return []


def _write_ambiguities(patch: dict[str, Any], index: _SchemaIndex) -> list[str]:
    errors: list[str] = []

    def check(label: str, catalog: str | None, database: str | None, name: str) -> None:
        candidates = index.candidates(catalog, database, name)
        if not _norm_cat(catalog) and len({key[0] for key in candidates}) > 1:
            names = [
                ".".join(part for part in key if part) for key in sorted(candidates)
            ]
            errors.append(
                f"{label}: ambiguous table; specify catalog: {', '.join(names)}"
            )

    for key, entry in patch["tables"].items():
        check(f"table '{key}'", entry.get("catalog"), entry["database"], entry["name"])
    for key, entry in patch["fields"].items():
        check(f"field '{key}'", entry.get("catalog"), entry["database"], entry["table"])
    for key, entry in patch["relationships"].items():
        for side in ("from", "to"):
            check(
                f"relationship '{key}' {side}",
                entry.get(f"{side}_catalog"),
                entry[f"{side}_database"],
                entry[f"{side}_table"],
            )
    for key, entry in patch["metrics"].items():
        refs = _metric_table_names(entry)
        for ref in refs:
            parts = str(ref).split(".")
            if len(parts) == 1:
                check(f"metric '{key}'", None, None, parts[0])
            elif len(parts) == 2:
                check(f"metric '{key}'", None, parts[0], parts[1])
        for sql in [entry["expression"], *(entry.get("filters") or [])]:
            try:
                parsed = sqlglot.parse_one(
                    str(sql), read=_DIALECT_MAP.get(entry.get("dialect"))
                )
            except sqlglot.errors.SqlglotError:
                continue
            if parsed is not None:
                for col in parsed.find_all(exp.Column):
                    parts = [p.name for p in col.parts if getattr(p, "name", None)]
                    if len(parts) == 3:
                        scoped = [
                            candidate
                            for ref in refs
                            for candidate in index.resolve_table_ref(str(ref))
                            if candidate[1:] == (parts[0], parts[1])
                        ]
                        if not scoped:
                            check(f"metric '{key}'", None, parts[0], parts[1])
                    elif len(parts) == 2:
                        scoped = [
                            candidate
                            for ref in refs
                            for candidate in index.resolve_table_ref(str(ref))
                            if candidate[2] == parts[0]
                        ]
                        if not scoped:
                            check(f"metric '{key}'", None, None, parts[0])
    return errors


def _norm_cat(value: str | None) -> str:
    return str(value or "").strip()


def _schema_path() -> Path:
    packaged = (
        Path(__file__).resolve().parent
        / "schemas"
        / "v2"
        / "semantic_override.schema.json"
    )
    if packaged.is_file():
        return packaged
    return (
        Path(__file__).resolve().parents[3]
        / "schemas"
        / "v2"
        / "semantic_override.schema.json"
    )


@lru_cache(maxsize=1)
def load_override_schema() -> dict[str, Any]:
    """Load the JSON Schema for the structured override document."""
    return json.loads(_schema_path().read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _override_validator() -> Draft202012Validator:
    return Draft202012Validator(load_override_schema())


def empty_overrides_doc() -> dict[str, Any]:
    """Return an empty version-1 structured semantic overrides document."""
    return {"version": 1, **{section: {} for section in _SECTION_KEYS}}


# Identity keys select an existing node. Only presentation keys can be written.
_DISPLAY_ATTRIBUTES = frozenset({"comment", "display_name", "synonyms", "instructions"})


def _physical_override_errors(doc: Mapping[str, Any]) -> list[str]:
    errors = []
    for kind in ("table", "field"):
        section = f"{kind}s"
        selectors = OVERRIDE_SELECTORS[kind]
        entries = doc.get(section)
        if not isinstance(entries, dict):
            continue
        for key, entry in entries.items():
            if isinstance(entry, dict):
                errors.extend(
                    f"Class 1: {section}.{key}.{attribute} cannot be written by semantic overrides"
                    for attribute in sorted(
                        entry.keys() - selectors - _DISPLAY_ATTRIBUTES
                    )
                )
    for section in ("lineage", "column_lineage", "joins"):
        if section in doc:
            errors.append(f"Class 1: {section} cannot be written by semantic overrides")
    return errors


def validate_override_document(doc: Any) -> list[str]:
    """Validate the overlay schema and cross-field evidence constraints."""
    if not isinstance(doc, dict):
        return ["Semantic overrides root must be a mapping object"]
    errors = _physical_override_errors(doc)
    for err in sorted(
        _override_validator().iter_errors(doc), key=lambda e: tuple(map(str, e.path))
    ):
        loc = ".".join(str(p) for p in err.path) or "<root>"
        errors.append(f"{loc}: {err.message}")
    if not errors:
        from .concept_stage import evidence_line_errors

        for section in ("concepts", "metrics"):
            for key, entry in doc.get(section, {}).items():
                errors.extend(
                    f"{section}.{key}.{error}" for error in evidence_line_errors(entry)
                )
    return errors


def normalize_override_document(raw: Any) -> dict[str, Any]:
    """Normalize a parsed YAML/JSON dict into canonical version-1 override sections."""
    if raw is None:
        return empty_overrides_doc()
    candidate = dict(raw) if isinstance(raw, dict) else None
    if candidate is None:
        raise ValueError("Semantic overrides document must be a YAML mapping")
    if "version" not in candidate:
        candidate["version"] = 1
    errors = validate_override_document(candidate)
    if errors:
        raise ValueError(f"Invalid semantic overrides document: {errors[0]}")
    out = empty_overrides_doc()
    for section in _SECTION_KEYS:
        section_val = candidate.get(section)
        if isinstance(section_val, dict):
            out[section] = {str(k): dict(v) for k, v in section_val.items()}
    return out


def normalize_structured_patch(patch: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a structured patch payload against the override schema."""
    normalized = normalize_override_document(patch)
    if not any(normalized[s] for s in _SECTION_KEYS):
        raise ValueError(
            "structured_patch must declare at least one entry in "
            "tables, fields, relationships, metrics, or concepts"
        )
    return normalized


def legacy_override_file_path(root: Path) -> Path:
    """Return the retired aggregate file used only by the one-time migration."""
    name = _LEGACY_OVERRIDE_STEM + _LEGACY_OVERRIDE_SUFFIX
    return root / _LEGACY_OVERRIDE_DIR / name


def _load_legacy_overrides_file(root: Path) -> tuple[dict[str, Any], str | None]:
    path = legacy_override_file_path(root)
    if not path.is_file():
        return empty_overrides_doc(), None
    raw_bytes = path.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    parsed = yaml.safe_load(raw_bytes.decode("utf-8"))
    return normalize_override_document(parsed), sha


def load_overrides_file(root: Path) -> tuple[dict[str, Any], str | None]:
    """Load the effective override document from independently versioned entries."""
    document, entries = read_model_overrides(root)
    digest = hashlib.sha256(
        json.dumps(
            [
                dump_overrides_yaml(document),
                sorted(
                    [
                        revision.data["section"],
                        revision.data["key"],
                        revision.rev,
                    ]
                    for revision in entries
                ),
            ],
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    return document, digest


def override_entry_path(section: str, key: str) -> Path:
    """Return the stable model path for an override's logical identity."""
    if section not in _SECTION_KEYS:
        raise ValueError(f"Unknown override section: {section}")
    identifier = (
        "override-"
        + hashlib.sha256(
            json.dumps([section, key], ensure_ascii=False).encode("utf-8")
        ).hexdigest()
    )
    return Path("model/overrides") / f"{identifier}.yaml"


def read_model_overrides(root: Path):
    """Return the merged overlay and its independently versioned entries."""
    from .source_directory import consistent_read

    with consistent_read(root):
        return _read_model_overrides_locked(root)


def _read_model_overrides_locked(root: Path):
    from . import revisions

    document = empty_overrides_doc()
    entries = []
    active = dict(revisions.active_entries(root, kind="overrides"))
    for path, entry in _model_override_entries(root).items():
        if entry.get("deleted") is True:
            continue
        section, key = entry["section"], entry["key"]
        if key in document[section]:
            raise ValueError(f"{path}: duplicate override identity {section}.{key}")
        document[section][key] = entry["value"]
        if (revision := active.get(path)) is not None:
            entries.append(revision)
    return normalize_override_document(document), entries


def read_model_overrides_at(root: Path, commit: str) -> dict[str, Any]:
    """Read the merged overlay from a historical Git commit."""
    from .canonical import (
        REVISION_ROOT,
        _model_validator,
        load_model_yaml,
        validate_model_entry,
    )
    from .source_directory import git

    heads_root = REVISION_ROOT / "heads" / "overrides"
    objects_root = REVISION_ROOT / "objects"
    model_root = Path(OVERRIDE_RELATIVE_PATH)
    blobs: dict[Path, dict[str, Any]] = {}

    def tree_files(path: Path) -> list[Path]:
        raw = git(root, "ls-tree", "-r", "--name-only", commit, "--", path.as_posix())
        return [Path(item) for item in raw.decode().splitlines() if item]

    for head in tree_files(heads_root):
        model_path = model_root / head.relative_to(heads_root)
        rev = git(root, "show", f"{commit}:{head.as_posix()}").decode().strip()
        if not rev:
            raise ValueError(f"{head}: empty revision head")
        obj_path = objects_root.joinpath(*model_path.parts[1:], f"{rev}.yaml")
        obj = load_model_yaml(git(root, "show", f"{commit}:{obj_path.as_posix()}"))
        _model_validator("revision").validate(obj)
        if obj["revision"]["rev"] != rev:
            raise ValueError(f"{obj_path}: revision ID differs from filename")
        data = obj["data"]
        validate_model_entry("overrides", data, obj_path.as_posix())
        blobs[model_path] = data

    for model_path in tree_files(model_root):
        if model_path in blobs:
            continue
        blobs[model_path] = load_model_yaml(
            git(root, "show", f"{commit}:{model_path.as_posix()}")
        )

    document = empty_overrides_doc()
    for path, entry in sorted(blobs.items()):
        validate_model_entry("overrides", entry, path.as_posix())
        if entry.get("deleted") is True:
            continue
        section, key = entry["section"], entry["key"]
        if key in document[section]:
            raise ValueError(f"{path}: duplicate override identity {section}.{key}")
        document[section][key] = entry["value"]
    return normalize_override_document(document)


def override_snapshot_at(root: Path, commit: str) -> str:
    return dump_overrides_yaml(read_model_overrides_at(root, commit))


def override_entry_data(section: str, key: str, value: Any) -> dict[str, Any]:
    path = override_entry_path(section, key)
    return {"id": path.stem, "section": section, "key": key, "value": value}


def _override_change_data(
    section: str,
    key: str,
    value: Any,
    *,
    deleted: bool,
) -> dict[str, Any]:
    data = override_entry_data(section, key, value)
    if deleted:
        data["deleted"] = True
    return data


def _model_override_entries(root: Path) -> dict[Path, dict[str, Any]]:
    from . import revisions
    from .canonical import load_model_yaml, model_file_kind, validate_model_entry
    from .source_directory import safe

    current = {
        path: revision.data
        for path, revision in revisions.active_entries(root, kind="overrides")
    }
    directory = safe(root, Path(OVERRIDE_RELATIVE_PATH))
    if not directory.is_dir():
        return current
    for target in sorted(directory.iterdir()):
        if target.is_symlink() or not target.is_file() or target.suffix != ".yaml":
            continue
        path = target.relative_to(root)
        if path in current:
            continue
        data = load_model_yaml(target.read_bytes())
        model_file_kind(path)
        validate_model_entry("overrides", data, path.as_posix())
        current[path] = data
    return current


def plan_override_changes(
    root: Path,
    document: dict[str, Any],
    *,
    replace: bool,
    append_only: bool = False,
) -> list[tuple[Path, dict[str, Any]]]:
    """Plan append-only revisions from the effective document to a desired one."""
    normalized = normalize_override_document(document)
    current = _model_override_entries(root)
    desired = {
        override_entry_path(section, key): _override_change_data(
            section, key, value, deleted=False
        )
        for section in _SECTION_KEYS
        for key, value in normalized[section].items()
    }
    if append_only:
        for path, data in desired.items():
            existing = current.get(path)
            if existing is None:
                continue
            if existing.get("deleted") is True:
                raise ValueError(f"{path}: append-only upload cannot restore an entry")
            if existing != data:
                raise ValueError(f"{path}: append-only upload cannot replace an entry")
    changes = []
    for path, data in desired.items():
        existing = current.get(path)
        if existing is None or existing != data:
            changes.append((path, data))
    if replace:
        desired_paths = set(desired)
        for path, entry in current.items():
            if path in desired_paths or entry.get("deleted") is True:
                continue
            changes.append(
                (
                    path,
                    _override_change_data(
                        entry["section"],
                        entry["key"],
                        entry["value"],
                        deleted=True,
                    ),
                )
            )
    return changes


def write_override_document_locked(
    root: Path,
    document: dict[str, Any],
    *,
    owner: str,
    commit_message: str,
    replace: bool,
    append_only: bool = False,
) -> list[tuple[Path, Any]]:
    """Append prerequisite override revisions for a desired aggregate document."""
    from . import revisions

    changes = plan_override_changes(
        root, document, replace=replace, append_only=append_only
    )
    written = revisions.append_many_locked(
        root,
        changes,
        owner=owner,
        commit_message=commit_message,
    )
    return list(zip((path for path, _ in changes), written, strict=True))


def override_snapshot(root: Path) -> str:
    document = read_model_overrides(root)[0]
    if not any(document[section] for section in _SECTION_KEYS):
        return ""
    return dump_overrides_yaml(document)


def commit_override_changes(
    root: Path,
    written: list[tuple[Path, Any]],
    *,
    message: str,
    author: str,
    allow_empty: bool = False,
) -> str:
    """Commit a staged override batch and retire its recovery journal."""
    from . import revisions
    from .source_directory import git

    paths = [
        path
        for path in (
            "model/revisions/heads/overrides",
            "model/revisions/objects/overrides",
            OVERRIDE_RELATIVE_PATH,
        )
        if (root / path).exists()
    ]
    if paths:
        git(root, "add", "-A", "--", *paths)
    if not written and not allow_empty:
        return git(root, "rev-parse", "HEAD").decode().strip()
    args = ["commit", "--quiet"]
    if allow_empty:
        args.append("--allow-empty")
    args.extend(["-m", message])
    try:
        git(root, *args, author=author)
    except Exception:
        if written:
            revisions.recover_pending(root)
        raise
    if written:
        revisions.complete_batch(root)
    return git(root, "rev-parse", "HEAD").decode().strip()


def migrate_override_file(root: Path) -> dict[str, Any]:
    """Copy the legacy file to individually versioned model entries."""
    from .source_directory import repository

    with repository(root) as locked:
        report, _ = _migrate_override_file_locked(locked)
    return report


def _migrate_override_file_locked(
    root: Path, *, commit_message: str | None = None
) -> tuple[dict[str, Any], list[tuple[Path, Any]]]:
    from . import revisions

    document, digest = _load_legacy_overrides_file(root)
    expected = {}
    changes = []
    for section in _SECTION_KEYS:
        for key, value in document[section].items():
            path = override_entry_path(section, key)
            identifier = path.stem
            data = {"id": identifier, "section": section, "key": key, "value": value}
            expected[path] = data
            current = revisions.read(root, path)
            if current is None or current.data.get("deleted") is True:
                changes.append((path, data))
            elif current.data != data:
                raise ValueError(
                    f"{path}: existing override differs from migration source"
                )
    written = []
    if changes:
        written = revisions.append_many_locked(
            root,
            changes,
            owner="overrides_adapter",
            commit_message=commit_message,
            finish=commit_message is None,
        )
    _, latest_digest = _load_legacy_overrides_file(root)
    if digest != latest_digest:
        raise ValueError("Override migration source changed during migration")
    actual = {
        path: revision.data
        for path, revision in revisions.active_entries(root, kind="overrides")
        if revision.data.get("deleted") is not True
    }
    differences = [
        f"{path}: {'missing' if path not in actual else 'unexpected' if path not in expected else 'changed'}"
        for path in sorted(expected.keys() | actual.keys())
        if expected.get(path) != actual.get(path)
    ]
    report = {
        "before": len(expected),
        "after": len(actual),
        "differences": differences,
    }
    return report, written


def migrate_legacy_override_files(
    project_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Migrate every configured project's legacy override aggregate at startup."""
    from . import project_context, source_directory
    from .db import Project, sessions

    if project_ids is None:
        with sessions()() as db:
            discovered = [row.id for row in db.query(Project.id).all()]
        project_ids = [*discovered, project_context.DEFAULT_PROJECT_ID]

    migrated = []
    for project_id in sorted(set(project_ids)):
        root = _resolve_project_source_dir(project_id)
        if root is None or not legacy_override_file_path(root).is_file():
            continue
        with source_directory.repository(root) as locked:
            if source_directory.git(locked, "diff", "--cached", "--name-only").strip():
                raise ValueError(
                    f"Project {project_id}: legacy override file migration is "
                    "blocked by staged source changes"
                )
            message = f"迁移语义覆盖至 model/overrides ({uuid4().hex})"
            report, written = _migrate_override_file_locked(
                locked, commit_message=message
            )
            if written:
                commit_override_changes(
                    locked,
                    written,
                    message=message,
                    author=LEGACY_MIGRATION_AUTHOR,
                )
        migrated.append({"project_id": project_id, **report})
    return migrated


def dump_overrides_yaml(doc: dict[str, Any]) -> str:
    """Serialize a normalized semantic override document deterministically to YAML."""
    normalized = normalize_override_document(doc)
    payload: dict[str, Any] = {"version": 1}
    for section in _SECTION_KEYS:
        if normalized[section]:
            payload[section] = normalized[section]
    return yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)


def merge_overrides_doc(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Merge a validated structured patch on top of an existing override document."""
    merged = normalize_override_document(base)
    patch_norm = normalize_structured_patch(patch)
    for section in _SECTION_KEYS:
        for key, entry in patch_norm[section].items():
            if section in {"tables", "fields", "concepts"} and key in merged[section]:
                merged[section][key].update(entry)
            elif (
                section == "metrics"
                and "evidence" not in entry
                and "evidence" in merged[section].get(key, {})
            ):
                merged[section][key] = {
                    **entry,
                    "evidence": merged[section][key]["evidence"],
                }
            else:
                merged[section][key] = dict(entry)
    return normalize_override_document(merged)


def approval_definition(
    base: Mapping[str, Any], patch: Mapping[str, Any]
) -> list[tuple[list[str], Any]]:
    """Return the previous values of exactly the keys this patch replaces."""
    definition = []
    for section in _SECTION_KEYS:
        for key, entry in sorted(patch.get(section, {}).items()):
            current = base.get(section, {}).get(key, {})
            if section in {"metrics", "relationships"}:
                replaced = dict(current)
                if section == "metrics" and "evidence" not in entry:
                    replaced.pop("evidence", None)
                definition.append(([section, key], replaced))
            else:
                for attribute in sorted(entry):
                    # Absence inherits. An explicit empty list clears a column.
                    value = [current[attribute]] if attribute in current else []
                    definition.append(([section, key, attribute], value))
    return definition


def legacy_target_to_patch(target: str, patch_text: str) -> dict[str, Any] | None:
    """Convert a legacy ``table:`` or ``field:`` target correction into a structured patch."""
    comment = patch_text.strip()
    if target.startswith("table:"):
        ident = target[len("table:") :].strip()
        parts = [p for p in ident.split(".") if p]
        if len(parts) == 2:
            db_name, tbl_name = parts
            entry: dict[str, Any] = {
                "database": db_name,
                "name": tbl_name,
                "comment": comment,
            }
        elif len(parts) == 3:
            cat_name, db_name, tbl_name = parts
            entry = {
                "catalog": cat_name,
                "database": db_name,
                "name": tbl_name,
                "comment": comment,
            }
        else:
            return None
        return {"version": 1, "tables": {ident: entry}}
    if target.startswith("field:"):
        ident = target[len("field:") :].strip()
        parts = [p for p in ident.split(".") if p]
        if len(parts) == 3:
            db_name, tbl_name, fld_name = parts
            entry = {
                "database": db_name,
                "table": tbl_name,
                "name": fld_name,
                "comment": comment,
            }
        elif len(parts) == 4:
            cat_name, db_name, tbl_name, fld_name = parts
            entry = {
                "catalog": cat_name,
                "database": db_name,
                "table": tbl_name,
                "name": fld_name,
                "comment": comment,
            }
        else:
            return None
        return {"version": 1, "fields": {ident: entry}}
    return None


def _table_entry_keys(entry: dict[str, Any]) -> tuple[str, str, str]:
    return (
        _norm_cat(entry.get("catalog")),
        str(entry["database"]),
        str(entry["name"]),
    )


def _field_entry_keys(entry: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        _norm_cat(entry.get("catalog")),
        str(entry["database"]),
        str(entry["table"]),
        str(entry["name"]),
    )


def _iter_strings(value: Any, path: str = "") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(value, str):
        found.append((path or "<text>", value))
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            found.extend(_iter_strings(item, f"{path}[{idx}]"))
    elif isinstance(value, dict):
        for k, v in value.items():
            sub = f"{path}.{k}" if path else str(k)
            found.extend(_iter_strings(v, sub))
    return found


def scan_secrets_and_injections(payload: Any) -> list[str]:
    """Detect credential/secret leaks and prompt-injection patterns in text fields."""
    errors: list[str] = []
    for path, text in _iter_strings(payload):
        if not text:
            continue
        for kind, pattern in _SECRET_PATTERNS:
            if pattern.search(text):
                errors.append(
                    f"Detected potential secret/credential ({kind}) in {path}"
                )
        for pattern in _INJECTION_PATTERNS:
            if pattern.search(text):
                errors.append(f"Detected prompt-injection pattern in {path}")
    return errors


def _validate_sql_fragment(
    sql: str,
    *,
    dialect: str | None,
    wrap_prefix: str,
    schema_index: _SchemaIndex,
    scope_tables: list[tuple[str, str, str]],
    check_columns: bool,
) -> list[str]:
    errors: list[str] = []
    mapped_dialect = _DIALECT_MAP.get(dialect)
    try:
        statements = sqlglot.parse(sql, read=mapped_dialect)
    except sqlglot.errors.SqlglotError as exc:
        return [f"SQL syntax error: {exc}"]
    if len(statements) != 1 or statements[0] is None:
        return ["SQL expression must contain exactly one statement"]
    for node in statements[0].walk():
        if isinstance(node, _FORBIDDEN_SQL_NODES):
            return [f"Disallowed SQL statement/command node: {type(node).__name__}"]

    try:
        wrapped = sqlglot.parse_one(f"{wrap_prefix} {sql}", read=mapped_dialect)
    except sqlglot.errors.SqlglotError as exc:
        return [f"Invalid SQL expression: {exc}"]

    if not check_columns:
        return errors

    alias_names = {
        alias.alias
        for alias in wrapped.find_all(exp.Alias)
        if isinstance(alias.alias, str) and alias.alias
    }
    scope_by_short: dict[str, list[tuple[str, str, str]]] = {}
    for tkey in scope_tables:
        scope_by_short.setdefault(tkey[2], []).append(tkey)

    for col in wrapped.find_all(exp.Column):
        if isinstance(col.this, exp.Star):
            continue
        col_name = col.name
        if not col_name or col_name in alias_names:
            continue
        parts = [p.name for p in col.parts if getattr(p, "name", None)]
        if len(parts) >= 4:
            tkeys = schema_index.match_table(parts[-4], parts[-3], parts[-2])
            if not tkeys or not any(col_name in schema_index.tables[k] for k in tkeys):
                errors.append(f"Unknown column '{'.'.join(parts)}' in metric SQL")
        elif len(parts) == 3:
            tkeys = schema_index.match_table(None, parts[0], parts[1])
            if not tkeys or not any(col_name in schema_index.tables[k] for k in tkeys):
                errors.append(f"Unknown column '{'.'.join(parts)}' in metric SQL")
        elif len(parts) == 2:
            tname = parts[0]
            candidates = scope_by_short.get(tname) or schema_index.by_name.get(
                tname, []
            )
            if not candidates:
                errors.append(f"Unknown table '{tname}' referenced in metric SQL")
            elif not any(col_name in schema_index.tables[k] for k in candidates):
                errors.append(f"Column '{col_name}' does not exist on table '{tname}'")
        else:
            candidates = scope_tables or list(schema_index.tables.keys())
            if candidates and not any(
                col_name in schema_index.tables[k] for k in candidates
            ):
                errors.append(
                    f"Column '{col_name}' does not exist on referenced tables"
                )
    return errors


def _validate_metric_entry(
    key: str, entry: dict[str, Any], schema_index: _SchemaIndex, *, check_schema: bool
) -> list[str]:
    errors: list[str] = []
    dialect = entry.get("dialect")
    if dialect not in _DIALECT_MAP:
        return [f"metric '{key}': unsupported dialect '{dialect}'"]

    scope_tables: list[tuple[str, str, str]] = []
    if check_schema:
        for ref in _metric_table_names(entry):
            matched = schema_index.resolve_table_ref(ref)
            if not matched:
                errors.append(
                    f"metric '{key}': referenced table '{ref}' does not exist"
                )
            else:
                scope_tables.extend(matched)

    if check_schema and (dependencies := entry.get("dependencies")):
        declared = {
            *dependencies["table_refs"],
            *(ref for refs in dependencies["field_refs"].values() for ref in refs),
        }
        missing = declared - schema_index.dependency_refs
        errors.extend(
            f"metric '{key}': dependency {ref} does not exist"
            for ref in sorted(missing)
        )

    errors.extend(
        f"metric '{key}': {msg}"
        for msg in _validate_sql_fragment(
            str(entry["expression"]),
            dialect=dialect,
            wrap_prefix="SELECT",
            schema_index=schema_index,
            scope_tables=scope_tables,
            check_columns=check_schema,
        )
    )
    for flt in entry.get("filters") or ():
        errors.extend(
            f"metric '{key}' filter: {msg}"
            for msg in _validate_sql_fragment(
                str(flt),
                dialect=dialect,
                wrap_prefix="SELECT 1 WHERE",
                schema_index=schema_index,
                scope_tables=scope_tables,
                check_columns=check_schema,
            )
        )
    return errors


def _validate_relationship_entry(
    key: str, entry: dict[str, Any], schema_index: _SchemaIndex
) -> tuple[list[str], tuple[str, str, str] | None, tuple[str, str, str] | None]:
    errors: list[str] = []
    from_cols = list(entry.get("from_columns") or ())
    to_cols = list(entry.get("to_columns") or ())
    if not from_cols or len(from_cols) != len(to_cols):
        return (
            [
                f"relationship '{key}': from_columns and to_columns must be equal non-empty"
            ],
            None,
            None,
        )

    from_matches = schema_index.match_table(
        entry.get("from_catalog"), entry["from_database"], entry["from_table"]
    )
    to_matches = schema_index.match_table(
        entry.get("to_catalog"), entry["to_database"], entry["to_table"]
    )
    if not from_matches:
        errors.append(
            f"relationship '{key}': source table "
            f"{entry['from_database']}.{entry['from_table']} not found"
        )
        from_key = None
    else:
        from_key = from_matches[0]
        missing_from = [c for c in from_cols if c not in schema_index.tables[from_key]]
        if missing_from:
            errors.append(
                f"relationship '{key}': missing source columns {missing_from}"
            )
    if not to_matches:
        errors.append(
            f"relationship '{key}': target table "
            f"{entry['to_database']}.{entry['to_table']} not found"
        )
        to_key = None
    else:
        to_key = to_matches[0]
        missing_to = [c for c in to_cols if c not in schema_index.tables[to_key]]
        if missing_to:
            errors.append(f"relationship '{key}': missing target columns {missing_to}")
    return errors, from_key, to_key


def _compose_search_description(
    existing: Any, synonyms: list[str] | None, instructions: str | None
) -> str | None:
    parts: list[str] = []
    base = str(existing or "").strip()
    if base:
        parts.append(base)
    if synonyms:
        parts.append("同义词: " + " ".join(synonyms))
    if instructions:
        parts.append("说明: " + instructions)
    return " | ".join(parts) if parts else None


def _load_legacy_sqlite_comments(
    project_id: str,
) -> tuple[dict[str, str], dict[str, str]]:
    table_comments: dict[str, str] = {}
    field_comments: dict[str, str] = {}
    with sessions()() as db:
        rows = (
            db.query(MetadataOverride)
            .filter(MetadataOverride.project_id == project_id)
            .all()
        )
    for row in rows:
        if row.target.startswith("table:"):
            table_comments[row.target[len("table:") :].strip()] = row.comment
        elif row.target.startswith("field:"):
            field_comments[row.target[len("field:") :].strip()] = row.comment
    return table_comments, field_comments


def _resolve_project_source_dir(project_id: str) -> Path | None:
    from . import knowledge, project_context

    try:
        values = (
            knowledge.settings()
            if project_id in (None, "default")
            else knowledge.settings(project_id)
        )
        raw = project_context.from_values(values, project_id).source_directory_value
    except (KeyError, ValueError, RuntimeError, OSError):
        return None
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_dir() else None


def _attach_override_source(record: Record) -> None:
    if OVERRIDE_RELATIVE_PATH not in record.source_files:
        record.source_files.append(OVERRIDE_RELATIVE_PATH)


def _match_record_table_keys(
    entry_catalog: str, database: str, name: str, table_records: list[Record]
) -> list[Record]:
    if entry_catalog:
        return [
            r
            for r in table_records
            if _norm_cat(r.data.get("catalog")) == entry_catalog
            and r.data["database"] == database
            and r.data["name"] == name
        ]
    candidates = [
        r
        for r in table_records
        if r.data["database"] == database and r.data["name"] == name
    ]
    empty = [r for r in candidates if not _norm_cat(r.data.get("catalog"))]
    return empty or candidates


def _match_record_field_keys(
    entry_catalog: str,
    database: str,
    table: str,
    name: str,
    field_records: list[Record],
) -> list[Record]:
    if entry_catalog:
        return [
            r
            for r in field_records
            if _norm_cat(r.data.get("catalog")) == entry_catalog
            and r.data["database"] == database
            and r.data["table"] == table
            and r.data["name"] == name
        ]
    candidates = [
        r
        for r in field_records
        if r.data["database"] == database
        and r.data["table"] == table
        and r.data["name"] == name
    ]
    empty = [r for r in candidates if not _norm_cat(r.data.get("catalog"))]
    return empty or candidates


def _legacy_key_variants(catalog: str | None, *parts: str) -> tuple[str, ...]:
    plain = ".".join(parts)
    cat = _norm_cat(catalog)
    return (f"{cat}.{plain}", plain) if cat else (plain,)


def _metric_table_names(entry: Mapping[str, Any]) -> list[str]:
    return ([entry["table"]] if entry.get("table") else []) + list(
        entry.get("tables") or ()
    )


def override_metric_ref(key: str) -> str:
    """Resolve the stable ref used for canonical and legacy override keys."""
    if _SLUG_PATTERN.fullmatch(key):
        return f"metric:{key}"
    return "metric:legacy-" + hashlib.sha256(key.encode()).hexdigest()


def metric_definition_version(definition: Mapping[str, Any]) -> str:
    """Hash a validated definition's calculation inputs using canonical JSON."""
    grain = definition.get("grain")
    if isinstance(grain, str):
        grain = {"description": grain, "legacy_unstructured": True}
    elif grain is not None and not grain.get("legacy_unstructured"):
        grain = {
            "entity_keys": sorted(set(grain["entity_keys"])),
            "time": grain["time"],
        }
    table_scope = definition.get("dependencies", definition)
    payload = {
        "expression": definition["expression"],
        "dialect": definition["dialect"],
        "filters": sorted(set(definition.get("filters", ()))),
        "grain": grain,
        "table_refs": sorted(set(table_scope.get("table_refs", ()))),
        "concept_ref": definition.get("concept_ref"),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return f"mv1:{hashlib.sha256(encoded).hexdigest()[:12]}"


_CALCULATION_ATTRIBUTES = (
    "expression",
    "dialect",
    "filters",
    "grain",
    "dependencies",
    "table_refs",
)
_REVIEW_ATTRIBUTES = frozenset(
    {"origin", "verified_by_human", "dtb_baseline_hash", "dtb_override_hash"}
)
_STRUCTURE_CLASSES = {
    "table": 1,
    "field": 1,
    "relationship": 1,
    "lineage": 1,
    "column_lineage": 1,
    "metric_definition": 2,
    "concept": 3,
}


def dtb_metric_hash(definition: Mapping[str, Any]) -> str:
    """Fingerprint the original DTB calculation, including dependency declarations."""
    encoded = json.dumps(
        {attribute: definition.get(attribute) for attribute in _CALCULATION_ATTRIBUTES},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _dtb_override_hash(entry: Mapping[str, Any]) -> str:
    attributes = (*_CALCULATION_ATTRIBUTES, "table", "tables", "concept_ref")
    encoded = json.dumps(
        {attribute: entry[attribute] for attribute in attributes if attribute in entry},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class StructureProvenance(BaseModel):
    fact_class: Literal[1, 2, 3] | None = Field(
        default=None, alias="class", exclude_if=lambda value: value is None
    )
    origin: Literal["dtb", "md", "human", "llm"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    verified_by_human: bool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


def structure_provenance(kind: str, data: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "class": _STRUCTURE_CLASSES[kind],
        "origin": data.get("origin")
        or {
            "ossie": "dtb",
            "overrides": "human",
            "discovery": "llm",
        }.get(data.get("source"), "md"),
        "verified_by_human": data.get("verified_by_human", False),
    }


def _relationship_key(data: Mapping[str, Any]) -> str:
    return relationship_ref(
        (data.get("from_catalog"), data["from_database"], data["from_table"]),
        (data.get("to_catalog"), data["to_database"], data["to_table"]),
        list(zip(data["from_columns"], data["to_columns"], strict=True)),
    )


def validate_review_metadata(patch: Mapping[str, Any]) -> None:
    for section in ("concepts", "metrics", "relationships"):
        entries = patch.get(section)
        if not isinstance(entries, dict):
            continue
        for key, entry in entries.items():
            if isinstance(entry, dict) and entry.keys() & _REVIEW_ATTRIBUTES:
                raise ValueError(
                    f"{section}.{key}: arbitration metadata is set by approval"
                )


def strip_review_metadata(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in entry.items() if key not in _REVIEW_ATTRIBUTES}


def _is_dtb_inference(record: Record, attributes: tuple[str, ...]) -> bool:
    sources = attribute_sources(record.kind, record.data)
    return any(
        sources.get(key, {}).get("origin") == "dtb" and sources[key]["layer"] == "L0b"
        for key in attributes
    )


def _dtb_records(root: Path, project_id: str) -> list[Record]:
    from .plugins import configured

    return [
        record
        for category, plugin, enabled, parameters in configured(project_id)
        if category == "source" and enabled and plugin.id == "ossie"
        for record in plugin.read(root, parameters).records
    ]


def dtb_metric_baselines(
    root: Path, project_id: str, metric_keys
) -> dict[str, str | None]:
    from .source_directory import preview_repository

    with preview_repository(root) as source:
        records = _dtb_records(source, project_id) if source.is_dir() else []
    metrics = {
        record.data["ref"]: record.data
        for record in records
        if record.kind == "metric_definition"
    }
    return {
        key: dtb_metric_hash(data) if (data := metrics.get(f"metric:{key}")) else None
        for key in metric_keys
    }


def bind_override_review(
    patch,
    root: Path,
    project_id: str,
    *,
    origin: str,
    verified: bool,
    schema: _SchemaIndex | None = None,
):
    """Bind approved metric calculations to source read under the repository lock."""
    if not any(
        patch.get(section) for section in ("concepts", "metrics", "relationships")
    ):
        return patch
    dtb = (
        _dtb_records(root, project_id)
        if patch.get("metrics") or patch.get("relationships")
        else []
    )
    baselines = {
        record.data["ref"]: dtb_metric_hash(record.data)
        for record in dtb
        if record.kind == "metric_definition"
    }
    relationship_keys = {
        _relationship_key(r.data) for r in dtb if r.kind == "relationship"
    }
    for key, entry in patch.get("relationships", {}).items():
        if schema is not None and _conflicting_dtb_relationship(
            entry, schema, relationship_keys
        ):
            reason = f"Class 1: relationships.{key} cannot replace a DTB JOIN"
            raise GateValidationError(GateReport(False, errors=[reason]))

    reviewed = {**patch}
    for section in ("concepts", "metrics", "relationships"):
        if not patch.get(section):
            continue
        reviewed[section] = {}
        for key, entry in patch[section].items():
            entry = {**entry, "origin": origin, "verified_by_human": verified}
            if section == "metrics" and (baseline := baselines.get(f"metric:{key}")):
                entry["dtb_baseline_hash"] = baseline
                entry["dtb_override_hash"] = _dtb_override_hash(entry)
            reviewed[section][key] = entry
    return reviewed


def _conflicting_dtb_relationship(entry, schema: _SchemaIndex, keys) -> bool:
    from_keys = schema.match_table(
        entry.get("from_catalog"), entry["from_database"], entry["from_table"]
    )
    to_keys = schema.match_table(
        entry.get("to_catalog"), entry["to_database"], entry["to_table"]
    )
    if len(from_keys) != 1 or len(to_keys) != 1:
        return False
    from_cols, to_cols = entry["from_columns"], entry["to_columns"]
    if not from_cols or len(from_cols) != len(to_cols):
        return False
    return (
        _relationship_key(
            {**entry, "from_catalog": from_keys[0][0], "to_catalog": to_keys[0][0]}
        )
        in keys
    )


def _render_metrics_markdown(metrics: dict[str, dict[str, Any]]) -> str:
    lines = ["# 已确认业务指标（语义覆盖层）", ""]
    for key, metric in metrics.items():
        name = str(metric.get("name") or key)
        lines.append(f"## {name}")
        if metric.get("description"):
            lines.append(f"- 定义：{metric['description']}")
        lines.append(f"- 计算表达式：`{metric['expression']}`")
        if metric.get("dialect"):
            lines.append(f"- 方言：{metric['dialect']}")
        refs = _metric_table_names(metric)
        if refs:
            lines.append("- 关联物理表：" + ", ".join(f"`{r}`" for r in refs))
        if metric.get("filters"):
            lines.append(
                "- 固定过滤条件：" + " AND ".join(f"`{f}`" for f in metric["filters"])
            )
        if metric.get("synonyms"):
            lines.append("- 同义词：" + "、".join(str(s) for s in metric["synonyms"]))
        if metric.get("instructions"):
            lines.append(f"- 使用约束：{metric['instructions']}")
        grain = metric.get("grain")
        if isinstance(grain, dict):
            if grain.get("legacy_unstructured"):
                grain = grain["description"]
            else:
                grain = json.dumps(grain, ensure_ascii=False, sort_keys=True)
        if grain:
            lines.append(f"- 粒度：{grain}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def _apply_entity_overlay(
    rec: Record,
    entry: dict[str, Any],
    *,
    legacy_parts: tuple[str, ...],
    matched_legacy_keys: set[str],
) -> None:
    if "comment" in entry and entry["comment"] is not None:
        rec.data["comment"] = entry["comment"]
        mark_override(rec.data, entry, "comment")
    if "display_name" in entry:
        rec.data["display_name"] = entry["display_name"]
        mark_override(rec.data, entry, "display_name")
    if entry.get("synonyms"):
        rec.data["synonyms"] = list(entry["synonyms"])
        mark_override(rec.data, entry, "synonyms")
    if entry.get("instructions"):
        rec.data["instructions"] = entry["instructions"]
        mark_override(rec.data, entry, "instructions")
    desc = _compose_search_description(
        rec.data.get("description"),
        entry.get("synonyms"),
        entry.get("instructions"),
    )
    if desc and desc != rec.data.get("description"):
        rec.data["description"] = desc
        mark_override(rec.data, entry, "description")
    _attach_override_source(rec)
    for lk in _legacy_key_variants(rec.data.get("catalog"), *legacy_parts):
        matched_legacy_keys.add(lk)


_LAYER_PRIORITY = {"L0a": 0, "L0b": 0, "L2": 1, "L1": 2}


def _overlay_adjudications(
    fact_ref: str,
    record: Record,
    baseline: dict,
    sources: dict,
    build_id: int | None,
) -> list[Adjudication]:
    before = fact_values(baseline)
    declared = record.data.get("provenance", {}).get("attributes", {})
    effective = {**sources, **declared}
    decisions = []
    for attribute, value in sorted(fact_values(record.data).items()):
        if attribute not in declared:
            continue
        origin = effective[attribute]
        inherited = sources.get(attribute)
        if inherited == origin and value == before[attribute]:
            continue
        candidates = []
        rejected = {}
        winner = "override"
        if inherited is not None:
            candidates.append(
                Candidate(id="source", value=before[attribute], provenance=inherited)
            )
            if (
                attribute in DESCRIPTIVE_ATTRIBUTES
                and _LAYER_PRIORITY[inherited["layer"]]
                > _LAYER_PRIORITY[origin["layer"]]
            ):
                winner = "source"
                record.data[attribute] = before[attribute]
                effective[attribute] = inherited
                rejected["override"] = "Lower source layer priority"
            else:
                rejected["source"] = "Superseded by the effective override"
        candidates.append(Candidate(id="override", value=value, provenance=origin))
        decisions.append(
            Adjudication(
                fact_ref=fact_ref,
                attribute=attribute,
                candidates=candidates,
                winners=[winner],
                rejected_reasons=rejected,
                build_id=build_id,
                stage="build",
            )
        )
    record.data["provenance"] = {"attributes": effective}
    return decisions


def apply_overrides_detailed(
    records: list[Record],
    project_id: str = "default",
    *,
    source_dir: Path | None = None,
    build_id: int | None = None,
    document_aliases: Mapping[str, str] | None = None,
) -> OverrideApplyResult:
    """Overlay Git-tracked structured overrides (and SQLite fallback) onto build records."""
    resolved_dir = source_dir or _resolve_project_source_dir(project_id)
    doc = empty_overrides_doc()
    entry_versions = {}
    if resolved_dir is not None:
        doc, entry_revisions = read_model_overrides(resolved_dir)
        entry_versions = {
            (revision.data["section"], revision.data["key"]): revision
            for revision in entry_revisions
        }

    def override_knowledge(section: str, key: str) -> dict[str, Any]:
        revision = entry_versions.get((section, key))
        return entry_for_override(
            section,
            key,
            revision,
            fallback_id=override_entry_path(section, key).stem,
        )

    attached: dict[int, list[dict[str, Any]]] = {}

    def remember(record: Record, item: dict[str, Any]) -> None:
        items = attached.setdefault(id(record), [])
        if item["ref"] not in {entry["ref"] for entry in items}:
            items.append(item)

    legacy_tables, legacy_fields = _load_legacy_sqlite_comments(project_id)

    copied = [
        Record(
            r.kind,
            dict(r.data),
            r.source_file,
            r.source_key,
            list(r.source_files),
        )
        for r in records
    ]
    schema_index = _SchemaIndex.from_records(copied)
    table_records = [r for r in copied if r.kind == "table"]
    field_records = [r for r in copied if r.kind == "field"]

    stale_overrides: list[dict[str, str]] = []
    adjudications: list[Adjudication] = []

    def reject_override(
        kind: str, key: str, entry: dict, reason: str, existing: Record | None = None
    ) -> None:
        if kind == "relationship" and (
            not entry["from_columns"]
            or len(entry["from_columns"]) != len(entry["to_columns"])
        ):
            refs = []  # An incomplete pairing has no fact to adjudicate.
        else:
            refs = override_fact_refs(kind, key, entry, schema_index)
        attrs = override_attributes(kind, entry) or ["$entry"]
        inherited = attribute_sources(existing.kind, existing.data) if existing else {}
        for fact_ref in refs:
            for attribute in attrs:
                candidates = []
                winners = []
                if existing is not None and attribute in inherited:
                    candidates.append(
                        Candidate(
                            id="source",
                            value=existing.data[attribute],
                            provenance=inherited[attribute],
                        )
                    )
                    winners.append("source")
                candidates.append(
                    Candidate(
                        id="override",
                        value=entry.get(attribute),
                        provenance=override_source(entry),
                    )
                )
                adjudications.append(
                    Adjudication(
                        fact_ref=fact_ref,
                        attribute=attribute,
                        candidates=candidates,
                        winners=winners,
                        rejected_reasons={"override": reason},
                        build_id=build_id,
                        stage="build",
                    )
                )
        stale_overrides.append({"kind": kind, "key": key, "reason": reason})

    applied_count = 0
    matched_table_legacy_keys: set[str] = set()
    matched_field_legacy_keys: set[str] = set()

    for key, entry in doc["tables"].items():
        cat, db_name, tbl_name = _table_entry_keys(entry)
        targets = _match_record_table_keys(cat, db_name, tbl_name, table_records)
        if not targets:
            reject_override(
                "table", key, entry, f"Table {db_name}.{tbl_name} not found"
            )
            continue
        for rec in targets:
            _apply_entity_overlay(
                rec,
                entry,
                legacy_parts=(db_name, tbl_name),
                matched_legacy_keys=matched_table_legacy_keys,
            )
            remember(rec, override_knowledge("tables", key))
            applied_count += 1

    for key, entry in doc["fields"].items():
        cat, db_name, tbl_name, fld_name = _field_entry_keys(entry)
        targets = _match_record_field_keys(
            cat, db_name, tbl_name, fld_name, field_records
        )
        if not targets:
            reject_override(
                "field", key, entry, f"Field {db_name}.{tbl_name}.{fld_name} not found"
            )
            continue
        for rec in targets:
            _apply_entity_overlay(
                rec,
                entry,
                legacy_parts=(db_name, tbl_name, fld_name),
                matched_legacy_keys=matched_field_legacy_keys,
            )
            remember(rec, override_knowledge("fields", key))
            applied_count += 1

    # Compatible fallback for any legacy SQLite MetadataOverride not shadowed by YAML
    for rec in table_records:
        for lk in _legacy_key_variants(
            rec.data.get("catalog"), rec.data["database"], rec.data["name"]
        ):
            if lk not in matched_table_legacy_keys and lk in legacy_tables:
                rec.data["comment"] = legacy_tables[lk]
                mark_override(rec.data, {}, "comment")
                applied_count += 1
                break
    for rec in field_records:
        for lk in _legacy_key_variants(
            rec.data.get("catalog"),
            rec.data["database"],
            rec.data["table"],
            rec.data["name"],
        ):
            if lk not in matched_field_legacy_keys and lk in legacy_fields:
                rec.data["comment"] = legacy_fields[lk]
                mark_override(rec.data, {}, "comment")
                applied_count += 1
                break

    # Overlay explicit RELATES_TO relationships
    dtb_by_key: dict[str, Record] = {}
    rel_index_by_key: dict[str, int] = {}
    concepts_by_ref: dict[str, Record] = {}
    metrics_by_ref: dict[str, Record] = {}
    for idx, rec in enumerate(copied):
        if rec.kind == "relationship":
            ref = _relationship_key(rec.data)
            rel_index_by_key[ref] = idx
            if _is_dtb_inference(rec, ("from_columns", "to_columns")):
                dtb_by_key[ref] = rec
        elif rec.kind == "concept":
            concepts_by_ref[rec.data["ref"]] = rec
        elif rec.kind == "metric_definition":
            metrics_by_ref[rec.data["ref"]] = rec

    for key, entry in doc["relationships"].items():
        rel_errors, from_key, to_key = _validate_relationship_entry(
            key, entry, schema_index
        )
        if rel_errors or from_key is None or to_key is None:
            reject_override(
                "relationship",
                key,
                entry,
                rel_errors[0] if rel_errors else "Target table missing",
            )
            continue
        rel_data: dict[str, Any] = {
            "name": entry["name"],
            "from_database": entry["from_database"],
            "from_table": entry["from_table"],
            "from_columns": list(entry["from_columns"]),
            "to_database": entry["to_database"],
            "to_table": entry["to_table"],
            "to_columns": list(entry["to_columns"]),
        }
        if from_key[0]:
            rel_data["from_catalog"] = from_key[0]
        if to_key[0]:
            rel_data["to_catalog"] = to_key[0]
        if "cardinality" in entry:
            rel_data["cardinality"] = entry["cardinality"]
            rel_data["cardinality_source"] = entry["cardinality_source"]
        if entry.get("description"):
            rel_data["description"] = entry["description"]
        if entry.get("instructions"):
            rel_data["instructions"] = entry["instructions"]

        rkey = _relationship_key(rel_data)
        if rkey in dtb_by_key:
            reject_override(
                "relationship",
                key,
                entry,
                f"Class 1: relationships.{key} cannot replace a DTB JOIN",
                dtb_by_key[rkey],
            )
            continue
        rel_data.update(
            structure_provenance("relationship", {"source": "overrides", **entry})
        )
        mark_override(rel_data, entry, *fact_values(rel_data))
        new_rec = Record(
            "relationship",
            rel_data,
            OVERRIDE_RELATIVE_PATH,
            source_key=OVERRIDE_RELATIVE_PATH,
            source_files=[OVERRIDE_RELATIVE_PATH],
        )
        if rkey in rel_index_by_key:
            existing_rec = copied[rel_index_by_key[rkey]]
            new_rec.source_files = sorted(
                {*existing_rec.source_files, OVERRIDE_RELATIVE_PATH}
            )
            copied[rel_index_by_key[rkey]] = new_rec
            remember(new_rec, override_knowledge("relationships", key))
        else:
            rel_index_by_key[rkey] = len(copied)
            copied.append(new_rec)
            remember(new_rec, override_knowledge("relationships", key))
        applied_count += 1

    # Overlay confirmed metrics as a searchable document linked to tables
    valid_metrics: dict[str, dict[str, Any]] = {}
    metric_knowledge: dict[str, dict[str, Any]] = {}
    for key, entry in doc["metrics"].items():
        existing = metrics_by_ref.get(f"metric:{key}")
        reviewed_hash_matches = entry.get("dtb_override_hash") == _dtb_override_hash(
            entry
        )
        if existing is not None and "dialect" not in entry:
            entry = {**entry, "dialect": existing.data["dialect"]}
        baseline = entry.get("dtb_baseline_hash")
        has_dtb_baseline = existing is not None and _is_dtb_inference(
            existing, _CALCULATION_ATTRIBUTES
        )
        if baseline and not has_dtb_baseline:
            reject_override(
                "metric", key, entry, "Class 2: original DTB metric is missing"
            )
            continue
        if existing is not None and has_dtb_baseline:
            binds_calculation = (
                any(
                    attr in entry and entry[attr] != existing.data.get(attr)
                    for attr in _CALCULATION_ATTRIBUTES
                )
                or "table" in entry
                or "tables" in entry
            )
            if (binds_calculation or baseline) and (
                not entry.get("verified_by_human")
                or not reviewed_hash_matches
                or baseline != dtb_metric_hash(existing.data)
            ):
                reject_override(
                    "metric",
                    key,
                    entry,
                    "Class 2: DTB calculation requires approval against the current baseline",
                    existing,
                )
                continue
        metric_errors = _validate_metric_entry(
            key, entry, schema_index, check_schema=True
        )
        if metric_errors:
            reject_override("metric", key, entry, metric_errors[0], existing)
            continue
        valid_metrics[key] = entry
        metric_knowledge[key] = override_knowledge("metrics", key)
        applied_count += 1

    if valid_metrics:
        copied.append(
            Record(
                "document",
                {
                    "category": OVERRIDE_METRICS_CATEGORY,
                    "path": OVERRIDE_METRICS_DOC_PATH,
                    "title": "已确认业务指标（语义覆盖层）",
                    "content": _render_metrics_markdown(valid_metrics),
                    "generated": True,
                    "knowledge": sorted(
                        metric_knowledge.values(), key=lambda item: item["id"]
                    ),
                },
                OVERRIDE_RELATIVE_PATH,
                source_key=OVERRIDE_METRICS_SOURCE_KEY,
                source_files=[OVERRIDE_RELATIVE_PATH],
            )
        )

    for slug, entry in doc["concepts"].items():
        ref = f"concept:{slug}"
        existing = concepts_by_ref.get(ref)
        if existing is not None:
            # Lists such as maps_to and references replace inherited values, including [].
            provenance = structure_provenance(
                "concept", {"source": "overrides", **entry}
            )
            if "origin" in existing.data or "origin" in entry:
                existing.data.update(provenance)
            existing.data.update(entry, source="overrides")
            mark_override(existing.data, entry, *fact_values(entry))
            _attach_override_source(existing)
            remember(existing, override_knowledge("concepts", slug))
        elif "name" in entry:
            concept = Record(
                "concept",
                {"ref": ref, **entry, "source": "overrides"},
                OVERRIDE_RELATIVE_PATH,
                source_key=OVERRIDE_RELATIVE_PATH,
                source_files=(OVERRIDE_RELATIVE_PATH,),
            )
            mark_override(concept.data, entry, *fact_values(concept.data))
            copied.append(concept)
            concepts_by_ref[ref] = concept
            remember(concept, override_knowledge("concepts", slug))
        else:
            reject_override("concept", slug, entry, f"{ref}: missing name")
            continue
        applied_count += 1

    from .knowledge import _model_record_ref, reference, rewrite_document_refs

    materialized_metrics = {}
    for key, entry in valid_metrics.items():
        # Legacy keys may be arbitrary display text. Escape them into a stable
        # ref outside the canonical slug namespace and retain the key for recall.
        ref = override_metric_ref(key)
        existing = metrics_by_ref.get(ref)
        if (
            "concept_ref" not in entry
            and existing is not None
            and "concept_ref" in existing.data
            and not entry.get("dtb_baseline_hash")
        ):
            updates = {
                attr: entry[attr]
                for attr in (
                    "evidence",
                    "deprecated",
                    "deprecated_reason",
                    "replaced_by",
                )
                if attr in entry
            }
            if updates:
                existing.data.update(updates, source="overrides")
                mark_override(existing.data, entry, *updates)
                _attach_override_source(existing)
            continue
        concept_ref = (
            f"concept:{entry['concept_ref']}" if "concept_ref" in entry else None
        )
        if entry.get("dialect") not in _METRIC_DEFINITION_DIALECTS:
            reason = "方言暂不支持生成指标定义"
            reject_override("metric", key, entry, reason)
            continue
        orphaned = bool(concept_ref and concept_ref not in concepts_by_ref)
        if orphaned and existing is not None:
            reject_override("metric", key, entry, f"Concept {concept_ref} not found")
            continue
        if existing is None and (
            orphaned or not concept_ref or not _SLUG_PATTERN.fullmatch(key)
        ):
            materialized_metrics[key] = ref
        metric_data: dict[str, Any] = {
            attr: entry[attr]
            for attr in (
                "name",
                "description",
                "expression",
                "dialect",
                "filters",
                "grain",
                "evidence",
                "deprecated",
                "deprecated_reason",
                "replaced_by",
                "origin",
                "verified_by_human",
                "dtb_baseline_hash",
                "dependencies",
            )
            if attr in entry
        }
        metric_data.update(ref=ref, dialect=entry["dialect"], source="overrides")
        if concept_ref:
            metric_data["concept_ref"] = concept_ref
        if not _SLUG_PATTERN.fullmatch(key):
            metric_data["legacy_key"] = key
        if existing is not None:
            metric_data = {**existing.data, **metric_data}
        if "table" in entry or "tables" in entry:
            table_refs = sorted(
                {
                    reference(
                        "table", {"catalog": catalog, "database": db, "name": name}
                    )
                    for declared in _metric_table_names(entry)
                    for catalog, db, name in schema_index.resolve_table_ref(declared)
                }
            )
            if "dependencies" in metric_data:
                metric_data["dependencies"] = {
                    **metric_data["dependencies"],
                    "table_refs": table_refs,
                }
            else:
                metric_data["table_refs"] = table_refs
        changed_attributes = {
            attr
            for attr, value in fact_values(metric_data).items()
            if attr in entry or existing is None or existing.data.get(attr) != value
        }
        version = metric_definition_version(metric_data)
        metric_data["definition_version"] = version
        if "dependencies" in entry:
            metric_data["definition_version"] = (
                f"mv2:{dtb_metric_hash(metric_data)[:12]}"
            )

        if existing is not None:
            if (
                "dependencies" in metric_data
                and "dependencies" not in entry
                and version != metric_definition_version(existing.data)
            ):
                # Keep the known table scope when the previous calculation's
                # field and join declarations are invalidated.
                metric_data["table_refs"] = metric_data.pop("dependencies")[
                    "table_refs"
                ]
                existing.data.pop("dependencies")
                changed_attributes.add("table_refs")
            mark_override(metric_data, entry, *changed_attributes)
            existing.data.update(metric_data)
            _attach_override_source(existing)
            remember(existing, metric_knowledge[key])
            continue
        mark_override(metric_data, entry, *changed_attributes)
        metric_record = Record(
            "metric_definition",
            metric_data,
            OVERRIDE_RELATIVE_PATH,
            source_key=OVERRIDE_RELATIVE_PATH,
            source_files=(OVERRIDE_RELATIVE_PATH,),
        )
        copied.append(metric_record)
        remember(metric_record, metric_knowledge[key])

    if materialized_metrics:
        logger.info(
            "Materialized document-only metrics project=%s inventory=%s",
            project_id,
            json.dumps(materialized_metrics, ensure_ascii=False, sort_keys=True),
        )
    if document_aliases:
        records = rewrite_document_refs(records, document_aliases)
        copied = rewrite_document_refs(copied, document_aliases)
    for index, rec in enumerate(copied):
        if rec.kind in FACT_KINDS:
            baseline = records[index].data if index < len(records) else {}
            validate_attribute_sources(rec.kind, baseline)
            sources = attribute_sources(rec.kind, baseline)
            if rec.data != baseline and (adjudication_ref := _model_record_ref(rec)):
                adjudications.extend(
                    _overlay_adjudications(
                        adjudication_ref, rec, baseline, sources, build_id
                    )
                )
            finalize_fact(rec.kind, rec.data, baseline, sources)
        if rec.kind == "relationship":
            rec.data["identity"] = {
                **rec.data.get("identity", {}),
                "id": _relationship_key(rec.data),
            }

    for rec in copied:
        items = attached.get(id(rec))
        if not items:
            continue
        existing = entries_from_data(rec.data)
        merged = {item["ref"]: item for item in (*existing, *items)}
        rec.data["knowledge"] = sorted(merged.values(), key=lambda item: item["id"])

    return OverrideApplyResult(
        records=copied,
        stale_overrides=stale_overrides,
        adjudications=adjudications,
        applied_count=applied_count,
        materialized_metrics=materialized_metrics,
    )


def _current_schema_index(project_id: str) -> tuple[_SchemaIndex | None, str | None]:
    """Build a SchemaIndex from the project's current Neo4j generation when reachable."""
    from . import knowledge
    from .knowledge import StorageUnavailable

    try:
        described = knowledge.describe(summary=False, project_id=project_id)
    except (
        StorageUnavailable,
        KeyError,
        ValueError,
        RuntimeError,
        ConnectionError,
        OSError,
    ) as exc:
        return None, str(exc)
    if not described:
        return _SchemaIndex(), None
    return _SchemaIndex.from_described(described), None


_SchemaRead = tuple[_SchemaIndex | None, str | None]
_run_schema_reads: ContextVar[dict[tuple[str, str], _SchemaRead] | None] = ContextVar(
    "run_schema_reads", default=None
)


@contextmanager
def reuse_l1_schema_for_run() -> Iterator[None]:
    """Share L1 schema reads for bound generations within one discovery run."""
    reads: dict[tuple[str, str], _SchemaRead] = {}
    token = _run_schema_reads.set(reads)
    try:
        yield
    finally:
        reads.clear()
        _run_schema_reads.reset(token)


def _l1_schema_index(project_id: str) -> _SchemaRead:
    from . import project_context

    reads = _run_schema_reads.get()
    generation = project_context.bound_generation(project_id)
    if reads is None or generation is None:
        return _current_schema_index(project_id)
    key = (project_id, generation)
    if key not in reads:
        # An unavailable schema also fails closed for this run. The next run
        # starts with a fresh cache and can retry the read.
        reads[key] = _current_schema_index(project_id)
    return reads[key]


def validate_markdown_relpath(
    raw_path: str,
    *,
    markdown_root: str = "knowledge",
    require_category_subdir: bool = True,
) -> str:
    """Validate and normalize a safe relative Markdown path under ``markdown_root``."""
    value = str(raw_path or "").strip()
    if not value or "\\" in value or "\x00" in value:
        raise ValueError("Invalid markdown path")
    if any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value):
        raise ValueError("Invalid markdown path")
    parts_raw = value.split("/")
    if any(p in ("", ".", "..", ".git") for p in parts_raw):
        raise ValueError("Invalid markdown path")
    rel = PurePosixPath(value)
    if rel.is_absolute():
        raise ValueError("Markdown path must be relative")
    parts = rel.parts
    if any(p.startswith(".") for p in parts):
        raise ValueError("Hidden directories or files are not allowed")
    if rel.suffix.lower() != ".md":
        raise ValueError("Markdown document target must end with .md")

    if require_category_subdir:
        root_clean = str(markdown_root or "knowledge").strip().strip("/") or "knowledge"
        root_parts = tuple(p for p in root_clean.split("/") if p)
        if len(parts) < len(root_parts) + 2 or parts[: len(root_parts)] != root_parts:
            raise ValueError(
                f"Document target must live under {root_clean}/<category>/*.md"
            )
        if rel.name.lower() == "index.md":
            raise ValueError(
                "Category index.md cannot be created or overwritten by corrections"
            )
    return rel.as_posix()


def _project_markdown_root(project_id: str) -> str:
    from . import project_context

    try:
        cfg = project_context.plugin_config("source", "markdown", project_id)
    except Exception:  # noqa: BLE001
        return "knowledge"
    if cfg and isinstance(cfg[1], dict):
        raw = str(cfg[1].get("path") or "knowledge").strip().strip("/")
        if raw:
            return raw
    return "knowledge"


def _project_type_safe(project_id: str) -> str:
    from . import project_context

    try:
        return project_context.project_type(project_id)
    except Exception:  # noqa: BLE001
        return project_context.DEFAULT_PROJECT_TYPE


def run_l1_gate(
    *,
    target: str,
    patch: str,
    reason: str,
    structured_patch: dict[str, Any] | None,
    target_kind: str,
    project_id: str,
    resolved_path: str | None = None,
    is_new_file: bool = False,
) -> GateReport:
    """Run deterministic L1 static checks on a correction or structured override proposal."""
    checks: list[dict[str, Any]] = []
    errors: list[str] = []

    secret_errors = scan_secrets_and_injections(
        {
            "target": target,
            "patch": patch,
            "reason": reason,
            "structured_patch": structured_patch,
        }
    )
    checks.append(
        {
            "name": "secret_and_injection",
            "passed": not secret_errors,
            "details": secret_errors,
        }
    )
    errors.extend(secret_errors)

    if target_kind == "document":
        path_errors: list[str] = []
        if not str(target or "").startswith("document:"):
            path_errors.append("Document correction target must start with 'document:'")
        else:
            raw_target_path = target[len("document:") :]
            md_root = _project_markdown_root(project_id)
            candidate_path = resolved_path or raw_target_path
            if is_new_file or raw_target_path.startswith(f"{md_root}/"):
                try:
                    validate_markdown_relpath(
                        candidate_path,
                        markdown_root=md_root,
                        require_category_subdir=True,
                    )
                except ValueError as exc:
                    path_errors.append(str(exc))
            elif (
                ".." in raw_target_path.split("/")
                or "\\" in raw_target_path
                or "\x00" in raw_target_path
                or raw_target_path.startswith("/")
            ):
                path_errors.append("Invalid document target path")
            elif resolved_path is not None:
                try:
                    validate_markdown_relpath(
                        resolved_path,
                        markdown_root=md_root,
                        require_category_subdir=False,
                    )
                except ValueError as exc:
                    path_errors.append(str(exc))
        checks.append(
            {
                "name": "markdown_path",
                "passed": not path_errors,
                "details": path_errors,
            }
        )
        errors.extend(path_errors)

    effective_patch: dict[str, Any] | None = structured_patch
    if (
        effective_patch is None
        and target_kind == "ossie"
        and target.startswith("ossie:")
    ):
        message = "Class 1: raw Ossie replacements can rewrite DTB physical facts"
        checks.append(
            {"name": "dtb_arbitration", "passed": False, "details": [message]}
        )
        errors.append(message)
    if effective_patch is None and target_kind in {"override", "ossie"}:
        effective_patch = legacy_target_to_patch(target, patch)

    if (
        target_kind in {"override", "ossie"}
        and _project_type_safe(project_id) == "document"
    ):
        pt_err = "Document project does not support warehouse semantic overrides"
        checks.append({"name": "project_type", "passed": False, "details": [pt_err]})
        errors.append(pt_err)

    schema_errors: list[str] = []
    normalized_patch: dict[str, Any] | None = None
    if effective_patch is not None:
        try:
            normalized_patch = normalize_structured_patch(effective_patch)
        except (OSError, ValueError) as exc:
            schema_errors.append(str(exc))
        checks.append(
            {
                "name": "json_schema",
                "passed": not schema_errors,
                "details": schema_errors,
            }
        )
        errors.extend(schema_errors)

    # Concept mappings are verified by L2. Only the other sections need the graph here.
    if normalized_patch is not None and any(
        normalized_patch[section] for section in _SECTION_KEYS if section != "concepts"
    ):
        schema_index, graph_err = _l1_schema_index(project_id)
        if schema_index is None or not schema_index.tables:
            # Structured patches require target physical tables/columns in current generation
            if structured_patch is not None:
                msg = (
                    f"Current generation schema unavailable for target verification: {graph_err}"
                    if graph_err
                    else "Current generation has no built physical tables to verify override targets"
                )
                checks.append(
                    {"name": "physical_schema", "passed": False, "details": [msg]}
                )
                errors.append(msg)
                # Still run sqlglot syntax validation even if schema wasn't built
                sql_errors: list[str] = []
                for mkey, mentry in normalized_patch["metrics"].items():
                    sql_errors.extend(
                        _validate_metric_entry(
                            mkey, mentry, _SchemaIndex(), check_schema=False
                        )
                    )
                checks.append(
                    {"name": "sqlglot", "passed": not sql_errors, "details": sql_errors}
                )
                errors.extend(sql_errors)
            else:
                # Legacy table:/field: without Neo4j generation built preserves compat
                checks.append(
                    {
                        "name": "physical_schema",
                        "passed": True,
                        "details": ["skipped: no active graph generation"],
                    }
                )
        else:
            phys_errors: list[str] = _write_ambiguities(normalized_patch, schema_index)
            sql_errors = []
            for tkey, tentry in normalized_patch["tables"].items():
                if not schema_index.match_table(
                    tentry.get("catalog"), tentry["database"], tentry["name"]
                ):
                    phys_errors.append(
                        f"table '{tkey}': {tentry['database']}.{tentry['name']} "
                        "does not exist in current generation"
                    )
            for fkey, fentry in normalized_patch["fields"].items():
                tmatches = schema_index.match_table(
                    fentry.get("catalog"), fentry["database"], fentry["table"]
                )
                if not tmatches or not any(
                    fentry["name"] in schema_index.tables[tm] for tm in tmatches
                ):
                    phys_errors.append(
                        f"field '{fkey}': "
                        f"{fentry['database']}.{fentry['table']}.{fentry['name']} "
                        "does not exist in current generation"
                    )
            dtb_keys = set()
            if normalized_patch["relationships"] and (
                root := _resolve_project_source_dir(project_id)
            ):
                try:
                    dtb_keys = {
                        _relationship_key(record.data)
                        for record in _dtb_records(root, project_id)
                        if record.kind == "relationship"
                    }
                except (OSError, ValueError) as exc:
                    phys_errors.append(f"Cannot verify DTB JOIN authority: {exc}")
            for rkey, rentry in normalized_patch["relationships"].items():
                rerrs, _, _ = _validate_relationship_entry(rkey, rentry, schema_index)
                phys_errors.extend(rerrs)
                if _conflicting_dtb_relationship(rentry, schema_index, dtb_keys):
                    phys_errors.append(
                        f"Class 1: relationships.{rkey} cannot replace a DTB JOIN"
                    )
            for mkey, mentry in normalized_patch["metrics"].items():
                merrs = _validate_metric_entry(
                    mkey, mentry, schema_index, check_schema=True
                )
                # Separate SQL syntax/statement failures cleanly alongside schema check
                for err_msg in merrs:
                    if "SQL" in err_msg or "dialect" in err_msg:
                        sql_errors.append(err_msg)
                    else:
                        phys_errors.append(err_msg)
            checks.append(
                {
                    "name": "physical_schema",
                    "passed": not phys_errors,
                    "details": phys_errors,
                }
            )
            checks.append(
                {"name": "sqlglot", "passed": not sql_errors, "details": sql_errors}
            )
            errors.extend(phys_errors)
            errors.extend(sql_errors)

    return GateReport(passed=not errors, checks=checks, errors=errors)


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text via a same-directory temp file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".semantic-override-")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _legacy_rows_to_patch(rows: list[MetadataOverride]) -> dict[str, Any] | None:
    patch: dict[str, Any] = {"version": 1, "tables": {}, "fields": {}}
    for row in rows:
        converted = legacy_target_to_patch(row.target, row.comment)
        if converted is None:
            continue
        for section in ("tables", "fields"):
            for k, v in converted.get(section, {}).items():
                patch[section][k] = v
    if not patch["tables"] and not patch["fields"]:
        return None
    return patch


def migrate_legacy_metadata_overrides(project_id: str | None = None) -> str | None:
    """Idempotently migrate legacy SQLite ``metadata_overrides`` rows into model/.

    When a project has an initialized ``source_directory``, legacy rows that do
    not already exist in ``model/overrides`` are merged in (with existing entries
    winning on conflicts), committed in a single Git commit,
    and removed from SQLite so future reverts cannot resurrect stale DB overrides.
    """
    from . import source_directory

    if project_id is None:
        with sessions()() as db:
            project_ids = [
                pid for (pid,) in db.query(MetadataOverride.project_id).distinct().all()
            ]
        last_commit: str | None = None
        for pid in project_ids:
            commit = migrate_legacy_metadata_overrides(pid)
            if commit is not None:
                last_commit = commit
        return last_commit

    src_dir = _resolve_project_source_dir(project_id)
    if src_dir is None or not (src_dir / ".git").exists():
        return None

    with sessions()() as db:
        rows = (
            db.query(MetadataOverride)
            .filter(MetadataOverride.project_id == project_id)
            .order_by(MetadataOverride.target.asc())
            .all()
        )
    if not rows:
        return None

    with source_directory.repository(src_dir) as root:
        if source_directory.git(root, "diff", "--cached", "--name-only").strip():
            logger.warning(
                "Skipping legacy override migration for project %s due to staged git changes",
                project_id,
            )
            return None

        merged, _ = load_overrides_file(root)
        existing_table_keys = {
            _table_entry_keys(entry) for entry in merged["tables"].values()
        }
        existing_field_keys = {
            _field_entry_keys(entry) for entry in merged["fields"].values()
        }

        added = False
        migrated_targets: list[str] = []
        for row in rows:
            converted = legacy_target_to_patch(row.target, row.comment)
            if converted is None:
                continue
            migrated_targets.append(row.target)
            for k, entry in converted.get("tables", {}).items():
                tkey = _table_entry_keys(entry)
                if k not in merged["tables"] and tkey not in existing_table_keys:
                    merged["tables"][k] = entry
                    existing_table_keys.add(tkey)
                    added = True
            for k, entry in converted.get("fields", {}).items():
                fkey = _field_entry_keys(entry)
                if k not in merged["fields"] and fkey not in existing_field_keys:
                    merged["fields"][k] = entry
                    existing_field_keys.add(fkey)
                    added = True

        commit_sha: str | None = None
        if added:
            message = f"迁移历史语义覆盖至 model/overrides ({uuid4().hex})"
            written = write_override_document_locked(
                root,
                merged,
                owner="overrides_adapter",
                commit_message=message,
                replace=False,
            )
            commit_sha = commit_override_changes(
                root,
                written,
                message=message,
                author=LEGACY_MIGRATION_AUTHOR,
            )

    if migrated_targets:
        with sessions().begin() as db:
            db.query(MetadataOverride).filter(
                MetadataOverride.project_id == project_id,
                MetadataOverride.target.in_(migrated_targets),
            ).delete(synchronize_session=False)
    return commit_sha
