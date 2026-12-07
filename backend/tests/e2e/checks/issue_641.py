"""Exercise retrieval modes and section evidence through real REST and MCP."""

import base64
import json

from checks.issue_423 import _build

from semantica_dataagent.markdown import section_instances
from semantica_dataagent.semantic_overrides import (
    OVERRIDE_METRICS_CATEGORY,
    OVERRIDE_METRICS_SOURCE_KEY,
    commit_override_changes,
    write_override_document_locked,
)
from semantica_dataagent.source_directory import repository

CATEGORY = "issue-641"
DOC = f"document:{CATEGORY}/shop.orders.md"
TERM = "蓝鲸棱镜凭据"
CONCEPT = "concept:i641-evidence"
SOURCE = f"# 连接规则\n{TERM}\nshop.orders.id = shop.customers.id\n# 私有段\n另一段。\n"


def _settings(ctx, mode, categories=()):
    response = ctx.rest.put(
        "/api/v1/settings",
        params={"project": "default"},
        json={
            "values": {
                "knowledge_retrieval_mode": mode,
                "structured_categories": json.dumps(list(categories)),
            }
        },
    )
    ctx.require(response.status_code == 200, response.text)


def _search(ctx, query, scope="all", **params):
    return ctx.mcp_call("search_knowledge", {"query": query, "scope": scope, **params})


def _denied(ctx, tool, arguments=None):
    error = ctx.mcp_call(tool, arguments, allow_error=True, raw=True)
    assert error.isError
    assert error.structuredContent["code"] == "retrieval_mode_forbidden"


def check_hybrid_baseline(ctx):
    return {
        query: [hit["ref"] for hit in _search(ctx, query)]
        for query in ("orders", "customer", "payment", "product")
    }


def check_retrieval_modes(ctx):
    assert ctx.source_dir.is_relative_to(ctx.work_dir.parent), (
        "Use a disposable source directory under --scratch"
    )
    directory = ctx.source_dir / "knowledge" / CATEGORY
    directory.mkdir()
    (directory / "index.md").write_text("# 规则\n目录说明。\n")
    (directory / "shop.orders.md").write_text(SOURCE)
    section, other = section_instances(DOC, SOURCE)
    (ctx.source_dir / "concepts.json").write_text(
        json.dumps(
            [
                {
                    "ref": CONCEPT,
                    "name": "蓝鲸概念",
                    "description": "订单连接规则",
                    "references": [DOC],
                    "evidence": [
                        {
                            "attribute": "description",
                            "doc_ref": DOC,
                            "section_ref": section.ref,
                            "section_path": list(section.section_path),
                            "line_start": section.line_start,
                            "line_end": section.line_end,
                            "anchor_sha256": section.anchor_sha256,
                        }
                    ],
                }
            ],
            ensure_ascii=False,
        )
    )
    lineage_path = ctx.source_dir / "lineage.json"
    lineage = json.loads(lineage_path.read_text())
    lineage.append(
        {
            "upstream": "shop.orders",
            "downstream": "shop.customers",
            "evidence": "declared",
            "parse_status": "success",
            "task_id": "i641_lineage",
        }
    )
    lineage_path.write_text(json.dumps(lineage))
    metric_name = "蓝鲸独立指标"
    message = "e2e issue-641 write model overrides"
    override_document = {
        "metrics": {
            "i641-standalone": {
                "name": metric_name,
                "dialect": "hive",
                "expression": "COUNT(*)",
            }
        }
    }
    with repository(ctx.source_dir) as root:
        written = write_override_document_locked(
            root,
            override_document,
            owner="overrides_adapter",
            commit_message=message,
            replace=True,
        )
        commit_override_changes(root, written, message=message, author="e2e")
    _build(ctx, "full")

    hybrid = _search(ctx, TERM, top_k=20)
    assert any(hit.get("doc_id") == DOC for hit in hybrid), hybrid
    tables = _search(ctx, TERM, "tables", top_k=10)
    assert any(
        hit["ref"] == "table:shop.orders" and "graph" in hit["sources"]
        for hit in tables
    ), [(h["ref"], h["sources"]) for h in tables]
    assert [hit["ref"] for hit in _search(ctx, metric_name, "metrics")] == [
        "metric:i641-standalone"
    ]
    assert _search(ctx, metric_name, "docs", category=OVERRIDE_METRICS_CATEGORY) == []
    _settings(ctx, "docs")
    for scope in ("all", "tables", "fields", "tasks", "concepts", "metrics"):
        hits = _search(ctx, TERM, scope)
        assert hits and {hit["type"] for hit in hits} == {"document"}, hits

    paged_args = {"query": TERM, "scope": "tables", "top_k": 100}
    page = ctx.mcp_call("search_knowledge", paged_args, raw=True).structuredContent
    assert page["truncated"]
    cursor = page["next_cursor"]
    payload = json.loads(base64.urlsafe_b64decode(cursor))
    assert payload["v"] == 2 and payload["generation"] != ctx.generation
    assert not ctx.mcp_call(
        "search_knowledge", {**paged_args, "cursor": cursor}, raw=True
    ).isError

    derived = _search(ctx, metric_name, "docs", category=OVERRIDE_METRICS_CATEGORY)
    assert derived and all(
        hit["source_key"] == OVERRIDE_METRICS_SOURCE_KEY for hit in derived
    ), derived

    _settings(ctx, "structured")
    assert all(hit["type"] != "document" for hit in _search(ctx, TERM, top_k=20))
    tables = _search(ctx, TERM, "tables", top_k=10)
    assert all(hit["type"] == "table" for hit in tables), tables
    _denied(ctx, "search_knowledge", {"query": TERM, "scope": "docs", "mode": "hybrid"})
    _denied(ctx, "list_categories")
    _denied(ctx, "read_category_index", {"category": CATEGORY})
    _denied(ctx, "read_document", {"doc_id": DOC})
    assert ctx.rest.get("/api/v1/categories").status_code == 403
    assert ctx.rest.get("/api/v1/document", params={"doc_id": DOC}).status_code == 403
    assert (
        ctx.mcp_call("describe_tables", {"names": ["shop.orders"]})[0]["documents"]
        == []
    )

    result = _search(ctx, "蓝鲸概念", "concepts")
    evidence = next(hit for hit in result if hit["ref"] == CONCEPT)["evidence"][0]
    args = {
        "doc_id": evidence["doc_ref"],
        "section_ref": evidence["section_ref"],
        "evidence_token": evidence["evidence_token"],
    }
    assert ctx.mcp_call("read_document", args)["content"] == "\n".join(
        SOURCE.splitlines()[:3]
    )
    assert (
        ctx.rest.get(
            "/api/v1/category-index", params={"category": CATEGORY}
        ).status_code
        == 403
    )
    summary = ctx.rest.get(
        "/api/v1/tables", params={"view": "summary", "search": "orders"}
    )
    assert summary.status_code == 200, summary.text
    assert (
        next(row for row in summary.json() if row["ref"] == "table:shop.orders")[
            "document_count"
        ]
        == 0
    )

    rest_evidence = ctx.rest.get(
        "/api/v1/document",
        params={"doc_id": args["doc_id"], "section_ref": args["section_ref"]},
        headers={"X-Dataagent-Evidence": args["evidence_token"]},
    )
    assert rest_evidence.status_code == 200, rest_evidence.text
    _denied(ctx, "read_document", {**args, "section_ref": other.ref})
    _denied(
        ctx,
        "read_document",
        {"doc_id": DOC, "evidence_token": evidence["evidence_token"]},
    )

    _settings(ctx, "structured", ["metrics"])
    assert any(
        hit.get("doc_id") == DOC
        for hit in _search(ctx, TERM, "docs", category=CATEGORY)
    )
    assert any(hit.get("doc_id") == DOC for hit in _search(ctx, TERM, top_k=20))
    assert ctx.mcp_call("read_document", {"doc_id": DOC})["ref"] == DOC
    _denied(
        ctx,
        "search_knowledge",
        {"query": "orders", "scope": "docs", "category": "metrics"},
    )

    _settings(ctx, "structured")
    _settings(ctx, "structured", [CATEGORY])
    tables = ctx.mcp_call("describe_tables", {"names": ["shop.orders"]})
    assert {link["category"] for link in tables[0]["documents"]} == {
        CATEGORY,
        "operations",
    }
    assert all(hit.get("category") != CATEGORY for hit in _search(ctx, TERM, top_k=20))
    scoped = _search(ctx, "shop.orders", category=CATEGORY)
    assert any(
        "exact" in h["sources"] and h["ref"] == "table:shop.orders" for h in scoped
    ), scoped
    scoped = _search(ctx, "蓝鲸概念", category=CATEGORY)
    assert any(h["ref"] == CONCEPT and "alias" in h["sources"] for h in scoped), scoped
    cross_tables = _search(ctx, TERM, "tables", top_k=10)
    assert any(
        h["ref"] == "table:shop.orders" and "graph" in h["sources"]
        for h in cross_tables
    ), cross_tables
    _settings(ctx, "structured")

    sql = (
        "SELECT o.id FROM shop.orders o JOIN shop.customers c ON o.id = c.id "
        "WHERE o.dt = '2025-01-01' AND c.dt = '2025-01-01'"
    )
    validation = ctx.mcp_call("validate_sql", {"sql": sql})
    assert any(
        proof["type"] == "document" and proof["ref"].startswith(DOC)
        for proof in validation["joins"][0]["evidence"]
    ), validation
    path = ctx.mcp_call("find_join_path", {"tables": ["shop.orders", "shop.customers"]})
    assert path["status"] == "found", path
    assert any(
        proof["type"] == "document" and proof["ref"].startswith(DOC)
        for step in path["steps"]
        for proof in step["evidence"]
    ), path

    rejected = ctx.mcp_call(
        "propose_query",
        {"sql": sql.replace("o.id = c.id", "o.id = c.created_at")},
        allow_error=True,
        raw=True,
    )
    assert (
        rejected.isError
        and "SQL validation did not pass" in rejected.structuredContent["message"]
    )
    accepted = ctx.mcp_call("propose_query", {"sql": sql}, allow_error=True, raw=True)
    assert (
        not accepted.isError
        or "SQL validation did not pass" not in accepted.structuredContent["message"]
    )

    _build(ctx, "full")
    _denied(ctx, "read_document", args)
    return {"modes": ["hybrid", "docs", "structured"], "join_evidence": True}
