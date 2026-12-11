"""Deterministic gates for document-sourced semantic candidates (spec #958 D5).

The four hard gates are dependency-free and replayable:

* structure -- template / L1 schema validation (computed by the caller).
* anchor    -- ``source_quote`` must be a normalized substring of the chunk.
* reference -- referenced concept/table/field must exist in the generation.
* numeric   -- every number asserted by the candidate must occur in the chunk.

The change gate is a threshold gate: it never rejects, but flags high-impact
changes (metric expression, deprecation, large diffs, downstream fields) so the
caller can hold them for the review window instead of building immediately.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from .semantic_overrides import strip_review_metadata

HARD_GATES = ("structure", "anchor", "reference", "numeric")
CHANGE_GATE_MAX_FIELDS = 3
CHANGE_GATE_DOWNSTREAM_FIELDS = frozenset(
    {
        "expression",
        "dialect",
        "table",
        "tables",
        "table_refs",
        "concept_ref",
        "filters",
        "grain",
        "grain_json",
        "deprecated",
    }
)
CHANGE_GATE_CONCEPT_DOWNSTREAM_FIELDS = frozenset({"maps_to", "deprecated"})

# Common deterministic numeric idioms.  The gate only compares tokens; it never
# tries to understand semantics.  Units are matched when both sides carry one.
_NUMBER_RE = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)(?![\w.])")
_UNIT_RE = re.compile(
    r"^\s*(个百分点|人民币|美元|小时|分钟|万元|亿元|天|日|月|年|周|倍|元|千|万|亿|％|%)"
)
_PERCENT_PREFIX_RE = re.compile(r"百分之\s*(\d[\d,]*(?:\.\d+)?)")

# Fields that carry business assertions.  Names, slugs and free-form synonyms
# are deliberately excluded so identifiers such as ``top10`` do not trip the
# gate.
_NUMERIC_FIELDS: dict[str, tuple[str, ...]] = {
    "metric": ("expression", "filters", "description"),
    "concept": ("description", "assertions", "boundary_notes"),
}


def _gate(passed: bool, details: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"passed": bool(passed), "details": list(details or [])}


def structure_gate(
    passed: bool, details: Iterable[Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    return _gate(passed, [dict(detail) for detail in details or ()])


def source_gates(
    source_text: str | None,
    source_quote: str | None,
    kind: str,
    slug: str,
    entry: Mapping[str, Any],
    *,
    programmatic: bool,
) -> dict[str, Any]:
    if programmatic:
        # D5/D6: parser tests cover the fidelity of programmatic candidates.
        # The caller still checks structure and references.
        return {
            name: {**_gate(True), "status": "exempt", "reason": "programmatic_source"}
            for name in ("anchor", "numeric")
        }
    return {
        "anchor": anchor_gate(source_text, source_quote),
        "numeric": numeric_gate(source_text, kind, slug, entry),
    }


def normalize_anchor(text: str) -> str:
    """Fold width and whitespace differences, then strip."""
    folded = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"\s+", " ", folded).strip()


def _source_excerpt(source: str, quote: str, size: int = 400) -> str:
    normalized_source = normalize_anchor(source)
    normalized_quote = normalize_anchor(quote)
    index = normalized_source.find(normalized_quote[:16]) if normalized_quote else -1
    if index < 0:
        return source[:size]
    ratio = index / max(len(normalized_source), 1)
    approximate = int(ratio * len(source))
    start = max(0, approximate - size // 2)
    return source[start : start + size]


def anchor_gate(source_text: str | None, quote: str | None) -> dict[str, Any]:
    if not isinstance(quote, str) or not quote.strip():
        return _gate(
            False,
            [
                {
                    "path": "source_quote",
                    "reason": "anchor_missing_quote",
                    "expected": "原文片段",
                    "actual": quote,
                }
            ],
        )
    if not isinstance(source_text, str) or not source_text:
        return _gate(
            False,
            [
                {
                    "path": "source_quote",
                    "reason": "anchor_missing_source",
                    "expected": "原文",
                    "actual": quote,
                }
            ],
        )
    normalized_quote = normalize_anchor(quote)
    normalized_source = normalize_anchor(source_text)
    if not normalized_quote or normalized_quote not in normalized_source:
        return _gate(
            False,
            [
                {
                    "path": "source_quote",
                    "reason": "anchor_not_found",
                    "expected": _source_excerpt(source_text, quote),
                    "actual": quote,
                }
            ],
        )
    return _gate(True)


def _canonical_number(raw: str) -> str | None:
    try:
        value = Decimal(raw.replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    return format(value.normalize(), "f")


def _unit_after(text: str, end: int, start: int) -> str | None:
    prefix = text[max(0, start - 3) : start]
    if "百分" in prefix:
        return "%"
    match = _UNIT_RE.match(text[end : end + 4])
    if not match:
        return None
    unit = match.group(1)
    return "%" if unit in {"％", "个百分点"} else unit


def extract_numbers(text: str | None) -> list[tuple[str, str | None]]:
    """Return ``(normalized_value, unit)`` pairs in first-occurrence order."""
    if not isinstance(text, str) or not text:
        return []
    found: list[tuple[str, str | None]] = []
    for match in _NUMBER_RE.finditer(text):
        value = _canonical_number(match.group(1))
        if value is not None:
            found.append((value, _unit_after(text, match.end(), match.start())))
    for match in _PERCENT_PREFIX_RE.finditer(text):
        value = _canonical_number(match.group(1))
        if value is not None:
            found.append((value, "%"))
    return list(dict.fromkeys(found))


def _iter_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _iter_strings(item)


def _numeric_assertions(kind: str, entry: Mapping[str, Any]):
    for field in _NUMERIC_FIELDS.get(kind, ()):
        if field not in entry:
            continue
        for text in _iter_strings(entry[field]):
            for value, unit in extract_numbers(text):
                yield field, value, unit


def _number_matches(
    source_numbers: set[tuple[str, str | None]], value: str, unit: str | None
) -> bool:
    same_value_units = {
        item_unit for item_value, item_unit in source_numbers if item_value == value
    }
    if not same_value_units:
        return False
    if (value, unit) in source_numbers:
        return True
    # A bare source number may be qualified by the candidate, and a candidate
    # that drops the unit still refers to the same token.  An explicit unit
    # change (天 -> 小时) is a real mismatch.
    return None in same_value_units or unit is None


def numeric_gate(
    source_text: str | None, kind: str, slug: str, entry: Mapping[str, Any]
) -> dict[str, Any]:
    source_numbers = set(extract_numbers(source_text))
    failures: list[dict[str, Any]] = []
    for field, value, unit in _numeric_assertions(kind, entry):
        if not _number_matches(source_numbers, value, unit):
            failures.append(
                {
                    "path": f"{kind}s.{slug}.{field}",
                    "reason": "numeric_mismatch",
                    "expected": sorted(
                        f"{number}{unit_text or ''}"
                        for number, unit_text in source_numbers
                    ),
                    "actual": f"{value}{unit or ''}",
                }
            )
    return _gate(not failures, failures)


def reference_gate(
    kind: str,
    slug: str,
    entry: Mapping[str, Any],
    concepts: set[str],
    physical_schema_available: bool,
) -> dict[str, Any]:
    failures: list[dict[str, Any]] = []
    if kind == "metric":
        if not physical_schema_available:
            failures.append(
                {
                    "path": f"metrics.{slug}",
                    "reason": "requires_physical_schema",
                    "expected": "物理模型",
                    "actual": "missing",
                }
            )
        concept_ref = entry.get("concept_ref")
        if concept_ref not in concepts:
            failures.append(
                {
                    "path": f"metrics.{slug}.concept_ref",
                    "reason": "reference_missing_concept",
                    "expected": sorted(concepts),
                    "actual": concept_ref,
                }
            )
        if not (entry.get("table") or entry.get("tables")):
            failures.append(
                {
                    "path": f"metrics.{slug}.table",
                    "reason": "reference_missing_table",
                    "expected": "table 或 tables",
                    "actual": None,
                }
            )
    # Concept-map references (``maps_to``) are physical refs validated by the
    # L1 schema gate.  Reaching this point means the structure gate accepted
    # them, so only document references remain (and those are id-preserving).
    return _gate(not failures, failures)


def change_gate(
    kind: str,
    slug: str,
    entry: Mapping[str, Any],
    before: Mapping[str, Any] | None,
    action: str,
) -> dict[str, Any]:
    details: list[dict[str, Any]] = []
    delayed = False
    if action == "deprecate" or entry.get("deprecated") is True:
        delayed = True
        details.append(
            {
                "path": f"{kind}s.{slug}",
                "reason": "deprecate",
                "expected": "review window",
                "actual": "deprecated",
            }
        )
    previous = strip_review_metadata(dict(before or {}))
    current = strip_review_metadata(dict(entry or {}))
    if previous:
        changed = sorted(
            key for key, value in current.items() if previous.get(key) != value
        )
        if kind == "metric":
            downstream = [
                key for key in changed if key in CHANGE_GATE_DOWNSTREAM_FIELDS
            ]
        else:
            downstream = [
                key for key in changed if key in CHANGE_GATE_CONCEPT_DOWNSTREAM_FIELDS
            ]
        if downstream:
            delayed = True
            details.append(
                {
                    "path": f"{kind}s.{slug}",
                    "reason": "downstream_dependency",
                    "expected": f"≤ {CHANGE_GATE_MAX_FIELDS} fields",
                    "actual": downstream,
                }
            )
        if len(changed) > CHANGE_GATE_MAX_FIELDS:
            delayed = True
            details.append(
                {
                    "path": f"{kind}s.{slug}",
                    "reason": "diff_threshold",
                    "expected": f"≤ {CHANGE_GATE_MAX_FIELDS} changed fields",
                    "actual": len(changed),
                }
            )
    return {
        "passed": True,
        "delayed": delayed,
        "threshold": CHANGE_GATE_MAX_FIELDS,
        "details": details,
    }


def hard_gates_passed(gates: Mapping[str, Any] | None) -> bool:
    if not gates:
        return False
    return all(
        isinstance(gates.get(name), Mapping) and gates[name].get("passed") is True
        for name in HARD_GATES
    )


def failing_details(gates: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    details: list[dict[str, Any]] = []
    for name in HARD_GATES:
        gate = (gates or {}).get(name)
        if isinstance(gate, Mapping) and gate.get("passed") is not True:
            for detail in gate.get("details") or ():
                details.append({"gate": name, **detail})
    return details


def report(
    hard_gates: Mapping[str, Any],
    change: Mapping[str, Any] | None = None,
    *,
    fidelity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the persisted gate_report fragment shared by proposals."""
    payload: dict[str, Any] = {
        name: dict(hard_gates.get(name) or _gate(False)) for name in HARD_GATES
    }
    if change is not None:
        payload["change"] = dict(change)
    payload["fidelity"] = (
        dict(fidelity) if fidelity is not None else {"status": "pending", "tickets": []}
    )
    return payload
