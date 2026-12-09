"""Read the active generation's ontology graph."""

from collections import deque
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from . import knowledge, project_context
from .auth import current_user
from .project_api import project_permission_scope
from .project_context import ProjectContext

router = APIRouter()


@router.get("/api/v1/ontology-graph")
def ontology_graph(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
    focus: str | None = None,
    depth: Annotated[int, Query(ge=1, le=3)] = 1,
):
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
    }
    if not generation:
        return result
    graph = knowledge.read_graph(values)
    params = {"generation": generation}
    rows = knowledge.execute(
        graph,
        "MATCH (n:SDAEntity {generation:$generation}) "
        "WHERE n:SDATable OR n:SDAConcept OR n:SDAMetricDefinition "
        "RETURN labels(n) AS labels, properties(n) AS node",
        params,
    )
    nodes = {}
    for row in rows:
        props = row["node"]
        labels = row["labels"]
        kind = (
            "table"
            if "SDATable" in labels
            else "concept"
            if "SDAConcept" in labels
            else "metric"
        )
        nodes[props["ref"]] = {
            "ref": props["ref"],
            "kind": kind,
            "name": props.get("name") or props["ref"],
            "layer": "L0a" if kind == "table" else props.get("layer", "L1"),
            "status": props.get("status", "active"),
        }
    rows = knowledge.execute(
        graph,
        "MATCH (a:SDAEntity {generation:$generation})-[r:MAPS_TO|HAS_METRIC|RELATES_TO]->(b:SDAEntity {generation:$generation}) "
        "RETURN a.ref AS source, b.ref AS target, type(r) AS type, properties(r) AS properties",
        params,
    )
    kinds = {"MAPS_TO": "maps_to", "HAS_METRIC": "depends_on", "RELATES_TO": "join"}
    edges = []
    for row in rows:
        if row["source"] in nodes and row["target"] in nodes:
            edge = {
                **row["properties"],
                "kind": kinds[row["type"]],
                "source": row["source"],
                "target": row["target"],
            }
            edges.append(edge)
    if focus is not None:
        selected = {focus} & nodes.keys()
        queue = deque((ref, 0) for ref in selected)
        adjacency = {ref: set() for ref in nodes}
        for edge in edges:
            adjacency[edge["source"]].add(edge["target"])
            adjacency[edge["target"]].add(edge["source"])
        while queue:
            ref, distance = queue.popleft()
            if distance < depth:
                for neighbor in adjacency[ref] - selected:
                    selected.add(neighbor)
                    queue.append((neighbor, distance + 1))
        nodes = {ref: node for ref, node in nodes.items() if ref in selected}
        edges = [
            edge
            for edge in edges
            if edge["source"] in selected and edge["target"] in selected
        ]
    result.update(nodes=list(nodes.values()), edges=edges, total_nodes=len(nodes))
    return result
