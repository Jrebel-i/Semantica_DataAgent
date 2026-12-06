"""Verify MCP structured Concept and Metric reads against real stores (#640)."""

from __future__ import annotations

import json

from checks.issue_423 import _build
from checks.issue_426 import _current_generation

from semantica_dataagent.mcp_context import EVAL_HEADER

CATEGORY = "issue-640"
DOC = f"document:{CATEGORY}/rules.md"
CONCEPT = "concept:i640-orders"
METRIC = "metric:i640-order-count"
NAME = "已确认订单总数"
GRAIN = {
    "entity_keys": ["field:shop.orders.id"],
    "time": {
        "field_ref": "field:shop.orders.created_at",
        "unit": "day",
        "timezone": "Asia/Shanghai",
    },
}
DEPENDENCIES = {
    "table_refs": ["table:shop.orders"],
    "field_refs": {
        "expression": ["field:shop.orders.id"],
        "filter": [],
        "grain": [
            "field:shop.orders.id",
            "field:shop.orders.created_at",
        ],
    },
    "relationship_refs": [],
}


def _write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _tool_value(result):
    structured = getattr(result, "structuredContent", None)
    return structured if isinstance(structured, dict) else None


def check_mcp_structured_reads(ctx):
    directory = ctx.source_dir / "knowledge" / CATEGORY
    doc = directory / "rules.md"
    concepts = ctx.source_dir / "concepts.json"
    metrics = ctx.source_dir / "metric_definitions.json"
    ctx.require(
        not any(path.exists() for path in (directory, concepts, metrics)),
        "use a disposable source without issue-640 ontology or knowledge files",
    )
    directory.mkdir(parents=True)
    doc.write_text("# 订单口径\n订单总数按已确认订单计数。\n", encoding="utf-8")
    _write_json(
        concepts,
        [
            {
                "ref": CONCEPT,
                "name": "订单",
                "description": "订单口径",
                "maps_to": [
                    {
                        "ref": "field:shop.orders.id",
                        "description": "订单编号",
                        "is_primary": True,
                    }
                ],
                "references": [DOC],
                "evidence": [{"attribute": "description", "doc_ref": DOC}],
            }
        ],
    )
    _write_json(
        metrics,
        [
            {
                "ref": METRIC,
                "name": NAME,
                "concept_ref": CONCEPT,
                "expression": "COUNT(*)",
                "dialect": "doris",
                "grain": GRAIN,
                "dependencies": DEPENDENCIES,
                "evidence": [{"attribute": "expression", "doc_ref": DOC}],
            }
        ],
    )
    eval_token = None
    try:
        build = _build(ctx, "full")
        generation = _current_generation(ctx)
        ctx.require(
            build["counts"].get("concept") == 1
            and build["counts"].get("metric_definition") == 1,
            f"ontology was not published: {build['counts']}",
        )

        names = {tool.name for tool in ctx.mcp.list_tools()}
        ctx.require(
            {"search_knowledge", "read_concept", "read_metric"} <= names,
            f"structured MCP tools missing from tools/list: {sorted(names)}",
        )
        hits = ctx.mcp_call(
            "search_knowledge", {"query": NAME, "scope": "metrics", "top_k": 5}
        )
        ctx.require(
            any(
                hit.get("ref") == METRIC
                and hit.get("type") == "metric"
                and hit.get("grain") == GRAIN
                for hit in hits
            ),
            f"metric scope did not recall {METRIC}: {hits}",
        )

        concept = ctx.mcp_call("read_concept", {"ref": CONCEPT})
        ctx.require(
            concept["maps_to"]
            == [
                {
                    "ref": "field:shop.orders.id",
                    "name": "shop.orders.id",
                    "description": "订单编号",
                    "condition": None,
                    "is_primary": True,
                }
            ],
            f"concept mappings mismatch: {concept}",
        )
        ctx.require(
            concept["metrics"]
            == [
                {
                    "ref": METRIC,
                    "name": NAME,
                    "expression": "COUNT(*)",
                    "dialect": "doris",
                    "grain": GRAIN,
                    "evidence": [concept["metrics"][0]["evidence"][0]],
                }
            ],
            f"concept metrics mismatch: {concept}",
        )
        ctx.require(
            concept["metrics"][0]["evidence"][0]["status"] == "fresh"
            and concept["evidence"][0]["status"] == "fresh",
            f"concept or metric evidence is not fresh: {concept}",
        )
        ctx.require(
            concept["documents"] == [{"ref": DOC, "name": "rules.md"}],
            f"concept documents mismatch: {concept}",
        )

        metric = ctx.mcp_call("read_metric", {"ref": METRIC})
        ctx.require(
            metric["expression"] == "COUNT(*)"
            and metric["dialect"] == "doris"
            and metric["grain"] == GRAIN
            and metric["dependencies"] == DEPENDENCIES
            and metric["table_refs"] == ["table:shop.orders"]
            and metric["fields"]
            == [
                "field:shop.orders.created_at",
                "field:shop.orders.id",
            ]
            and metric["evidence"][0]["status"] == "fresh",
            f"metric detail mismatch: {metric}",
        )

        missing = ctx.mcp_call(
            "read_concept", {"ref": "concept:missing"}, allow_error=True
        )
        ctx.require(
            missing.isError
            and missing.structuredContent["code"] == "invalid_input"
            and missing.structuredContent["message"] == "Concept not found",
            f"missing Concept did not fail as invalid input: {missing}",
        )

        issued = ctx.rest.post(
            "/api/v1/eval-tokens",
            json={"project_id": "default", "generation": generation},
        )
        ctx.require(issued.status_code == 201, issued.text[:300])
        eval_token = issued.json()["token"]
        eval_session = ctx.open_mcp(ctx.token, headers={EVAL_HEADER: eval_token})
        eval_names = {tool.name for tool in eval_session.list_tools()}
        ctx.require(
            {"read_concept", "read_metric"} <= eval_names,
            f"read-only evaluation cannot see structured tools: {sorted(eval_names)}",
        )
        evaluated = _tool_value(
            eval_session.call_tool("read_metric", {"ref": METRIC}, timeout=60)
        )
        ctx.require(
            evaluated is not None
            and evaluated.get("ref") == METRIC
            and evaluated.get("expression") == "COUNT(*)",
            f"read-only evaluation could not read the metric: {evaluated}",
        )
        rejected = eval_session.call_tool(
            "propose_query", {"sql": "SELECT 1"}, timeout=60
        )
        ctx.require(
            rejected.isError
            and rejected.structuredContent["code"] == "invalid_input"
            and "只读评测" in rejected.structuredContent["message"],
            f"read-only evaluation accepted a write tool: {rejected}",
        )
        return {
            "generation": generation,
            "metric": METRIC,
            "concept": CONCEPT,
            "evidence": "fresh",
            "evaluation_read_only": True,
        }
    finally:
        if eval_token is not None:
            ctx.rest.post("/api/v1/eval-tokens/revoke", json={"token": eval_token})
        for fixture in (doc, concepts, metrics):
            fixture.unlink(missing_ok=True)
        directory.rmdir() if directory.exists() else None
