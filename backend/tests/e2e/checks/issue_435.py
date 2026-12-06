"""Exercise Concept vectors, embedding reuse and retention in real stores."""

import json
from pathlib import Path

from checks.issue_423 import _build
from checks.issue_426 import _current_generation, _nodes
from checks.issue_429 import (
    _assert_concept_vectors,
    _assert_retired,
    _observe_publish,
    _set_retention,
    _vector_scopes,
)
from neo4j import GraphDatabase

DEMO = Path(__file__).resolve().parents[4] / "samples" / "demo"
ORDERS = "concept:retail-orders"
RETURNS = "concept:retail-returns"
METRIC = "metric:retail-order-count"


def _write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def check_concept_vectors(ctx):
    concepts = ctx.source_dir / "concepts.json"
    metrics = ctx.source_dir / "metric_definitions.json"
    ctx.require(
        ctx.source_dir.resolve() != DEMO.resolve()
        and not concepts.exists()
        and not metrics.exists()
        and (ctx.source_dir / "tables.json").is_file(),
        "use a disposable copy of samples/demo without ontology files",
    )
    records = [
        {
            "ref": ORDERS,
            "name": "零售订单",
            "description": "门店订单",
            "synonyms": ["成交"],
        },
        {"ref": RETURNS, "name": "零售退货", "synonyms": ["退单"]},
    ]
    try:
        with GraphDatabase.driver(
            ctx.config.neo4j_uri,
            auth=(ctx.config.neo4j_user, ctx.runtime.password),
            connection_timeout=10,
        ) as driver:
            baseline = _vector_scopes(ctx, ctx.generation)
            ctx.require(
                {"tables", "fields", "docs"} <= set(baseline.values())
                and not _assert_concept_vectors(ctx, driver, ctx.generation, baseline),
                f"wrong legacy baseline in {ctx.generation}: {baseline}",
            )
            _write_json(concepts, records)
            _write_json(
                metrics,
                [{"ref": METRIC, "expression": "COUNT(*)", "dialect": "hive"}],
            )
            full = _build(ctx, "full")
            old = _current_generation(ctx)
            before = _vector_scopes(ctx, old)
            refs = _assert_concept_vectors(ctx, driver, old, before)
            ctx.require(
                full["counts"]["concept"] == len(refs) and refs == {ORDERS, RETURNS},
                f"wrong Concept vector inventory in {old}: {refs}",
            )
            ctx.require(
                {
                    ref: scope
                    for ref, scope in before.items()
                    if ref not in refs | {METRIC}
                }
                == baseline,
                f"legacy vector IDs or scopes changed in {old}",
            )
            ctx.require(
                full["counts"]["embedding_cache_misses"] == len(refs) + 1,
                f"full build {full['id']} should embed only the new ontology nodes: {full['counts']}",
            )

            _set_retention(ctx, 1)
            records[0]["synonyms"] = ["有效订单", "门店成交"]
            _write_json(concepts, records)
            incremental = _observe_publish(ctx, old)
            new = _current_generation(ctx)
            after = _vector_scopes(ctx, new)
            _assert_concept_vectors(ctx, driver, new, after)
            ctx.require(
                after == before, f"vector IDs or scopes changed in {old} -> {new}"
            )
            updated = next(
                props
                for labels, props in _nodes(driver, new)
                if "SDAConcept" in labels and props["ref"] == ORDERS
            )
            ctx.require(
                updated["synonyms"] == records[0]["synonyms"],
                f"changed synonyms were not published in {new}: {updated}",
            )
            misses = incremental["counts"]["embedding_cache_misses"]
            ctx.require(
                misses == 1,
                f"incremental build {incremental['id']} in {new} should have one "
                f"Concept embedding cache miss: {incremental['counts']}",
            )
            _assert_retired(ctx, driver, old)
            return {
                "baseline_generation": ctx.generation,
                "full_generation": old,
                "incremental_generation": new,
                "legacy_vectors": len(baseline),
                "concept_vectors": len(refs),
                "incremental_embedding_cache_misses": misses,
            }
    finally:
        concepts.unlink(missing_ok=True)
        metrics.unlink(missing_ok=True)
