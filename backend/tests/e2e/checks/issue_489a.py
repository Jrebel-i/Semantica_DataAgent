"""Verify metric overlays and database filters against the published ontology."""

import yaml
from checks.issue_423 import _build
from checks.issue_426 import _current_generation, _edges, _nodes
from neo4j import GraphDatabase

SALES = "concept:sales__orders"
SALES_METRIC = "metric:sales__orders__count"
OPS = "concept:ops__orders"
OPS_METRIC = "metric:ops__orders__count"


def check_metric_overlay_and_database_filter(ctx):
    ctx.require(
        ctx.config.generation.startswith("e2e489a_"),
        "use --generation-prefix e2e489a_ with a disposable issue_425 fixture copy",
    )
    path = ctx.source_dir / "overrides" / "semantic_overrides.yaml"
    ctx.require(
        (ctx.source_dir / "ossie" / "ops.yaml").is_file()
        and (ctx.source_dir / "ossie" / "sales.yaml").is_file()
        and not path.exists(),
        "use a disposable copy of the issue_425 fixture without overrides",
    )
    filter_response = ctx.rest.get("/api/v1/filters")
    filter_response.raise_for_status()
    filters = filter_response.json()
    created_directory = not path.parent.exists()
    path.parent.mkdir(exist_ok=True)
    try:
        path.write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "metrics": {
                        "sales__orders__count": {
                            "name": "有效订单数",
                            "expression": "COUNT(DISTINCT id)",
                            "concept_ref": "sales__orders",
                            "table": "retail.dw.orders",
                            "grain": "order",
                        }
                    },
                },
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
        with GraphDatabase.driver(
            ctx.config.neo4j_uri,
            auth=(ctx.config.neo4j_user, ctx.runtime.password),
            connection_timeout=10,
        ) as driver:
            overlaid = _build(ctx, "full")
            nodes = _nodes(driver, _current_generation(ctx))
            matching = [
                node
                for labels, node in nodes
                if "SDAMetricDefinition" in labels and node["ref"] == SALES_METRIC
            ]
            ctx.require(len(matching) == 1, f"expected one {SALES_METRIC}: {matching}")
            (metric,) = matching
            expected = {
                "name": "有效订单数",
                "expression": "COUNT(DISTINCT id)",
                "dialect": "spark",
                "concept_ref": SALES,
                "grain": "order",
                "source": "overrides",
                "source_file": "ossie/sales.yaml",
                "source_key": "ossie/sales.yaml",
                "source_files": [
                    "ossie/sales.yaml",
                    path.relative_to(ctx.source_dir).as_posix(),
                ],
                "build_id": overlaid["id"],
            }
            ctx.require(
                {key: metric.get(key) for key in expected} == expected,
                f"wrong merged metric properties: {metric}",
            )
            before = {node["ref"] for _, node in nodes}
            ctx.require(
                {OPS, OPS_METRIC} <= before, f"missing filter controls: {before}"
            )

            ctx.rest.put(
                "/api/v1/filters",
                json={
                    **filters,
                    "database_exclude": [*filters["database_exclude"], "ops"],
                },
            ).raise_for_status()
            filtered = _build(ctx, "full")
            after = {
                node["ref"] for _, node in _nodes(driver, _current_generation(ctx))
            }
            ctx.require(
                after == before - {OPS, OPS_METRIC},
                f"filter removed or kept the wrong ontology refs: {after}",
            )
            ctx.require(
                filtered["counts"].get("concept_dangling_maps_to") == 0
                and not any(
                    log["stage"] == "concept" and OPS in log["message"]
                    for log in filtered["logs"]
                ),
                f"excluded dataset produced a dangling warning: {filtered['logs']}",
            )

            overrides = yaml.safe_load(path.read_bytes())
            surviving_target = "field:retail.dw.orders.id"
            overrides["concepts"] = {
                "ops__orders": {"maps_to": [{"ref": surviving_target}]},
                "excluded-only": {
                    "name": "仅排除库",
                    "maps_to": [{"ref": "field:retail.ops.orders.id"}],
                },
            }
            path.write_text(
                yaml.safe_dump(overrides, allow_unicode=True), encoding="utf-8"
            )
            retargeted = _build(ctx, "full")
            generation = _current_generation(ctx)
            reintroduced = {node["ref"]: node for _, node in _nodes(driver, generation)}
            ctx.require(
                reintroduced.keys() == before and reintroduced[OPS]["name"] == "orders",
                f"filter failed to honor the final concept mappings: {reintroduced.keys()}",
            )
            ops_targets = {
                edge["target"]
                for edge in _edges(driver, generation, "MAPS_TO")
                if edge["source"] == OPS
            }
            ctx.require(
                ops_targets == {surviving_target}
                and retargeted["counts"].get("concept_dangling_maps_to") == 0,
                f"expected a surviving mapping for {OPS}, found {ops_targets}",
            )
        return {
            "overlay_build": overlaid["id"],
            "filtered_build": filtered["id"],
            "retargeted_build": retargeted["id"],
        }
    finally:
        path.unlink(missing_ok=True)
        if created_directory:
            path.parent.rmdir()
        ctx.rest.put("/api/v1/filters", json=filters).raise_for_status()
