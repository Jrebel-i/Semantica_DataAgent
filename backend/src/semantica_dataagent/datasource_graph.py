"""Read-only physical hierarchy for the current project generation."""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from . import knowledge, project_context
from .auth import current_user
from .project_api import project_permission_scope
from .project_context import ProjectContext
from .pull_instances import list_pull_instances

router = APIRouter()
TABLE_LIMIT = 2000


class PhysicalTable(BaseModel):
    name: str
    ref: str
    database: str
    catalog: str | None = None
    field_count: int


class PhysicalDatabase(BaseModel):
    name: str
    tables: list[PhysicalTable]


class PhysicalInstance(BaseModel):
    id: str | None
    display_name: str
    plugin_id: str | None
    enabled: bool
    catalog_prefix: str | None
    last_table_count: int | None
    databases: list[PhysicalDatabase]


class DatasourceGraph(BaseModel):
    instances: list[PhysicalInstance]
    total_tables: int
    truncated: bool


def instance_for_table(row: dict) -> str | None:
    # Preserve source order: the first matching path owns a multi-source table.
    paths = row.get("source_files") or []
    if row.get("source_file") and row["source_file"] not in paths:
        paths = [*paths, row["source_file"]]
    for path in paths:
        parts = path.split("/")
        if len(parts) >= 3 and parts[0] in {"ossie", "pulls"} and parts[1]:
            return parts[1]
    return None


def build_graph(rows, instances, total: int) -> DatasourceGraph:
    groups = {}
    for instance in instances:
        groups[instance.id] = PhysicalInstance(
            id=instance.id, display_name=instance.display_name,
            plugin_id=instance.plugin_id, enabled=instance.enabled,
            catalog_prefix=instance.catalog_prefix, last_table_count=instance.last_table_count,
            databases=[],
        )
    for row in rows[:TABLE_LIMIT]:
        owner = instance_for_table(row)
        if owner not in groups:
            groups[owner] = PhysicalInstance(
                id=owner, display_name=owner or "未归属", plugin_id=None,
                enabled=False, catalog_prefix=None, last_table_count=None, databases=[],
            )
        group = groups[owner]
        database = next((db for db in group.databases if db.name == row["database"]), None)
        if database is None:
            database = PhysicalDatabase(name=row["database"], tables=[])
            group.databases.append(database)
        database.tables.append(PhysicalTable.model_validate(row))
    return DatasourceGraph(instances=list(groups.values()), total_tables=total, truncated=total > TABLE_LIMIT)


@router.get("/api/v1/datasource-graph", response_model=DatasourceGraph)
def datasource_graph(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[ProjectContext, Depends(project_permission_scope("knowledge.read"))],
):
    instances = list_pull_instances(scope.project_id, scope)
    values = knowledge.settings() if scope.project_id == project_context.DEFAULT_PROJECT_ID else knowledge.settings(scope.project_id)
    generation = project_context.from_values(values).generation
    if not generation:
        return build_graph([], instances, 0)
    graph = knowledge.read_graph(values)
    params = {"generation": generation}
    total = knowledge.execute(graph, "MATCH (t:SDATable {generation:$generation}) RETURN count(t) AS total", params)[0]["total"]
    rows = knowledge.execute(graph, "MATCH (t:SDATable {generation:$generation}) WITH t ORDER BY coalesce(t.catalog, ''), t.database, t.name, t.ref LIMIT 2000 OPTIONAL MATCH (t)-[:HAS_FIELD]->(f:SDAField {generation:$generation}) RETURN properties(t) AS table, count(f) AS field_count", params)
    return build_graph([{**row["table"], "field_count": row["field_count"]} for row in rows], instances, total)
