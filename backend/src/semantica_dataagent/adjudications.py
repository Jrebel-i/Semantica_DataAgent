"""Fact decisions shared by builds, approvals and change impact runs."""

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, JsonValue
from sqlalchemy import func, select, true
from sqlalchemy.orm import Session

from .db import (
    Build,
    ChangeImpactRun,
    CorrectionProposal,
    KnowledgeGeneration,
    generation_pointer,
)
from .provenance import AttributeProvenance
from .refs import bounded_ref

if TYPE_CHECKING:
    from .semantic_overrides import _SchemaIndex


class Candidate(BaseModel):
    id: str
    value: JsonValue = None
    provenance: AttributeProvenance | None = None


class Adjudication(BaseModel):
    fact_ref: str
    attribute: str
    candidates: list[Candidate]
    winners: list[str]
    rejected_reasons: dict[str, str]
    build_id: int | None
    stage: Literal["build", "approval", "tier3"]


OVERRIDE_SELECTORS = {
    "table": frozenset({"catalog", "database", "name"}),
    "field": frozenset({"catalog", "database", "table", "name"}),
    "relationship": frozenset(
        {
            "name",
            "from_catalog",
            "from_database",
            "from_table",
            "to_catalog",
            "to_database",
            "to_table",
        }
    ),
}
_OVERRIDE_REVIEW = frozenset(
    {
        "origin",
        "verified_by_human",
        "dtb_baseline_hash",
        "dtb_override_hash",
    }
)


def override_attributes(kind: str, entry: Mapping) -> list[str]:
    return sorted(
        entry.keys() - OVERRIDE_SELECTORS.get(kind, frozenset()) - _OVERRIDE_REVIEW
    )


def override_fact_refs(
    kind: str, key: str, entry: Mapping, schema: "_SchemaIndex"
) -> list[str]:
    """Resolve legacy selectors to the same qualified references used by the build."""
    from .knowledge import reference
    from .semantic_overrides import override_metric_ref

    if kind == "metric":
        return [bounded_ref(override_metric_ref(key))]
    if kind in {"table", "field"}:
        table = entry["name"] if kind == "table" else entry["table"]
        matches = schema.match_table(entry.get("catalog"), entry["database"], table)
        if matches:
            return sorted(
                {
                    reference(kind, {**entry, "catalog": catalog})
                    for catalog, _, _ in matches
                }
            )
        return [reference(kind, entry)]
    if kind == "relationship":
        resolved = dict(entry)
        for end in ("from", "to"):
            matches = schema.match_table(
                entry.get(f"{end}_catalog"),
                entry[f"{end}_database"],
                entry[f"{end}_table"],
            )
            if matches:
                resolved[f"{end}_catalog"] = matches[0][0]
        return [reference(kind, resolved)]
    return [bounded_ref(f"{kind}:{key}")]


def current_build(
    db: Session, project_id: str, generation: str | None = None
) -> Build | None:
    from .project_context import generation_access_error, successful_generation_build

    if generation is None:
        pointer = generation_pointer(db, project_id)
        if pointer is None:
            return None
        generation = pointer.generation
    row = db.get(KnowledgeGeneration, generation)
    if row is None or generation_access_error(row, project_id):
        return None
    return successful_generation_build(db, row)


def read_adjudications(
    db: Session, project_id: str, generation: str, fact_ref: str
) -> list[Adjudication]:
    """Read the published build decision and project-scoped review history."""
    build = current_build(db, project_id, generation)
    results = []
    if build is not None and build.document_changes:
        snapshot = json.loads(build.document_changes)
        results.extend(
            Adjudication.model_validate(item)
            for item in snapshot.get("adjudications", ())
            if item["fact_ref"] == fact_ref
        )
    for model, payload in (
        (CorrectionProposal, CorrectionProposal.gate_report),
        (ChangeImpactRun, ChangeImpactRun.analysis_result),
    ):
        decisions = func.json_each(payload, "$.adjudications").table_valued(
            "key", "value"
        )
        rows = db.scalars(
            select(decisions.c.value)
            .select_from(model)
            .join(decisions, true())
            .where(
                model.project_id == project_id,
                func.json_extract(decisions.c.value, "$.fact_ref") == fact_ref,
            )
            .order_by(model.created_at.desc(), model.id.desc(), decisions.c.key)
        )
        results.extend(Adjudication.model_validate_json(row) for row in rows)
    return results
