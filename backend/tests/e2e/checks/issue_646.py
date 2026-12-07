"""Repeat a paired eval against real stores with a scripted model and DTB gateway."""

import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from checks.issue_423 import _build
from checks.issue_426 import _current_generation

from semantica_dataagent.cli import main
from semantica_dataagent.semantic_overrides import metric_definition_version

MODEL = "issue-646-model"
QUESTION = "我们现在一共有多少笔交易订单？"
SQL = "SELECT COUNT(DISTINCT id) AS order_count FROM shop.orders"
PASSAGE = "document:operations/products.md#chunk-2"
METRIC = "metric:i646-order-count"
SETTINGS = "/api/v1/projects/default/retrieval"


def _model_response(request):
    messages = request["messages"]
    question = next(
        message["content"] for message in messages if message["role"] == "user"
    )
    tool_results = [
        message["content"] for message in messages if message["role"] == "tool"
    ]
    if tool_results:
        evidence = json.dumps(tool_results, ensure_ascii=False)
        found = PASSAGE in evidence
        is_sql = QUESTION in json.dumps(question, ensure_ascii=False)
        text = f"证据：{PASSAGE}" if found else "缺少文档证据。"
        if METRIC in evidence:
            text += f"\n指标：{METRIC}"
        if found and is_sql:
            text += f"\n```sql\n{SQL}\n```"
        delta = {"role": "assistant", "content": text}
        finish = "stop"
    else:
        search = next(
            tool["function"]["name"]
            for tool in request["tools"]
            if tool["function"]["name"].endswith("search_knowledge")
        )
        delta = {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": f"call_issue646_search_{index}",
                    "index": index,
                    "type": "function",
                    "function": {
                        "name": search,
                        "arguments": json.dumps(arguments, ensure_ascii=False),
                    },
                }
                for index, arguments in enumerate(
                    (
                        {
                            "query": "商品以什么编号进行识别",
                            "scope": "docs",
                            "category": "operations",
                            "top_k": 20,
                        },
                        {"query": "订单去重计数", "scope": "metrics", "top_k": 5},
                    )
                )
            ],
        }
        finish = "tool_calls"
    chunk = {
        "id": "chatcmpl-issue-646",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": request["model"],
    }
    return (
        "".join(
            f"data: {json.dumps({**chunk, 'choices': [choice]})}\n\n"
            for choice in (
                {"index": 0, "delta": delta, "finish_reason": None},
                {"index": 0, "delta": {}, "finish_reason": finish},
            )
        )
        + "data: [DONE]\n\n"
    )


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, payload, content_type, headers=None):
        body = payload.encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/chat/completions"):
            self._send(_model_response(payload), "text/event-stream")
        else:
            self._send(
                json.dumps({"data": {"queryKey": "issue-646"}}), "application/json"
            )

    def do_GET(self):
        if "/result/" in self.path:
            result = {
                "progress": 1,
                "columns": [{"name": "order_count", "type": "long"}],
                "data": [[5]],
            }
            self._send(
                json.dumps({"data": {"status": "200", "data": result}}),
                "application/json",
            )
        else:
            self._send(
                "order_count\n5\n",
                "text/csv",
                {"Content-Disposition": 'attachment; filename="query.csv"'},
            )


def _configure_gateway(ctx, url):
    ctx.rest.put(
        "/api/v1/plugins/executor/dtb_ai_gateway",
        json={
            "enabled": True,
            "parameters": {
                "base_url": url,
                "row_limit": 100,
                "download_limit": 100,
                "timeout_seconds": 5,
            },
        },
    ).raise_for_status()
    ctx.rest.put("/api/v1/me/dtb-token", json={"token": "test-dtb"}).raise_for_status()
    response = ctx.rest.post(
        "/api/v1/providers",
        json={
            "name": "issue 646 scripted model",
            "type": "openai-completions",
            "base_url": url,
            "api_key": "test",
            "models": [MODEL],
        },
    )
    response.raise_for_status()
    return str(response.json()["id"])


def _stable_rows(report):
    return {
        mode: [
            (
                row["id"],
                row["result"],
                [
                    (
                        run["sql"],
                        run["comparison"],
                        run["clarification_received"],
                        run["citations"],
                    )
                    for run in row["runs"]
                ],
            )
            for row in arm["questions"] + arm["passage_questions"]
        ]
        for mode, arm in report["modes"].items()
    }


def _publish_sql_fixture(ctx):
    assert ctx.source_dir.is_relative_to(ctx.config.scratch)
    fields_path = ctx.source_dir / "fields.json"
    metrics_path = ctx.source_dir / "metric_definitions.json"
    assert not metrics_path.exists()
    fields = json.loads(fields_path.read_text())
    (partition,) = [
        field
        for field in fields
        if field["database"] == "shop"
        and field["table"] == "orders"
        and field["name"] == "dt"
    ]
    # The existing d01 reference counts the whole table. Model the disposable
    # test table as unpartitioned and publish its metric for the normal SQL gate.
    assert partition["partition"]
    partition["partition"] = False
    fields_path.write_text(json.dumps(fields, ensure_ascii=False), encoding="utf-8")
    metric = {
        "ref": METRIC,
        "name": "订单去重计数",
        "dialect": "hive",
        "expression": "COUNT(DISTINCT id)",
        "grain": {"entity_keys": [], "time": None},
        "dependencies": {
            "table_refs": ["table:shop.orders"],
            "field_refs": {
                "expression": ["field:shop.orders.id"],
                "filter": [],
                "grain": [],
            },
            "relationship_refs": [],
        },
    }
    metric["definition_version"] = metric_definition_version(metric)
    metrics_path.write_text(json.dumps([metric], ensure_ascii=False), encoding="utf-8")
    build = _build(ctx, "full")
    assert build["counts"]["metric_definition"] == 1, build["counts"]
    return _current_generation(ctx)


def check_paired_retrieval(ctx):
    generation = _publish_sql_fixture(ctx)
    ctx.rest.put(
        SETTINGS,
        json={
            "knowledge_retrieval_mode": "docs",
            "structured_categories": '["operations"]',
        },
    ).raise_for_status()
    before = [ctx.rest.get(path).json() for path in (SETTINGS, SETTINGS + "/history")]
    ask = {"question": QUESTION, "project": "default", "agent": "pi"}
    sample_headers = {"X-Dataagent-Eval-Retrieval-Mode": "structured"}
    assert (
        ctx.rest.post(
            "/api/v1/conversations/ask", json=ask, headers=sample_headers
        ).status_code
        == 403
    )
    for bound in (None, ctx.generation, generation):
        issued = ctx.rest.post(
            "/api/v1/eval-tokens", json={"project_id": "default", "generation": bound}
        )
        issued.raise_for_status()
        token = issued.json()["token"]
        headers = {**sample_headers, "X-Dataagent-Eval-Token": token}
        try:
            if bound is None:
                denied = ctx.rest.post(
                    "/api/v1/conversations/ask", json=ask, headers=headers
                )
                assert denied.status_code == 403, denied.text
            elif bound != generation:
                denied = ctx.rest.post(
                    "/api/v1/queries/plan",
                    params={"project": "default"},
                    json={"sql": SQL},
                    headers=headers,
                )
                assert denied.status_code == 409, denied.text
                assert (
                    denied.json()["detail"]["code"] == "evaluation_generation_changed"
                )
        finally:
            ctx.rest.post(
                "/api/v1/eval-tokens/revoke", json={"token": token}
            ).raise_for_status()
        denied = ctx.rest.post("/api/v1/conversations/ask", json=ask, headers=headers)
        assert denied.status_code == 403, denied.text

    suite = Path(__file__).resolve().parents[4] / "eval/demo"
    report_dir = ctx.config.scratch / f"reports-{ctx.config.generation}"
    server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    thread = Thread(target=server.serve_forever)
    thread.start()
    reports = []
    try:
        provider = _configure_gateway(ctx, f"http://127.0.0.1:{server.server_port}")
        plan = ctx.rest.post(
            "/api/v1/queries/plan", params={"project": "default"}, json={"sql": SQL}
        )
        assert plan.is_success, plan.text
        arguments = [
            "eval-exec",
            "--questions",
            str(suite / "questions.yaml"),
            "--docs-questions",
            str(suite / "docs_non_target_questions.yaml"),
            "--only",
            "d01,nt03",
            "--split",
            "all",
            "--base-url",
            ctx.runtime.base_url,
            "--token",
            "ISSUE646_EVAL_TOKEN",
            "--agent",
            "pi",
            "--provider-id",
            provider,
            "--model",
            MODEL,
            "--retrieval-mode",
            "paired",
            "--generation",
            generation,
        ]
        with patch.dict(os.environ, {"ISSUE646_EVAL_TOKEN": ctx.token}):
            for trial in ("first", "second"):
                prefix = report_dir / trial
                assert main([*arguments, "--report", str(prefix)]) == 0
                reports.append(json.loads(prefix.with_suffix(".json").read_text()))
                assert "| d01 |" in prefix.with_suffix(".md").read_text()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    first, second = reports
    assert first["metadata"] == second["metadata"]
    assert first["metadata"]["repeat"] == 3
    assert _stable_rows(first) == _stable_rows(second)
    assert first["comparisons"] == second["comparisons"]
    assert first["sample_coverage"]["文档独有"] == ["nt03"]
    comparison = first["comparisons"]["hybrid_to_structured"]
    assert comparison["zero_regression"]["regression_ids"] == ["d01", "nt03"], {
        mode: [
            (row["id"], row["result"], row.get("reference_detail"))
            for row in arm["questions"]
        ]
        for mode, arm in first["modes"].items()
    }
    assert comparison["deltas_pp"] == {"pass_rate": -100, "clarification_rate": 0}
    assert (
        first["modes"]["hybrid"]["paired_metrics"]["citation_sources"]["document"][
            "numerator"
        ]
        == 6
    )
    assert (
        first["modes"]["docs"]["paired_metrics"]["citation_sources"]["metric"][
            "numerator"
        ]
        == 0
    )
    assert (
        first["modes"]["hybrid"]["paired_metrics"]["citation_sources"]["metric"][
            "numerator"
        ]
        == 6
    )
    assert (
        first["modes"]["structured"]["paired_metrics"]["citation_sources"]["metric"][
            "numerator"
        ]
        == 6
    )
    after = [ctx.rest.get(path).json() for path in (SETTINGS, SETTINGS + "/history")]
    assert after == before
    return {
        "modes": list(first["modes"]),
        "repeat": 3,
        "regressions": ["d01", "nt03"],
        "same_inputs_same_rows": True,
        "production_settings_unchanged": True,
    }
