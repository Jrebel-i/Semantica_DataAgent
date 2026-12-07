"""Append task nodes and table-level lineage for the current build."""

from dataclasses import replace
from urllib.parse import quote

import sqlglot
from sqlglot import exp

from .plugins import parse_task
from .provenance import graph_fact_metadata
from .refs import bounded_ref
from .stage_contract import StageResult, delete_batches

# Synthetic catalog inserted only into sqlglot's in-memory schema so mixed
# qualified and unqualified table names resolve at the same depth. It never
# names a storage key; test_project_context_guard allowlists this exact value.
_UNQUALIFIED_CATALOG_PREFIX = "__sda_unqualified__"


def vector_texts(records) -> list[str]:
    """Return embedding texts for all task records."""
    return [
        r.data["name"] + " " + r.data.get("description", "")
        for r in records
        if r.kind == "task"
    ]


def rank_task_hits(hits):
    """Demote output-less tasks while preserving relevance within each group."""
    return sorted(hits, key=lambda item: not item.get("has_output", False))


def resolve_task(task, declared, parsed):
    declared = set(declared)
    derived = (
        set(parsed.edges)
        if parsed.edges is not None
        else {(read, write) for read in parsed.reads for write in parsed.writes}
    )
    return parsed, [
        (
            up,
            down,
            "both"
            if (up, down) in declared and (up, down) in derived
            else "declared"
            if (up, down) in declared
            else "parsed",
        )
        for up, down in sorted(declared | derived)
    ]


def _provenance(record, build_id):
    return {
        **graph_fact_metadata(record.data),
        "source_file": record.source_file,
        "source_key": record.source_key or record.source_file,
        "source_files": list(record.source_files),
        "build_id": build_id,
    }


def _edge_provenance(task, declarations, build_id):
    files = {task.source_file, *task.source_files}
    for declaration in declarations:
        files.add(declaration.source_file)
        files.update(declaration.source_files)
    return {
        "source_file": task.source_file,
        "source_key": task.source_key or task.source_file,
        "source_files": sorted(files),
        "build_id": build_id,
        **(graph_fact_metadata(declarations[0].data) if len(declarations) == 1 else {}),
    }


def _table_resolver(records):
    qualified, unqualified = {}, {}
    for record in records:
        if record.kind != "table":
            continue
        data = record.data
        key = (data.get("catalog") or "", data["database"], data["name"])
        catalog, database, name = key
        unqualified.setdefault(f"{database}.{name}", set()).add(key)
        if catalog:
            qualified.setdefault(f"{catalog}.{database}.{name}", set()).add(key)
    warnings = set()

    def resolve(name, *, warn=True):
        choices = qualified.get(name) or unqualified.get(name) or set()
        if len(choices) == 1:
            return next(iter(choices))
        defaults = [key for key in choices if not key[0]]
        if len(defaults) == 1:
            return defaults[0]
        if choices and warn:
            candidates = sorted(
                ".".join(part for part in key if part) for key in choices
            )
            warnings.add(
                f"WARNING: Ambiguous lineage table {name}: {', '.join(candidates)}"
            )
        return None

    return resolve, warnings


def _location(key):
    return {"catalog": key[0], "database": key[1], "name": key[2]}


def _physical_edge_rows(rows, resolve, upstream="upstream", downstream="downstream"):
    result = []
    for row in rows:
        a, b = resolve(row[upstream]), resolve(row[downstream])
        if a and b:
            result.append(
                {"source": _location(a), "target": _location(b), "properties": row}
            )
    return result


def _write_physical(storage, generation, rows, edges, resolve, *, relink=False):
    for direction, relationship in (("reads", "READS"), ("writes", "PRODUCES")):
        locations = []
        for row in rows:
            for name in row[direction]:
                key = resolve(name)
                if key:
                    locations.append({"ref": row["ref"], **_location(key)})
        storage.execute(
            f"""UNWIND $rows AS row MATCH (task:SDATask {{generation:$generation, ref:row.ref}})
            MATCH (table:SDATable {{generation:$generation, database:row.database, name:row.name}})
            WHERE coalesce(table.catalog, '') = row.catalog
            MERGE (task)-[:{relationship}]->(table)""",
            {"rows": locations, "generation": generation},
        )
    verb = "MERGE" if relink else "CREATE"
    identity = (
        " {task_id: row.properties.task_id, upstream: row.properties.upstream, downstream: row.properties.downstream}"
        if relink
        else ""
    )
    setting = "ON CREATE SET" if relink else "SET"
    storage.execute(
        f"""UNWIND $rows AS row
        MATCH (a:SDATable {{generation:$generation, database:row.source.database, name:row.source.name}})
        WHERE coalesce(a.catalog, '') = row.source.catalog
        MATCH (b:SDATable {{generation:$generation, database:row.target.database, name:row.target.name}})
        WHERE coalesce(b.catalog, '') = row.target.catalog
        {verb} (a)-[r:DEPENDS_ON{identity}]->(b) {setting} r = row.properties""",
        {"rows": _physical_edge_rows(edges, resolve), "generation": generation},
    )


class _ParserSchema(dict):
    """Present a uniform nesting depth to sqlglot while retaining lookup names."""

    def items(self):
        items = list(super().items())
        if not any(name.count(".") == 2 for name, _ in items):
            return items
        prefix = _UNQUALIFIED_CATALOG_PREFIX
        while any(name.startswith(prefix + ".") for name, _ in items):
            prefix += "_"
        return [
            (f"{prefix}.{name}" if name.count(".") == 1 else name, fields)
            for name, fields in items
        ]


def _parse_with_schema(task, preliminary, schema):
    """Disambiguate mixed qualified SQL names for sqlglot's schema lookup."""
    if preliminary.status != "success":
        return preliminary
    names = set(preliminary.reads) | set(preliminary.writes)
    task_schema = {name: columns for name, columns in schema.items() if name in names}
    qualified_suffixes = {
        name.split(".", 1)[1] for name in task_schema if name.count(".") == 2
    }
    if task.data.get("type") not in {
        "sql",
        "hive",
        "spark",
        "doris",
    } or not qualified_suffixes.intersection(
        name for name in task_schema if name.count(".") == 1
    ):
        return parse_task(task, schema=_ParserSchema(task_schema))
    dialect = task.data.get("dialect", task.data.get("type", "hive"))
    if dialect == "sql":
        dialect = "hive"
    prefix = _UNQUALIFIED_CATALOG_PREFIX
    while any(name.startswith(prefix + ".") for name in task_schema):
        prefix += "_"
    mapping = {name: f"{prefix}.{name}" for name in task_schema if name.count(".") == 1}
    try:
        statements = sqlglot.parse(
            task.data["sql"], read=dialect, error_level=sqlglot.ErrorLevel.RAISE
        )
        for statement in statements:
            if statement is None:
                continue
            for table in statement.find_all(exp.Table):
                name = ".".join(
                    part for part in (table.catalog, table.db, table.name) if part
                )
                if name in mapping:
                    table.set("catalog", exp.to_identifier(prefix))
            for column in statement.find_all(exp.Column):
                name = ".".join(
                    part for part in (column.catalog, column.db, column.table) if part
                )
                if name in mapping:
                    column.set("catalog", exp.to_identifier(prefix))
        normalized_sql = "; ".join(
            statement.sql(dialect=dialect)
            for statement in statements
            if statement is not None
        )
    except (sqlglot.errors.SqlglotError, ValueError) as exc:
        return replace(
            preliminary, column_edges=[], column_status="failed", column_reason=str(exc)
        )
    normalized = replace(task, data={**task.data, "sql": normalized_sql})
    normalized_schema = {
        mapping.get(name, name): fields for name, fields in task_schema.items()
    }
    parsed = parse_task(normalized, schema=normalized_schema)
    reverse = {value: key for key, value in mapping.items()}
    columns = [
        (reverse.get(up, up), source, reverse.get(down, down), target)
        for up, source, down, target in (parsed.column_edges or [])
    ]
    return replace(
        preliminary,
        column_edges=columns,
        column_status=parsed.column_status,
        column_reason=parsed.column_reason,
    )


def write(records, generation, storage):
    all_records = storage.all_records if storage.all_records is not None else records
    all_tasks = [r for r in all_records if r.kind == "task"]
    all_declarations = [r for r in all_records if r.kind == "lineage"]
    resolve, warnings = _table_resolver(all_records)
    schema = {}
    for record in all_records:
        if record.kind == "field":
            field = record.data
            catalog = field.get("catalog") or ""
            db, table = field["database"], field["table"]
            key = (catalog, db, table)
            names = [f"{db}.{table}"]
            if catalog:
                names.append(f"{catalog}.{db}.{table}")
            for name in names:
                if resolve(name, warn=False) == key:
                    schema.setdefault(name, []).append(field["name"])
    parsed_tasks = {}
    for task in all_tasks:
        preliminary = parse_task(task, schema={})
        parsed_tasks[task.data["name"]] = _parse_with_schema(task, preliminary, schema)
    rebuild_all = (
        not storage.is_incremental
        or any(record.kind == "lineage" for record in records)
        or bool(getattr(storage, "_touched_lineage", False))
    )
    if rebuild_all:
        tasks = all_tasks
        delete_batches(
            storage.execute,
            "MATCH (t:SDATask {generation:$generation})",
            "t",
            {"generation": generation},
            detach=True,
        )
        delete_batches(
            storage.execute,
            "MATCH (:SDALineageTable {generation:$generation})-[r:DEPENDS_ON]->(:SDALineageTable {generation:$generation})",
            "r",
            {"generation": generation},
            detach=False,
        )
        delete_batches(
            storage.execute,
            "MATCH (:SDATable {generation:$generation})-[r:DEPENDS_ON]->(:SDATable {generation:$generation})",
            "r",
            {"generation": generation},
            detach=False,
        )
    else:
        tasks = [r for r in records if r.kind == "task"]
        names = [r.data["name"] for r in tasks]
        delete_batches(
            storage.execute,
            "MATCH (:SDALineageTable {generation:$generation})-[r:DEPENDS_ON]->(:SDALineageTable {generation:$generation}) WHERE r.task_id IN $names",
            "r",
            {"generation": generation, "names": names},
            detach=False,
        )
        delete_batches(
            storage.execute,
            "MATCH (:SDATable {generation:$generation})-[r:DEPENDS_ON]->(:SDATable {generation:$generation}) WHERE r.task_id IN $names",
            "r",
            {"generation": generation, "names": names},
            detach=False,
        )
    names = [r.data["name"] for r in tasks]
    if len(names) != len(set(names)):
        seen_tasks: dict[str, str] = {}
        for task_rec in tasks:
            tname = task_rec.data["name"]
            prov = task_rec.source_file or "<unknown>"
            if tname in seen_tasks:
                raise ValueError(
                    f"Duplicate task name {tname!r}: {seen_tasks[tname]} vs {prov}"
                )
            seen_tasks[tname] = prov
        raise ValueError("Duplicate task name")
    storage.rebuilt_task_names.update(names)
    declarations = {}
    for record in all_declarations:
        task_id = record.data.get("task_id")
        if task_id:
            pair = (record.data["upstream"], record.data["downstream"])
            declarations.setdefault(task_id, {}).setdefault(pair, []).append(record)
    rows, edges, failures = [], [], []
    truncations = {}
    for task in tasks:
        name = task.data["name"]
        ref = bounded_ref("task:" + quote(name, safe=""), truncations)
        declared = list(declarations.get(name, {}))
        result, resolved = resolve_task(task, declared, parsed_tasks[name])
        reads = sorted(set(result.reads) | {u for u, _ in declared})
        writes = sorted(set(result.writes) | {d for _, d in declared})
        rows.append(
            {
                "name": name,
                "type": task.data.get("type", ""),
                "ref": ref,
                "sql": task.data["sql"],
                "description": task.data.get("description", ""),
                "parse_status": result.status,
                "reason": result.reason or "",
                "reads": reads,
                "writes": writes,
                "has_output": bool(writes),
                **_provenance(task, storage.build_id),
            }
        )
        edges.extend(
            {
                "upstream": u,
                "downstream": d,
                "evidence": e,
                "parse_status": result.status,
                "task_id": name,
                "ref": ref,
                **_edge_provenance(
                    task, declarations.get(name, {}).get((u, d), []), storage.build_id
                ),
            }
            for u, d, e in resolved
        )
        if result.status == "failed":
            failures.append(
                {"task_id": name, "reason": result.reason or "Parse failed"}
            )
    # Legacy lineage records can be independent of a task, or refer to a task
    # that is not present in this source snapshot.
    if rebuild_all:
        known = {record.data["name"] for record in all_tasks}
        edges.extend(
            {
                **graph_fact_metadata(record.data),
                "upstream": record.data["upstream"],
                "downstream": record.data["downstream"],
                "evidence": record.data["evidence"],
                "parse_status": record.data["parse_status"],
                "task_id": record.data.get("task_id", ""),
                "ref": (
                    bounded_ref(
                        "task:" + quote(record.data["task_id"], safe=""),
                        truncations,
                    )
                    if record.data.get("task_id")
                    else ""
                ),
                **_provenance(record, storage.build_id),
            }
            for record in all_declarations
            if record.data.get("task_id") not in known
        )
    storage.execute(
        "UNWIND $rows AS row CREATE (t:SDAEntity:SDATask) SET t = row, t.generation = $generation",
        {"rows": rows, "generation": generation},
    )
    storage.execute(
        """UNWIND $rows AS row MATCH (t:SDATask {generation:$generation, ref:row.ref})
    UNWIND row.reads AS name MERGE (n:SDAEntity:SDALineageTable {generation:$generation, name:name}) MERGE (t)-[:READS]->(n)""",
        {"rows": rows, "generation": generation},
    )
    storage.execute(
        """UNWIND $rows AS row MATCH (t:SDATask {generation:$generation, ref:row.ref})
    UNWIND row.writes AS name MERGE (n:SDAEntity:SDALineageTable {generation:$generation, name:name}) MERGE (t)-[:PRODUCES]->(n)""",
        {"rows": rows, "generation": generation},
    )
    storage.execute(
        """UNWIND $rows AS row MERGE (a:SDAEntity:SDALineageTable {generation:$generation, name:row.upstream}) MERGE (b:SDAEntity:SDALineageTable {generation:$generation, name:row.downstream}) CREATE (a)-[r:DEPENDS_ON]->(b) SET r = row""",
        {"rows": edges, "generation": generation},
    )
    lineage_nodes = {}
    for edge in edges:
        for name in (edge["upstream"], edge["downstream"]):
            node = lineage_nodes.setdefault(
                name,
                {
                    "name": name,
                    "source_file": edge["source_file"],
                    "source_key": edge["source_key"],
                    "source_files": set(),
                },
            )
            node["source_files"].update(edge["source_files"])
    storage.execute(
        """UNWIND $rows AS row MERGE (n:SDAEntity:SDALineageTable {generation:$generation, name:row.name}) SET n.source_file = row.source_file, n.source_key = row.source_key, n.source_files = row.source_files, n.build_id = $build_id""",
        {
            "rows": [
                {**row, "source_files": sorted(row["source_files"])}
                for row in lineage_nodes.values()
            ],
            "generation": generation,
            "build_id": storage.build_id,
        },
    )
    _write_physical(storage, generation, rows, edges, resolve)
    if rows:
        storage.add_vectors(
            [r["ref"] for r in rows],
            [r["name"] + " " + r["description"] for r in rows],
            [
                {
                    "scope": "tasks",
                    **{
                        k: r[k]
                        for k in (
                            "ref",
                            "name",
                            "description",
                            "has_output",
                            "parse_status",
                        )
                    },
                }
                for r in rows
            ],
        )
    selected_table_keys = {
        (
            record.data.get("catalog") or "",
            record.data["database"],
            record.data["table"],
        )
        for record in records
        if record.kind == "field"
    }
    selected_table_keys.update(getattr(storage, "rebuilt_table_keys", set()))
    if (
        storage.is_incremental
        and not rebuild_all
        and (selected_table_keys or getattr(storage, "_deleted_table_or_field", False))
    ):
        rebuilt_table_names: set[str] = set()
        for cat, db, tbl in selected_table_keys:
            rebuilt_table_names.add(f"{db}.{tbl}")
            if cat:
                rebuilt_table_names.add(f"{cat}.{db}.{tbl}")
        rebuilt_task_set = set(names)
        relink_rows = []
        relink_edges = []
        for task in all_tasks:
            tname = task.data["name"]
            if tname in rebuilt_task_set:
                continue
            ref = bounded_ref("task:" + quote(tname, safe=""), truncations)
            declared = list(declarations.get(tname, {}))
            result, resolved = resolve_task(task, declared, parsed_tasks[tname])
            reads = sorted(set(result.reads) | {u for u, _ in declared})
            writes = sorted(set(result.writes) | {d for _, d in declared})
            if not getattr(
                storage, "_deleted_table_or_field", False
            ) and not rebuilt_table_names.intersection(reads + writes):
                continue
            relink_rows.append(
                {"ref": ref, "reads": reads, "writes": writes, "name": tname}
            )
            for u, d, e in resolved:
                relink_edges.append(
                    {
                        "upstream": u,
                        "downstream": d,
                        "evidence": e,
                        "parse_status": result.status,
                        "task_id": tname,
                        "ref": ref,
                        **_edge_provenance(
                            task,
                            declarations.get(tname, {}).get((u, d), []),
                            storage.build_id,
                        ),
                    }
                )
        known_tasks = {task.data["name"] for task in all_tasks}
        orphan_edges = [
            {**record.data, **graph_fact_metadata(record.data)}
            for record in all_declarations
            if record.data.get("task_id") not in known_tasks
            and (
                getattr(storage, "_deleted_table_or_field", False)
                or record.data["upstream"] in rebuilt_table_names
                or record.data["downstream"] in rebuilt_table_names
            )
        ]
        for orphan in orphan_edges:
            resolve(orphan["upstream"])
            resolve(orphan["downstream"])
        storage.execute(
            """UNWIND $rows AS row
            MATCH (:SDATable {generation:$generation})-[r:DEPENDS_ON]->(:SDATable {generation:$generation})
            WHERE r.task_id = coalesce(row.task_id, '') AND r.upstream = row.upstream AND r.downstream = row.downstream
            DELETE r""",
            {"generation": generation, "rows": orphan_edges},
        )
        storage.execute(
            "MATCH (t:SDATask {generation:$generation})-[r:READS|PRODUCES]->(:SDATable {generation:$generation}) WHERE t.ref IN $refs DELETE r",
            {"generation": generation, "refs": [row["ref"] for row in relink_rows]},
        )
        storage.execute(
            "MATCH (:SDATable {generation:$generation})-[r:DEPENDS_ON]->(:SDATable {generation:$generation}) WHERE r.task_id IN $names DELETE r",
            {"generation": generation, "names": [row["name"] for row in relink_rows]},
        )
        _write_physical(
            storage, generation, relink_rows, relink_edges, resolve, relink=True
        )
    column_count, column_failures = write_column_lineage(
        all_records, all_tasks, parsed_tasks, schema, generation, storage, resolve
    )
    failures.extend(column_failures)
    column_failure_tasks = len({failure["task_id"] for failure in column_failures})
    return StageResult(
        counts={
            "task": len(rows),
            "lineage": len(edges),
            "column_lineage": column_count,
            "column_failures": column_failure_tasks,
            **truncations,
        },
        failures=failures,
        warnings=sorted(warnings),
    )


def write_column_lineage(
    records, tasks, parsed_tasks, schema, generation, storage, resolve=None
):
    """Reconcile field edges against the complete source snapshot on every build."""
    if resolve is None:
        resolve, _ = _table_resolver(records)
    declared = {}
    for record in records:
        if record.kind != "column_lineage":
            continue
        data = record.data
        key = (
            data["upstream_table"],
            data["upstream_field"],
            data["downstream_table"],
            data["downstream_field"],
        )
        declared.setdefault(data["task_id"], {})[key] = record
    rows, failures = [], []
    for task in tasks:
        name = task.data["name"]
        result = parsed_tasks[name]
        parsed = set(result.column_edges or [])
        declared_for_task = declared.pop(name, {})
        if result.status == "unsupported" or (
            result.status == "success" and result.column_status != "success"
        ):
            failures.append(
                {
                    "task_id": name,
                    "reason": result.column_reason
                    or result.reason
                    or "Column lineage unavailable",
                }
            )
        for edge in sorted(parsed | declared_for_task.keys()):
            upstream, source, downstream, target = edge
            resolve(upstream)
            resolve(downstream)
            if source not in schema.get(upstream, []) or target not in schema.get(
                downstream, []
            ):
                failures.append(
                    {
                        "task_id": name,
                        "reason": f"Field metadata missing for {upstream}.{source} or {downstream}.{target}",
                    }
                )
                continue
            declaration = declared_for_task.get(edge)
            rows.append(
                {
                    "upstream_table": upstream,
                    "upstream_field": source,
                    "downstream_table": downstream,
                    "downstream_field": target,
                    "task_id": name,
                    "evidence": "both"
                    if declaration and edge in parsed
                    else "declared"
                    if declaration
                    else "parsed",
                    "parse_status": result.column_status,
                    **_edge_provenance(
                        task, [declaration] if declaration else [], storage.build_id
                    ),
                }
            )
    # Orphan declarations are retained if both fields exist.
    for items in declared.values():
        for edge, record in items.items():
            upstream, source, downstream, target = edge
            resolve(upstream)
            resolve(downstream)
            if source in schema.get(upstream, []) and target in schema.get(
                downstream, []
            ):
                rows.append(
                    {
                        **record.data,
                        **_provenance(record, storage.build_id),
                    }
                )
    delete_batches(
        storage.execute,
        "MATCH (:SDAField {generation:$generation})-[r:FIELD_DEPENDS_ON]->(:SDAField {generation:$generation})",
        "r",
        {"generation": generation},
        detach=False,
    )
    storage.execute(
        """UNWIND $rows AS row
        MATCH (a:SDAField {generation:$generation, database:row.source.database,
               table:row.source.name, name:row.properties.upstream_field})
        WHERE coalesce(a.catalog, '') = row.source.catalog
        MATCH (b:SDAField {generation:$generation, database:row.target.database,
               table:row.target.name, name:row.properties.downstream_field})
        WHERE coalesce(b.catalog, '') = row.target.catalog
        CREATE (a)-[r:FIELD_DEPENDS_ON]->(b) SET r = row.properties""",
        {
            "rows": _physical_edge_rows(
                rows, resolve, "upstream_table", "downstream_table"
            ),
            "generation": generation,
        },
    )
    return len(rows), failures
