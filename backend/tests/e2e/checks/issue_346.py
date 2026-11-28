"""Verify catalog-aware task lineage on the issue 346 fixture."""

from neo4j import GraphDatabase


def check_catalog_lineage(ctx):
    driver = GraphDatabase.driver(
        ctx.config.neo4j_uri, auth=(ctx.config.neo4j_user, ctx.runtime.password)
    )
    try:
        with driver.session() as session:
            edges = [
                dict(row)
                for row in session.run(
                    "MATCH (a:SDATable {generation:$g})-[r:DEPENDS_ON]->(b:SDATable {generation:$g}) "
                    "RETURN a.catalog AS source, b.catalog AS target, r.task_id AS task ORDER BY task,source,target",
                    g=ctx.generation,
                )
            ]
            fields = [
                dict(row)
                for row in session.run(
                    "MATCH (a:SDAField {generation:$g})-[r:FIELD_DEPENDS_ON]->(b:SDAField {generation:$g}) "
                    "RETURN a.catalog AS source, b.catalog AS target, r.task_id AS task ORDER BY task,source,target",
                    g=ctx.generation,
                )
            ]
        build = ctx.rest.get(f"/api/v1/builds/{ctx.build_id}").json()
        logs = build.get("logs", [])
        for name in ("orders", "output"):
            ctx.require(
                any(
                    entry.get("level") == "info"
                    and entry.get("message", "").startswith("WARNING")
                    and f"hive.i346shop.{name}" in entry["message"]
                    and f"internal.i346shop.{name}" in entry["message"]
                    for entry in logs
                ),
                f"missing ambiguity warning for {name}: {logs}",
            )
        expected = [{"source": "hive", "target": "hive", "task": "i346_three"}]
        ctx.require(edges == expected, f"table lineage endpoints: {edges}")
        ctx.require(fields == expected, f"field lineage endpoints: {fields}")
        return {"table_edges": edges, "field_edges": fields}
    finally:
        driver.close()


def check_incremental_relink(ctx):
    import json
    import time

    path = ctx.source_dir / "tables.json"
    original = path.read_bytes()
    fields_path = ctx.source_dir / "fields.json"
    original_fields = fields_path.read_bytes()
    tasks_path = ctx.source_dir / "tasks.json"
    original_tasks = tasks_path.read_bytes()
    lineage_path = ctx.source_dir / "lineage.json"
    original_lineage = lineage_path.read_bytes() if lineage_path.exists() else None
    driver = GraphDatabase.driver(
        ctx.config.neo4j_uri, auth=(ctx.config.neo4j_user, ctx.runtime.password)
    )

    def build():
        response = ctx.rest.post("/api/v1/builds", json={"build_type": "incremental"})
        response.raise_for_status()
        build_id = response.json()["id"]
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            result = ctx.rest.get(f"/api/v1/builds/{build_id}").json()
            if result["status"] not in ("running", "queued"):
                ctx.require(
                    result["status"] == "succeeded"
                    and result["build_type"] == "incremental",
                    f"incremental failed: {result}",
                )
                return result
            time.sleep(1)
        raise AssertionError("incremental build timed out")

    def edges():
        with driver.session() as session:
            return [
                dict(row)
                for row in session.run(
                    "MATCH (a:SDATable {generation:$g})-[r:DEPENDS_ON]->(b:SDATable {generation:$g}) "
                    "RETURN a.catalog AS source, b.catalog AS target, r.task_id AS task ORDER BY task,source,target",
                    g=ctx.generation,
                )
            ]

    try:
        rows = json.loads(original)
        field_rows = json.loads(original_fields)
        fields_path.write_text(
            json.dumps([row for row in field_rows if row["catalog"] == "hive"]),
            encoding="utf-8",
        )
        path.write_text(
            json.dumps([row for row in rows if row["catalog"] == "hive"]),
            encoding="utf-8",
        )
        build()
        single = edges()
        ctx.require(
            {edge["task"] for edge in single} == {"i346_three", "i346_two"},
            f"unique catalog relink: {single}",
        )
        path.write_bytes(original)
        fields_path.write_bytes(original_fields)
        build()
        ambiguous = edges()
        ctx.require(
            ambiguous == [{"source": "hive", "target": "hive", "task": "i346_three"}],
            f"ambiguity relink: {ambiguous}",
        )
        path.write_text(
            json.dumps([row for row in rows if row["catalog"] == "internal"]),
            encoding="utf-8",
        )
        fields_path.write_text(
            json.dumps([row for row in field_rows if row["catalog"] == "internal"]),
            encoding="utf-8",
        )
        build()
        removed_qualified = edges()
        ctx.require(
            removed_qualified
            == [{"source": "internal", "target": "internal", "task": "i346_two"}],
            f"deleted qualified endpoints: {removed_qualified}",
        )
        path.write_bytes(original)
        fields_path.write_bytes(original_fields)
        build()
        path.write_text(
            json.dumps([row for row in rows if row["catalog"] == "hive"]),
            encoding="utf-8",
        )
        build()
        table_only = edges()
        ctx.require(
            {edge["task"] for edge in table_only} == {"i346_three", "i346_two"},
            f"table-only removal: {table_only}",
        )
        fields_path.write_text(
            json.dumps([row for row in field_rows if row["catalog"] == "hive"]),
            encoding="utf-8",
        )
        tasks_path.write_text("[]", encoding="utf-8")
        lineage_path.write_text(
            json.dumps(
                [
                    {
                        "upstream": "i346shop.orders",
                        "downstream": "i346shop.output",
                        "evidence": "declared",
                        "parse_status": "success",
                    }
                ]
            ),
            encoding="utf-8",
        )
        build()
        ctx.require(
            any(not edge["task"] for edge in edges()), "orphan declared lineage missing"
        )
        path.write_bytes(original)
        fields_path.write_bytes(original_fields)
        ambiguous_build = build()
        orphan_after = edges()
        for name in ("orders", "output"):
            ctx.require(
                any(
                    entry.get("level") == "info"
                    and entry.get("message", "").startswith("WARNING")
                    and f"hive.i346shop.{name}" in entry["message"]
                    and f"internal.i346shop.{name}" in entry["message"]
                    for entry in ambiguous_build.get("logs", [])
                ),
                f"missing orphan ambiguity warning for {name}",
            )
        ctx.require(
            all(edge["task"] for edge in orphan_after),
            f"ambiguous orphan edge retained: {orphan_after}",
        )
        return {
            "single": single,
            "ambiguous": ambiguous,
            "removed_qualified": removed_qualified,
            "table_only": table_only,
            "orphan_after": orphan_after,
        }
    finally:
        path.write_bytes(original)
        fields_path.write_bytes(original_fields)
        tasks_path.write_bytes(original_tasks)
        if original_lineage is None:
            lineage_path.unlink(missing_ok=True)
        else:
            lineage_path.write_bytes(original_lineage)
        driver.close()


def check_declared_catalog_edges(ctx):
    """Execute the declaration reconciliation Cypher against isolated Neo4j nodes."""
    from semantica_dataagent.canonical import Record
    from semantica_dataagent.relationships import reconcile

    generation = ctx.generation + "_decl"
    driver = GraphDatabase.driver(
        ctx.config.neo4j_uri, auth=(ctx.config.neo4j_user, ctx.runtime.password)
    )
    try:
        with driver.session() as session:

            class Storage:
                build_id = ctx.build_id
                is_incremental = True

                def execute(self, query, parameters):
                    return [dict(row) for row in session.run(query, parameters)]

            tables = [
                {"catalog": catalog, "database": "i346_decl", "name": name}
                for catalog in ("hive", "internal")
                for name in ("orders", "output")
            ]
            lineage = [
                {
                    "upstream": "hive.i346_decl.orders",
                    "downstream": "hive.i346_decl.output",
                    "task_id": "i346f_qualified",
                    "evidence": "declared",
                    "parse_status": "success",
                },
                {
                    "upstream": "i346_decl.orders",
                    "downstream": "i346_decl.output",
                    "task_id": "i346f_ambiguous",
                    "evidence": "declared",
                    "parse_status": "success",
                },
            ]
            records = [Record("table", table, "fixture") for table in tables] + [
                Record("lineage", edge, "fixture") for edge in lineage
            ]
            try:
                session.run(
                    "UNWIND $rows AS row CREATE (t:SDAEntity:SDATable) SET t = row, t.generation = $generation",
                    rows=tables,
                    generation=generation,
                ).consume()
                reconcile(Storage(), records, generation)
                actual = [
                    dict(row)
                    for row in session.run(
                        "MATCH (a:SDATable {generation:$g})-[r:DEPENDS_ON]->(b:SDATable {generation:$g}) RETURN a.catalog AS source, a.name AS source_name, b.catalog AS target, b.name AS target_name, r.task_id AS task ORDER BY task,source,target",
                        g=generation,
                    )
                ]
                expected = [
                    {
                        "source": "hive",
                        "source_name": "orders",
                        "target": "hive",
                        "target_name": "output",
                        "task": "i346f_qualified",
                    }
                ]
                ctx.require(actual == expected, f"declared catalog endpoints: {actual}")
                return {"edges": actual}
            finally:
                session.run(
                    "MATCH (n:SDAEntity {generation:$g}) DETACH DELETE n", g=generation
                ).consume()
                remaining = session.run(
                    "MATCH (n:SDAEntity {generation:$g}) RETURN count(n) AS count",
                    g=generation,
                ).single()["count"]
                ctx.require(
                    remaining == 0, f"declaration generation remains: {remaining}"
                )
    finally:
        driver.close()
