"""Task SQL and lineage access for MCP and table details."""

from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from . import knowledge, project_context
from .auth import current_user
from .project_api import project_permission_scope
from .project_context import ProjectContext

router = APIRouter()


def get_lineage(
    table: str,
    direction: Literal["up", "down"] = "up",
    depth: int = 1,
    column: str | None = None,
    project_id: str | None = None,
) -> list[dict]:
    """Find table lineage, or field lineage when column is provided.

    Table is database.table; column is its field name. Direction is up or
    down and depth is the number of dependency hops (1–3).
    """
    if not table or direction not in ("up", "down") or not 1 <= depth <= 3:
        raise ValueError("Invalid table, direction or depth")
    values = (
        knowledge.settings()
        if project_id in (None, project_context.DEFAULT_PROJECT_ID)
        else knowledge.settings(project_id)
    )
    project = project_context.from_values(values)
    if column is not None:
        if not column:
            raise ValueError("Invalid column")
        pattern = (
            "(start)<-[:FIELD_DEPENDS_ON*1..%d]-(other)"
            if direction == "up"
            else "(start)-[:FIELD_DEPENDS_ON*1..%d]->(other)"
        )
        rows = knowledge.execute(
            knowledge.read_graph(values),
            "MATCH (start:SDAField {generation:$generation, name:$column}) "
            "WHERE start.database + '.' + start.table = $table "
            + "MATCH p="
            + (pattern % depth)
            + " UNWIND relationships(p) AS edge "
            + "OPTIONAL MATCH (task:SDATask {generation:$generation, name:edge.task_id}) "
            + "RETURN DISTINCT properties(edge) AS edge, task.type AS task_type",
            {
                "generation": project.generation,
                "table": table,
                "column": column,
            },
        )
        return [
            {
                **row["edge"],
                "task_type": row.get("task_type", row["edge"].get("task_type")),
            }
            for row in rows
        ]
    pattern = (
        "(start)<-[:DEPENDS_ON*1..%d]-(other)"
        if direction == "up"
        else "(start)-[:DEPENDS_ON*1..%d]->(other)"
    )
    rows = knowledge.execute(
        knowledge.read_graph(values),
        "MATCH (start:SDALineageTable {generation:$generation, name:$table}) MATCH p="
        + (pattern % depth)
        + " UNWIND relationships(p) AS edge RETURN DISTINCT properties(edge) AS edge",
        {"generation": project.generation, "table": table},
    )
    return [
        {
            **r["edge"],
            "ref": "lineage:"
            + quote(r["edge"]["task_id"], safe="")
            + ":"
            + quote(r["edge"]["upstream"], safe="")
            + ":"
            + quote(r["edge"]["downstream"], safe=""),
        }
        for r in rows
    ]


def read_task_sql(task_id: str, project_id: str | None = None) -> dict:
    values = (
        knowledge.settings()
        if project_id in (None, project_context.DEFAULT_PROJECT_ID)
        else knowledge.settings(project_id)
    )
    project = project_context.from_values(values)
    rows = knowledge.execute(
        knowledge.read_graph(values),
        "MATCH (t:SDATask {generation:$generation, name:$name}) RETURN properties(t) AS task",
        {"generation": project.generation, "name": task_id},
    )
    if not rows:
        raise ValueError("Task not found")
    return rows[0]["task"]


class EdgeView(BaseModel):
    upstream: str
    downstream: str
    evidence: str
    parse_status: str
    task_id: str
    ref: str


class TaskView(BaseModel):
    name: str
    ref: str


class TableLineageView(BaseModel):
    upstream: list[EdgeView]
    downstream: list[EdgeView]
    tasks: list[TaskView]


@router.get("/api/v1/table-lineage", response_model=TableLineageView)
def table_lineage(
    table: str,
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
):
    values = (
        knowledge.settings()
        if scope.project_id == project_context.DEFAULT_PROJECT_ID
        else knowledge.settings(scope.project_id)
    )
    project = project_context.from_values(values)
    rows = knowledge.execute(
        knowledge.read_graph(values),
        "MATCH (t:SDATask {generation:$generation})-[:PRODUCES]->(:SDALineageTable {generation:$generation, name:$table}) RETURN t.name AS name, t.ref AS ref",
        {"generation": project.generation, "table": table},
    )
    return {
        "upstream": get_lineage(table, "up", project_id=scope.project_id),
        "downstream": get_lineage(table, "down", project_id=scope.project_id),
        "tasks": rows,
    }


@router.get("/api/v1/column-lineage")
def column_lineage(
    table: Annotated[str, Query(min_length=1)],
    column: Annotated[str, Query(min_length=1)],
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
    depth: Annotated[int, Query(ge=1, le=3)] = 1,
):
    return {
        "upstream": get_lineage(table, "up", depth, column, scope.project_id),
        "downstream": get_lineage(table, "down", depth, column, scope.project_id),
    }
