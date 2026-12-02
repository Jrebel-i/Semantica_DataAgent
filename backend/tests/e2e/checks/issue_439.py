"""Check MAPS_TO expansion, concept_matches and field-to-table recall (#439)."""

SALES_CARRIER = "field:flights.flight.sales_carrier"
OPERATING_CARRIER = "field:flights.flight.operating_carrier"
CARRIER = "concept:carrier"
CARRIER_SHADOW = "concept:carrier_shadow"
CARRIER_TABLE = "concept:carrier_table"
CARRIER_TABLE_TARGET = "table:flights.flight"
WIDE_FIELD = "field:wide.t_wide.c080"
WIDE_TABLE = "table:wide.t_wide"
WIDE_CONCEPT = "concept:wide_target"
WIDE_SHADOW = "concept:wide_shadow"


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


def _matches(hit):
    value = hit.get("concept_matches")
    if not isinstance(value, list):
        raise TypeError(f"concept_matches is not a list: {hit}")
    return value


def _require_carrier_match(ctx, hit, expected):
    matches = _matches(hit)
    found = [
        match
        for match in matches
        if match.get("concept_ref") == CARRIER
        and match.get("description") == expected["description"]
        and match.get("condition") == expected["condition"]
        and match.get("is_primary") is expected["is_primary"]
    ]
    ctx.require(found, f"{hit['ref']} missing carrier mapping {expected}: {matches}")


def check_carrier_concept_matches(ctx):
    ctx.require(
        ctx.build.get("status") == "succeeded",
        f"ontology fixture did not build: {ctx.build}",
    )
    hits = _by_ref(_search(ctx, "承运人", 10, scope="fields"))
    for ref, expected in (
        (
            SALES_CARRIER,
            {
                "description": "销售承运人",
                "condition": "sales_flag = 1",
                "is_primary": True,
            },
        ),
        (
            OPERATING_CARRIER,
            {
                "description": "运营承运人",
                "condition": "operating_flag = 1",
                "is_primary": False,
            },
        ),
    ):
        hit = hits.get(ref)
        ctx.require(hit is not None, f"承运人 expansion missed {ref}: {hits.keys()}")
        ctx.require(hit["type"] == "field", f"{ref} should stay a field: {hit}")
        _require_carrier_match(ctx, hit, expected)

    operating = _matches(hits[OPERATING_CARRIER])
    carrier_matches = [m for m in operating if m.get("concept_ref") == CARRIER]
    shadow_matches = [m for m in operating if m.get("concept_ref") == CARRIER_SHADOW]
    ctx.require(
        carrier_matches and shadow_matches,
        f"operating carrier should merge both Concepts: {operating}",
    )
    ctx.require(
        operating
        == sorted(
            operating,
            key=lambda m: (
                not m.get("is_primary", False),
                m.get("concept_ref") or "",
            ),
        ),
        f"concept_matches merge order is not deterministic: {operating}",
    )

    mcp_hits = _by_ref(
        ctx.mcp_call(
            "search_knowledge",
            {"query": "承运人", "scope": "fields", "top_k": 10},
        )
    )
    for ref in (SALES_CARRIER, OPERATING_CARRIER):
        ctx.require(ref in mcp_hits, f"MCP missed {ref}: {mcp_hits.keys()}")
        ctx.require(
            mcp_hits[ref].get("concept_matches"),
            f"MCP dropped concept_matches for {ref}: {mcp_hits[ref]}",
        )

    reverse_hits = _by_ref(_search(ctx, "销售承运人代码", 10, scope="fields"))
    reverse = reverse_hits.get(CARRIER)
    ctx.require(
        reverse is not None,
        f"physical field did not expand back to {CARRIER}: {reverse_hits.keys()}",
    )
    ctx.require(
        reverse["type"] == "concept", f"{CARRIER} should stay a concept: {reverse}"
    )
    reverse_matches = [
        match for match in _matches(reverse) if match.get("concept_ref") == CARRIER
    ]
    ctx.require(
        reverse_matches
        and all(
            match.get("name") == "承运人"
            and match.get("description")
            and match.get("condition")
            and isinstance(match.get("is_primary"), bool)
            for match in reverse_matches
        ),
        f"{CARRIER} reverse expansion lost mapping metadata: {reverse}",
    )

    return {
        "carrier_fields": {
            SALES_CARRIER: hits[SALES_CARRIER]["concept_matches"],
            OPERATING_CARRIER: hits[OPERATING_CARRIER]["concept_matches"],
        },
        "reverse_concept": reverse["concept_matches"],
    }


def check_wide_mapping_top_five(ctx):
    rows = _search(ctx, "宽表目标", 5, scope="fields")
    hits = _by_ref(rows)
    ctx.require(
        WIDE_FIELD in hits,
        f"late-ref mapped field missed top five: {[row['ref'] for row in rows]}",
    )
    matches = _matches(hits[WIDE_FIELD])
    refs = [match.get("concept_ref") for match in matches]
    ctx.require(
        set(refs) == {WIDE_CONCEPT, WIDE_SHADOW},
        f"{WIDE_FIELD} should merge both wide Concepts: {matches}",
    )
    ctx.require(
        matches
        == sorted(
            matches,
            key=lambda m: (not m.get("is_primary", False), m.get("concept_ref") or ""),
        ),
        f"wide concept_matches order is not deterministic: {matches}",
    )
    return {
        "top_refs": [row["ref"] for row in rows],
        "wide_matches": matches,
    }


def check_direct_table_concept_matches(ctx):
    rows = _search(ctx, "承运人表", 10)
    hits = _by_ref(rows)
    hit = hits.get(CARRIER_TABLE_TARGET)
    ctx.require(
        hit is not None,
        f"Concept→table mapping missed {CARRIER_TABLE_TARGET}: {rows}",
    )
    ctx.require(
        hit["type"] == "table", f"{CARRIER_TABLE_TARGET} should be a table: {hit}"
    )
    matches = _matches(hit)
    found = [
        match
        for match in matches
        if match.get("concept_ref") == CARRIER_TABLE
        and match.get("description") == "承运人所在航班表"
        and match.get("condition") == "flight_no IS NOT NULL"
        and match.get("is_primary") is False
    ]
    ctx.require(
        found,
        f"{CARRIER_TABLE_TARGET} missing direct Concept mapping: {matches}",
    )
    return {
        "table_matches": matches,
        "top_refs": [row["ref"] for row in rows],
    }


def check_field_comment_table_recall(ctx):
    rows = _search(ctx, "业务时段", 5, scope="tables")
    ctx.require(
        "table:shop.orders" in {row["ref"] for row in rows},
        f"field comment did not recall owning table: {[row['ref'] for row in rows]}",
    )
    ctx.require(
        all(row["type"] == "table" for row in rows),
        f"tables scope returned a non-table: {rows}",
    )

    exact_rows = _search(ctx, "t_wide", 5, scope="tables")
    ctx.require(exact_rows, "exact table search returned nothing")
    ctx.require(
        exact_rows[0]["ref"] == WIDE_TABLE and "exact" in exact_rows[0]["sources"],
        f"exact table name was not ranked first: {exact_rows[0]}",
    )

    carrier_table = _search(ctx, "销售承运人代码", 5, scope="tables")
    ctx.require(
        "table:flights.flight" in {row["ref"] for row in carrier_table},
        f"carrier field comment did not recall its table: {carrier_table}",
    )
    return {
        "field_comment_tables": [row["ref"] for row in rows],
        "exact_table_first": exact_rows[0]["ref"],
        "carrier_comment_tables": [row["ref"] for row in carrier_table],
    }
