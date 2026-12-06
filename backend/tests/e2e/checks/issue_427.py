"""Exercise the concept REST contract on a real graph built from Ossie and overrides."""

import json
from urllib.parse import quote

import yaml
from checks.issue_423 import _build
from checks.issue_426 import (
    CONCEPT,
    EVENTS,
    FIXTURE,
    METRIC,
    MISSING,
    OPS,
    OVERRIDE,
    SALES,
    _current_generation,
)
from neo4j import GraphDatabase

CONCEPTS = "/api/v1/concepts"
SECOND_METRIC = "metric:retail-order-ids"
THIRD_MAPPING = "field:retail.dw.order_events.amount"


def _get(ctx, path=CONCEPTS, **params):
    response = ctx.rest.get(path, params=params)
    response.raise_for_status()
    return response.json()


def _expected_detail(driver, generation):
    # Read stored endpoints and edge properties independently of the REST query.
    rows, _, _ = driver.execute_query(
        """MATCH (c:SDAConcept {generation:$generation, ref:$ref})-[edge]->(target)
        RETURN type(edge) AS kind, properties(edge) AS edge,
               properties(target) AS target, labels(target) AS labels""",
        generation=generation,
        ref=CONCEPT,
    )
    mappings, metrics = [], []
    for row in rows:
        target = row["target"]
        if row["kind"] == "MAPS_TO":
            edge = row["edge"]
            name = [target.get("catalog"), target.get("database")]
            if "SDAField" in row["labels"]:
                name.append(target["table"])
            name.append(target["name"])
            mappings.append(
                {
                    "ref": target["ref"],
                    "name": ".".join(filter(None, name)),
                    "description": edge.get("description"),
                    "condition": edge.get("condition"),
                    "is_primary": edge.get("is_primary", False),
                }
            )
        elif row["kind"] == "HAS_METRIC":
            grain = target.get("grain")
            stored = target.get("grain_json")
            if isinstance(stored, str):
                try:
                    grain = json.loads(stored)
                except json.JSONDecodeError:
                    pass
            metrics.append(
                {
                    "ref": target.get("ref"),
                    "name": target.get("name"),
                    "expression": target.get("expression"),
                    "dialect": target.get("dialect"),
                    "grain": grain,
                }
            )
    mappings.sort(key=lambda item: (not item["is_primary"], item["ref"]))
    metrics.sort(key=lambda item: (item["name"], item["ref"]))
    rows, _, _ = driver.execute_query(
        """MATCH (c:SDAConcept {generation:$generation, ref:$ref})-[:REFERENCED_BY]->(d:SDADocument {generation:$generation})
        RETURN DISTINCT d.ref AS ref, coalesce(d.path, d.ref) AS name""",
        generation=generation,
        ref=CONCEPT,
    )
    documents = sorted(
        ({"ref": row["ref"], "name": row["name"]} for row in rows),
        key=lambda item: (item["name"], item["ref"]),
    )
    return mappings, metrics, documents


def _check_documents(ctx):
    response = ctx.rest.post(
        "/api/v1/projects", json={"name": "Documents", "type": "document"}
    )
    response.raise_for_status()
    for path in (CONCEPTS, f"{CONCEPTS}/{CONCEPT}"):
        rejected = ctx.rest.get(path, params={"project_id": response.json()["id"]})
        ctx.require(
            rejected.status_code == 400, f"document project at {path}: {rejected.text}"
        )


def _check_ontology(ctx, driver):
    path = ctx.source_dir / OVERRIDE
    ctx.require(not path.exists(), "use a disposable copy of the issue_425 fixture")
    overrides = yaml.safe_load(FIXTURE.read_bytes())
    concept = overrides["concepts"]["retail-orders"]
    concept["synonyms"].append("Retail Purchases")
    concept["maps_to"].append({"ref": THIRD_MAPPING})
    overrides["metrics"]["retail-order-ids"] = {
        "name": "零售订单数",
        "expression": "COUNT(id)",
        "dialect": "hive",
        "concept_ref": "retail-orders",
    }

    created_directory = not path.parent.exists()
    path.parent.mkdir(exist_ok=True)
    try:
        path.write_text(yaml.safe_dump(overrides, allow_unicode=True), encoding="utf-8")
        ctx.rest.put(
            "/api/v1/settings", json={"values": {"generation_retention": "2"}}
        ).raise_for_status()
        _build(ctx, "full")
        generation = _current_generation(ctx)
        listing = _get(ctx)
        items = listing["items"]
        ctx.require(
            listing["total"] == len(items) == 4
            and {item["ref"] for item in items} == {CONCEPT, SALES, OPS, EVENTS}
            and [(item["name"], item["ref"]) for item in items]
            == sorted((item["name"], item["ref"]) for item in items),
            f"wrong concept listing or order: {listing}",
        )
        summary = {
            "ref": CONCEPT,
            "name": "零售订单",
            "synonyms": ["交易", "Retail Purchases"],
            "source": "overrides",
            "maps_to_count": 3,
            "metric_count": 2,
        }
        ctx.require(
            _get(ctx, source="overrides") == {"items": [summary], "total": 1},
            "override must have 3 mappings and 2 metrics with independent counts",
        )
        ossie = _get(ctx, source="ossie")
        ctx.require(
            ossie["total"] == 3
            and ossie["items"] == [item for item in items if item["ref"] != CONCEPT]
            and all(item["source"] == "ossie" for item in ossie["items"]),
            f"wrong Ossie filter: {ossie}",
        )
        ctx.require(
            _get(ctx, name="pURCH") == {"items": [summary], "total": 1}
            and _get(ctx, name="零售") == {"items": [summary], "total": 1}
            and _get(ctx, name="pURCH", source="ossie") == {"items": [], "total": 0},
            "name and synonym filters must apply case-insensitively before pagination",
        )
        page = _get(ctx, page=2, page_size=1)
        ctx.require(page == {"items": items[1:2], "total": 4}, f"wrong page: {page}")
        ctx.require(
            _get(ctx, page=5, page_size=1) == {"items": [], "total": 4},
            "an empty page must preserve the filtered total",
        )

        detail_path = f"{CONCEPTS}/{quote(CONCEPT, safe='')}"
        detail = _get(ctx, detail_path)
        mappings, metrics, documents = _expected_detail(driver, generation)
        ctx.require(
            {item["ref"] for item in mappings}
            == {"field:retail.dw.orders.id", "table:retail.ops.orders", THIRD_MAPPING}
            and [item["ref"] for item in metrics] == [METRIC, SECOND_METRIC],
            f"unexpected graph fixture in {generation}: {mappings}, {metrics}",
        )
        ctx.require(
            detail
            == {
                "ref": CONCEPT,
                "name": summary["name"],
                "synonyms": summary["synonyms"],
                "source": summary["source"],
                "description": concept["description"],
                "maps_to": mappings,
                "metrics": metrics,
                "documents": documents,
            }
            and MISSING not in {mapping["ref"] for mapping in detail["maps_to"]},
            f"REST detail does not match stored endpoints and edges: {detail}",
        )
        missing = ctx.rest.get(f"{CONCEPTS}/concept:missing")
        ctx.require(
            missing.status_code == 404
            and missing.json() == {"detail": "Concept not found"},
            f"wrong missing-concept response: {missing.status_code} {missing.text}",
        )

        concept["maps_to"] = []
        path.write_text(yaml.safe_dump(overrides, allow_unicode=True), encoding="utf-8")
        _build(ctx, "incremental")
        new_generation = _current_generation(ctx)
        ctx.require(
            new_generation != generation,
            "incremental build did not publish a new generation",
        )
        ctx.require(
            _expected_detail(driver, generation) == (mappings, metrics, documents),
            "retain the prior generation to exercise generation isolation",
        )
        actual = _get(ctx, detail_path)
        ctx.require(
            actual == {**detail, "maps_to": []},
            f"incremental build did not clear mappings in detail: {actual}",
        )
        listing = _get(ctx, source="overrides")
        ctx.require(
            listing == {"items": [{**summary, "maps_to_count": 0}], "total": 1},
            f"incremental build did not clear mappings in list: {listing}",
        )
        return {"old_generation": generation, "new_generation": new_generation}
    finally:
        path.unlink(missing_ok=True)
        if created_directory:
            path.parent.rmdir()


def _check_canonical(ctx):
    concepts = ctx.source_dir / "concepts.json"
    metrics = ctx.source_dir / "metric_definitions.json"
    ctx.require(
        not concepts.exists() and not metrics.exists(),
        "use a disposable copy of samples/demo",
    )
    metric = {
        "ref": "metric:unnamed",
        "expression": "COUNT(*)",
        "dialect": "hive",
    }
    try:
        concepts.write_text(
            json.dumps([{"ref": CONCEPT, "name": "Orders"}]), encoding="utf-8"
        )
        metrics.write_text(
            json.dumps([{**metric, "concept_ref": CONCEPT}]), encoding="utf-8"
        )
        _build(ctx, "full")
        listing = _get(ctx)
        ctx.require(
            listing
            == {
                "total": 1,
                "items": [
                    {
                        "ref": CONCEPT,
                        "name": "Orders",
                        "source": None,
                        "synonyms": [],
                        "maps_to_count": 0,
                        "metric_count": 1,
                    }
                ],
            },
            f"canonical concept without a source must remain readable: {listing}",
        )
        detail = _get(ctx, f"{CONCEPTS}/{CONCEPT}")
        ctx.require(
            detail
            == {
                "ref": CONCEPT,
                "name": "Orders",
                "source": None,
                "synonyms": [],
                "description": None,
                "maps_to": [],
                "metrics": [{**metric, "name": metric["ref"], "grain": None}],
                "documents": [],
            },
            f"canonical detail with an unnamed metric must remain readable: {detail}",
        )
    finally:
        concepts.unlink(missing_ok=True)
        metrics.unlink(missing_ok=True)


def check_concept_api(ctx):
    if not (ctx.source_dir / "ossie" / "sales.yaml").is_file():
        listing = _get(ctx)
        ctx.require(
            listing == {"items": [], "total": 0}, f"wrong legacy listing: {listing}"
        )
        _check_documents(ctx)
        _check_canonical(ctx)
        return {"legacy_generation": ctx.generation}

    with GraphDatabase.driver(
        ctx.config.neo4j_uri,
        auth=(ctx.config.neo4j_user, ctx.runtime.password),
        connection_timeout=10,
    ) as driver:
        return _check_ontology(ctx, driver)
