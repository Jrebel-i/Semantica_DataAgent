"""Check Concept alias retrieval and confidence on real Neo4j and Milvus."""

from checks.issue_426 import EVENTS, OPS, SALES

SHARED_ALIAS = "订单"
CONCEPT_NAME = "orders"
ORDERS_TABLE = "table:retail.dw.orders"


def _search(ctx, query, top_k, scope="all"):
    response = ctx.rest.get(
        "/api/v1/search",
        params={"query": query, "scope": scope, "top_k": top_k},
    )
    ctx.require(
        response.is_success,
        f"{query!r}: HTTP {response.status_code}: {response.text}",
    )
    return response.json()


def _by_ref(rows):
    return {row["ref"]: row for row in rows}


def _require_alias_hit(ctx, hit, query, label):
    ctx.require(
        "alias" in hit["sources"],
        f"{label} {query!r} missed the alias source: {hit}",
    )
    ctx.require(
        hit["confidence"] == "medium",
        f"{label} {query!r} shared an alias but was not capped at medium: {hit}",
    )


def check_concept_alias_scope_and_confidence(ctx):
    ctx.require(
        ctx.build.get("status") == "succeeded",
        f"ontology fixture did not build: {ctx.build}",
    )
    shared = _search(ctx, SHARED_ALIAS, 10)
    hits = _by_ref(shared)
    for ref in (SALES, EVENTS):
        ctx.require(ref in hits, f"synonym or name alias missed {ref}: {shared}")
        _require_alias_hit(ctx, hits[ref], SHARED_ALIAS, "concept")

    table = hits.get(ORDERS_TABLE)
    ctx.require(table is not None, f"missing {ORDERS_TABLE}: {shared}")
    ctx.require(
        {"fulltext", "vector"} <= set(table["sources"]),
        f"{ORDERS_TABLE} should hit fulltext and vector: {table}",
    )
    ctx.require(
        table["confidence"] == "medium",
        f"shared alias did not cap the dual-channel table: {table}",
    )

    [top] = _search(ctx, SHARED_ALIAS, 1)
    ctx.require(
        top["type"] == "concept" and "alias" in top["sources"],
        f"top_k=1 did not return the shared Concept alias: {top}",
    )
    ctx.require(
        top["confidence"] == "medium",
        f"top_k=1 shared alias was not capped at medium: {top}",
    )

    named = _by_ref(_search(ctx, CONCEPT_NAME, 10))
    for ref in (SALES, OPS):
        ctx.require(ref in named, f"Concept name alias missed {ref}: {named.get(ref)}")
        _require_alias_hit(ctx, named[ref], CONCEPT_NAME, "concept name")

    fields = _by_ref(_search(ctx, SHARED_ALIAS, 10, scope="fields"))
    for ref in (SALES, EVENTS):
        ctx.require(ref in fields, f"fields scope dropped Concept {ref}: {fields}")
        _require_alias_hit(ctx, fields[ref], SHARED_ALIAS, "fields concept")

    tables = _search(ctx, SHARED_ALIAS, 10, scope="tables")
    ctx.require(
        tables and all(row["type"] == "table" for row in tables),
        f"tables scope returned non-table hits: {tables}",
    )
    ctx.require(
        all("alias" not in row["sources"] for row in tables),
        f"tables scope returned an alias source: {tables}",
    )

    mcp_hits = ctx.mcp_call(
        "search_knowledge",
        {"query": SHARED_ALIAS, "scope": "all", "top_k": 10},
    )
    ctx.require(isinstance(mcp_hits, list), f"MCP search returned {type(mcp_hits)}")
    mcp = _by_ref(mcp_hits)
    for ref in (SALES, EVENTS):
        ctx.require(ref in mcp, f"MCP alias query missed {ref}: {mcp_hits}")
        _require_alias_hit(ctx, mcp[ref], SHARED_ALIAS, "MCP concept")

    return {
        "shared_alias_concepts": [SALES, EVENTS],
        "scores": {
            row["ref"]: {"score": round(row["score"], 6), "sources": row["sources"]}
            for row in shared
        },
        "dual_channel_table": {
            "ref": table["ref"],
            "sources": table["sources"],
            "confidence": table["confidence"],
        },
        "top_k_one": {
            "ref": top["ref"],
            "sources": top["sources"],
            "confidence": top["confidence"],
        },
        "mcp_alias_refs": [SALES, EVENTS],
        "fields_scope_refs": [SALES, EVENTS],
        "tables_scope_refs": [row["ref"] for row in tables],
    }
