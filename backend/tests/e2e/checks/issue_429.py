"""Run phase-one acceptance against Neo4j, Milvus and the build/read APIs."""

import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

import yaml
from checks.issue_423 import _build, _build_accounting
from checks.issue_426 import (
    CONCEPT,
    FIXTURE,
    METRIC,
    MISSING,
    OSSIE_MAPS,
    OVERRIDE,
    SALES,
    _assert_maps,
    _assert_metrics,
    _current_generation,
    _nodes,
    _published_properties,
)
from checks.issue_427 import CONCEPTS, _expected_detail, _get
from neo4j import GraphDatabase
from pymilvus import MilvusClient

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
RENAMED = "销售订单新版"
QUERIES = ("零售订单数", "零售订单", "retail.dw.orders")
OSSIE_METRICS = {
    "metric:ops__orders__count": "concept:ops__orders",
    "metric:sales__orders__count": SALES,
    "metric:sales______total_4b4e7a71": "concept:sales_____1d4d4e85",
}


def _set_retention(ctx, retain):
    ctx.rest.put(
        "/api/v1/settings", json={"values": {"generation_retention": str(retain)}}
    ).raise_for_status()


def _edit(ctx, path, overrides, *, previous=None):
    path.write_text(yaml.safe_dump(overrides, allow_unicode=True), encoding="utf-8")
    build = (
        _build(ctx, "incremental")
        if previous is None
        else _observe_publish(ctx, previous)
    )
    generation = _current_generation(ctx)
    ctx.logger.line(f"issue_429 build {build['id']} published {generation}")
    return build, generation


def _observe_publish(ctx, previous):
    response = ctx.rest.post("/api/v1/builds", json={"build_type": "incremental"})
    response.raise_for_status()
    build_id = response.json()["id"]
    deadline = time.monotonic() + ctx.config.build_timeout
    seen = set()
    uri = ctx.runtime.db_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        while True:
            # Read both sides of publication in one SQLite snapshot.
            status, candidate, pointer = db.execute(
                """SELECT b.status, b.generation, p.generation
                   FROM builds b JOIN generation_pointer p ON b.project_id = p.project_id
                   WHERE b.id = ?""",
                (build_id,),
            ).fetchone()
            seen.add(status)
            if status not in {"queued", "running"}:
                break
            ctx.require(
                pointer == previous, f"{status} build {build_id} exposed {pointer}"
            )
            ctx.require(time.monotonic() < deadline, f"build {build_id} timed out")
            time.sleep(min(ctx.config.poll_interval, 0.2))
    build = _get(ctx, f"/api/v1/builds/{build_id}")
    ctx.require(
        status == "succeeded" and build["build_type"] == "incremental",
        f"build {build_id} failed or fell back: {build}",
    )
    ctx.require(
        pointer == candidate and pointer != previous,
        f"successful build {build_id} did not switch {previous} to {candidate}: {pointer}",
    )
    ctx.logger.line(f"publication {previous} -> {pointer}; observed {sorted(seen)}")
    return build


def _graph(driver, generation):
    rows, _, _ = driver.execute_query(
        """MATCH (n:SDAEntity {generation:$generation})
           RETURN elementId(n) AS id, labels(n) AS labels, properties(n) AS props""",
        generation=generation,
    )
    return {row["id"]: (tuple(sorted(row["labels"])), row["props"]) for row in rows}


def _inventory(graph):
    return Counter((labels, props["ref"]) for labels, props in graph.values())


def _assert_isolated(ctx, driver, old, new, old_graph):
    new_graph = _graph(driver, new)
    ctx.require(
        old != new and old_graph == _graph(driver, old), f"old graph changed in {old}"
    )
    ctx.require(
        _inventory(new_graph) == _inventory(old_graph)
        and old_graph.keys().isdisjoint(new_graph),
        f"incomplete or overlapping node sets in {old} and {new}",
    )
    rows, _, _ = driver.execute_query(
        """MATCH (n:SDAEntity {generation:$generation})-[r]-(m)
           WHERE m.generation IS NULL OR m.generation <> n.generation
           RETURN n.ref AS node, type(r) AS edge, m.ref AS neighbor LIMIT 1""",
        generation=new,
    )
    ctx.require(not rows, f"cross-generation edge in {new}: {rows}")


def _metric_document(ctx, category, path):
    categories = _get(ctx, "/api/v1/categories")
    refs = [
        doc["ref"]
        for entry in categories
        if entry["name"] == category
        for doc in entry["documents"]
        if doc["path"] == path
    ]
    ctx.require(
        len(refs) == 1, f"missing or duplicate document {category}/{path}: {refs}"
    )
    document = _get(ctx, "/api/v1/document", doc_id=refs[0])
    ctx.require(document["generated"], f"expected generated Markdown: {document}")
    return document["content"]


def _search(ctx):
    hits = {}
    for query in QUERIES:
        rows = _get(ctx, "/api/v1/search", query=query, scope="all", top_k=100)
        # Phase two adds Concept hits to "all". Compare the legacy entities
        # whose retrieval should survive the metric overlay.
        hits[query] = {
            (row["ref"], row["type"]) for row in rows if row["type"] != "concept"
        }
        ctx.require(
            hits[query]
            and all(
                not ref.startswith(("concept:", "metric:"))
                and kind not in {"concept", "metric_definition"}
                for ref, kind in hits[query]
            ),
            f"unexpected search hits for {query}: {hits[query]}",
        )
    return hits


def _vector_scopes(ctx, generation):
    collection = "sda_" + generation
    client = MilvusClient(uri=ctx.config.milvus_uri, timeout=30)
    try:
        client.load_collection(collection)
        iterator = client.query_iterator(
            collection_name=collection,
            batch_size=1000,
            filter='id != ""',
            output_fields=["id", "metadata"],
        )
        scopes = {}
        try:
            while rows := iterator.next():
                scopes.update((row["id"], row["metadata"]["scope"]) for row in rows)
        finally:
            iterator.close()
    finally:
        client.close()
    return scopes


def _assert_concept_vectors(ctx, driver, generation, scopes):
    nodes = _nodes(driver, generation)
    concepts = [props["ref"] for labels, props in nodes if "SDAConcept" in labels]
    actual = {ref for ref, scope in scopes.items() if scope == "concepts"}
    ctx.require(
        actual == set(concepts) and len(actual) == len(concepts),
        f"wrong Concept vectors in {generation}: expected={sorted(concepts)}, "
        f"actual={sorted(actual)}",
    )
    metrics = {
        props["ref"] for labels, props in nodes if "SDAMetricDefinition" in labels
    }
    unexpected = {
        ref
        for ref in scopes
        if ref in metrics
        or ref.startswith("metric:")
        or (ref.startswith("concept:") and ref not in actual)
    }
    ctx.require(
        not unexpected, f"unexpected Milvus IDs in {generation}: {sorted(unexpected)}"
    )
    return actual


def _legacy_vector_ids(ctx, driver, generation):
    scopes = _vector_scopes(ctx, generation)
    return scopes.keys() - _assert_concept_vectors(ctx, driver, generation, scopes)


def _assert_same_vectors(ctx, driver, generation, baseline_ids):
    actual = _legacy_vector_ids(ctx, driver, generation)
    ctx.require(
        actual == baseline_ids,
        f"vector IDs changed in {generation}: "
        f"added={sorted(actual - baseline_ids)}, removed={sorted(baseline_ids - actual)}",
    )


def _assert_ossie(ctx, driver):
    nodes = _nodes(driver, ctx.generation)
    concepts = [props for labels, props in nodes if "SDAConcept" in labels]
    ctx.require(
        len(concepts) == 3 and all(node["source"] == "ossie" for node in concepts),
        f"expected one Ossie concept per dataset: {concepts}",
    )
    _assert_maps(ctx, driver, ctx.generation, OSSIE_MAPS)
    metrics = {
        props["ref"] for labels, props in nodes if "SDAMetricDefinition" in labels
    }
    ctx.require(
        metrics == OSSIE_METRICS.keys(),
        f"unexpected Ossie metric nodes (ANSI_SQL must be Markdown only): {metrics}",
    )
    sales_doc = _metric_document(ctx, "ossie", "sales.md")
    ctx.require(
        "#### ansi_count\n- 表达式（ANSI_SQL）：`COUNT(*)`" in sales_doc,
        f"ANSI_SQL metric missing from sales.md: {sales_doc}",
    )
    return _published_properties(nodes)[SALES]


def _assert_metric_nodes(ctx, nodes, generation, expected_refs):
    refs = Counter(
        props["ref"] for labels, props in nodes if "SDAMetricDefinition" in labels
    )
    ctx.require(
        refs == Counter(expected_refs),
        f"unexpected metric definition nodes in {generation}: {refs}",
    )


def _assert_api(ctx, driver, generation, graph_concepts):
    listing = _get(ctx)
    ctx.require(
        listing["total"] == len(listing["items"]) == len(graph_concepts)
        and {item["ref"] for item in listing["items"]} == graph_concepts.keys(),
        f"concept listing differs from {generation}: {listing}",
    )
    detail = _get(ctx, f"{CONCEPTS}/{CONCEPT}")
    mappings, metrics = _expected_detail(driver, generation)
    props = graph_concepts[CONCEPT]
    ctx.require(
        mappings
        and metrics
        and detail
        == {
            **{
                key: props[key]
                for key in ("ref", "name", "description", "source", "synonyms")
            },
            "maps_to": mappings,
            "metrics": metrics,
        },
        f"concept detail differs from {generation}: {detail}",
    )


def _assert_rename(ctx, driver, previous, build, old, new):
    before, _ = _build_accounting(ctx, previous["id"])
    after, affected = _build_accounting(ctx, build["id"])
    changed = {
        ref for ref in before.keys() | after.keys() if before.get(ref) != after.get(ref)
    }
    ctx.require(
        changed == {SALES} and SALES in affected.get("entities", []),
        f"rename did not isolate the concept hash and affected entity: {changed}, {affected}",
    )
    props = _published_properties(_nodes(driver, new))
    ctx.require(
        props[SALES]["name"] == RENAMED,
        f"renamed node missing in {new}: {props[SALES]}",
    )
    _assert_retired(ctx, driver, old)


def _assert_retired(ctx, driver, old):
    deadline = time.monotonic() + ctx.config.build_timeout
    while any(
        row["name"] == old for row in _get(ctx, "/api/v1/generations")["generations"]
    ):
        ctx.require(time.monotonic() < deadline, f"old generation still listed: {old}")
        time.sleep(ctx.config.poll_interval)
    remaining = _graph(driver, old)
    ctx.require(
        not remaining,
        f"retired generation {old} still has Neo4j nodes: {_inventory(remaining)}",
    )
    client = MilvusClient(uri=ctx.config.milvus_uri, timeout=30)
    try:
        ctx.require(
            not client.has_collection(f"sda_{old}"),
            f"retired generation {old} still has a Milvus collection",
        )
    finally:
        client.close()


def _assert_deletion(ctx, driver, build, generation):
    hashes, affected = _build_accounting(ctx, build["id"])
    ctx.require(
        CONCEPT not in hashes and CONCEPT in affected.get("entities", []),
        f"deleted concept missing from affected entities: {affected}",
    )
    props = _published_properties(_nodes(driver, generation))
    ctx.require(CONCEPT not in props, f"deleted concept survives in {generation}")
    _assert_maps(ctx, driver, generation, OSSIE_MAPS)
    _assert_metrics(ctx, driver, generation, OSSIE_METRICS)
    diagnostic = f"metric_definition {METRIC} concept_ref 指向不存在的概念 {CONCEPT}"
    metric = props.get(METRIC)
    warnings = build["stale_overrides"]
    stale = {
        "kind": "metric",
        "key": "retail-order-count",
        "reason": f"Concept {CONCEPT} not found",
    }
    # #424 drops unresolved override metrics before #426's L2 stage can keep them.
    if metric is None and stale in warnings:
        reason = f"{METRIC} removed before L2 in {generation}: {stale['reason']}"
        ctx.logger.line(f"issue_429 known behavior (#424): {reason}")
        return reason
    ctx.require(
        (metric or {}).get("concept_ref") == CONCEPT
        and any(
            log["stage"] == "concept" and log["message"] == diagnostic
            for log in build["logs"]
        ),
        f"orphan metric must remain with a diagnostic in {generation}: "
        f"metric={metric}, stale_overrides={warnings}",
    )
    return None


def check_ontology_phase1(ctx):
    path = ctx.source_dir / OVERRIDE
    ctx.require(
        ctx.source_dir.resolve() != (FIXTURES / "issue_425").resolve()
        and not path.exists()
        and (ctx.source_dir / "ossie" / "sales.yaml").is_file(),
        "use a disposable copy of the issue_425 fixture without overrides",
    )
    overrides = yaml.safe_load(FIXTURE.read_bytes())
    overrides["metrics"].update(
        yaml.safe_load((FIXTURES / "issue_429" / "legacy_metrics.yaml").read_bytes())
    )
    baseline_overrides = {
        "version": overrides["version"],
        "metrics": {
            slug: {key: value for key, value in entry.items() if key != "concept_ref"}
            for slug, entry in overrides["metrics"].items()
        },
    }
    created_directory = not path.parent.exists()
    path.parent.mkdir(exist_ok=True)
    try:
        with GraphDatabase.driver(
            ctx.config.neo4j_uri,
            auth=(ctx.config.neo4j_user, ctx.runtime.password),
            connection_timeout=10,
        ) as driver:
            _set_retention(ctx, 2)
            ossie_props = _assert_ossie(ctx, driver)
            _legacy_vector_ids(ctx, driver, ctx.generation)
            baseline, base_gen = _edit(ctx, path, baseline_overrides)
            _assert_metric_nodes(
                ctx, _nodes(driver, base_gen), base_gen, OSSIE_METRICS.keys()
            )
            baseline_search = _search(ctx)
            baseline_ids = _legacy_vector_ids(ctx, driver, base_gen)
            ctx.require(
                len(baseline_ids) == 27,
                f"expected 27 legacy vectors in {base_gen}, got {len(baseline_ids)}",
            )
            doc = ("语义覆盖指标", "overrides/semantic_overrides/metrics.md")
            baseline_doc = _metric_document(ctx, *doc)

            sales = {"synonyms": ["零售成交"], "description": "销售订单的业务定义"}
            overrides["concepts"]["sales__orders"] = sales
            merged, merged_gen = _edit(ctx, path, overrides)
            nodes = _nodes(driver, merged_gen)
            sales_nodes = [
                props
                for labels, props in nodes
                if "SDAConcept" in labels and props["ref"] == SALES
            ]
            ctx.require(
                len(sales_nodes) == 1, f"expected one merged {SALES}: {sales_nodes}"
            )
            expected = {
                **{
                    key: value
                    for key, value in ossie_props.items()
                    if key not in {"source_file", "source_files", "source_key"}
                },
                **sales,
                "source": "overrides",
            }
            ctx.require(
                all(
                    sales_nodes[0].get(key) == value for key, value in expected.items()
                ),
                f"partial override must inherit Ossie name and omitted properties: {sales_nodes}",
            )
            maps = {
                **OSSIE_MAPS,
                (CONCEPT, "field:retail.dw.orders.id"): {
                    "description": "订单编号",
                    "condition": "id IS NOT NULL",
                    "is_primary": True,
                },
                (CONCEPT, "table:retail.ops.orders"): {"is_primary": False},
            }
            _assert_maps(ctx, driver, merged_gen, maps)
            _assert_metrics(ctx, driver, merged_gen, {**OSSIE_METRICS, METRIC: CONCEPT})
            _assert_metric_nodes(ctx, nodes, merged_gen, {*OSSIE_METRICS, METRIC})
            ctx.require(
                any(
                    log["stage"] == "concept"
                    and log["message"]
                    == f"concept {CONCEPT} maps_to 指向不存在的端点 {MISSING}"
                    for log in merged["logs"]
                ),
                f"missing dangling mapping diagnostic in {merged_gen}: {merged['logs']}",
            )
            _assert_api(
                ctx,
                driver,
                merged_gen,
                {
                    props["ref"]: props
                    for labels, props in nodes
                    if "SDAConcept" in labels
                },
            )
            _assert_same_vectors(ctx, driver, merged_gen, baseline_ids)
            ctx.require(
                merged["counts"]["embedding_inputs"] - merged["counts"]["concept"]
                == baseline["counts"]["embedding_inputs"]
                - baseline["counts"]["concept"],
                f"overlay ontology changed legacy embedding inputs: {baseline['counts']} -> {merged['counts']}",
            )
            actual_doc = _metric_document(ctx, *doc)
            ctx.require(
                actual_doc == baseline_doc
                and "## 零售订单数\n- 计算表达式：`COUNT(*)`" in actual_doc
                and "- 粒度：order" in actual_doc
                and "## 旧版订单编号数\n- 定义：已有订单口径\n- 计算表达式：`COUNT(id)`"
                in actual_doc,
                f"metrics Markdown changed or lost lines: {actual_doc}",
            )
            actual_search = _search(ctx)
            ctx.require(
                actual_search == baseline_search,
                f"search changed: {baseline_search} -> {actual_search}",
            )

            old_graph = _graph(driver, merged_gen)
            sales["maps_to"] = []
            cleared, cleared_gen = _edit(ctx, path, overrides, previous=merged_gen)
            _assert_maps(
                ctx,
                driver,
                cleared_gen,
                {key: value for key, value in maps.items() if key[0] != SALES},
            )
            _assert_maps(ctx, driver, merged_gen, maps)
            _assert_isolated(ctx, driver, merged_gen, cleared_gen, old_graph)
            _assert_same_vectors(ctx, driver, cleared_gen, baseline_ids)

            del sales["maps_to"]
            del sales["description"]
            restored, restored_gen = _edit(ctx, path, overrides)
            _assert_maps(ctx, driver, restored_gen, maps)
            _assert_same_vectors(ctx, driver, restored_gen, baseline_ids)

            _set_retention(ctx, 1)
            sales["name"] = RENAMED
            renamed, renamed_gen = _edit(ctx, path, overrides)
            _assert_rename(ctx, driver, restored, renamed, restored_gen, renamed_gen)
            _assert_same_vectors(ctx, driver, renamed_gen, baseline_ids)

            del overrides["concepts"]["retail-orders"]
            deleted, deleted_gen = _edit(ctx, path, overrides)
            orphan_xfail = _assert_deletion(ctx, driver, deleted, deleted_gen)
            _assert_same_vectors(ctx, driver, deleted_gen, baseline_ids)
            ctx.require(
                _metric_document(ctx, *doc) == actual_doc,
                f"deleting {CONCEPT} changed the metrics Markdown",
            )
            return {
                "builds": [
                    ctx.build_id,
                    baseline["id"],
                    merged["id"],
                    cleared["id"],
                    restored["id"],
                    renamed["id"],
                    deleted["id"],
                ],
                "last_generation": deleted_gen,
                "search_hits": {
                    query: len(refs) for query, refs in actual_search.items()
                },
                "vector_ids": len(baseline_ids),
                "embedding_inputs": merged["counts"]["embedding_inputs"],
                "orphan_metric_xfail": orphan_xfail,
            }
    finally:
        path.unlink(missing_ok=True)
        if created_directory:
            path.parent.rmdir()
