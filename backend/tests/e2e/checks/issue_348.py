"""Exercise catalog-aware reads against the isolated issue 348 fixture."""


def check_table_details_and_dimension_lookup(ctx):
    ambiguous = ctx.rest.get("/api/v1/tables/i348shop/orders")
    ctx.require(
        ambiguous.status_code == 422, f"expected ambiguity: {ambiguous.status_code}"
    )
    detail = ambiguous.json()["detail"]
    ctx.require(
        {item["catalog"] for item in ambiguous.json()["candidates"]}
        == {"hive", "internal"},
        f"wrong structured candidates: {ambiguous.text}",
    )
    ctx.require(
        "hive.i348shop.orders" in detail and "internal.i348shop.orders" in detail,
        f"missing candidates: {detail}",
    )
    for catalog in ("hive", "internal"):
        response = ctx.rest.get(
            "/api/v1/tables/i348shop/orders", params={"catalog": catalog}
        )
        ctx.require(
            response.status_code == 200 and response.json()["catalog"] == catalog,
            f"wrong table: {response.text}",
        )
        for value_catalog in ("hive", "internal"):
            values = ctx.mcp_call(
                "lookup_dim_values",
                {
                    "table": f"{catalog}.i348shop.orders",
                    "field": "code",
                    "keyword": f"{value_catalog}_only",
                },
            )
            expected = [f"{catalog}_only"] if catalog == value_catalog else []
            ctx.require(
                [value["value"] for value in values] == expected,
                f"wrong values: {values}",
            )
    single = ctx.rest.get("/api/v1/tables/i348single/orders")
    ctx.require(
        single.status_code == 200 and single.json()["catalog"] == "hive",
        f"single table: {single.text}",
    )
    result = ctx.mcp.call_tool(
        "lookup_dim_values", {"table": "i348shop.orders", "keyword": "hive_only"}
    )
    message = " ".join(getattr(item, "text", "") for item in result.content)
    ctx.require(
        result.isError
        and "hive.i348shop.orders" in message
        and "internal.i348shop.orders" in message,
        f"missing ambiguity: {message}",
    )
    defaults = ctx.mcp_call(
        "lookup_dim_values", {"table": "i348default.orders", "keyword": "hive_only"}
    )
    ctx.require(defaults == [], f"default catalog mixed with hive: {defaults}")
    default_table = ctx.rest.get("/api/v1/tables/i348default/orders")
    ctx.require(
        default_table.status_code == 200 and not default_table.json().get("catalog"),
        f"wrong default: {default_table.text}",
    )
    return {"detail_candidates": detail}
