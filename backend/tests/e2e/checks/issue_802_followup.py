"""#802 follow-up: post-switch reads, candidate preview order, ask citations.

Prepare the source with ``python -m checks.issue_802_followup --prepare DIR``
and run ``harness.py`` with ``--generation-prefix i802b_`` and
``--no-builtin-checks``.
"""

from __future__ import annotations

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import ClassVar

from checks import issue_802 as base
from checks.issue_423 import _build

PROJECT = base.PROJECT
DELETE_PATH = base.DELETE_PATH
FIELD = "candidate_flag"
FIELD_COMMENT = "候选标志字段"
FIELD_REF = "field:shop.orders.candidate_flag"
ASK_MODEL = "issue-802-followup-model"


def _expect(response, status=200):
    return base._expect(response, status)


def _freeze_target(ctx, category, commit, generation):
    result = _expect(
        ctx.rest.post(
            f"{PROJECT}/category-freezes/{category}/freeze",
            json={"source_commit": commit, "generation": generation},
        )
    )
    assert result["state"] == "frozen", result
    snapshot = result["snapshot_id"]
    assert snapshot, result
    return f"/api/v1/migrations/{snapshot}"


def _admit_candidate(ctx, generation, commit):
    with base._model(ctx):
        path = _freeze_target(ctx, "B", commit, generation)
        base._scan(ctx, path)
        _expect(
            ctx.rest.post(
                path + "/adjudications",
                json={
                    "kind": "empty_category",
                    "category": "B",
                    "reason": "对照类没有待兑现义务",
                },
            ),
            201,
        )
    status = base._snapshot_status(ctx, path)
    assert status["overall"] == "admitted", status
    return path


def _candidate_commit(ctx):
    deleted = ctx.source_dir / DELETE_PATH
    assert deleted.exists(), deleted
    deleted.unlink()
    fields_path = ctx.source_dir / "fields.json"
    fields = json.loads(fields_path.read_text(encoding="utf-8"))
    assert not any(
        field["database"] == "shop"
        and field["table"] == "orders"
        and field["name"] == FIELD
        for field in fields
    )
    fields.append(
        {
            "database": "shop",
            "table": "orders",
            "name": FIELD,
            "type": "string",
            "comment": FIELD_COMMENT,
            "partition": False,
        }
    )
    fields_path.write_text(
        json.dumps(fields, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return base._commit(ctx.source_dir, "构建候选代并新增标志字段")


def _sequence(rows):
    return [(row["ref"], row["type"]) for row in rows]


def _current_generation(ctx):
    rows = _expect(ctx.rest.get("/api/v1/generations"))["generations"]
    current = [row["name"] for row in rows if row["current"]]
    assert len(current) == 1, rows
    return current[0]


def _rest_search(ctx, query):
    return _expect(ctx.rest.get("/api/v1/search", params={"query": query, "top_k": 5}))


def _mcp_search(ctx, query):
    rows = ctx.mcp_call(
        "search_knowledge", {"query": query, "scope": "fields", "top_k": 5}
    )
    assert isinstance(rows, list), rows
    return rows


def _orders_summary(ctx):
    rows = _expect(
        ctx.rest.get(
            "/api/v1/tables",
            params={
                "database": "shop",
                "search": "orders",
                "view": "summary",
                "exact": True,
            },
        )
    )
    assert isinstance(rows, list), rows
    matches = [row for row in rows if row["name"] == "orders"]
    assert len(matches) == 1, rows
    return matches[0]


def _table_detail(ctx):
    return _expect(ctx.rest.get("/api/v1/tables/shop/orders"))


def _describe(ctx):
    rows = ctx.mcp_call("describe_tables", {"names": ["shop.orders"]})
    assert isinstance(rows, list) and len(rows) == 1, rows
    return rows[0]


class _SampleGateway(BaseHTTPRequestHandler):
    submissions: ClassVar[list[dict]] = []

    def log_message(self, *_):
        pass

    def _reply(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"data": data}).encode())

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.submissions.append(request)
        self._reply({"queryKey": str(len(self.submissions))})

    def do_GET(self):
        key = int(self.path.rsplit("/", 1)[-1])
        sql = self.submissions[key - 1]["sql"]
        if "metadata_table" in sql:
            payload = {
                "columns": [{"name": "partition_name"}],
                "data": [["dt=2025-01-03"]],
            }
        else:
            payload = {"columns": [{"name": "id"}], "data": [["1"]]}
        self._reply({"status": "200", "data": {"progress": 1, **payload}})


def _start_sample_gateway(ctx):
    _SampleGateway.submissions = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SampleGateway)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    ctx.rest.put(
        "/api/v1/plugins/executor/dtb_ai_gateway",
        json={
            "enabled": True,
            "parameters": {
                "base_url": f"http://127.0.0.1:{server.server_port}",
                "timeout_seconds": 5,
            },
        },
    ).raise_for_status()
    ctx.rest.put(
        "/api/v1/me/dtb-token", json={"token": "dtb-sample-fixture"}
    ).raise_for_status()
    return server, thread


def _sample_sql(ctx):
    result = ctx.mcp_call("sample_table_data", {"table": "shop.orders", "limit": 1})
    assert result["row_count"] == 1, result
    return result["sql"]


def _read_entries(ctx):
    summary = _orders_summary(ctx)
    detail = _table_detail(ctx)
    described = _describe(ctx)
    rest_hits = _rest_search(ctx, FIELD_COMMENT)
    mcp_hits = _mcp_search(ctx, FIELD_COMMENT)
    return {
        "field_count": summary["field_count"],
        "detail_fields": [field["name"] for field in detail["fields"]],
        "describe_fields": [field["name"] for field in described["fields"]],
        "rest_refs": [row["ref"] for row in rest_hits],
        "mcp_refs": [row["ref"] for row in mcp_hits],
        "sample_sql": _sample_sql(ctx),
    }


class _AskModel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def _send(self, payload):
        body = payload.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        tool_results = [
            message["content"]
            for message in request["messages"]
            if message.get("role") == "tool"
        ]
        if tool_results:
            evidence = "\n".join(str(item) for item in tool_results)
            text = (
                f"证据：{FIELD_REF}"
                if FIELD_REF in evidence
                else "检索结果中没有候选标志字段。"
            )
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
                        "id": "call_i802b_search",
                        "index": 0,
                        "type": "function",
                        "function": {
                            "name": search,
                            "arguments": json.dumps(
                                {
                                    "query": FIELD_COMMENT,
                                    "scope": "fields",
                                    "top_k": 5,
                                },
                                ensure_ascii=False,
                            ),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        chunk = {
            "id": "chatcmpl-issue-802-followup",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": request["model"],
        }
        self._send(
            "".join(
                f"data: {json.dumps({**chunk, 'choices': [choice]}, ensure_ascii=False)}\n\n"
                for choice in (
                    {"index": 0, "delta": delta, "finish_reason": None},
                    {"index": 0, "delta": {}, "finish_reason": finish},
                )
            )
            + "data: [DONE]\n\n"
        )


def _parse_sse(text):
    events = []
    for block in text.split("\n\n"):
        name = None
        data = None
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        if name is not None:
            events.append((name, data or {}))
    return events


def _ask_runner(ctx):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _AskModel)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ctx.rest.put(
            "/api/v1/me/llm-key", json={"api_key": "i802b-followup"}
        ).raise_for_status()
        provider = _expect(
            ctx.rest.post(
                "/api/v1/providers",
                json={
                    "name": "issue 802 follow-up runner",
                    "type": "openai-completions",
                    "base_url": f"http://127.0.0.1:{server.server_port}",
                    "api_key": "i802b",
                    "models": [ASK_MODEL],
                },
            ),
            201,
        )
        with ctx.rest.stream(
            "POST",
            "/api/v1/conversations/ask",
            json={
                "question": f"{FIELD_COMMENT}是什么？请先检索再引用。",
                "agent": "pi",
                "provider_id": provider["id"],
                "model": ASK_MODEL,
                "project": "default",
            },
            timeout=300,
        ) as response:
            assert response.status_code == 200, response.read()[:800]
            text = "".join(response.iter_text())
        events = _parse_sse(text)
        ctx.logger.line(f"ask events: {[name for name, _ in events]}")
        starts = [
            data
            for name, data in events
            if name == "tool_start"
            and str(data.get("name", "")).endswith("search_knowledge")
        ]
        ends = [
            data
            for name, data in events
            if name == "tool_end"
            and str(data.get("name", "")).endswith("search_knowledge")
        ]
        done = next((data for name, data in reversed(events) if name == "done"), None)
        assert done is not None, {"events": events[-5:], "text": text[-2000:]}
        citations = [item["ref"] for item in done.get("citations", [])]
        assert starts and ends, events[-5:]
        assert not any(end.get("is_error") for end in ends), ends
        assert FIELD_REF in done.get("text", ""), done
        assert FIELD_REF in citations, done
        return {"tool_calls": len(starts), "citations": citations}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def check_followup_reads_preview_and_runner(ctx):
    assert ctx.config.generation.startswith("i802b_")
    assert ctx.source_dir.is_relative_to(ctx.config.scratch)
    serving = _current_generation(ctx)
    commit = base._git(ctx.source_dir, "rev-parse", "HEAD")
    _expect(ctx.rest.put(f"{PROJECT}/auto-build", json={"enabled": False}))
    _expect(
        ctx.rest.put("/api/v1/settings", json={"values": {"generation_retention": "8"}})
    )

    # Adopt A on the serving generation so the candidate build stays a candidate
    # (exclusive mode) while B remains pending for the preview.
    with base._model(ctx) as control:
        serving_path = base._freeze_and_settle(ctx, commit, serving, control)
        base._preview_and_adopt(ctx, serving_path, serving)
    assert base._states(ctx)["A"]["state"] == "adopted"
    assert base._states(ctx).get("B", {}).get("state", "pending") == "pending"

    candidate_commit = _candidate_commit(ctx)
    candidate = _build(ctx, "full")
    generation = candidate["generation"]
    assert generation, candidate
    ctx.logger.line(
        f"candidate build {candidate['id']} generation={generation} serving={serving}"
    )
    assert generation != serving, candidate
    assert _current_generation(ctx) == serving, "candidate build moved the pointer"

    candidate_path = _admit_candidate(ctx, generation, candidate_commit)
    assert base._snapshot_status(ctx, candidate_path)["generation"] == generation

    base._questions(ctx)
    states_before = base._states(ctx)
    preview = _expect(
        ctx.rest.get(candidate_path + "/preview-adopt", params={"category": "B"})
    )
    assert preview["generation"] == generation, preview
    assert base._states(ctx) == states_before, "preview changed category state"
    assert _current_generation(ctx) == serving, "preview moved the pointer"
    cases = preview["target_questions"] + preview["non_target_questions"]
    assert cases, preview

    compared = []
    for case in cases:
        assert len(case["current"]) == len(case["proposed"]) == 5, case
        live = _rest_search(ctx, case["question"])
        assert _sequence(live) == _sequence(case["current"]), case["question"]
        compared.append(case["question"])

    sample_server, sample_thread = _start_sample_gateway(ctx)
    try:
        before = _read_entries(ctx)
        assert before["field_count"] == 3, before
        assert FIELD not in before["detail_fields"], before
        assert FIELD not in before["describe_fields"], before
        assert FIELD_REF not in before["rest_refs"], before
        assert FIELD_REF not in before["mcp_refs"], before
        assert FIELD not in before["sample_sql"], before

        _expect(ctx.rest.post(candidate_path + "/adopt", json={"category": "B"}))
        base._switch(ctx, generation)
        assert _current_generation(ctx) == generation

        after = _read_entries(ctx)
    finally:
        sample_server.shutdown()
        sample_server.server_close()
        sample_thread.join()

    assert after["field_count"] == 4, after
    assert FIELD in after["detail_fields"], after
    assert FIELD in after["describe_fields"], after
    assert FIELD_REF in after["rest_refs"], after
    assert FIELD_REF in after["mcp_refs"], after
    assert FIELD in after["sample_sql"], after

    for case in cases:
        live = _rest_search(ctx, case["question"])
        assert _sequence(live) == _sequence(case["proposed"]), case["question"]

    runner = _ask_runner(ctx)
    ctx.logger.line(
        "i802b candidate switch reads, preview order and ask citations passed: "
        f"{compared} {runner}"
    )
    return {
        "serving": serving,
        "candidate": generation,
        "preview_questions": compared,
        "before": before,
        "after": after,
        "runner": runner,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", type=Path, required=True)
    base._prepare(parser.parse_args().prepare)
