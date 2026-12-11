"""Score automatic structured conversion against a manually annotated golden set.

This module is deliberately independent of the extraction chain and of the T4
gate implementation.  It consumes only the released *outputs*: exported
``correction_proposals`` rows (``target`` + ``structured_patch`` + ``gate_report``)
or an effective overrides document.  That keeps the metric reusable while the
gate interface is still moving.

Definitions used by the report (issue #966):

* false positive rate (错放率) = extra produced entries / produced entries
* false negative rate (错拒率) = expected entries missing / expected entries

Matching is deterministic first: exact slug, exact target key, or exact
normalized name/synonym.  A normalized containment match that is *not* exact is
reported as ``suspected`` and is excluded from both numerators; the unmatched
expected/produced entries stay in their denominators.  ``must_not_extract``
rules turn an unwanted produced entry into a false positive.

Real business documents need an annotation file next to the document, following
``schemas/v2/golden_doc.schema.json``.  The command in ``scripts/golden_eval.py``
scores them unchanged; no script edit is required.
"""

from __future__ import annotations

import fnmatch
import json
import re
import sqlite3
import unicodedata
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import quote

from jsonschema import Draft202012Validator

SCHEMA_FILE = "golden_doc.schema.json"
SUPPORTED_SHAPES = (
    "data_dictionary",
    "metric_list",
    "policy",
    "narrative",
    "faq",
)
DEFAULT_RELEASED_STATUSES = ("auto_applied",)
APPROVED_STATUS = "approved"
SECTION_KINDS = (
    ("concepts", "concept"),
    ("metrics", "metric"),
    ("fields", "field"),
    ("tables", "table"),
    ("relationships", "relationship"),
)
KIND_PREFIXES = {kind: kind for _, kind in SECTION_KINDS}
ARRAY_DEFAULTS = (
    "concepts",
    "metrics",
    "fields",
    "tables",
    "relationships",
    "statements",
    "must_not_extract",
)


class GoldenAnnotationError(ValueError):
    """A golden annotation violates the JSON schema."""

    def __init__(self, errors: Sequence[Mapping[str, str]]):
        self.errors = [dict(error) for error in errors]
        super().__init__(json.dumps(self.errors, ensure_ascii=False))


def _schemas_dir() -> Path:
    packaged = Path(__file__).resolve().parent / "schemas" / "v2"
    if packaged.is_dir():
        return packaged
    return Path(__file__).resolve().parents[3] / "schemas" / "v2"


@cache
def load_schema() -> dict[str, Any]:
    return json.loads((_schemas_dir() / SCHEMA_FILE).read_text(encoding="utf-8"))


def validate_golden_annotation(document: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one annotation and return a normalized copy with list defaults."""

    try:
        data = json.loads(json.dumps(document, ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        raise GoldenAnnotationError(
            [{"path": "$", "rule": "json", "message": str(exc)}]
        ) from exc
    validator = Draft202012Validator(load_schema())
    errors = [
        {
            "path": "$" + "".join(f"[{part}]" for part in error.absolute_path),
            "rule": f"schema:{error.validator}",
            "message": error.message,
        }
        for error in sorted(
            validator.iter_errors(data), key=lambda item: list(item.absolute_path)
        )
    ]
    if errors:
        raise GoldenAnnotationError(errors)
    for key in ARRAY_DEFAULTS:
        data.setdefault(key, [])
    return data


def load_golden_annotations(path: Path | str) -> list[dict[str, Any]]:
    """Load one annotation file or every ``*.golden.json`` in a directory."""

    source = Path(path)
    if source.is_dir():
        files = sorted(source.glob("*.golden.json"))
    elif source.is_file():
        files = [source]
    else:
        raise FileNotFoundError(source)
    if not files:
        raise FileNotFoundError(f"no *.golden.json annotation under {source}")
    annotations = []
    seen: dict[str, Path] = {}
    for file in files:
        document = validate_golden_annotation(
            json.loads(file.read_text(encoding="utf-8"))
        )
        doc_ref = document["doc_ref"]
        if doc_ref in seen:
            raise ValueError(
                f"duplicate doc_ref {doc_ref!r} in {seen[doc_ref]} and {file}"
            )
        seen[doc_ref] = file
        annotations.append(document)
    return annotations


@dataclass(frozen=True)
class ObservedEntry:
    doc_ref: str
    kind: str
    slug: str
    target: str
    name: str | None
    payload: Mapping[str, Any]
    quote: str = ""


@dataclass(frozen=True)
class ObservationBatch:
    entries: tuple[ObservedEntry, ...]
    warnings: tuple[str, ...] = ()
    records: int = 0
    skipped: int = 0


def released_statuses(include_approved: bool = False) -> tuple[str, ...]:
    if include_approved:
        return (*DEFAULT_RELEASED_STATUSES, APPROVED_STATUS)
    return DEFAULT_RELEASED_STATUSES


def _json_object(value: Any, *, label: str, warnings: list[str]) -> dict[str, Any]:
    if value is None or value == "":
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            warnings.append(f"{label}: unparsable JSON ignored")
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    warnings.append(f"{label}: non-object value ignored")
    return {}


def _proposal_doc_ref(record: Mapping[str, Any], gate: Mapping[str, Any]) -> str:
    direct = record.get("doc_ref")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    for key in ("evidence", "discovery_evidence", "provenance"):
        block = gate.get(key)
        if not isinstance(block, Mapping):
            continue
        if key == "evidence":
            block = block.get("trigger_evidence") or {}
            if not isinstance(block, Mapping):
                continue
        value = block.get("document_ref")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _proposal_quote(gate: Mapping[str, Any]) -> str:
    evidence = gate.get("evidence")
    if isinstance(evidence, Mapping):
        trigger = evidence.get("trigger_evidence")
        if isinstance(trigger, Mapping):
            for key in ("source_quote", "statement"):
                value = trigger.get(key)
                if isinstance(value, str) and value:
                    return value
            reconciliation = trigger.get("reconciliation")
            if isinstance(reconciliation, Mapping):
                value = reconciliation.get("source_quote") or reconciliation.get(
                    "statement"
                )
                if isinstance(value, str):
                    return value
    for key in ("source_quote", "statement"):
        value = gate.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _target_for(section: str, key: str) -> str:
    prefix = {section_name: kind for section_name, kind in SECTION_KINDS}[section]
    return f"{prefix}:{key}"


def _entry_name(kind: str, key: str, payload: Mapping[str, Any]) -> str | None:
    name = payload.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    if kind in {"field", "table"}:
        return key.rsplit(".", 1)[-1]
    return None


def _entries_from_patch(
    *, doc_ref: str, patch: Mapping[str, Any], quote: str
) -> list[ObservedEntry]:
    entries: list[ObservedEntry] = []
    for section, kind in SECTION_KINDS:
        block = patch.get(section)
        if not isinstance(block, Mapping):
            continue
        for key, value in block.items():
            if not isinstance(key, str):
                continue
            payload = dict(value) if isinstance(value, Mapping) else {}
            entries.append(
                ObservedEntry(
                    doc_ref=doc_ref,
                    kind=kind,
                    slug=key,
                    target=_target_for(section, key),
                    name=_entry_name(kind, key, payload),
                    payload=payload,
                    quote=quote,
                )
            )
    return entries


def _dedupe(
    entries: Iterable[ObservedEntry], warnings: list[str]
) -> tuple[ObservedEntry, ...]:
    merged: dict[tuple[str, str, str], ObservedEntry] = {}
    for entry in entries:
        key = (entry.doc_ref, entry.kind, entry.target)
        prior = merged.get(key)
        if prior is None:
            merged[key] = entry
            continue
        warnings.append(
            f"duplicate produced target {entry.target} in {entry.doc_ref}; merged"
        )
        payload = {**prior.payload, **entry.payload}
        merged[key] = ObservedEntry(
            doc_ref=prior.doc_ref,
            kind=prior.kind,
            slug=prior.slug,
            target=prior.target,
            name=prior.name or entry.name,
            payload=payload,
            quote=prior.quote or entry.quote,
        )
    return tuple(
        merged[key]
        for key in sorted(merged, key=lambda item: (item[0], item[1], item[2]))
    )


def observations_from_proposal_records(
    records: Iterable[Mapping[str, Any]],
    *,
    statuses: Collection[str] | None = DEFAULT_RELEASED_STATUSES,
) -> ObservationBatch:
    """Turn exported proposal rows into produced entries.

    Rows without a status (hand-written fixtures) are kept.  Rows with a status
    outside ``statuses`` are skipped.  The document is taken from the proposal
    column or, else, from the gate report's trigger evidence.
    """

    warnings: list[str] = []
    entries: list[ObservedEntry] = []
    total = 0
    skipped = 0
    for index, record in enumerate(records):
        if not isinstance(record, Mapping):
            warnings.append(f"record[{index}]: not an object; ignored")
            skipped += 1
            continue
        total += 1
        status = record.get("status")
        if statuses is not None and status and status not in statuses:
            skipped += 1
            continue
        gate = _json_object(
            record.get("gate_report"),
            label=f"record[{index}].gate_report",
            warnings=warnings,
        )
        doc_ref = _proposal_doc_ref(record, gate)
        if not doc_ref:
            warnings.append(f"record[{index}]: no document_ref; ignored")
            skipped += 1
            continue
        patch = _json_object(
            record.get("structured_patch"),
            label=f"record[{index}].structured_patch",
            warnings=warnings,
        )
        quote = _proposal_quote(gate)
        produced = _entries_from_patch(doc_ref=doc_ref, patch=patch, quote=quote)
        if produced:
            entries.extend(produced)
            continue
        target = record.get("target")
        if isinstance(target, str) and ":" in target:
            kind, _, slug = target.partition(":")
            if kind in KIND_PREFIXES.values():
                entries.append(
                    ObservedEntry(
                        doc_ref=doc_ref,
                        kind=kind,
                        slug=slug,
                        target=target,
                        name=slug,
                        payload={},
                        quote=quote,
                    )
                )
                continue
        warnings.append(f"record[{index}]: no produced entry; ignored")
        skipped += 1
    return ObservationBatch(
        entries=_dedupe(entries, warnings),
        warnings=tuple(warnings),
        records=total,
        skipped=skipped,
    )


def observations_from_overrides_document(
    document: Mapping[str, Any], *, default_doc_ref: str | None = None
) -> ObservationBatch:
    """Score an effective overrides document; entries inherit their doc_ref."""

    warnings: list[str] = []
    entries: list[ObservedEntry] = []
    skipped = 0
    for section, kind in SECTION_KINDS:
        block = document.get(section)
        if block is None:
            continue
        if not isinstance(block, Mapping):
            warnings.append(f"{section}: not an object; ignored")
            continue
        for key, value in block.items():
            if not isinstance(key, str):
                continue
            payload = dict(value) if isinstance(value, Mapping) else {}
            doc_refs: list[str] = []
            evidence = payload.get("evidence")
            if isinstance(evidence, list):
                doc_refs.extend(
                    item["doc_ref"]
                    for item in evidence
                    if isinstance(item, Mapping)
                    and isinstance(item.get("doc_ref"), str)
                )
            references = payload.get("references")
            if isinstance(references, list):
                doc_refs.extend(item for item in references if isinstance(item, str))
            doc_ref = next((item for item in doc_refs if item.strip()), None)
            doc_ref = doc_ref or default_doc_ref
            if not doc_ref:
                warnings.append(f"{section}[{key}]: no doc_ref; ignored")
                skipped += 1
                continue
            quote = ""
            if isinstance(evidence, list):
                quote = next(
                    (
                        item["source_quote"]
                        for item in evidence
                        if isinstance(item, Mapping)
                        and isinstance(item.get("source_quote"), str)
                    ),
                    "",
                )
            entries.append(
                ObservedEntry(
                    doc_ref=doc_ref,
                    kind=kind,
                    slug=key,
                    target=_target_for(section, key),
                    name=_entry_name(kind, key, payload),
                    payload=payload,
                    quote=quote,
                )
            )
    return ObservationBatch(
        entries=_dedupe(entries, warnings),
        warnings=tuple(warnings),
        records=len(entries) + skipped,
        skipped=skipped,
    )


def load_proposal_records(path: Path | str) -> list[dict[str, Any]]:
    """Load a proposal export: a list or an object with ``proposals``/``records``."""

    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, list):
        rows = data
    elif isinstance(data, Mapping):
        rows = data.get("proposals", data.get("records"))
        if rows is None and isinstance(data.get("documents"), list):
            rows = []
            for document in data["documents"]:
                if not isinstance(document, Mapping):
                    continue
                doc_ref = document.get("doc_ref")
                for entry in document.get("entries") or ():
                    if not isinstance(entry, Mapping):
                        continue
                    rows.append(
                        {
                            **entry,
                            "doc_ref": entry.get("doc_ref") or doc_ref,
                            "structured_patch": entry.get("structured_patch")
                            or {
                                "version": 1,
                                f"{entry.get('kind', 'concept')}s": {
                                    entry.get("slug", ""): entry.get("payload", {})
                                },
                            },
                        }
                    )
    else:
        rows = None
    if not isinstance(rows, list):
        raise TypeError("proposal export must be a list or contain 'proposals'")
    return [dict(row) for row in rows if isinstance(row, Mapping)]


def read_proposal_records(
    db_path: Path | str,
    *,
    project_id: str = "default",
    statuses: Collection[str] = DEFAULT_RELEASED_STATUSES,
    doc_refs: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """Read released proposals from a SQLite app database without writing it."""

    path = Path(db_path).resolve()
    uri = f"file:{quote(path.as_posix())}?mode=ro"
    query = """
        SELECT target, target_kind, structured_patch, gate_report, status,
               auto_applied, doc_ref, source, created_at
          FROM correction_proposals
         WHERE project_id = ?
    """
    parameters: list[Any] = [project_id]
    if statuses:
        placeholders = ",".join("?" for _ in statuses)
        query += f" AND status IN ({placeholders})"
        parameters.extend(statuses)
    if doc_refs:
        placeholders = ",".join("?" for _ in doc_refs)
        query += f" AND doc_ref IN ({placeholders})"
        parameters.extend(doc_refs)
    query += " ORDER BY created_at, target"
    in_memory = path.name in {"", ":memory:"}
    if in_memory:
        raise ValueError("read_proposal_records needs a file-backed database")
    with sqlite3.connect(uri, uri=True) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(query, parameters).fetchall()
    return [dict(row) for row in rows]


def _normalize_label(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"[\W_]+", "", text)


def _normalize_expression(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"\s+", "", text)


def _empty(value: Any) -> bool:
    return value is None or value == "" or value in ([], {}, False)


@dataclass(frozen=True)
class Expected:
    kind: str
    label: str
    target: str | None = None
    names: tuple[str, ...] = ()
    required_fields: tuple[str, ...] = ()
    expression_elements: tuple[str, ...] = ()
    dialect: str | None = None
    pattern: str | None = None
    statement: str | None = None


def _expected_items(annotation: Mapping[str, Any]) -> list[Expected]:
    expected: list[Expected] = []
    for item in annotation["concepts"]:
        slug = item.get("slug")
        expected.append(
            Expected(
                kind="concept",
                label=f"concept:{slug or item['name']}",
                target=f"concept:{slug}" if slug else None,
                names=(item["name"], *(item.get("synonyms") or [])),
                required_fields=tuple(item.get("required_fields") or ()),
            )
        )
    for item in annotation["metrics"]:
        slug = item.get("slug")
        expected.append(
            Expected(
                kind="metric",
                label=f"metric:{slug or item['name']}",
                target=f"metric:{slug}" if slug else None,
                names=(item["name"], *(item.get("synonyms") or [])),
                required_fields=tuple(item.get("required_fields") or ()),
                expression_elements=tuple(item.get("expression_elements") or ()),
                dialect=item.get("dialect"),
            )
        )
    for item in annotation["fields"]:
        target = f"field:{item['table']}.{item['name']}"
        expected.append(
            Expected(
                kind="field",
                label=target,
                target=target,
                required_fields=tuple(item.get("required_fields") or ()),
            )
        )
    for item in annotation["tables"]:
        target = f"table:{item['name']}"
        expected.append(
            Expected(
                kind="table",
                label=target,
                target=target,
                required_fields=tuple(item.get("required_fields") or ()),
            )
        )
    for item in annotation["relationships"]:
        expected.append(
            Expected(
                kind="relationship",
                label=f"relationship:{item['name']}",
                target=f"relationship:{item['name']}",
                required_fields=tuple(item.get("required_fields") or ()),
            )
        )
    for item in annotation["statements"]:
        expected.append(
            Expected(
                kind="statement",
                label=f"statement:{item['statement'][:40]}",
                pattern=item["target_key_pattern"],
                statement=item["statement"],
            )
        )
    return expected


def _exact_match(expected: Expected, produced: ObservedEntry) -> bool:
    if expected.kind != "statement" and produced.kind != expected.kind:
        return False
    if expected.pattern is not None:
        pattern = expected.pattern.casefold()
        if "*" in pattern or "?" in pattern:
            return fnmatch.fnmatchcase(produced.target.casefold(), pattern)
        return produced.target.casefold() == pattern
    if expected.target and produced.target == expected.target:
        return True
    if expected.kind in {"concept", "metric"} and expected.names:
        actual = {
            _normalize_label(produced.name),
            *(
                _normalize_label(value)
                for value in produced.payload.get("synonyms") or ()
                if isinstance(value, str)
            ),
        }
        actual.discard("")
        return any(_normalize_label(name) in actual for name in expected.names)
    return False


def _fuzzy_match(expected: Expected, produced: ObservedEntry) -> bool:
    if expected.kind != "statement" and produced.kind != expected.kind:
        return False
    if expected.pattern is not None:
        if "*" in expected.pattern or "?" in expected.pattern:
            return False
        needle = _normalize_label(expected.pattern)
        haystack = _normalize_label(produced.target)
        return len(needle) >= 2 and (needle in haystack or haystack in needle)
    if expected.kind in {"concept", "metric"}:
        actual = [
            _normalize_label(produced.name),
            *(
                _normalize_label(value)
                for value in produced.payload.get("synonyms") or ()
                if isinstance(value, str)
            ),
        ]
        for name in expected.names:
            needle = _normalize_label(name)
            if len(needle) < 2:
                continue
            if any(needle in item or item in needle for item in actual if item):
                return True
        return False
    if expected.target:
        needle = _normalize_label(expected.target.partition(":")[2])
        haystack = _normalize_label(produced.target.partition(":")[2])
        return (
            len(needle) >= 2
            and bool(haystack)
            and (needle in haystack or haystack in needle)
        )
    return False


def _content_problems(
    expected: Expected, produced: ObservedEntry
) -> list[dict[str, Any]]:
    problems: list[dict[str, Any]] = []
    for field_name in expected.required_fields:
        if _empty(produced.payload.get(field_name)):
            problems.append(
                {
                    "field": field_name,
                    "rule": "required_non_empty",
                    "actual": produced.payload.get(field_name),
                }
            )
    if expected.expression_elements:
        expression = _normalize_expression(produced.payload.get("expression"))
        for element in expected.expression_elements:
            if _normalize_expression(element) not in expression:
                problems.append(
                    {
                        "field": "expression",
                        "rule": "expected_element",
                        "expected": element,
                        "actual": produced.payload.get("expression"),
                    }
                )
    if expected.dialect is not None:
        actual = produced.payload.get("dialect")
        if (
            not isinstance(actual, str)
            or actual.casefold() != expected.dialect.casefold()
        ):
            problems.append(
                {
                    "field": "dialect",
                    "rule": "expected_value",
                    "expected": expected.dialect,
                    "actual": actual,
                }
            )
    return problems


def _must_not_match(
    rule: Mapping[str, Any], produced: ObservedEntry
) -> tuple[bool, bool]:
    """Return (exact, fuzzy) for one must-not-extract rule."""

    exact = False
    if isinstance(rule.get("target"), str) and produced.target == rule["target"]:
        exact = True
    if isinstance(rule.get("slug"), str) and produced.slug == rule["slug"]:
        exact = True
    if isinstance(rule.get("name"), str) and _normalize_label(
        rule["name"]
    ) == _normalize_label(produced.name):
        exact = True
    pattern = rule.get("pattern")
    if isinstance(pattern, str):
        candidates = (produced.target, produced.slug, produced.name or "")
        if any(
            fnmatch.fnmatchcase(value.casefold(), pattern.casefold())
            for value in candidates
        ):
            exact = True
    statement = rule.get("statement")
    if (
        isinstance(statement, str)
        and produced.quote
        and (_normalize_label(statement) in _normalize_label(produced.quote))
    ):
        exact = True
    if exact:
        return True, False
    fuzzy = False
    name = rule.get("name")
    if isinstance(name, str) and produced.name:
        needle = _normalize_label(name)
        haystack = _normalize_label(produced.name)
        fuzzy = len(needle) >= 2 and (needle in haystack or haystack in needle)
    return False, fuzzy


def _doc_key(doc_ref: str) -> str:
    return doc_ref.removeprefix("document:")


def docs_match(left: str, right: str) -> bool:
    """Exact doc_ref first, then a path suffix, then a unique-looking basename."""

    if left == right:
        return True
    a, b = _doc_key(left).strip("/"), _doc_key(right).strip("/")
    if a == b:
        return True
    if a.endswith("/" + b) or b.endswith("/" + a):
        return True
    return a.rsplit("/", 1)[-1] == b.rsplit("/", 1)[-1]


def _counts(
    *,
    expected: int,
    produced: int,
    matched: int,
    missing: int,
    extra: int,
    suspected: int,
) -> dict[str, Any]:
    false_negative_rate = missing / expected if expected else 0.0
    false_positive_rate = extra / produced if produced else 0.0
    return {
        "expected": expected,
        "produced": produced,
        "matched": matched,
        "missing": missing,
        "extra": extra,
        "suspected": suspected,
        "false_negative_rate": round(false_negative_rate, 6),
        "false_positive_rate": round(false_positive_rate, 6),
    }


def _score_document(
    annotation: Mapping[str, Any],
    produced: Sequence[ObservedEntry],
    *,
    false_positive_target: float,
) -> dict[str, Any]:
    expected_items = _expected_items(annotation)
    consumed: set[int] = set()
    suspected_produced: set[int] = set()
    missing_details: list[dict[str, Any]] = []
    extra_details: list[dict[str, Any]] = []
    suspected_details: list[dict[str, Any]] = []
    matched = 0

    for expected in expected_items:
        candidates = [
            (index, entry)
            for index, entry in enumerate(produced)
            if (expected.kind == "statement" or index not in consumed)
            and _exact_match(expected, entry)
        ]
        if candidates:
            index, entry = candidates[0]
            problems = (
                []
                if expected.kind == "statement"
                else _content_problems(expected, entry)
            )
            if problems:
                missing_details.append(
                    {
                        "kind": expected.kind,
                        "expected": expected.label,
                        "target": entry.target,
                        "reason": "content_mismatch",
                        "details": problems,
                    }
                )
            else:
                matched += 1
            consumed.add(index)
            continue
        fuzzy = [
            (index, entry)
            for index, entry in enumerate(produced)
            if (expected.kind == "statement" or index not in consumed)
            and index not in suspected_produced
            and _fuzzy_match(expected, entry)
        ]
        if fuzzy:
            index, entry = fuzzy[0]
            suspected_produced.add(index)
            suspected_details.append(
                {
                    "expected_kind": expected.kind,
                    "expected": expected.label,
                    "observed": entry.target,
                    "reason": "normalized_containment",
                }
            )
            continue
        missing_details.append(
            {
                "kind": expected.kind,
                "expected": expected.label,
                "target": expected.target or expected.pattern,
                "reason": "missing",
            }
        )

    rules = annotation["must_not_extract"]
    for index, entry in enumerate(produced):
        if index in consumed or index in suspected_produced:
            continue
        matched_rule = None
        fuzzy_rule = None
        for rule in rules:
            exact, fuzzy = _must_not_match(rule, entry)
            if exact:
                matched_rule = rule
                break
            if fuzzy and fuzzy_rule is None:
                fuzzy_rule = rule
        if matched_rule is not None:
            extra_details.append(
                {
                    "kind": entry.kind,
                    "target": entry.target,
                    "name": entry.name,
                    "reason": "must_not_extract",
                    "must_not_reason": matched_rule["reason"],
                }
            )
            continue
        if fuzzy_rule is not None:
            suspected_produced.add(index)
            suspected_details.append(
                {
                    "expected_kind": "must_not_extract",
                    "expected": fuzzy_rule.get("name") or fuzzy_rule.get("target"),
                    "observed": entry.target,
                    "reason": "normalized_containment",
                }
            )
            continue
        extra_details.append(
            {
                "kind": entry.kind,
                "target": entry.target,
                "name": entry.name,
                "reason": "unexpected",
            }
        )

    produced_count = len(produced)
    used = len(consumed | suspected_produced)
    counts = _counts(
        expected=len(expected_items),
        produced=produced_count,
        matched=matched,
        missing=len(missing_details),
        extra=produced_count - used,
        suspected=len(suspected_details),
    )
    counts["false_positive_within_target"] = (
        counts["false_positive_rate"] <= false_positive_target
    )
    return {
        "doc_ref": annotation["doc_ref"],
        "doc_path": annotation.get("doc_path"),
        "shape": annotation["shape"],
        "counts": counts,
        "differences": {
            "missing": missing_details,
            "extra": extra_details,
            "suspected": suspected_details,
        },
    }


def score(
    annotations: Sequence[Mapping[str, Any]],
    observations: ObservationBatch | Iterable[ObservedEntry],
    *,
    false_positive_target: float = 0.02,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Score produced entries against validated annotations."""

    if isinstance(observations, ObservationBatch):
        entries = observations.entries
        metadata = {
            "records": observations.records,
            "skipped": observations.skipped,
            "warnings": list(observations.warnings),
        }
    else:
        entries = tuple(observations)
        metadata = {"records": len(entries), "skipped": 0, "warnings": []}
    documents = []
    for annotation in annotations:
        produced = [
            entry
            for entry in entries
            if docs_match(entry.doc_ref, annotation["doc_ref"])
        ]
        documents.append(
            _score_document(
                annotation,
                produced,
                false_positive_target=false_positive_target,
            )
        )
    documents.sort(key=lambda item: item["doc_ref"])

    by_shape: dict[str, dict[str, Any]] = {}
    for shape in SUPPORTED_SHAPES:
        shape_docs = [item for item in documents if item["shape"] == shape]
        if not shape_docs:
            continue
        totals = {
            key: sum(item["counts"][key] for item in shape_docs)
            for key in (
                "expected",
                "produced",
                "matched",
                "missing",
                "extra",
                "suspected",
            )
        }
        counts = _counts(**totals)
        counts["false_positive_within_target"] = (
            counts["false_positive_rate"] <= false_positive_target
        )
        counts["documents"] = len(shape_docs)
        by_shape[shape] = counts
    totals = {
        key: sum(item["counts"][key] for item in documents)
        for key in (
            "expected",
            "produced",
            "matched",
            "missing",
            "extra",
            "suspected",
        )
    }
    total_counts = _counts(**totals)
    total_counts["false_positive_within_target"] = (
        total_counts["false_positive_rate"] <= false_positive_target
    )
    total_counts["documents"] = len(documents)
    return {
        "version": 1,
        "generated_at": generated_at or datetime.now(UTC).isoformat(),
        "false_positive_target": false_positive_target,
        "sources": metadata,
        "totals": total_counts,
        "by_shape": by_shape,
        "documents": documents,
    }


def _percent(value: float) -> str:
    return f"{value * 100:.2f}%"


def render_markdown(report: Mapping[str, Any]) -> str:
    totals = report["totals"]
    lines = [
        "# 金标准转换质量报告",
        "",
        f"- 生成时间：{report['generated_at']}",
        (
            f"- 总错放率：{_percent(totals['false_positive_rate'])}"
            f"（{totals['extra']}/{totals['produced']}，目标 < "
            f"{_percent(report['false_positive_target'])}）"
        ),
        (
            f"- 总错拒率：{_percent(totals['false_negative_rate'])}"
            f"（{totals['missing']}/{totals['expected']}）"
        ),
        f"- 疑似（未计入分子）：{totals['suspected']}",
        "",
        "## 按形态",
        "",
        "| 形态 | 文档数 | 期望 | 产出 | 错拒 | 错放 | 错拒率 | 错放率 | 疑似 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for shape, counts in report["by_shape"].items():
        lines.append(
            f"| {shape} | {counts['documents']} | {counts['expected']} | "
            f"{counts['produced']} | {counts['missing']} | {counts['extra']} | "
            f"{_percent(counts['false_negative_rate'])} | "
            f"{_percent(counts['false_positive_rate'])} | {counts['suspected']} |"
        )
    lines.extend(["", "## 逐文档差异", ""])
    for document in report["documents"]:
        counts = document["counts"]
        lines.append(
            f"### {document['doc_ref']}（{document['shape']}）\n"
            f"错拒率 {_percent(counts['false_negative_rate'])}，"
            f"错放率 {_percent(counts['false_positive_rate'])}。"
        )
        for kind in ("missing", "extra", "suspected"):
            details = document["differences"][kind]
            if not details:
                continue
            lines.append(f"- {kind}:")
            for item in details:
                if kind == "missing":
                    lines.append(f"  - {item['expected']}（{item['reason']}）")
                elif kind == "extra":
                    reason = item["reason"]
                    if item.get("must_not_reason"):
                        reason += f": {item['must_not_reason']}"
                    lines.append(f"  - {item['target']}（{reason}）")
                else:
                    lines.append(f"  - 疑似 {item['expected']} ↔ {item['observed']}")
        lines.append("")
    lines.append(
        "> 仅合成集验证时，两率为 0 只能证明度量闭环可用，"
        "不能作为真实业务文档的质量结论。"
    )
    return "\n".join(lines)
