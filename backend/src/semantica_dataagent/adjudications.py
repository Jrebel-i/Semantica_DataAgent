"""Fact decisions shared by builds, approvals and change impact runs."""

import json
from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, JsonValue
from sqlalchemy import case, func, select, true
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


def override_fact_ref(kind: str, key: str, entry: Mapping) -> str:
    """Resolve a declared override using the same identity as the build."""
    from .knowledge import reference
    from .semantic_overrides import override_metric_ref

    if kind == "metric":
        return bounded_ref(override_metric_ref(key))
    if kind in {"table", "field", "relationship"}:
        return reference(kind, entry)
    return bounded_ref(f"{kind}:{key}")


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
        valid_json = case((func.json_valid(payload), payload), else_="{}")
        decisions = func.json_each(valid_json, "$.adjudications").table_valued("value")
        rows = db.scalars(
            select(decisions.c.value)
            .select_from(model)
            .join(decisions, true())
            .where(
                model.project_id == project_id,
                func.json_extract(decisions.c.value, "$.fact_ref") == fact_ref,
            )
            .order_by(model.id.desc())
        )
        results.extend(Adjudication.model_validate_json(row) for row in rows)
    return results
