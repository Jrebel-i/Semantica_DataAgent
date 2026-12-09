"""Verify document-only and physical builds against real stores."""


def check_build_storage(ctx):
    from neo4j import GraphDatabase
    from pymilvus import MilvusClient

    build = ctx.rest.get(f"/api/v1/builds/{ctx.build_id}").json()
    counts = build["counts"]
    document_only = not (ctx.source_dir / "tables.json").exists()
    assert build["status"] == "succeeded"
    with GraphDatabase.driver(
        ctx.config.neo4j_uri, auth=(ctx.config.neo4j_user, ctx.runtime.password)
    ) as driver:
        rows, _, _ = driver.execute_query(
            "MATCH (n:SDAEntity {generation:$generation}) RETURN "
            "count(CASE WHEN n:SDADocument THEN 1 END) AS documents, "
            "count(CASE WHEN n:SDATable THEN 1 END) AS tables, "
            "count(CASE WHEN n:SDALineageTable THEN 1 END) AS lineage",
            generation=ctx.generation,
        )
    graph = dict(rows[0])
    client = MilvusClient(uri=ctx.config.milvus_uri)
    collection = "sda_" + ctx.generation
    client.flush(collection)
    stats = client.get_collection_stats(collection)
    client.close()
    hits = ctx.mcp_call(
        "search_knowledge", {"query": "销售额", "scope": "docs", "top_k": 5}
    )
    assert (
        graph["documents"] > 0
        and any("vector" in hit["sources"] for hit in hits)
        and stats["row_count"] > 0
    ), (graph, len(hits), stats)
    if document_only:
        assert all(counts[k] == 0 for k in ("table", "field", "lineage"))
        assert graph["tables"] == graph["lineage"] == 0
        assert any(
            "纯文档模式（无 DTB 数据）" in item["message"] for item in build["logs"]
        )
    else:
        assert counts["table"] > 0 and counts["field"] > 0 and graph["tables"] > 0
    return {
        "mode": "document" if document_only else "tables",
        "counts": counts,
        "graph": graph,
        "milvus_rows": stats["row_count"],
        "document_hits": len(hits),
    }
