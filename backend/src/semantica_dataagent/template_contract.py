"""Executable ontology/semantic template contract.

The two layer specs describe fields that were previously only readable prose.
This module turns them into a versioned contract stored in ``project_settings``:

* ``ontology_template`` / ``semantic_template`` hold a template document whose
  ``fields`` list describes every generated field (type, required tier, enum,
  ``since_version``).
* Every write increments ``template_version`` and records a project audit row.
* ``validate_entry`` validates one generated record against the *active*
  template version.  A record produced for another version is rejected; there
  is deliberately no multi-version or backfill branch (design D1.2).

The JSON Schemas in ``schemas/v2/ontology_template.schema.json`` and
``schemas/v2/semantic_template.schema.json`` validate the template document
itself.  ``*_template.default.json`` is the seed that matches the current
specs.  Conflict resolution: ``unsupported_dimensions`` belongs to
``MetricDefinition`` (semantic-layer-spec §5), not ``Concept``; the ontology
template therefore has no dimension fields.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from . import project_context

ONTOLOGY_TEMPLATE_KEY = "ontology_template"
SEMANTIC_TEMPLATE_KEY = "semantic_template"
TEMPLATE_KEYS = (ONTOLOGY_TEMPLATE_KEY, SEMANTIC_TEMPLATE_KEY)


@dataclass(frozen=True)
class TemplateSpec:
    key: str
    schema_file: str
    default_file: str
    audit_action: str
    label: str


TEMPLATE_SPECS: dict[str, TemplateSpec] = {
    ONTOLOGY_TEMPLATE_KEY: TemplateSpec(
        key=ONTOLOGY_TEMPLATE_KEY,
        schema_file="ontology_template.schema.json",
        default_file="ontology_template.default.json",
        audit_action="ontology_template_update",
        label="本体层",
    ),
    SEMANTIC_TEMPLATE_KEY: TemplateSpec(
        key=SEMANTIC_TEMPLATE_KEY,
        schema_file="semantic_template.schema.json",
        default_file="semantic_template.default.json",
        audit_action="semantic_template_update",
        label="语义层",
    ),
}

# Entity prefix -> display name used by the front-end schema panel.
ENTITY_TITLES = {
    "concept": "Concept",
    "relation": "ConceptRelation",
    "evidence": "Evidence",
    "metric": "MetricDefinition",
    "mapping": "Mapping",
}
# Nested structure prefixes that the panel shows as their own entity.
NESTED_ENTITY_TITLES = {
    "metric.source_tables": "SourceTable",
    "metric.filter_conditions": "FilterCondition",
    "metric.time_semantics": "TimeSemantics",
    "metric.canonical_sql": "CanonicalSQL",
    "metric.unsupported_dimensions": "UnsupportedDimension",
}

_VALID_TYPES = frozenset({"string", "integer", "number", "boolean", "array", "object"})


class TemplateContractError(ValueError):
    """A template or entry violates the executable contract."""

    def __init__(self, errors: list[dict[str, Any]]):
        self.errors = errors
        super().__init__(json.dumps(errors, ensure_ascii=False))


def _schemas_dir() -> Path:
    packaged = Path(__file__).resolve().parent / "schemas" / "v2"
    if packaged.is_dir():
        return packaged
    return Path(__file__).resolve().parents[3] / "schemas" / "v2"


def _load_json(name: str) -> dict[str, Any]:
    return json.loads((_schemas_dir() / name).read_text(encoding="utf-8"))


@cache
def load_template_schema(key: str) -> dict[str, Any]:
    return _load_json(TEMPLATE_SPECS[key].schema_file)


@cache
def load_default_template(key: str) -> dict[str, Any]:
    return _load_json(TEMPLATE_SPECS[key].default_file)


def _schema_errors(validator: Draft202012Validator, doc: Any) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    for error in sorted(validator.iter_errors(doc), key=lambda item: list(item.path)):
        path = "$" + "".join(f"[{part}]" for part in error.absolute_path)
        errors.append(
            {
                "path": path,
                "rule": f"schema:{error.validator}",
                "expected": error.message,
                "actual": error.instance if _jsonable(error.instance) else None,
            }
        )
    return errors


def _jsonable(value: Any) -> bool:
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return False
    return True


def validate_template_document(key: str, document: Any) -> list[dict[str, Any]]:
    """Return machine-readable errors for a template document itself."""
    if key not in TEMPLATE_SPECS:
        raise KeyError(key)
    validator = Draft202012Validator(load_template_schema(key))
    errors = _schema_errors(validator, document)
    if errors or not isinstance(document, dict):
        return errors

    version = document.get("template_version")
    seen: set[str] = set()
    fields = document.get("fields")
    if not isinstance(fields, list):
        return errors
    for index, field in enumerate(fields):
        if not isinstance(field, dict):
            continue
        path = field.get("path")
        if not isinstance(path, str):
            continue
        if path in seen:
            errors.append(
                {
                    "path": f"fields[{index}].path",
                    "rule": "duplicate_path",
                    "expected": "every field path occurs once",
                    "actual": path,
                }
            )
        seen.add(path)
        since = field.get("since_version")
        required_since = field.get("required_since")
        if isinstance(version, int) and isinstance(since, int) and since > version:
            errors.append(
                {
                    "path": f"fields[{index}].since_version",
                    "rule": "since_version_in_future",
                    "expected": f"<= template_version {version}",
                    "actual": since,
                }
            )
        if (
            isinstance(since, int)
            and isinstance(required_since, int)
            and required_since < since
        ):
            errors.append(
                {
                    "path": f"fields[{index}].required_since",
                    "rule": "required_before_introduced",
                    "expected": f">= since_version {since}",
                    "actual": required_since,
                }
            )

    references = document.get("references")
    if (
        key == SEMANTIC_TEMPLATE_KEY
        and isinstance(references, dict)
        and references.get("shared_structures_template") != ONTOLOGY_TEMPLATE_KEY
    ):
        errors.append(
            {
                "path": "references.shared_structures_template",
                "rule": "shared_template_reference",
                "expected": ONTOLOGY_TEMPLATE_KEY,
                "actual": references.get("shared_structures_template"),
            }
        )
    return errors


def _template_error(path: str, rule: str, expected: Any, actual: Any) -> dict[str, Any]:
    return {
        "path": path,
        "rule": rule,
        "expected": expected,
        "actual": actual,
    }


def _is_required(field: dict[str, Any], active_version: int) -> bool:
    required_since = field.get("required_since")
    return (
        field.get("status") == "active"
        and isinstance(required_since, int)
        and required_since <= active_version
    )


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def _field_tree(fields: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    root: dict[str, Any] = {}
    for field in fields:
        path = field.get("path")
        if not isinstance(path, str):
            continue
        parts = path.split(".")
        if len(parts) < 2 or parts[0] != kind:
            continue
        children = root
        for raw in parts[1:]:
            is_array = raw.endswith("[]")
            name = raw[:-2] if is_array else raw
            child = children.setdefault(
                name,
                {"field": None, "children": {}, "array_items": False},
            )
            child["array_items"] = child["array_items"] or is_array
            children = child["children"]
        child["field"] = field
    return root


def _validate_datetime(value: str) -> bool:
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _validate_value(
    value: Any,
    field: dict[str, Any],
    node: dict[str, Any],
    path: str,
    active_version: int,
    errors: list[dict[str, Any]],
) -> None:
    expected_type = field.get("type")
    if isinstance(expected_type, str) and expected_type in _VALID_TYPES:
        type_matches = _matches_type(value, expected_type)
    elif isinstance(expected_type, list):
        type_matches = any(_matches_type(value, item) for item in expected_type)
    else:
        type_matches = True
    if not type_matches:
        errors.append(
            _template_error(path, "type", expected_type, type(value).__name__)
        )
        return

    enum = field.get("enum")
    if isinstance(enum, list) and value not in enum:
        errors.append(_template_error(path, "enum", enum, value))

    if isinstance(value, str):
        min_length = field.get("min_length")
        if isinstance(min_length, int) and len(value) < min_length:
            errors.append(_template_error(path, "min_length", min_length, len(value)))
        max_length = field.get("max_length")
        if isinstance(max_length, int) and len(value) > max_length:
            errors.append(_template_error(path, "max_length", max_length, len(value)))
        if field.get("format") == "date-time" and not _validate_datetime(value):
            errors.append(_template_error(path, "format", "ISO 8601 date-time", value))

    if isinstance(value, list):
        item_type = field.get("item_type")
        if item_type in _VALID_TYPES:
            for index, item in enumerate(value):
                if not _matches_type(item, item_type):
                    errors.append(
                        _template_error(
                            f"{path}[{index}]",
                            "item_type",
                            item_type,
                            type(item).__name__,
                        )
                    )
        if node.get("children"):
            for index, item in enumerate(value):
                if not isinstance(item, dict):
                    errors.append(
                        _template_error(
                            f"{path}[{index}]", "type", "object", type(item).__name__
                        )
                    )
                    continue
                _validate_object(
                    item,
                    node["children"],
                    f"{path}[{index}]",
                    active_version,
                    errors,
                )

    if isinstance(value, dict) and node.get("children"):
        _validate_object(value, node["children"], path, active_version, errors)


def _validate_object(
    value: dict[str, Any],
    tree: dict[str, Any],
    path: str,
    active_version: int,
    errors: list[dict[str, Any]],
) -> None:
    for name, node in tree.items():
        field = node.get("field")
        if (
            field is not None
            and name != "*"
            and _is_required(field, active_version)
            and name not in value
        ):
            errors.append(
                _template_error(f"{path}.{name}", "required", field.get("type"), None)
            )

    for name, item in value.items():
        node = tree.get(name) or tree.get("*")
        item_path = f"{path}.{name}"
        if node is None:
            errors.append(
                _template_error(
                    item_path,
                    "unknown_field",
                    sorted(key for key in tree if key != "*"),
                    name,
                )
            )
            continue
        field = node.get("field")
        if field is not None:
            _validate_value(item, field, node, item_path, active_version, errors)
        elif node.get("children"):
            if isinstance(item, dict):
                _validate_object(
                    item, node["children"], item_path, active_version, errors
                )
            elif isinstance(item, list) and node.get("array_items"):
                for index, entry in enumerate(item):
                    if not isinstance(entry, dict):
                        errors.append(
                            _template_error(
                                f"{item_path}[{index}]",
                                "type",
                                "object",
                                type(entry).__name__,
                            )
                        )
                        continue
                    _validate_object(
                        entry,
                        node["children"],
                        f"{item_path}[{index}]",
                        active_version,
                        errors,
                    )
            else:
                errors.append(
                    _template_error(item_path, "type", "object", type(item).__name__)
                )


def validate_entry(
    entry: dict[str, Any],
    template: dict[str, Any],
    *,
    kind: str,
) -> list[dict[str, Any]]:
    """Validate one generated record against the active template version.

    ``entry`` is the generated record plus a top-level ``template_version``.
    ``kind`` is the template prefix: ``concept``, ``relation``, ``evidence``,
    ``metric`` or ``mapping``.  A version mismatch rejects the whole record and
    no other rules are evaluated, matching D1.3.
    """
    errors: list[dict[str, Any]] = []
    if not isinstance(entry, dict):
        return [_template_error("$", "type", "object", type(entry).__name__)]
    active_version = template.get("template_version")
    entry_version = entry.get("template_version")
    if entry_version is None:
        errors.append(
            _template_error(
                "template_version", "required", active_version, entry_version
            )
        )
        return errors
    if entry_version != active_version:
        errors.append(
            _template_error(
                "template_version", "version_mismatch", active_version, entry_version
            )
        )
        return errors

    fields = template.get("fields")
    if not isinstance(fields, list):
        return [_template_error("fields", "type", "array", type(fields).__name__)]
    tree = _field_tree(fields, kind)
    body = {
        key: value
        for key, value in entry.items()
        if key not in {"template_version", "kind"}
    }
    _validate_object(body, tree, kind, active_version, errors)
    return errors


def _field_index(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for field in document.get("fields") or []:
        if isinstance(field, dict) and isinstance(field.get("path"), str):
            index[field["path"]] = field
    return index


def template_diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    before_fields = _field_index(before)
    after_fields = _field_index(after)
    added = sorted(set(after_fields) - set(before_fields))
    removed = sorted(set(before_fields) - set(after_fields))
    changed = [
        {
            "path": path,
            "before": before_fields[path],
            "after": after_fields[path],
        }
        for path in sorted(set(before_fields) & set(after_fields))
        if before_fields[path] != after_fields[path]
    ]
    return {"added": added, "removed": removed, "changed": changed}


def _iso_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def prepare_template_update(
    key: str,
    fields: list[dict[str, Any]],
    current: dict[str, Any],
    *,
    actor_id: str,
) -> dict[str, Any]:
    """Return the next template document, assigning versions server-side."""
    current_version = current.get("template_version")
    if not isinstance(current_version, int) or current_version < 1:
        raise TemplateContractError(
            [
                _template_error(
                    "template_version",
                    "stored_template_invalid",
                    "positive integer",
                    current_version,
                )
            ]
        )
    next_version = current_version + 1
    current_fields = _field_index(current)
    prepared: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for index, raw in enumerate(fields):
        if not isinstance(raw, dict):
            errors.append(
                _template_error(
                    f"fields[{index}]", "type", "object", type(raw).__name__
                )
            )
            continue
        field = copy.deepcopy(raw)
        path = field.get("path")
        previous = current_fields.get(path) if isinstance(path, str) else None
        if previous is not None:
            since = field.get("since_version")
            if since is not None and since != previous.get("since_version"):
                errors.append(
                    _template_error(
                        f"fields[{index}].since_version",
                        "immutable_since_version",
                        previous.get("since_version"),
                        since,
                    )
                )
                continue
            field["since_version"] = previous.get("since_version")
            required_since = field.get("required_since", previous.get("required_since"))
            old_required = previous.get("required_since")
            if old_required is not None and required_since is None:
                errors.append(
                    _template_error(
                        f"fields[{index}].required_since",
                        "required_cannot_relax",
                        old_required,
                        required_since,
                    )
                )
                continue
            if old_required is None and isinstance(required_since, int):
                if required_since < next_version:
                    errors.append(
                        _template_error(
                            f"fields[{index}].required_since",
                            "new_required_since_version",
                            next_version,
                            required_since,
                        )
                    )
                    continue
            elif isinstance(required_since, int) and required_since < old_required:
                errors.append(
                    _template_error(
                        f"fields[{index}].required_since",
                        "required_cannot_relax",
                        old_required,
                        required_since,
                    )
                )
                continue
            field["required_since"] = required_since
            if (
                previous.get("status") == "deprecated"
                and field.get("status") == "active"
            ):
                errors.append(
                    _template_error(
                        f"fields[{index}].status",
                        "status_cannot_revive",
                        "deprecated",
                        field.get("status"),
                    )
                )
                continue
        else:
            since = field.get("since_version")
            if since is None:
                field["since_version"] = next_version
            elif since != next_version:
                errors.append(
                    _template_error(
                        f"fields[{index}].since_version",
                        "new_field_since_version",
                        next_version,
                        since,
                    )
                )
                continue
            required_since = field.get("required_since")
            if required_since is not None and (
                not isinstance(required_since, int) or required_since < next_version
            ):
                errors.append(
                    _template_error(
                        f"fields[{index}].required_since",
                        "new_required_since_version",
                        next_version,
                        required_since,
                    )
                )
                continue
        prepared.append(field)

    document: dict[str, Any] = {
        "template_version": next_version,
        "activated_at": _iso_now(),
        "activated_by": actor_id,
        "fields": prepared,
    }
    if key == SEMANTIC_TEMPLATE_KEY:
        references = copy.deepcopy(current.get("references") or {})
        references.setdefault("shared_structures_version", 1)
        references.setdefault("shared_structures_template", ONTOLOGY_TEMPLATE_KEY)
        document["references"] = references
    errors.extend(validate_template_document(key, document))
    if errors:
        raise TemplateContractError(errors)
    return document


def read_active_template(db, project_id: str, key: str) -> dict[str, Any] | None:
    """Read the active template; absent rows fall back to the built-in seed."""
    raw = project_context.read_project_setting_value(db, project_id, key)
    if raw is None:
        return copy.deepcopy(load_default_template(key))
    try:
        document = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if validate_template_document(key, document):
        return None
    return document


def load_active_template_for_write(db, project_id: str, key: str) -> dict[str, Any]:
    raw = project_context.read_project_setting_value(db, project_id, key)
    if raw is None:
        return copy.deepcopy(load_default_template(key))
    try:
        document = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise TemplateContractError(
            [
                _template_error(
                    "$", "stored_template_unreadable", "template document", str(exc)
                )
            ]
        ) from None
    errors = validate_template_document(key, document)
    if errors:
        raise TemplateContractError(errors)
    return document


def _direct_children(fields: list[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    children = []
    for field in fields:
        path = field.get("path")
        if not isinstance(path, str) or not path.startswith(prefix + "."):
            continue
        remaining = path[len(prefix) + 1 :]
        if "." in remaining or "[]" in remaining:
            continue
        children.append(field)
    return children


def legacy_schema_view(document: dict[str, Any]) -> dict[str, Any]:
    """Derive the shape the existing schema panel already renders."""
    fields = document.get("fields") or []
    version = document.get("template_version")
    definitions: dict[str, Any] = {}
    prefixes = {**ENTITY_TITLES, **NESTED_ENTITY_TITLES}
    for prefix, title in prefixes.items():
        children = _direct_children(fields, prefix)
        if not children:
            continue
        properties: dict[str, Any] = {}
        required: list[str] = []
        for field in children:
            name = field["path"].rsplit(".", 1)[-1]
            property_schema: dict[str, Any] = {"type": field.get("type")}
            if field.get("description"):
                property_schema["description"] = field["description"]
            if isinstance(field.get("enum"), list):
                property_schema["enum"] = field["enum"]
            properties[name] = property_schema
            if (
                isinstance(field.get("required_since"), int)
                and isinstance(version, int)
                and field["required_since"] <= version
                and field.get("status") == "active"
            ):
                required.append(name)
        definitions[title] = {"properties": properties, "required": required}
    return {"$defs": definitions}


def template_view(document: dict[str, Any]) -> dict[str, Any]:
    view = copy.deepcopy(document)
    view["schema"] = legacy_schema_view(document)
    return view
