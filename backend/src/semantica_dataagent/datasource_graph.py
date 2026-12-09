"""Read-only physical hierarchy for the current project generation."""

from itertools import chain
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

# Share metadata and ref prefixes across rows to keep the Bolt payload small.
# Preserve full refs for tables whose name is not a literal suffix of the ref.
_TABLE_ROWS_QUERY = """
CALL () {
    MATCH (t:SDATable {generation:$generation})
    WITH t ORDER BY coalesce(t.catalog, ''), t.database, t.name, t.ref
    LIMIT $limit
    WITH t, CASE WHEN t.ref ENDS WITH t.name
                 THEN left(t.ref, size(t.ref) - size(t.name))
            END AS ref_prefix
    WITH t.catalog AS catalog, t.database AS database,
         t.source_file AS source_file, t.source_files AS source_files, ref_prefix,
         collect([t.name, CASE WHEN ref_prefix IS NULL THEN t.ref END, COUNT {
             (t)-[:HAS_FIELD]->(:SDAField {generation:$generation})
         }]) AS tables
    RETURN collect({
        catalog: catalog, database: database,
        source_file: source_file, source_files: source_files,
        ref_prefix: ref_prefix, tables: tables
    }) AS groups
}
RETURN groups, COUNT { MATCH (:SDATable {generation:$generation}) } AS total
"""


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
    for path in chain(row.get("source_files") or (), (row.get("source_file"),)):
        if not path:
            continue
        parts = path.split("/", 2)
        if len(parts) >= 3 and parts[0] in {"ossie", "pulls"} and parts[1]:
            return parts[1]
    return None


def build_graph(rows, instances, total: int) -> DatasourceGraph:
    groups = {}
    databases = {}
    for instance in instances:
        groups[instance.id] = PhysicalInstance(
            id=instance.id,
            display_name=instance.display_name,
            plugin_id=instance.plugin_id,
            enabled=instance.enabled,
            catalog_prefix=instance.catalog_prefix,
            last_table_count=instance.last_table_count,
            databases=[],
        )
    for row in rows[:TABLE_LIMIT]:
        owner = instance_for_table(row)
        if owner not in groups:
            groups[owner] = PhysicalInstance(
                id=owner,
                display_name=owner or "未归属",
                plugin_id=None,
                enabled=False,
                catalog_prefix=None,
                last_table_count=None,
                databases=[],
            )
        group = groups[owner]
        key = (owner, row["database"])
        database = databases.get(key)
        if database is None:
            database = PhysicalDatabase(name=row["database"], tables=[])
            databases[key] = database
            group.databases.append(database)
        database.tables.append(PhysicalTable.model_validate(row))
    return DatasourceGraph(
        instances=list(groups.values()),
        total_tables=total,
        truncated=total > TABLE_LIMIT,
    )


def _graph_from_query(records, instances) -> DatasourceGraph:
    if not records:
        return build_graph([], instances, 0)
    result = records[0]
    rows = [
        {
            "catalog": group["catalog"],
            "database": group["database"],
            "source_file": group["source_file"],
            "source_files": group["source_files"],
            "name": name,
            "ref": ref if ref is not None else group["ref_prefix"] + name,
            "field_count": field_count,
        }
        for group in result["groups"]
        for name, ref, field_count in group["tables"]
    ]
    return build_graph(rows, instances, result["total"])


@router.get("/api/v1/datasource-graph", response_model=DatasourceGraph)
def datasource_graph(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
):
    instances = list_pull_instances(scope.project_id, scope)
    values = (
        knowledge.settings()
        if scope.project_id == project_context.DEFAULT_PROJECT_ID
        else knowledge.settings(scope.project_id)
    )
    generation = project_context.from_values(values).generation
    if not generation:
        return build_graph([], instances, 0)
    graph = knowledge.read_graph(values)
    records = knowledge.execute(
        graph, _TABLE_ROWS_QUERY, {"generation": generation, "limit": TABLE_LIMIT}
    )
    return _graph_from_query(records, instances)
