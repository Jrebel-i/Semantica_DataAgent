"""Read the active generation's ontology graph.

``total_nodes`` counts every table, field, concept and metric in the active
generation before kind, focus or limit filtering. ``hidden_edges`` counts
edges with exactly one endpoint in the returned node set. ``truncated`` is
true when the filtered node set exceeds ``limit``, an expanded table exceeds
the 300-field cap, or any edge is hidden.
"""

from collections import defaultdict, deque
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query

from . import knowledge, project_context
from .auth import current_user
from .project_api import project_permission_scope
from .project_context import ProjectContext

router = APIRouter()

NODE_KINDS = ("table", "concept", "metric", "field")
DEFAULT_KINDS = frozenset(("table", "concept", "metric"))
FIELD_LIMIT = 300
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
) -> list[dict]:
    edges = {}
    rows = knowledge.execute(
        graph,
        "MATCH (a:SDAEntity {generation:$generation})"
        "-[r:MAPS_TO|HAS_METRIC|DEPENDS_ON|RELATES_TO]->"
        "(b:SDAEntity {generation:$generation}) "
        "WHERE a.ref IS NOT NULL AND b.ref IS NOT NULL "
        "RETURN a.ref AS source, b.ref AS target, type(r) AS type, "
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
                row.get("properties") or {},
            )

    lineage_rows = knowledge.execute(
        graph,
        "MATCH (a:SDAEntity:SDALineageTable {generation:$generation})"
        "-[r:DEPENDS_ON]->"
        "(b:SDAEntity:SDALineageTable {generation:$generation}) "
        "RETURN a.name AS source_name, b.name AS target_name, "
        "properties(r) AS properties",
        params,
    )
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


@router.get("/api/v1/ontology-graph")
def ontology_graph(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
    focus: str | None = None,
    depth: Annotated[int, Query(ge=1, le=3)] = 1,
    kinds: str | None = None,
    expand: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
):
    requested_kinds = _parse_kinds(kinds)
    expanded_refs = _parse_expand(expand)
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
    _, total_nodes = _load_node_counts(graph, params)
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

    if focus is not None and focus not in nodes:
        result.update(total_nodes=total_nodes, focus_found=False)
        return result

    distances = None
    selected = set(nodes)
    if focus is not None:
        distances = _focus_nodes(nodes, all_edges, focus, depth)
        selected &= distances.keys()
        result["focus_found"] = True
    selected = {
        ref
        for ref in selected
        if nodes[ref]["kind"] in requested_kinds or ref in field_nodes
    }

    def sort_key(ref: str):
        distance = distances[ref] if distances is not None else 0
        node = nodes[ref]
        return (distance, _KIND_ORDER[node["kind"]], ref)

    candidates = sorted(selected, key=sort_key)
    node_truncated = len(candidates) > limit
    selected = set(candidates[:limit])
    returned_edges = [
        edge
        for edge in all_edges
        if edge["source"] in selected and edge["target"] in selected
    ]
    hidden_edges = sum(
        1
        for edge in all_edges
        if (edge["source"] in selected) != (edge["target"] in selected)
    )
    result.update(
        nodes=[nodes[ref] for ref in sorted(selected, key=sort_key)],
        edges=returned_edges,
        truncated=node_truncated or field_cap_hit or hidden_edges > 0,
        total_nodes=total_nodes,
        hidden_edges=hidden_edges,
    )
    return result
