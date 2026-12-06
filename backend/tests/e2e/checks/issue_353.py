"""Search acceptance checks against the test stores and demo snapshot."""

from uuid import uuid4

from neo4j import GraphDatabase

from semantica_dataagent import knowledge_fulltext


def _search(ctx, query, *, scope="tables", top_k=5):
    response = ctx.rest.get(
        "/api/v1/search", params={"query": query, "scope": scope, "top_k": top_k}
    )
    ctx.require(response.is_success, f"{query!r}: HTTP {response.status_code}")
    return response.json()


def check_cross_project_fulltext(ctx):
    ctx.require(ctx.generation.startswith("i353"), "use --generation-prefix i353_")
    run_id = uuid4().hex
    foreign = f"i353_b_{run_id}"
    term = f"i353term{run_id}"
    target = f"document:i353_{run_id}#chunk-1"
    config = ctx.config
    with GraphDatabase.driver(
        config.neo4j_uri, auth=(config.neo4j_user, ctx.runtime.password)
    ) as driver:
        try:
            driver.execute_query(
                """CREATE (:SDAEntity:SDAChunk {generation:$generation, ref:$target,
                            content:$content, i353_fixture:$run_id})
                   WITH 1 AS ignored
                   UNWIND range(1, 64) AS i
                   CREATE (:SDAEntity:SDAChunk {generation:$foreign,
                            ref:$foreign + ':' + toString(i),
                            content:$term, i353_fixture:$run_id})""",
                generation=ctx.generation,
                target=target,
                content=f"{term} " + "other words " * 40,
                term=term,
                foreign=foreign,
                run_id=run_id,
            )
            driver.execute_query(
                "CALL db.index.fulltext.awaitEventuallyConsistentIndexRefresh()"
            )
            rows, _, _ = driver.execute_query(
                f"""{knowledge_fulltext.read_index_clause()}
                   CALL db.index.fulltext.queryNodes(knowledgeIndex, $term, {{limit:50}})
                   YIELD node RETURN node.generation AS generation""",
                knowledge_v1=knowledge_fulltext.INDEX_V1,
                knowledge_v2=knowledge_fulltext.INDEX_V2,
                knowledge_v3=knowledge_fulltext.INDEX_V3,
                term=term,
            )
            ctx.require(
                len(rows) == 50 and all(row["generation"] == foreign for row in rows),
                "fixture must fill the old global top 50 with foreign hits",
            )
            hits = _search(ctx, term, scope="docs", top_k=1)
            refs = [hit["ref"] for hit in hits]
            ctx.require(refs == [target], f"local fulltext result missing: {refs}")
            ctx.require(
                hits[0]["sources"] == ["fulltext"], f"unexpected sources: {hits}"
            )
        finally:
            driver.execute_query(
                """MATCH (n:SDAChunk {i353_fixture:$run_id})
                   WHERE n.generation IN $generations DETACH DELETE n""",
                run_id=run_id,
                generations=[ctx.generation, foreign],
            )
            rows, _, _ = driver.execute_query(
                "MATCH (n:SDAChunk {i353_fixture:$run_id}) RETURN count(n) AS remaining",
                run_id=run_id,
            )
            ctx.require(rows[0]["remaining"] == 0, "search fixture cleanup failed")
    return {"foreign_hits": 64, "refs": refs}


def check_exact_table_first(ctx):
    hits = _search(ctx, "shop.inventory")
    refs = [hit["ref"] for hit in hits]
    ctx.require(
        refs and refs[0] == "table:shop.inventory" and "exact" in hits[0]["sources"],
        f"exact table must rank first: {refs}",
    )
    return {"refs": refs}


def check_demo_recall(ctx):
    expected = {
        "库存周转": "table:shop.inventory",
        "客户分群": "table:shop.customer_segments",
        "退款原因": "table:shop.refunds",
        "销售额": "table:shop.orders",
        "供应商": "table:shop.suppliers",
    }
    results = {term: [hit["ref"] for hit in _search(ctx, term)] for term in expected}
    for term, refs in results.items():
        ctx.logger.line(f"{term}: {refs}")
    ctx.require(
        expected["库存周转"] in results["库存周转"][:2],
        "inventory turnover table must rank in the first two",
    )
    for term, ref in expected.items():
        ctx.require(ref in results[term], f"{term!r} missed {ref}: {results[term]}")
    return results


def check_reserved_words(ctx):
    return {
        term: [hit["ref"] for hit in _search(ctx, term, scope="all")]
        for term in ("AND", "OR", "NOT", "库存 AND OR NOT")
    }


def check_dimension_reserved_words(ctx):
    ctx.require(ctx.generation.startswith("i353"), "use --generation-prefix i353_")
    run_id = uuid4().hex
    term = f"i353dim{run_id}"
    field = "reserved_word"
    operators = ("AND", "OR", "NOT")
    value = f"{term} AND OR NOT tail"
    row = {
        "value": value,
        "normalized": value,
        "ref": f"dimension_value:shop.orders.{field}.{run_id}",
    }
    config = ctx.config
    with GraphDatabase.driver(
        config.neo4j_uri, auth=(config.neo4j_user, ctx.runtime.password)
    ) as driver:
        try:
            driver.execute_query(
                """UNWIND $rows AS row
                   CREATE (:SDAEntity:SDADimensionValue {
                       generation:$generation, database:'shop', table:'orders',
                       field:$field, value:row.value, normalized:row.normalized,
                       aliases:[], ref:row.ref, i353_fixture:$run_id})""",
                rows=[row],
                generation=ctx.generation,
                field=field,
                run_id=run_id,
            )
            driver.execute_query(
                "CALL db.index.fulltext.awaitEventuallyConsistentIndexRefresh()"
            )
            returned = {}
            for operator in operators:
                hits = ctx.mcp_call(
                    "lookup_dim_values",
                    {
                        "table": "shop.orders",
                        "field": field,
                        "keyword": f"{term} {operator}",
                    },
                )
                ctx.require(
                    any(hit["value"] == value for hit in hits),
                    f"{operator}: wrong dimension hits: {hits}",
                )
                ctx.require(
                    any(hit["match"] == "fulltext" for hit in hits),
                    f"{operator}: expected fulltext match: {hits}",
                )
                returned[operator] = [hit["value"] for hit in hits]
        finally:
            driver.execute_query(
                """MATCH (n:SDADimensionValue {i353_fixture:$run_id})
                   WHERE n.generation = $generation DETACH DELETE n""",
                run_id=run_id,
                generation=ctx.generation,
            )
            rows, _, _ = driver.execute_query(
                "MATCH (n:SDADimensionValue {i353_fixture:$run_id}) "
                "RETURN count(n) AS remaining",
                run_id=run_id,
            )
            ctx.require(rows[0]["remaining"] == 0, "dimension fixture cleanup failed")
    return returned
