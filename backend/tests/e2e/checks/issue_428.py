"""Verify the REST data used by the read-only business terms UI."""

from urllib.parse import quote

from checks.issue_426 import CONCEPT, METRIC, SALES

CONCEPTS = "/api/v1/concepts"


def check_business_term_data(ctx):
    params = {"project": "default"}
    listing = ctx.rest.get(CONCEPTS, params={**params, "page": 1, "page_size": 200})
    listing.raise_for_status()
    data = listing.json()
    sources = {item["ref"]: item["source"] for item in data["items"]}
    ctx.require(
        data["total"] == len(sources) == 4
        and sources.get(CONCEPT) == "overrides"
        and sources.get(SALES) == "ossie",
        f"unexpected business term tree data: {data}",
    )

    response = ctx.rest.get(f"{CONCEPTS}/{quote(CONCEPT, safe='')}", params=params)
    response.raise_for_status()
    detail = response.json()
    ctx.require("交易" in detail["synonyms"], "expected retail synonym")
    preferred = detail["maps_to"][0]
    ctx.require(
        preferred["ref"] == "field:retail.dw.orders.id"
        and preferred["name"] == "retail.dw.orders.id"
        and preferred["is_primary"]
        and preferred["description"] == "订单编号"
        and preferred["condition"] == "id IS NOT NULL",
        f"wrong preferred field data: {preferred}",
    )
    metric = next(item for item in detail["metrics"] if item["ref"] == METRIC)
    ctx.require(
        metric["expression"].startswith("COUNT(*)")
        and metric["dialect"] == "hive"
        and metric["grain"] == "order",
        f"wrong metric display data: {metric}",
    )

    tables = ctx.rest.get("/api/v1/tables", params={**params, "view": "summary"})
    tables.raise_for_status()
    ctx.require(
        any(table["ref"] == "table:retail.dw.orders" for table in tables.json()),
        "preferred field's exact parent ref is missing from the table tree",
    )
    orders = ctx.rest.get(
        "/api/v1/tables/dw/orders", params={**params, "catalog": "retail"}
    )
    orders.raise_for_status()
    ctx.require(
        any(field["name"] == "id" for field in orders.json()["fields"]),
        "preferred field is missing from its table detail",
    )
    return {"terms": data["total"], "preferred_field": preferred["ref"]}
