"""Document chunk scope and docs-only graph expansion checks (#583)."""

from __future__ import annotations


def _search(ctx, query, scope, top_k):
    response = ctx.rest.get(
        "/api/v1/search",
        params={"query": query, "scope": scope, "top_k": top_k},
    )
    ctx.require(
        response.is_success,
        f"{query!r}: HTTP {response.status_code}: {response.text}",
    )
    return response.json()


def check_graph_recalled_document_chunk(ctx):
    rows = _search(ctx, "shop.orders", "all", 100)
    chunks = [
        row
        for row in rows
        if row["ref"].startswith("document:")
        and "#chunk-" in row["ref"]
        and "graph" in row["sources"]
    ]
    ctx.require(
        chunks,
        f"graph expansion did not keep any document chunk: {[row['ref'] for row in rows]}",
    )
    return {"chunks": {row["ref"]: row["sources"] for row in chunks}}


def check_docs_scope_skips_graph_expansion(ctx):
    from semantica_dataagent import knowledge

    values = {
        **ctx.runtime.settings,
        "neo4j_password": ctx.runtime.password,
        "knowledge_generation": ctx.generation,
        "_project_type": "warehouse",
        "_project_id": "default",
        "rerank_enabled": "false",
    }
    queries = []
    original_settings = knowledge.settings
    original_readable = knowledge.project_context.generation_is_readable
    original_execute = knowledge.execute

    def settings(*_args):
        return values

    def execute(store, query, parameters):
        queries.append(query)
        return original_execute(store, query, parameters)

    knowledge.settings = settings
    knowledge.project_context.generation_is_readable = lambda *_: True
    knowledge.execute = execute
    try:
        hits = knowledge.search("销售额", "docs", 10)
    finally:
        knowledge.settings = original_settings
        knowledge.project_context.generation_is_readable = original_readable
        knowledge.execute = original_execute

    ctx.require(hits, "docs search returned no hits, so the skip check is vacuous")
    graph_queries = [query for query in queries if "MATCH (seed:SDAEntity" in query]
    lexical_queries = [
        query for query in queries if "db.index.fulltext.queryNodes" in query
    ]
    ctx.require(
        len(lexical_queries) == 1,
        f"docs search should issue one lexical query, got {len(lexical_queries)}",
    )
    ctx.require(
        not graph_queries,
        f"docs search issued {len(graph_queries)} graph expansion queries",
    )
    return {
        "hits": len(hits),
        "neo4j_queries": len(queries),
        "graph_queries": len(graph_queries),
        "lexical_queries": len(lexical_queries),
    }
