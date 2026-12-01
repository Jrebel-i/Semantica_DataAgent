"""Check ontology writes and retrieval isolation using REST and the test Neo4j."""

import json
import time
from pathlib import Path

import yaml
from checks.issue_423 import _build
from neo4j import GraphDatabase

OVERRIDE = Path("overrides/semantic_overrides.yaml")
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "issue_426" / OVERRIDE
CONCEPT = "concept:retail-orders"
METRIC = "metric:retail-order-count"
SALES = "concept:sales__orders"
OPS = "concept:ops__orders"
EVENTS = "concept:sales_____1d4d4e85"
MISSING = "field:retail.dw.orders.missing"
COUNTS = {
    "concept": 4,
    "metric_definition": 4,
    "maps_to_edge": 5,
    "has_metric_edge": 4,
    "concept_dangling_maps_to": 1,
    "metric_definition_orphan": 0,
}


def _current_generation(ctx):
    response = ctx.rest.get("/api/v1/generations")
    response.raise_for_status()
    return next(row["name"] for row in response.json()["generations"] if row["current"])


def _nodes(driver, generation):
    rows, _, _ = driver.execute_query(
        """MATCH (n {generation:$generation})
        WHERE n:SDAConcept OR n:SDAMetricDefinition
        RETURN labels(n) AS labels, properties(n) AS properties""",
        generation=generation,
    )
    return [(set(row["labels"]), dict(row["properties"])) for row in rows]


def _edges(driver, generation, relationship):
    rows, _, _ = driver.execute_query(
        """MATCH (c:SDAConcept {generation:$generation})-[r]->(target)
        WHERE type(r) = $relationship
        RETURN c.ref AS source, target.ref AS target, target.generation AS target_generation,
               labels(target) AS labels, properties(r) AS properties""",
        generation=generation,
        relationship=relationship,
    )
    return [row.data() for row in rows]


def _published_properties(nodes):
    return {
        props["ref"]: {
            key: value
            for key, value in props.items()
            if key not in {"build_id", "generation"}
        }
        for _, props in nodes
    }


def _check_ossie(ctx, driver):
    path = ctx.source_dir / OVERRIDE
    ctx.require(not path.exists(), "use a disposable copy of the issue_425 fixture")
    ctx.rest.put(
        "/api/v1/settings", json={"values": {"generation_retention": "1"}}
    ).raise_for_status()

    created_directory = not path.parent.exists()
    path.parent.mkdir(exist_ok=True)
    try:
        path.write_bytes(FIXTURE.read_bytes())
        build = _build(ctx, "full")
        generation = _current_generation(ctx)
        ctx.require(
            {key: build["counts"].get(key) for key in COUNTS} == COUNTS,
            f"wrong ontology counts: {build['counts']}",
        )
        message = f"concept {CONCEPT} maps_to 指向不存在的端点 {MISSING}"
        ctx.require(
            sum(
                log["stage"] == "concept" and log["message"] == message
                for log in build["logs"]
            )
            == 1,
            f"expected one dangling mapping in build logs: {build['logs']}",
        )

        expected_metrics = {
            "metric:ops__orders__count": OPS,
            "metric:sales__orders__count": SALES,
            "metric:sales______total_4b4e7a71": EVENTS,
            METRIC: CONCEPT,
        }
        nodes = _nodes(driver, generation)
        props = _published_properties(nodes)
        ctx.require(
            len(nodes) == 8
            and props.keys() == {CONCEPT, SALES, OPS, EVENTS, *expected_metrics},
            f"wrong ontology nodes (including ANSI exclusion): {nodes}",
        )
        for labels, node in nodes:
            label = (
                "SDAConcept"
                if node["ref"].startswith("concept:")
                else "SDAMetricDefinition"
            )
            ctx.require(
                labels == {"SDAEntity", label}, f"wrong labels for {node}: {labels}"
            )
            ctx.require(
                node["build_id"] == build["id"] and node["generation"] == generation,
                f"wrong build provenance: {node}",
            )

        override_provenance = {
            "source": "overrides",
            "source_file": str(OVERRIDE),
            "source_key": str(OVERRIDE),
            "source_files": [str(OVERRIDE)],
        }
        ctx.require(
            props[CONCEPT]
            == {
                "ref": CONCEPT,
                "name": "零售订单",
                "description": "订单统计口径",
                "synonyms": ["交易"],
                **override_provenance,
            },
            f"wrong override concept properties: {props[CONCEPT]}",
        )
        ctx.require(
            props[METRIC]
            == {
                "ref": METRIC,
                "name": "零售订单数",
                "concept_ref": CONCEPT,
                "expression": "COUNT(*)",
                "dialect": "hive",
                "filters": ["id IS NOT NULL"],
                "grain": "order",
                **override_provenance,
            },
            f"wrong override metric properties: {props[METRIC]}",
        )
        ctx.require(
            props[EVENTS]
            == {
                "ref": EVENTS,
                "name": "订单",
                "source": "ossie",
                "source_file": "ossie/sales.yaml",
                "source_key": "ossie/sales.yaml",
                "source_files": ["ossie/sales.yaml"],
            },
            f"wrong Ossie concept properties: {props[EVENTS]}",
        )

        expected_maps = {
            (CONCEPT, "field:retail.dw.orders.id"): {
                "description": "订单编号",
                "condition": "id IS NOT NULL",
                "is_primary": True,
            },
            (CONCEPT, "table:retail.ops.orders"): {"is_primary": False},
            (SALES, "field:retail.dw.orders.id"): {},
            (OPS, "field:retail.ops.orders.id"): {},
            (EVENTS, "field:retail.dw.order_events.amount"): {},
        }

        def assert_edges(new_generation, maps):
            rows = _edges(driver, new_generation, "MAPS_TO")
            ctx.require(
                len(rows) == len(maps)
                and {(row["source"], row["target"]): row["properties"] for row in rows}
                == maps,
                f"wrong mappings (including missing and calculated field exclusions): {rows}",
            )
            for row in rows:
                label = "SDAField" if row["target"].startswith("field:") else "SDATable"
                ctx.require(
                    set(row["labels"]) == {"SDAEntity", label}
                    and row["target_generation"] == new_generation,
                    f"wrong mapping endpoint: {row}",
                )
            rows = _edges(driver, new_generation, "HAS_METRIC")
            ctx.require(
                len(rows) == len(expected_metrics)
                and {row["target"]: row["source"] for row in rows} == expected_metrics
                and all(
                    set(row["labels"]) == {"SDAEntity", "SDAMetricDefinition"}
                    and row["target_generation"] == new_generation
                    and not row["properties"]
                    for row in rows
                ),
                f"wrong metric edges: {rows}",
            )

        assert_edges(generation, expected_maps)
        response = ctx.rest.get("/api/v1/tables")
        response.raise_for_status()
        tables = response.json()
        expected_tables = {
            "table:retail.dw.orders": ["field:retail.dw.orders.id"],
            "table:retail.ops.orders": ["field:retail.ops.orders.id"],
            "table:retail.dw.order_events": ["field:retail.dw.order_events.amount"],
        }
        ctx.require(
            len(tables) == len(expected_tables)
            and {
                table["ref"]: [field["ref"] for field in table["fields"]]
                for table in tables
            }
            == expected_tables,
            f"ontology changed the table and field listing: {tables}",
        )
        overrides = yaml.safe_load(path.read_bytes())
        overrides["concepts"]["retail-orders"].update(synonyms=["成交"], maps_to=[])
        path.write_text(yaml.safe_dump(overrides, allow_unicode=True), encoding="utf-8")
        edited = _build(ctx, "incremental")
        new_generation = _current_generation(ctx)
        ctx.require(
            new_generation != generation,
            "incremental build did not publish a new generation",
        )
        new_nodes = _nodes(driver, new_generation)
        props[CONCEPT]["synonyms"] = ["成交"]
        ctx.require(
            len(new_nodes) == len(nodes) and _published_properties(new_nodes) == props,
            f"unexpected ontology changes in the new generation: {new_nodes}",
        )
        assert_edges(
            new_generation,
            {
                pair: attrs
                for pair, attrs in expected_maps.items()
                if pair[0] != CONCEPT
            },
        )
        ctx.require(
            edited["counts"].get("concept_dangling_maps_to") == 0
            and not any(log["message"] == message for log in edited["logs"]),
            f"cleared mappings still produce a diagnostic: {edited['logs']}",
        )

        # Publication precedes retention cleanup, so wait for the old graph to disappear.
        deadline = time.monotonic() + ctx.config.build_timeout
        while _nodes(driver, generation):
            ctx.require(
                time.monotonic() < deadline,
                f"old ontology still present in {generation}",
            )
            time.sleep(ctx.config.poll_interval)
        return {
            "old_generation": generation,
            "new_generation": new_generation,
            "ontology_nodes": len(new_nodes),
        }
    finally:
        path.unlink(missing_ok=True)
        if created_directory:
            path.parent.rmdir()


def _check_legacy(ctx, driver):
    concepts = ctx.source_dir / "concepts.json"
    metrics = ctx.source_dir / "metric_definitions.json"
    ctx.require(
        not concepts.exists() and not metrics.exists(),
        "use a disposable copy of samples/demo",
    )
    ctx.require(
        not _nodes(driver, ctx.generation)
        and COUNTS.keys().isdisjoint(ctx.build["counts"]),
        f"legacy build has ontology nodes or counts: {ctx.build['counts']}",
    )
    response = ctx.rest.get(f"/api/v1/builds/{ctx.build_id}")
    response.raise_for_status()
    logs = response.json()["logs"]
    ctx.require(
        not any(
            log["stage"] == "concept" and "指向不存在" in log["message"] for log in logs
        ),
        f"legacy build has an ontology warning: {logs}",
    )

    def search():
        response = ctx.rest.get(
            "/api/v1/search", params={"query": "orders", "scope": "all", "top_k": 100}
        )
        response.raise_for_status()
        hits = {(hit["ref"], hit["type"]) for hit in response.json()}
        ctx.require(
            hits
            and all(
                not ref.startswith(("concept:", "metric:"))
                and kind not in {"concept", "metric", "metric_definition"}
                for ref, kind in hits
            ),
            f"unexpected search hits: {hits}",
        )
        return hits

    before = search()
    try:
        concepts.write_text(
            json.dumps(
                [
                    {
                        "ref": CONCEPT,
                        "name": "orders",
                        "maps_to": [{"ref": "table:shop.orders"}],
                    }
                ]
            ),
            encoding="utf-8",
        )
        metrics.write_text(
            json.dumps(
                [
                    {
                        "ref": METRIC,
                        "name": "orders",
                        "expression": "COUNT(*)",
                        "dialect": "hive",
                        "concept_ref": CONCEPT,
                    }
                ]
            ),
            encoding="utf-8",
        )
        build = _build(ctx, "full")
        ctx.require(
            len(_nodes(driver, _current_generation(ctx))) == 2,
            "the search comparison requires both ontology nodes to exist",
        )
        after = search()
        ctx.require(
            before == after,
            f"ontology changed search hits: added={after - before}, removed={before - after}",
        )
        ctx.require(
            build["counts"]["embedding_inputs"]
            == ctx.build["counts"]["embedding_inputs"],
            f"ontology changed embedding inputs: {ctx.build['counts']} → {build['counts']}",
        )
        return {
            "search_hits": len(after),
            "embedding_inputs": build["counts"]["embedding_inputs"],
        }
    finally:
        concepts.unlink(missing_ok=True)
        metrics.unlink(missing_ok=True)


def check_ontology_build(ctx):
    with GraphDatabase.driver(
        ctx.config.neo4j_uri,
        auth=(ctx.config.neo4j_user, ctx.runtime.password),
        connection_timeout=10,
    ) as driver:
        if (ctx.source_dir / "ossie" / "sales.yaml").is_file():
            return _check_ossie(ctx, driver)
        return _check_legacy(ctx, driver)
