"""Verify metric recall through REST against the test Neo4j and Milvus."""

import json
from contextlib import closing

from checks.issue_423 import _build
from checks.issue_426 import _current_generation
from checks.issue_429 import _set_retention
from neo4j import GraphDatabase
from pymilvus import MilvusClient

from semantica_dataagent.knowledge_fulltext import INDEX_V3
from semantica_dataagent.semantic_overrides import (
    OVERRIDE_METRICS_DOC_PATH,
    commit_override_changes,
    write_override_document_locked,
)
from semantica_dataagent.source_directory import repository

DOC = "document:issue-639/rules.md"
CONCEPT = "concept:i639-orders"
NAME = "已确认预订总数"
ORPHAN = "metric:i639-orphan"
STANDALONE = "metric:i639-standalone"
UNNAMED = "metric:i639-unnamed"
LINKED = "metric:i639-linked"
FIELD = "field:shop.orders.created_at"
DOC_ONLY = {"i639-orphan": ORPHAN, "i639-standalone": STANDALONE}
EXPRESSION_TERM = "927439639"
GRAIN = {"entity_keys": [], "time": None}


def _search(ctx, query, scope="metrics", **params):
    response = ctx.rest.get(
        "/api/v1/search", params={"query": query, "scope": scope, **params}
    )
    response.raise_for_status()
    return response.json()


def _write_overrides(ctx, document):
    message = "e2e issue-639 write model overrides"
    with repository(ctx.source_dir) as root:
        written = write_override_document_locked(
            root,
            document,
            owner="overrides_adapter",
            commit_message=message,
            replace=True,
        )
        commit_override_changes(root, written, message=message, author="e2e")


def _hit(ctx, query, ref, source, *, scope="metrics", **params):
    hits = _search(ctx, query, scope, **params)
    hit = next((item for item in hits if item["ref"] == ref), {})
    ctx.require(
        source in hit.get("sources", []) and hit.get("type") == ref.split(":")[0],
        f"{query}: expected {source} to recall {ref}: {hits}",
    )
    return hit


def _metric_vectors(client, generation):
    return {
        row["id"]: row["metadata"]
        for row in client.query(
            collection_name=f"sda_{generation}",
            filter='metadata["scope"] == "metrics"',
            output_fields=["id", "metadata"],
            consistency_level="Strong",
        )
    }


def _drop_document(driver, client, generation):
    # Model a disabled metrics.md recall channel by removing only its lexical,
    # vector and graph entry points from this disposable generation.
    rows, _, _ = driver.execute_query(
        """MATCH (d:SDADocument {generation:$generation, path:$path})
        OPTIONAL MATCH (d)-[:HAS_CHUNK]->(c:SDAChunk {generation:$generation})
        WITH d, collect(c) AS chunks, collect(c.ref) AS refs
        FOREACH (c IN chunks | DETACH DELETE c)
        DETACH DELETE d
        RETURN refs""",
        generation=generation,
        path=OVERRIDE_METRICS_DOC_PATH,
    )
    (row,) = rows
    client.delete(collection_name=f"sda_{generation}", ids=row["refs"])
    return row["refs"]


def _assert_qualified_recall(ctx):
    _hit(ctx, NAME, ORPHAN, "fulltext", scope="all", category="issue-639", top_k=1)
    _hit(ctx, NAME, ORPHAN, "vector", scope="all", category="issue-639")
    ctx.require(
        not any(
            item["type"] == "metric"
            for item in _search(ctx, NAME, "all", category="unrelated")
        ),
        "metrics leaked across categories",
    )
    invalid = ctx.rest.get(
        "/api/v1/search",
        params={"query": NAME, "scope": "metrics", "category": "issue-639"},
    )
    ctx.require(
        invalid.status_code == 422, f"category+metrics accepted: {invalid.text}"
    )


def _assert_fulltext_limit(ctx, driver, generation):
    # Give both foreign-generation and wrong-category hits higher relevance.
    for decoy_generation, category in (
        (ctx.generation, "issue-639"),
        (generation, "unrelated"),
    ):
        driver.execute_query(
            """UNWIND range(1, 6) AS id
            CREATE (:SDAEntity:SDAMetricDefinition {generation:$generation,
                ref:'metric:i639-decoy-' + toString(id),
                name:$term, description:$term, expression:$term,
                evidence_categories:[$category]})""",
            generation=decoy_generation,
            category=category,
            term=EXPRESSION_TERM,
        )
    rows, _, _ = driver.execute_query(
        """CALL db.index.fulltext.queryNodes($index, $term, {limit:3})
        YIELD node RETURN node.ref AS ref""",
        index=INDEX_V3,
        term=EXPRESSION_TERM,
    )
    ctx.require(
        len(rows) == 3
        and all(row["ref"].startswith("metric:i639-decoy-") for row in rows),
        f"fulltext limit control did not fill with decoys: {rows}",
    )
    _hit(
        ctx,
        EXPRESSION_TERM,
        ORPHAN,
        "fulltext",
        scope="all",
        category="issue-639",
        top_k=1,
    )


def _assert_vector_generation(ctx, client, generation):
    collection = f"sda_{generation}"
    (row,) = client.get(
        collection,
        ORPHAN,
        output_fields=["id", "vector", "metadata"],
        consistency_level="Strong",
    )
    foreign_ref = "metric:i639-foreign-vector"
    client.insert(
        collection,
        [
            {
                **row,
                "id": foreign_ref,
                "metadata": {
                    **row["metadata"],
                    "ref": foreign_ref,
                    "generation": ctx.generation,
                },
            }
        ],
    )
    try:
        ctx.require(
            client.get(collection, foreign_ref, consistency_level="Strong"),
            "no foreign vector",
        )
        hits = _search(ctx, NAME)
        ctx.require(
            foreign_ref not in {hit["ref"] for hit in hits}
            and any(
                hit["ref"] == ORPHAN and "vector" in hit["sources"] for hit in hits
            ),
            f"vector generation fence failed: {hits}",
        )
    finally:
        client.delete(collection_name=collection, ids=[foreign_ref])


def check_metric_recall(ctx):
    concepts = ctx.source_dir / "concepts.json"
    metrics = ctx.source_dir / "metric_definitions.json"
    override_heads = ctx.source_dir / "model" / "revisions" / "heads" / "overrides"
    directory = ctx.source_dir / "knowledge" / "issue-639"
    ctx.require(
        not any(
            p.exists() or p.is_symlink()
            for p in (concepts, metrics, override_heads, directory)
        ),
        "use a disposable source without this check's fixture paths",
    )
    _set_retention(ctx, 4)
    directory.mkdir()
    (directory / "rules.md").write_text(
        "# 预订规则\n只计确认的预订。\n", encoding="utf-8"
    )
    concepts.write_text(
        json.dumps([{"ref": CONCEPT, "name": "预订业务分类", "synonyms": ["业务乙"]}]),
        encoding="utf-8",
    )
    metrics.write_text(
        json.dumps(
            [
                {
                    "ref": UNNAMED,
                    "dialect": "hive",
                    "expression": "COUNT(*)",
                    "grain": GRAIN,
                },
                {
                    "ref": LINKED,
                    "dialect": "hive",
                    "expression": "COUNT(created_at)",
                    "concept_ref": CONCEPT,
                    "name": "日预订频数",
                    "grain": {
                        "entity_keys": [],
                        "time": {"field_ref": FIELD, "unit": "day", "timezone": "UTC"},
                    },
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    entries = {
        "metrics": {
            "i639-orphan": {
                "name": NAME,
                "concept_ref": "i639-absent",
                "dialect": "hive",
                "expression": f"SUM({EXPRESSION_TERM})",
                "evidence": [{"attribute": "expression", "doc_ref": DOC}],
            },
            "i639-standalone": {
                "name": "无关联累计预订",
                "dialect": "hive",
                "expression": "COUNT(*)",
            },
        }
    }
    _write_overrides(ctx, entries)
    _build(ctx, "full")
    full = _current_generation(ctx)

    with (
        GraphDatabase.driver(
            ctx.config.neo4j_uri, auth=(ctx.config.neo4j_user, ctx.runtime.password)
        ) as driver,
        closing(MilvusClient(uri=ctx.config.milvus_uri, timeout=30)) as client,
    ):
        ctx.require(
            not _metric_vectors(client, ctx.generation),
            "initial generation unexpectedly has metric vectors",
        )
        hit = _hit(ctx, NAME, ORPHAN, "exact", top_k=1)
        ctx.require(
            hit["concept_ref"] == "concept:i639-absent", f"lost declared ref: {hit}"
        )
        _hit(ctx, EXPRESSION_TERM, ORPHAN, "fulltext")
        _assert_fulltext_limit(ctx, driver, full)
        _assert_vector_generation(ctx, client, full)
        _hit(ctx, "业务乙", LINKED, "graph")
        _hit(ctx, "created_at", LINKED, "graph")
        _hit(ctx, "日预订频数", FIELD, "graph", scope="all", top_k=50)
        _assert_qualified_recall(ctx)
        before = _metric_vectors(client, full)
        ctx.require(
            set(before) == {ORPHAN, STANDALONE, UNNAMED, LINKED}, f"vectors: {before}"
        )
        ctx.require(
            all(v["generation"] == full for v in before.values()),
            "metric vectors have the wrong generation metadata",
        )

        # Simulate an existing deployment with structure but pre-#639 vectors.
        client.delete(collection_name=f"sda_{full}", ids=list(before))
        ctx.require(
            not _metric_vectors(client, full), "pre-backfill vector simulation failed"
        )
        removed = _drop_document(driver, client, full)
        ctx.require(removed, "metrics.md had no chunks to exclude")
        for key, ref in DOC_ONLY.items():
            _hit(ctx, key, ref, "alias", scope="all", top_k=10)
        ctx.logger.line(
            f"document-only metric inventory={json.dumps(DOC_ONLY, sort_keys=True)}"
        )

        # Change a single source. The incremental publication must backfill
        # unchanged definitions and fence off retained old graph nodes.
        entries["metrics"]["i639-orphan"]["expression"] = "SUM(927439640)"
        _write_overrides(ctx, entries)
        _build(ctx, "incremental")
        incremental = _current_generation(ctx)
        ctx.require(
            full != incremental, "incremental build did not publish a new generation"
        )
        after = _metric_vectors(client, incremental)
        ctx.require(
            set(after) == set(before)
            and all(v["generation"] == incremental for v in after.values()),
            f"incremental metric backfill incomplete: {after}",
        )
        ctx.require(
            not _metric_vectors(client, full),
            "backfill changed the retained generation",
        )
        ctx.require(
            not any(
                h["generation"] != incremental for h in _search(ctx, EXPRESSION_TERM)
            ),
            "search leaked a retired generation",
        )
        old = _search(ctx, EXPRESSION_TERM)
        ctx.require(
            all(h["ref"] != ORPHAN or "fulltext" not in h["sources"] for h in old),
            f"old expression leaked through the shared fulltext index: {old}",
        )
        _hit(ctx, "927439640", ORPHAN, "fulltext")
        _assert_qualified_recall(ctx)
        for query in ("i639-unnamed", UNNAMED):
            hit = _hit(ctx, query, UNNAMED, "alias")
            ctx.require(hit["grain"] == GRAIN, f"grain was not decoded: {hit}")
        ctx.require(
            _drop_document(driver, client, incremental),
            "incremental metrics.md missing",
        )
        _hit(ctx, NAME, ORPHAN, "exact", scope="all")
        _hit(ctx, "无关联累计预订", STANDALONE, "exact", scope="all")
