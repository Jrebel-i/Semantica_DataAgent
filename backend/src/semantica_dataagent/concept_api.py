"""Read-only ontology endpoints for warehouse projects."""

import json
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from . import knowledge, project_context
from .auth import Requester, current_requester, current_user
from .canonical import _load_schema_and_validator
from .db import EntityHealthStatus, sessions
from .project_api import project_scope, require_project_permission
from .project_context import ProjectContext
from .refs import bounded_ref
from .semantic_overrides import StructureProvenance

router = APIRouter()

ConceptSourceFilter = Literal["overrides", "ossie"]
ConceptStatus = Literal["active", "stale", "pending_analysis"]


class MetricProvenance(StructureProvenance):
    dtb_baseline_hash: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


def _provenance(node: dict) -> dict:
    return {
        key: node.get(key)
        for key in ("class", "origin", "verified_by_human", "dtb_baseline_hash")
    }


class ConceptIdentity(StructureProvenance):
    ref: str
    name: str
    synonyms: list[str] = Field(default_factory=list)
    source: Literal["overrides", "ossie", "discovery"] | None


class ConceptSummary(ConceptIdentity):
    maps_to_count: int
    metric_count: int
    mapping_state: Literal["mapped", "unmapped", "dangling"]


class ConceptList(BaseModel):
    items: list[ConceptSummary]
    total: int


class ConceptMapping(BaseModel):
    ref: str
    name: str
    description: str | None = None
    condition: str | None = None
    is_primary: bool = False


class EvidenceDeclaration(BaseModel):
    owner_kind: Literal["concept", "metric_definition"]
    owner_ref: str
    attribute: str
    doc_ref: str
    category: str
    project_id: str
    generation: str
    section_ref: str | None = None
    section_path: list[str] | None = None
    line_start: int | None = None
    line_end: int | None = None
    anchor_sha256: str | None = None
    status: Literal["fresh", "drifted", "missing"]
    evidence_token: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ConceptMetric(MetricProvenance):
    ref: str
    name: str
    expression: str
    dialect: str
    grain: str | dict[str, Any] | None = None
    evidence: list[EvidenceDeclaration] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )


class MetricDetail(MetricProvenance):
    origin: str | None = None
    ref: str
    name: str
    description: str | None = None
    concept_ref: str | None = None
    expression: str | None = None
    dialect: str | None = None
    grain: str | dict[str, Any] | None = None
    aggregation: str | None = None
    result_alias: str | None = None
    currency: str | None = None
    unit: str | None = None
    datatype: str | None = None
    desired_direction: str | None = None
    supported_dimensions: list[str] = Field(default_factory=list)
    unsupported_dimensions: list[dict[str, Any]] | None = None
    source_tables: list[dict[str, Any]] | None = None
    filter_conditions: list[dict[str, Any]] | None = None
    time_semantics: dict[str, Any] | None = None
    canonical_sql: dict[str, Any] | None = None
    pitfall_notes: list[str] = Field(default_factory=list)
    generation_status: str | None = None
    generation_note: str | None = None
    certification: dict[str, Any] | None = None
    provenance: dict[str, Any] | None = None
    review_status: str | None = None
    dependencies: dict[str, Any] | None = None
    table_refs: list[str] = Field(default_factory=list)
    fields: list[str] = Field(default_factory=list)
    evidence: list[EvidenceDeclaration] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )


def _metric_grain(metric: dict[str, Any]) -> str | dict[str, Any] | None:
    stored_json = metric.get("grain_json")
    if isinstance(stored_json, str):
        try:
            grain = json.loads(stored_json)
        except json.JSONDecodeError:
            return metric.get("grain")
        _, validator = _load_schema_and_validator("metric_definition")
        if validator.evolve(schema={"$ref": "#/$defs/GrainObject"}).is_valid(grain):
            return grain
    return metric.get("grain")


def _metric_dependencies(metric: dict[str, Any]) -> dict[str, Any] | None:
    stored_json = metric.get("dependencies_json")
    if not isinstance(stored_json, str):
        return None
    try:
        dependencies = json.loads(stored_json)
    except json.JSONDecodeError as exc:
        raise ValueError("Invalid metric dependencies") from exc
    if not isinstance(dependencies, dict):
        raise TypeError("Invalid metric dependencies")
    return dependencies


class ConceptDocument(BaseModel):
    ref: str
    name: str


class ConceptDetail(ConceptIdentity):
    description: str | None = None
    maps_to: list[ConceptMapping]
    mapping_state: Literal["mapped", "unmapped", "dangling"]
    dangling_targets: list[str]
    metrics: list[ConceptMetric]
    documents: list[ConceptDocument]
    evidence: list[EvidenceDeclaration] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )


def _warehouse_scope(
    requester: Annotated[Requester, Depends(current_requester)],
    project: Annotated[str | None, Query()] = None,
    project_id: Annotated[str | None, Query()] = None,
) -> ProjectContext:
    if project is not None and project_id is not None and project != project_id:
        raise HTTPException(status_code=422, detail="请只提供一种项目选择")
    scope = project_scope(requester, project if project is not None else project_id)
    require_project_permission(scope, requester, "knowledge.read")
    return scope


_FILTERED_CONCEPTS = """
MATCH (c:SDAConcept {generation: $generation})
WHERE ($source IS NULL OR c.source = $source)
  AND ($name IS NULL OR toLower(c.name) CONTAINS $name
       OR any(synonym IN coalesce(c.synonyms, []) WHERE toLower(synonym) CONTAINS $name))
"""

_LIST_CONCEPTS = (
    _FILTERED_CONCEPTS
    + """
WITH c ORDER BY c.name, c.ref SKIP $offset LIMIT $limit
OPTIONAL MATCH (c)-[:MAPS_TO]->(target {generation: $generation})
WHERE target:SDAField OR target:SDATable
WITH c, count(DISTINCT target) AS maps_to_count, collect(DISTINCT target.ref) AS target_refs
OPTIONAL MATCH (c)-[:HAS_METRIC]->(metric:SDAMetricDefinition {generation: $generation})
RETURN c.ref AS ref, c.name AS name, coalesce(c.synonyms, []) AS synonyms,
       c.source AS source, c.class AS class, c.origin AS origin,
       c.verified_by_human AS verified_by_human, c.mapping_refs AS mapping_refs,
       target_refs, maps_to_count, count(DISTINCT metric) AS metric_count
ORDER BY name, ref
"""
)

_CONCEPT_DETAIL = """
MATCH (c:SDAConcept {generation: $generation, ref: $ref})
OPTIONAL MATCH (c)-[edge:MAPS_TO]->(target {generation: $generation})
WHERE target:SDAField OR target:SDATable
WITH c, collect(CASE WHEN target IS NOT NULL THEN {
    target: target {.ref, .catalog, .database, .table, .name},
    edge: properties(edge)
} END) AS mappings
OPTIONAL MATCH (c)-[:HAS_METRIC]->(metric:SDAMetricDefinition {generation: $generation})
WITH c, mappings, collect(metric {.ref, .name, .expression, .dialect, .grain, .grain_json,
    .class, .origin, .verified_by_human, .dtb_baseline_hash,
    evidence: [(metric)-[:HAS_EVIDENCE]->(e:SDAEvidence {generation: $generation}) | properties(e)]
}) AS metrics
OPTIONAL MATCH (c)-[:REFERENCED_BY]->(doc:SDADocument {generation: $generation})
RETURN c {.ref, .name, .description, .synonyms, .source, .class, .origin, .verified_by_human, .mapping_refs,
    evidence: [(c)-[:HAS_EVIDENCE]->(e:SDAEvidence {generation: $generation}) | properties(e)]
} AS concept, mappings, metrics,
       collect(DISTINCT doc {.ref, name: coalesce(doc.path, doc.ref)}) AS documents
"""

_METRIC_DETAIL = """
MATCH (metric:SDAMetricDefinition {generation: $generation, ref: $ref})
OPTIONAL MATCH (metric)-[:MAPS_TO]->(target {generation: $generation})
WHERE target:SDAField OR target:SDATable
WITH metric, collect(DISTINCT target.ref) AS mappings
RETURN properties(metric) + {evidence: [(metric)-[:HAS_EVIDENCE]->(e:SDAEvidence {generation: $generation}) | properties(e)]} AS metric, mappings
"""


@router.get("/api/v1/concepts", response_model=ConceptList)
def list_concepts(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[ProjectContext, Depends(_warehouse_scope)],
    source: ConceptSourceFilter | None = None,
    name: str | None = None,
    status: ConceptStatus | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ConceptList:
    store = knowledge.read_graph(scope.values)
    params = {
        "generation": scope.generation,
        "source": source,
        "name": name.lower() if name is not None else None,
    }
    offset = (page - 1) * page_size
    if status is None:
        counts = knowledge.execute(
            store, _FILTERED_CONCEPTS + "RETURN count(c) AS total", params
        )
        total = counts[0]["total"] if counts else 0
        rows = (
            knowledge.execute(
                store, _LIST_CONCEPTS, {**params, "offset": offset, "limit": page_size}
            )
            if offset < total
            else []
        )
    else:
        candidates = knowledge.execute(
            store, _LIST_CONCEPTS, {**params, "offset": 0, "limit": 1_000_000}
        )
        statuses = _concept_health_statuses(scope.project_id, candidates)
        filtered = [
            row for row in candidates if statuses.get(row["ref"], "active") == status
        ]
        total = len(filtered)
        rows = filtered[offset : offset + page_size]
    return ConceptList(
        items=[
            ConceptSummary.model_validate(
                {
                    **row,
                    "mapping_state": _mapping_state(
                        row.get("mapping_refs"),
                        row.get("target_refs"),
                        row["maps_to_count"],
                    )[0],
                }
            )
            for row in rows
        ],
        total=total,
    )


def _mapping_state(declared, targets, count):
    if declared is None:
        return ("mapped" if count else "unmapped"), []
    found = set(targets or ())
    dangling = sorted({ref for ref in declared if bounded_ref(ref) not in found})
    return ("dangling" if dangling else "mapped" if declared else "unmapped"), dangling


def _concept_health_statuses(
    project_id: str, rows: list[dict[str, Any]]
) -> dict[str, str]:
    refs = [row["ref"] for row in rows if isinstance(row.get("ref"), str)]
    if not refs:
        return {}
    with sessions()() as db:
        stored = (
            db.query(EntityHealthStatus.entity_ref, EntityHealthStatus.status)
            .filter(
                EntityHealthStatus.project_id == project_id,
                EntityHealthStatus.entity_ref.in_(refs),
            )
            .all()
        )
    return {ref: row_status for ref, row_status in stored}


def _mapping(row: dict) -> ConceptMapping:
    target, edge = row["target"], row["edge"]
    name = ".".join(
        part
        for key in ("catalog", "database", "table", "name")
        if (part := target.get(key))
    )
    return ConceptMapping(ref=target["ref"], name=name, **edge)


def _evidence(
    owner: dict,
    scope: ProjectContext,
    subject: str | None,
) -> list[EvidenceDeclaration]:
    rows = sorted(
        (EvidenceDeclaration.model_validate(row) for row in owner.get("evidence", ())),
        key=lambda row: (row.attribute, row.doc_ref, row.section_ref or ""),
    )
    if subject and scope.uses_structured_evidence(row.category for row in rows):
        for row in rows:
            if row.status == "fresh" and row.section_ref:
                row.evidence_token = project_context.evidence_token(
                    scope, subject, row.doc_ref, row.section_ref
                )
    return rows


def get_concept_detail(
    scope: ProjectContext,
    ref: str,
    *,
    subject: str | None = None,
) -> ConceptDetail:
    store = knowledge.read_graph(scope.values)
    rows = knowledge.execute(
        store, _CONCEPT_DETAIL, {"generation": scope.generation, "ref": ref}
    )
    if not rows:
        raise LookupError("Concept not found")
    row = rows[0]
    concept = row["concept"]
    metrics = [
        ConceptMetric(
            **_provenance(metric),
            ref=metric["ref"],
            name=metric["ref"] if metric.get("name") is None else metric["name"],
            expression=metric["expression"],
            dialect=metric["dialect"],
            grain=_metric_grain(metric),
            evidence=_evidence(metric, scope, subject),
        )
        for metric in row["metrics"]
    ]
    evidence = _evidence(concept, scope, subject)
    mapping_state, dangling_targets = _mapping_state(
        concept.get("mapping_refs"),
        [mapping["target"]["ref"] for mapping in row["mappings"]],
        len(row["mappings"]),
    )
    documents = (
        []
        if scope.uses_structured_evidence(row.category for row in evidence)
        else sorted(
            (ConceptDocument.model_validate(doc) for doc in row["documents"]),
            key=lambda doc: (doc.name, doc.ref),
        )
    )
    return ConceptDetail(
        **_provenance(concept),
        ref=concept["ref"],
        name=concept["name"],
        description=concept.get("description"),
        synonyms=concept.get("synonyms") or [],
        source=concept.get("source"),
        evidence=evidence,
        mapping_state=mapping_state,
        dangling_targets=dangling_targets,
        maps_to=sorted(
            (_mapping(mapping) for mapping in row["mappings"]),
            key=lambda mapping: (not mapping.is_primary, mapping.ref),
        ),
        metrics=sorted(metrics, key=lambda metric: (metric.name, metric.ref)),
        documents=documents,
    )


@router.get("/api/v1/concepts/{ref}", response_model=ConceptDetail)
def concept_detail(
    requester: Annotated[Requester, Depends(current_requester)],
    scope: Annotated[ProjectContext, Depends(_warehouse_scope)],
    ref: str,
) -> ConceptDetail:
    try:
        return get_concept_detail(
            scope, ref, subject=project_context.evidence_subject(requester)
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def get_metric_detail(
    scope: ProjectContext,
    ref: str,
    *,
    subject: str | None = None,
) -> MetricDetail:
    store = knowledge.read_graph(scope.values)
    rows = knowledge.execute(
        store, _METRIC_DETAIL, {"generation": scope.generation, "ref": ref}
    )
    if not rows:
        raise LookupError("Metric not found")
    metric = rows[0]["metric"]
    try:
        dependencies = _metric_dependencies(metric)
    except (ValueError, TypeError):
        dependencies = None
    stored_table_refs = metric.get("table_refs")
    table_refs = (
        dependencies.get("table_refs")
        if dependencies is not None
        else stored_table_refs
    )
    if not table_refs:
        table_refs = stored_table_refs
    field_refs = dependencies.get("field_refs", {}) if dependencies else {}
    fields = {
        field_ref
        for owner in field_refs.values()
        if isinstance(owner, (list, tuple, set, frozenset))
        for field_ref in owner
        if isinstance(field_ref, str)
    }
    mapped = rows[0].get("mappings", [])
    fields.update(
        ref for ref in mapped if isinstance(ref, str) and ref.startswith("field:")
    )
    mapped_tables = {
        ref for ref in mapped if isinstance(ref, str) and ref.startswith("table:")
    }
    json_fields = {
        key: _metric_json(metric.get(key), kind)
        for key, kind in (
            ("source_tables", list),
            ("unsupported_dimensions", list),
            ("filter_conditions", list),
            ("time_semantics", dict),
            ("canonical_sql", dict),
            ("certification", dict),
            ("provenance", dict),
        )
    }
    return MetricDetail(
        **_provenance(metric),
        **json_fields,
        **{
            key: metric.get(key)
            for key in (
                "aggregation",
                "result_alias",
                "currency",
                "unit",
                "datatype",
                "desired_direction",
                "generation_status",
                "generation_note",
                "review_status",
            )
        },
        supported_dimensions=metric.get("supported_dimensions") or [],
        pitfall_notes=metric.get("pitfall_notes") or [],
        ref=metric["ref"],
        name=metric["ref"] if metric.get("name") is None else metric["name"],
        description=metric.get("description"),
        concept_ref=metric.get("concept_ref"),
        expression=metric.get("expression"),
        dialect=metric.get("dialect"),
        grain=_metric_grain(metric),
        dependencies=dependencies,
        table_refs=sorted(
            mapped_tables
            | (
                {ref for ref in table_refs if isinstance(ref, str)}
                if isinstance(table_refs, (list, tuple, set, frozenset))
                else set()
            )
        ),
        fields=sorted(fields),
        evidence=_evidence(metric, scope, subject),
    )


def _metric_json(value: Any, expected: type) -> Any:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return None
    return value if isinstance(value, expected) else None


@router.get("/api/v1/metrics/{ref}", response_model=MetricDetail)
def metric_detail(
    requester: Annotated[Requester, Depends(current_requester)],
    scope: Annotated[ProjectContext, Depends(_warehouse_scope)],
    ref: str,
) -> MetricDetail:
    try:
        return get_metric_detail(
            scope, ref, subject=project_context.evidence_subject(requester)
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
class MetricSummary(BaseModel):
    ref: str
    name: str
    concept_ref: str | None = None
    dialect: str
    expression: str
    mapping_state: Literal["mapped", "unmapped", "dangling"]


class MetricList(BaseModel):
    items: list[MetricSummary]
    total: int


class OverrideSummary(BaseModel):
    section: str
    target: str
    source: str
    status: str


class OverrideList(BaseModel):
    items: list[OverrideSummary]
    total: int


@router.get("/api/v1/metrics", response_model=MetricList)
def list_metrics(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[ProjectContext, Depends(_warehouse_scope)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[int | None, Query(ge=1)] = None,
) -> MetricList:
    page = cursor if cursor is not None else page
    store = knowledge.read_graph(scope.values)
    params = {"generation": scope.generation}
    counts = knowledge.execute(
        store,
        "MATCH (m:SDAMetricDefinition {generation: $generation}) RETURN count(m) AS total",
        params,
    )
    total = counts[0]["total"] if counts else 0
    rows = (
        knowledge.execute(
            store,
            """
MATCH (m:SDAMetricDefinition {generation: $generation})
WITH m ORDER BY m.name, m.ref SKIP $offset LIMIT $limit
OPTIONAL MATCH (c:SDAConcept {generation: $generation})-[:HAS_METRIC]->(m)
OPTIONAL MATCH (c)-[:MAPS_TO]->(target {generation: $generation})
WHERE target:SDAField OR target:SDATable
RETURN m.ref AS ref, coalesce(m.name, m.ref) AS name, m.concept_ref AS concept_ref,
       m.dialect AS dialect, m.expression AS expression, c.mapping_refs AS mapping_refs,
       collect(DISTINCT target.ref) AS target_refs, count(DISTINCT target) AS maps_to_count
ORDER BY name, ref
""",
            {**params, "offset": (page - 1) * page_size, "limit": page_size},
        )
        if (page - 1) * page_size < total
        else []
    )
    return MetricList(
        items=[
            MetricSummary.model_validate(
                {
                    **row,
                    "mapping_state": _mapping_state(
                        row.get("mapping_refs"),
                        row.get("target_refs"),
                        row.get("maps_to_count", 0),
                    )[0],
                }
            )
            for row in rows
        ],
        total=total,
    )


@router.get("/api/v1/overrides", response_model=OverrideList)
def list_overrides(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[ProjectContext, Depends(_warehouse_scope)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[int | None, Query(ge=1)] = None,
) -> OverrideList:
    from . import semantic_overrides

    page = cursor if cursor is not None else page
    root = semantic_overrides._resolve_project_source_dir(scope.project_id)
    from .db import Build

    with sessions()() as db:
        build = (
            db.query(Build)
            .filter_by(
                project_id=scope.project_id,
                generation=scope.generation,
                status="succeeded",
            )
            .order_by(Build.id.desc())
            .first()
        )
        commit = build.source_commit if build else None
        stale = (
            {
                (item["kind"], item["key"])
                for item in json.loads(build.stale_overrides or "[]")
            }
            if build
            else set()
        )
    document = (
        semantic_overrides.read_model_overrides_at(root, commit)
        if root and commit
        else {}
    )
    rows = [
        OverrideSummary(
            section=section,
            target=key,
            source=str(semantic_overrides.override_entry_path(section, key)),
            status="applied",
        )
        for section, kind in (("concepts", "concept"), ("metrics", "metric"))
        for key in sorted(document.get(section, {}))
        if (kind, key) not in stale
    ]
    offset = (page - 1) * page_size
    return OverrideList(items=rows[offset : offset + page_size], total=len(rows))
