"""Read the active generation's ontology graph.

``total_nodes`` counts every table, field, concept and metric in the active
generation before kind, focus, mapped or limit filtering, plus source documents
when requested. The overview orders default nodes by their relationship degree,
then ref. Source documents attach to selected concepts as leaves, with up to
``limit`` additional documents within the 500-node response cap.
``hidden_edges`` counts edges with exactly one endpoint in the returned set, plus
source document edges omitted by caps. In mapped=only overview, concept-to-field
MAPS_TO edges whose field is absent are excluded. ``truncated`` is true when a cap
is hit or any edge is hidden.
"""

import json
from collections import defaultdict, deque
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.dialects.sqlite import insert

from . import knowledge, project_context, template_contract
from .api_time import UtcDatetime
from .auth import Requester, current_requester, current_user
from .db import ProjectSetting, Setting, sessions
from .project_api import project_permission_scope
from .project_audit import actor_name, record_project_audit
from .project_context import ProjectContext

router = APIRouter()


class GraphNode(BaseModel):
    ref: str
    kind: str
    name: str
    layer: str
    status: str


class GraphEdge(BaseModel):
    model_config = ConfigDict(extra="allow")

    kind: str
    source: str
    target: str


class OntologyGraphView(BaseModel):
    generation: str
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    truncated: bool
    total_nodes: int
    hidden_edges: int
    focus_found: bool


class TemplatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fields: list[dict[str, Any]]


class TemplateUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ontology_template: TemplatePayload | None = None
    semantic_template: TemplatePayload | None = None


class TemplateView(BaseModel):
    template_version: int
    activated_at: UtcDatetime | None = None
    activated_by: str | None = None
    fields: list[dict[str, Any]]
    references: dict[str, Any] | None = None
    schema_view: dict[str, Any] = Field(alias="schema")


class TemplatesView(BaseModel):
    ontology_template: TemplateView | None
    semantic_template: TemplateView | None


NODE_KINDS = ("table", "concept", "metric", "field")
DEFAULT_KINDS = frozenset(("concept", "metric"))
FIELD_LIMIT = 300
GRAPH_LIMIT = 500
DOCUMENTS_PER_CONCEPT = 10
# Concept declarations already persist their doc_ref as evidence during builds.
_SOURCE_DOCUMENTS = """
MATCH (c)-[:HAS_EVIDENCE]->(e:SDAEvidence {
    generation:$generation, status:'fresh'
})
MATCH (d:SDADocument {generation:$generation, ref:e.doc_ref})
"""
_KIND_LABELS = {
    "table": "SDATable",
    "concept": "SDAConcept",
    "metric": "SDAMetricDefinition",
}
_KIND_ORDER = {kind: index for index, kind in enumerate(NODE_KINDS)}
_EDGE_ORDER = {
    "has_field": 0,
    "maps_to": 1,
    "depends_on": 2,
    "lineage": 3,
    "join": 4,
}
_EDGE_KINDS = {
    "MAPS_TO": "maps_to",
    "HAS_METRIC": "depends_on",
    "DEPENDS_ON": "depends_on",
    "RELATES_TO": "join",
}


def _parse_kinds(raw: str | None) -> frozenset[str]:
    if raw is None:
        return DEFAULT_KINDS
    kinds = [item.strip() for item in raw.split(",") if item.strip()]
    if not kinds or any(kind not in NODE_KINDS for kind in kinds):
        raise HTTPException(
            status_code=422,
            detail="kinds must contain table, concept, metric or field",
        )
    return frozenset(kinds)


def _parse_expand(raw: str | None) -> frozenset[str]:
    if raw is None:
        return frozenset()
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def _node_kind(labels) -> str | None:
    labels = set(labels or ())
    if "SDATable" in labels:
        return "table"
    if "SDAField" in labels:
        return "field"
    if "SDAConcept" in labels:
        return "concept"
    if "SDAMetricDefinition" in labels:
        return "metric"
    return None


def _node_view(props: dict, kind: str) -> dict:
    return {
        "ref": props["ref"],
        "kind": kind,
        "name": props.get("name") or props["ref"],
        "layer": "L0a" if kind in {"table", "field"} else props.get("layer", "L1"),
        "status": props.get("status", "active"),
    }


def _table_key(props: dict) -> tuple[str, str, str]:
    return (
        props.get("catalog") or "",
        props.get("database") or "",
        props.get("name") or "",
    )


def _field_table_key(props: dict) -> tuple[str, str, str]:
    return (
        props.get("catalog") or "",
        props.get("database") or "",
        props.get("table") or "",
    )


def _load_node_counts(graph, params: dict) -> tuple[dict[str, int], int]:
    """Count all nodes; overview filtering affects only the returned set."""
    rows = knowledge.execute(
        graph,
        "MATCH (n:SDAEntity {generation:$generation}) "
        "WHERE n:SDATable OR n:SDAField OR n:SDAConcept "
        "OR n:SDAMetricDefinition "
        "RETURN labels(n) AS labels, count(*) AS count",
        params,
    )
    counts = {}
    for row in rows:
        kind = _node_kind(row["labels"])
        if kind is not None:
            counts[kind] = counts.get(kind, 0) + int(row["count"])
    return counts, sum(counts.values())


def _load_base_nodes(graph, params: dict) -> tuple[dict[str, dict], dict[str, dict]]:
    rows = knowledge.execute(
        graph,
        "MATCH (n:SDAEntity {generation:$generation}) "
        "WHERE n:SDATable OR n:SDAConcept OR n:SDAMetricDefinition "
        "RETURN labels(n) AS labels, properties(n) AS node",
        params,
    )
    nodes = {}
    props_by_ref = {}
    for row in rows:
        props = row["node"]
        kind = _node_kind(row["labels"])
        if kind is None:
            continue
        nodes[props["ref"]] = _node_view(props, kind)
        props_by_ref[props["ref"]] = props
    return nodes, props_by_ref


def _load_overview_nodes(
    graph,
    params: dict,
    kinds: frozenset[str],
    limit: int,
    mapped_only: bool = False,
    *,
    mapped_concepts_only: bool = False,
) -> tuple[dict[str, dict], dict[str, dict]]:
    labels = sorted(_KIND_LABELS[kind] for kind in kinds if kind in _KIND_LABELS)
    if not labels:
        return {}, {}
    table_filter = (
        "WHERE EXISTS { MATCH (:SDAConcept {generation:$generation})-[:MAPS_TO]->(n) } "
        "OR EXISTS { MATCH (n)-[:HAS_FIELD]->(f:SDAField {generation:$generation}) "
        "MATCH (:SDAConcept {generation:$generation})-[:MAPS_TO]->(f) } "
        if mapped_only
        else ""
    )
    table_branch = (
        "MATCH (n:SDATable {generation:$generation}) "
        + table_filter
        + "RETURN n UNION ALL "
        if "table" in kinds
        else ""
    )
    concept_filter = (
        "WHERE EXISTS { MATCH (n)-[:MAPS_TO]->"
        "(target:SDAEntity {generation:$generation}) "
        "WHERE target:SDATable OR target:SDAField } "
        if mapped_concepts_only
        else ""
    )
    rows = knowledge.execute(
        graph,
        "CALL () { "
        + table_branch
        + "MATCH (n:SDAConcept {generation:$generation}) "
        + concept_filter
        + "RETURN n "
        "UNION ALL MATCH (n:SDAMetricDefinition {generation:$generation}) RETURN n "
        "} "
        "OPTIONAL MATCH (n)-[r:MAPS_TO|HAS_METRIC|DEPENDS_ON|RELATES_TO]-"
        "(m:SDAEntity {generation:$generation}) "
        "WITH n, count(r) AS degree "
        "WHERE any(label IN labels(n) WHERE label IN $node_labels) "
        "RETURN labels(n) AS labels, properties(n) AS node, degree "
        "ORDER BY degree DESC, n.ref ASC LIMIT $limit",
        {**params, "node_labels": labels, "limit": limit},
    )
    nodes = {}
    props_by_ref = {}
    for row in rows:
        props = row["node"]
        kind = _node_kind(row["labels"])
        if kind is None:
            continue
        nodes[props["ref"]] = _node_view(props, kind)
        props_by_ref[props["ref"]] = props
    return nodes, props_by_ref


def _load_table_props(
    graph, params: dict, refs: frozenset[str] | None = None
) -> dict[str, dict]:
    query = "MATCH (n:SDATable {generation:$generation}) "
    parameters = params
    if refs is not None:
        if not refs:
            return {}
        query += "WHERE n.ref IN $refs "
        parameters = {**params, "refs": sorted(refs)}
    rows = knowledge.execute(
        graph,
        query + "RETURN properties(n) AS node",
        parameters,
    )
    return {row["node"]["ref"]: row["node"] for row in rows}


def _load_lineage_rows(graph, params: dict) -> list[dict]:
    return knowledge.execute(
        graph,
        "MATCH (a:SDAEntity:SDALineageTable {generation:$generation})"
        "-[r:DEPENDS_ON]->"
        "(b:SDAEntity:SDALineageTable {generation:$generation}) "
        "RETURN a.name AS source_name, b.name AS target_name, "
        "properties(r) AS properties",
        params,
    )


def _load_expanded_fields(
    graph,
    params: dict,
    table_props: dict[str, dict],
    expand: frozenset[str],
) -> tuple[dict[str, dict], dict[str, dict], bool]:
    keys = {_table_key(table_props[ref]): ref for ref in expand if ref in table_props}
    if not keys:
        return {}, {}, False
    rows = knowledge.execute(
        graph,
        "UNWIND $tables AS table "
        "MATCH (f:SDAField {generation:$generation, "
        "database:table.database, table:table.table}) "
        "WHERE coalesce(f.catalog, '') = table.catalog "
        "RETURN properties(f) AS node",
        {
            **params,
            "tables": [
                {"catalog": catalog, "database": database, "table": table}
                for catalog, database, table in sorted(keys)
            ],
        },
    )
    grouped = defaultdict(list)
    for row in rows:
        props = row["node"]
        grouped[_field_table_key(props)].append(props)
    nodes = {}
    props_by_ref = {}
    cap_hit = False
    for fields in grouped.values():
        fields.sort(key=lambda props: props["ref"])
        if len(fields) > FIELD_LIMIT:
            cap_hit = True
            fields = fields[:FIELD_LIMIT]
        for props in fields:
            nodes[props["ref"]] = _node_view(props, "field")
            props_by_ref[props["ref"]] = props
    return nodes, props_by_ref, cap_hit


def _edge_ref(kind: str, source: str, target: str, props: dict) -> str:
    existing = props.get("ref")
    if isinstance(existing, str) and existing:
        return existing
    return "edge:" + kind + ":" + quote(source, safe="") + ":" + quote(target, safe="")


def _add_edge(edges: dict, kind: str, source: str, target: str, props: dict) -> None:
    edge = {
        **props,
        "kind": kind,
        "source": source,
        "target": target,
    }
    edge["ref"] = _edge_ref(kind, source, target, props)
    key = (
        kind,
        source,
        target,
        edge["ref"],
        str(props.get("task_id") or ""),
        str(props.get("upstream") or ""),
        str(props.get("downstream") or ""),
    )
    edges.setdefault(key, edge)


def _load_edges(
    graph,
    params: dict,
    table_props: dict[str, dict],
    field_props: dict[str, dict],
    lineage_rows: list[dict] | None = None,
) -> list[dict]:
    edges = {}
    rows = knowledge.execute(
        graph,
        "MATCH (a:SDAEntity {generation:$generation})"
        "-[r:MAPS_TO|HAS_METRIC|DEPENDS_ON|RELATES_TO]->"
        "(b:SDAEntity {generation:$generation}) "
        "WHERE a.ref IS NOT NULL AND b.ref IS NOT NULL "
        "RETURN a.ref AS source, b.ref AS target, type(r) AS type, labels(b) AS target_labels, "
        "properties(r) AS properties",
        params,
    )
    for row in rows:
        kind = _EDGE_KINDS.get(row["type"])
        if kind is not None:
            _add_edge(
                edges,
                kind,
                row["source"],
                row["target"],
                {
                    **(row.get("properties") or {}),
                    "_target_field": "SDAField" in row.get("target_labels", []),
                },
            )

    if lineage_rows is None:
        lineage_rows = _load_lineage_rows(graph, params)
    name_refs = defaultdict(set)
    for ref, props in table_props.items():
        name = (props.get("database") or "") + "." + (props.get("name") or "")
        name_refs[name].add(ref)
        catalog = props.get("catalog") or ""
        if catalog:
            name_refs[catalog + "." + name].add(ref)

    def resolve(name: str) -> str | None:
        refs = name_refs.get(name) or ()
        return next(iter(refs)) if len(refs) == 1 else None

    for row in lineage_rows:
        source = resolve(row["source_name"])
        target = resolve(row["target_name"])
        if source and target:
            _add_edge(
                edges,
                "lineage",
                source,
                target,
                row.get("properties") or {},
            )

    table_refs = {_table_key(props): ref for ref, props in table_props.items()}
    for child_ref, props in field_props.items():
        parent_ref = table_refs.get(_field_table_key(props))
        if parent_ref is not None:
            _add_edge(edges, "has_field", parent_ref, child_ref, {})
    return sorted(
        edges.values(),
        key=lambda edge: (
            _EDGE_ORDER.get(edge["kind"], len(_EDGE_ORDER)),
            edge["kind"],
            edge["source"],
            edge["target"],
            edge["ref"],
        ),
    )


def _focus_nodes(nodes: dict[str, dict], edges: list[dict], focus: str, depth: int):
    adjacency = defaultdict(set)
    for edge in edges:
        source, target = edge["source"], edge["target"]
        if source in nodes and target in nodes:
            adjacency[source].add(target)
            adjacency[target].add(source)
    distances = {focus: 0}
    queue = deque([(focus, 0)])
    while queue:
        ref, distance = queue.popleft()
        if distance >= depth:
            continue
        for neighbor in sorted(adjacency[ref]):
            if neighbor not in distances:
                distances[neighbor] = distance + 1
                queue.append((neighbor, distance + 1))
    return distances


def _append_source_documents(graph, params, nodes, ordered_refs, document_budget):
    concepts = [ref for ref in ordered_refs if nodes[ref]["kind"] == "concept"]
    if not concepts:
        return [], 0
    rows = knowledge.execute(
        graph,
        """
        UNWIND $concepts AS ref
        MATCH (c:SDAConcept {generation:$generation, ref:ref})
        CALL (c) {
        """
        + _SOURCE_DOCUMENTS
        + """
            WITH DISTINCT d
            ORDER BY d.ref
            RETURN count(d) AS count,
                   collect(d{.ref, name:d.path})[..$per_concept] AS documents
        }
        RETURN ref AS source, count, documents
        ORDER BY source
        """,
        {**params, "concepts": concepts, "per_concept": DOCUMENTS_PER_CONCEPT},
    )
    edges = {}
    hidden = 0
    for row in rows:
        hidden += row["count"] - len(row["documents"])
        for document in row["documents"]:
            target = document["ref"]
            if target not in nodes:
                if document_budget == 0:
                    hidden += 1
                    continue
                document_budget -= 1
                nodes[target] = _node_view({**document, "layer": "L0b"}, "document")
                ordered_refs.append(target)
            _add_edge(edges, "derived_from", row["source"], target, {})
    return list(edges.values()), hidden


@router.get("/api/v1/ontology-graph", response_model=OntologyGraphView)
def ontology_graph(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
    focus: str | None = None,
    depth: Annotated[int, Query(ge=1, le=3)] = 1,
    kinds: str | None = None,
    expand: str | None = None,
    limit: Annotated[int, Query(ge=1, le=GRAPH_LIMIT)] = 200,
    mapped: str | None = None,
    include_documents: bool = False,
    include_tables: bool = False,
):
    requested_kinds = _parse_kinds(kinds)
    if include_tables and kinds is None:
        requested_kinds = requested_kinds | {"table"}
    if not include_tables and kinds is not None:
        requested_kinds = requested_kinds - {"table"}
    expanded_refs = _parse_expand(expand) if include_tables else frozenset()
    values = (
        knowledge.settings()
        if scope.project_id == project_context.DEFAULT_PROJECT_ID
        else knowledge.settings(scope.project_id)
    )
    generation = project_context.from_values(values).generation
    result = {
        "generation": generation,
        "nodes": [],
        "edges": [],
        "truncated": False,
        "total_nodes": 0,
        "hidden_edges": 0,
        "focus_found": focus is None,
    }
    if not generation:
        return result

    graph = knowledge.read_graph(values)
    params = {"generation": generation}
    counts, total_nodes = _load_node_counts(graph, params)
    if focus is None:
        overview_kinds = requested_kinds.intersection(_KIND_LABELS)
        node_truncated = sum(counts.get(kind, 0) for kind in overview_kinds) > limit
        mapped_only = mapped == "only"
        nodes, props_by_ref = _load_overview_nodes(
            graph,
            params,
            overview_kinds,
            limit + 1 if mapped_only else limit,
            mapped_only,
            mapped_concepts_only=mapped_only and not include_tables,
        )
        if mapped_only:
            node_truncated = len(nodes) > limit
            nodes = dict(list(nodes.items())[:limit])
        table_props = _load_table_props(graph, params, expanded_refs)
        field_nodes, field_props, field_cap_hit = _load_expanded_fields(
            graph, params, table_props, expanded_refs
        )
        nodes.update(field_nodes)
        lineage_rows = _load_lineage_rows(graph, params)
        if lineage_rows:
            table_props = _load_table_props(graph, params)
        all_edges = _load_edges(graph, params, table_props, field_props, lineage_rows)
        ordered_refs = list(nodes)
    else:
        nodes, props_by_ref = _load_base_nodes(graph, params)
        table_props = {
            ref: props
            for ref, props in props_by_ref.items()
            if nodes[ref]["kind"] == "table"
        }
        field_nodes, field_props, field_cap_hit = _load_expanded_fields(
            graph, params, table_props, expanded_refs
        )
        nodes.update(field_nodes)
        all_edges = _load_edges(graph, params, table_props, field_props)

        if focus not in nodes:
            result.update(total_nodes=total_nodes, focus_found=False)
            return result

        distances = _focus_nodes(nodes, all_edges, focus, depth)
        base_selected = {
            ref
            for ref in distances
            if nodes[ref]["kind"] in requested_kinds
            or (not include_tables and ref == focus and nodes[ref]["kind"] == "table")
        }
        candidates = sorted(
            base_selected,
            key=lambda ref: (
                distances[ref],
                _KIND_ORDER[nodes[ref]["kind"]],
                ref,
            ),
        )
        node_truncated = len(candidates) > limit
        ordered_refs = candidates[:limit]
        ordered_refs.extend(ref for ref in field_nodes if ref in distances)
        result["focus_found"] = True

    document_edges = []
    hidden_documents = 0
    if include_documents:
        document_count = knowledge.execute(
            graph,
            "MATCH (c:SDAConcept {generation:$generation}) "
            + _SOURCE_DOCUMENTS
            + "RETURN count(DISTINCT d) AS count",
            params,
        )
        total_nodes += document_count[0]["count"]
        if len(ordered_refs) > GRAPH_LIMIT:
            ordered_refs = ordered_refs[:GRAPH_LIMIT]
            node_truncated = True
        document_edges, hidden_documents = _append_source_documents(
            graph,
            params,
            nodes,
            ordered_refs,
            min(limit, GRAPH_LIMIT - len(ordered_refs)),
        )

    selected = set(ordered_refs)
    returned_edges = [
        edge
        for edge in all_edges
        if edge["source"] in selected and edge["target"] in selected
    ]
    hidden_edges = hidden_documents + sum(
        1
        for edge in all_edges
        if (edge["source"] in selected) != (edge["target"] in selected)
        and not (
            focus is None
            and mapped == "only"
            and edge["kind"] == "maps_to"
            and edge.get("_target_field")
            and edge["target"] not in selected
        )
    )
    for edge in returned_edges:
        edge.pop("_target_field", None)
    result.update(
        nodes=[nodes[ref] for ref in ordered_refs],
        edges=[*returned_edges, *document_edges],
        truncated=node_truncated or field_cap_hit or hidden_edges > 0,
        total_nodes=total_nodes,
        hidden_edges=hidden_edges,
    )
    return result


def _template_views(db, project_id):
    result = {}
    for key in template_contract.TEMPLATE_KEYS:
        document = template_contract.read_active_template(db, project_id, key)
        result[key] = template_contract.template_view(document) if document else None
    return result


@router.get(
    "/api/v1/settings/ontology-schema",
    response_model=TemplatesView,
    response_model_exclude_unset=True,
)
def ontology_schema(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_scope("project.settings", allow_frozen=True)),
    ],
):
    with sessions()() as db:
        return _template_views(db, scope.project_id)


def _write_template_if_unchanged(db, project_id, key, previous, document):
    identity = {"key": key}
    if project_id == project_context.DEFAULT_PROJECT_ID:
        table = Setting.__table__
    else:
        table = ProjectSetting.__table__
        identity["project_id"] = project_id
    value = json.dumps(document, ensure_ascii=False)
    if previous is None:
        statement = (
            insert(table).values(**identity, value=value).on_conflict_do_nothing()
        )
    else:
        statement = (
            table.update()
            .where(
                *(table.c[column] == expected for column, expected in identity.items()),
                table.c.value == previous,
            )
            .values(value=value)
        )
    if db.execute(statement).rowcount != 1:
        raise HTTPException(status_code=409, detail="Template changed concurrently")


@router.put(
    "/api/v1/settings/ontology-schema",
    response_model=TemplatesView,
    response_model_exclude_unset=True,
)
def update_ontology_schema(
    body: TemplateUpdate,
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("project.settings"))
    ],
    requester: Annotated[Requester, Depends(current_requester)],
):
    updates = {}
    for key in template_contract.TEMPLATE_KEYS:
        payload = getattr(body, key)
        if payload is not None:
            updates[key] = payload.fields
    if not updates:
        raise HTTPException(status_code=422, detail="No template provided")
    with sessions().begin() as db:
        previous = {
            key: project_context.read_project_setting_value(db, scope.project_id, key)
            for key in updates
        }
        prepared: dict[str, dict[str, Any]] = {}
        try:
            current = {
                key: template_contract.load_active_template_for_write(key, raw)
                for key, raw in previous.items()
            }
            for key, fields in updates.items():
                prepared[key] = template_contract.prepare_template_update(
                    key,
                    fields,
                    current[key],
                    actor_id=requester.id,
                )
            if template_contract.SEMANTIC_TEMPLATE_KEY in prepared:
                ontology = prepared.get(template_contract.ONTOLOGY_TEMPLATE_KEY)
                if ontology is None:
                    ontology = template_contract.read_active_template(
                        db,
                        scope.project_id,
                        template_contract.ONTOLOGY_TEMPLATE_KEY,
                    )
                if ontology is not None:
                    semantic = prepared[template_contract.SEMANTIC_TEMPLATE_KEY]
                    semantic.setdefault("references", {})[
                        "shared_structures_version"
                    ] = ontology["template_version"]
                    errors = template_contract.validate_template_document(
                        template_contract.SEMANTIC_TEMPLATE_KEY, semantic
                    )
                    if errors:
                        raise template_contract.TemplateContractError(errors)
        except template_contract.TemplateContractError as exc:
            raise HTTPException(status_code=422, detail=exc.errors) from None

        actor = actor_name(db, requester)
        for key, document in prepared.items():
            spec = template_contract.TEMPLATE_SPECS[key]
            diff = template_contract.template_diff(current[key], document)
            _write_template_if_unchanged(
                db, scope.project_id, key, previous[key], document
            )
            record_project_audit(
                db,
                project_id=scope.project_id,
                actor_id=requester.id,
                actor_name=actor,
                action=spec.audit_action,
                detail={
                    "before_version": current[key]["template_version"],
                    "after_version": document["template_version"],
                    "diff": diff,
                    "before": current[key],
                    "after": document,
                },
            )
        db.expire_all()
        return _template_views(db, scope.project_id)
