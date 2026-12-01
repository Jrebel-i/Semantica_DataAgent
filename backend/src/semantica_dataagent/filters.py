"""Runtime inclusion and exclusion rules for canonical records."""

import fnmatch
import json

from .db import Setting, sessions
from .refs import bounded_ref

DEFAULT_FILTERS = {
    "database_include": [],
    "database_exclude": ["tmp", "test"],
    "task_include": [],
    "task_exclude": [],
}


def get_filters():
    with sessions()() as db:
        row = db.get(Setting, "ingestion_filters")
        return json.loads(row.value) if row else DEFAULT_FILTERS.copy()


def filter_records(records, rules):
    kept, filtered_targets = filter_source_records(records, rules)
    kept, _ = filter_ontology(kept, filtered_targets)
    return kept, len(records) - len(kept)


def filter_source_records(records, rules):
    """Apply source rules and retain the physical refs excluded by database rules."""
    from .knowledge import reference

    def allowed(value, include, exclude):
        return (
            not include
            or any(fnmatch.fnmatchcase(value, pattern) for pattern in include)
        ) and not any(fnmatch.fnmatchcase(value, pattern) for pattern in exclude)

    kept = []
    filtered_targets = set()
    for record in records:
        data = record.data
        ok = True
        if "database" in data:
            ok = allowed(
                data["database"], rules["database_include"], rules["database_exclude"]
            )
        if record.kind == "relationship":
            ok = ok and (
                allowed(
                    data["from_database"],
                    rules["database_include"],
                    rules["database_exclude"],
                )
                and allowed(
                    data["to_database"],
                    rules["database_include"],
                    rules["database_exclude"],
                )
            )
        if record.kind == "task":
            ok = ok and allowed(
                data["name"], rules["task_include"], rules["task_exclude"]
            )
        if ok:
            kept.append(record)
        elif record.kind in {"table", "field"}:
            filtered_targets.add(reference(record.kind, data))

    return kept, filtered_targets


def filter_ontology(records, filtered_targets):
    """Remove concepts and metrics whose effective mappings were filtered."""
    if not filtered_targets:
        return records, 0

    # A missing target alone is not evidence that a database filter removed it.
    filtered_concepts = {
        record.data["ref"]
        for record in records
        if record.kind == "concept"
        and (maps_to := record.data.get("maps_to"))
        and all(bounded_ref(mapping["ref"]) in filtered_targets for mapping in maps_to)
    }
    if not filtered_concepts:
        return records, 0

    kept = [
        record
        for record in records
        if not (
            (record.kind == "concept" and record.data["ref"] in filtered_concepts)
            or (
                record.kind == "metric_definition"
                and record.data.get("concept_ref") in filtered_concepts
            )
        )
    ]
    return kept, len(records) - len(kept)
