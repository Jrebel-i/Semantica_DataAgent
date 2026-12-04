"""Verify tables and fields mapping recall through REST and MCP (#582)."""

FLIGHT = "table:flights.flight"
SALES_CARRIER = "field:flights.flight.sales_carrier"
OPERATING_CARRIER = "field:flights.flight.operating_carrier"
CARRIER = "concept:carrier"
DIRECT = "concept:carrier_table"
PRIMARY_MAPPING = {
    "name": "承运人",
    "concept_ref": CARRIER,
    "description": "销售承运人",
    "condition": "sales_flag = 1",
    "is_primary": True,
}
DIRECT_MAPPING = {
    "name": "承运人表",
    "concept_ref": DIRECT,
    "description": "承运人所在航班表",
    "condition": "flight_no IS NOT NULL",
    "is_primary": False,
}


def _search_both(ctx, query, scope, top_k):
    params = {"query": query, "scope": scope, "top_k": top_k}
    response = ctx.rest.get("/api/v1/search", params=params)
    ctx.require(response.is_success, f"{params}: HTTP {response.status_code}")
    return {
        "REST": response.json(),
        "MCP": ctx.mcp_call("search_knowledge", params),
    }


def _require_table(ctx, rows, ref, match, context):
    refs = [row["ref"] for row in rows]
    ctx.require(all(value.startswith("table:") for value in refs), f"{context}: {refs}")
    found = next((row for row in rows if row["ref"] == ref), None)
    ctx.require(found is not None, f"{context}: missing {ref} in {refs}")
    ctx.require(match in found["concept_matches"], f"{context}: {found}")
    return found


def check_concept_names_and_synonyms(ctx):
    results = {}
    for query, match in (
        ("承运人表", DIRECT_MAPPING),
        ("航司表", DIRECT_MAPPING),
        ("承运人", PRIMARY_MAPPING),
        ("航司", PRIMARY_MAPPING),
    ):
        results[query] = {}
        for entry, rows in _search_both(ctx, query, "tables", 10).items():
            found = _require_table(ctx, rows, FLIGHT, match, (entry, query))
            ctx.require("graph" in found["sources"], f"{entry}, {query}: {found}")
            ctx.require("alias" not in found["sources"], f"{entry}, {query}: {found}")
            results[query][entry] = found["sources"]
    return results


def check_business_and_field_comment(ctx):
    results = {}
    for query in ("销售承运人", "销售承运人代码"):
        results[query] = {}
        for entry, rows in _search_both(ctx, query, "tables", 10).items():
            found = _require_table(ctx, rows, FLIGHT, PRIMARY_MAPPING, (entry, query))
            results[query][entry] = found["ref"]

    for entry, rows in _search_both(ctx, "销售承运人代码", "fields", 1).items():
        ctx.require(
            len(rows) == 1 and rows[0]["ref"] in {SALES_CARRIER, OPERATING_CARRIER},
            f"{entry} field comment top hit: {rows}",
        )
        ctx.require(
            any(
                match["concept_ref"] == CARRIER for match in rows[0]["concept_matches"]
            ),
            f"{entry} field lost carrier mapping: {rows}",
        )
        results["销售承运人代码"][f"{entry} fields top_k=1"] = rows[0]["ref"]

    for entry, rows in _search_both(ctx, "销售承运人代码", "fields", 10).items():
        found = {row["ref"]: row for row in rows}
        for ref in (SALES_CARRIER, CARRIER):
            ctx.require(
                ref in found and PRIMARY_MAPPING in found[ref]["concept_matches"],
                f"{entry} fields lost {ref} mapping: {rows}",
            )
    return results


def check_shared_alias_and_exact_priority(ctx):
    results = {}
    for entry, rows in _search_both(ctx, "承运人", "tables", 50).items():
        found = _require_table(ctx, rows, FLIGHT, PRIMARY_MAPPING, (entry, "共享别名"))
        ctx.require(
            "graph" in found["sources"]
            and ({"vector", "fulltext"} & set(found["sources"]))
            and found["confidence"] == "medium",
            f"{entry} shared alias confidence: {found}",
        )
        results[entry] = {"shared_alias": found["confidence"]}

    for entry, rows in _search_both(ctx, "航司表", "tables", 1).items():
        _require_table(ctx, rows, FLIGHT, DIRECT_MAPPING, (entry, "top_k=1"))
        ctx.require(len(rows) == 1, f"{entry} top_k=1: {rows}")
        results[entry]["top_k_one"] = rows[0]["ref"]

    for entry, rows in _search_both(ctx, "flight", "tables", 5).items():
        _require_table(ctx, rows, FLIGHT, PRIMARY_MAPPING, (entry, "精确表名"))
        ctx.require(
            rows[0]["ref"] == FLIGHT and "exact" in rows[0]["sources"],
            f"{entry} exact table first: {rows}",
        )
        results[entry]["exact_first"] = rows[0]["ref"]
    return results
