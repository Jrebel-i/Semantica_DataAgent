"""Exercise confirmed online queries with local DTB and model fixtures."""

import json
import os
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import time


def screenshot(ctx, result=False):
    if not os.environ.get("ISSUE81_SCREENSHOTS"):
        return
    from pathlib import Path

    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(ctx.runtime.base_url, wait_until="domcontentloaded")
            page.evaluate("token => localStorage.setItem('token', token)", ctx.token)
            page.goto(ctx.runtime.base_url + "/chat", wait_until="networkidle")
            page.locator(
                ".query-result-preview" if result else ".query-plan-card"
            ).wait_for(timeout=15000)
            if result:
                ctx.require(
                    page.get_by_role("tab", name="结果").get_attribute("aria-selected")
                    == "true",
                    "result panel did not follow the completed query",
                )
            output = Path(os.environ["ISSUE81_SCREENSHOTS"])
            output.mkdir(parents=True, exist_ok=True)
            page.screenshot(
                path=str(output / ("result-1440.png" if result else "plan-1440.png"))
            )
        finally:
            browser.close()


def events(lines):
    name, data = None, None
    for line in lines:
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: "):
            data = json.loads(line[6:])
        elif not line and name:
            yield name, data
            name, data = None, None


def model_conclusion(model):
    chunk = {
        "id": "chatcmpl-issue-81",
        "object": "chat.completion.chunk",
        "created": int(time()),
        "model": model,
    }
    text = {"role": "assistant", "content": "订单数为 12345。"}
    start = {"index": 0, "delta": text, "finish_reason": None}
    stop = {"index": 0, "delta": {}, "finish_reason": "stop"}
    return (
        "".join(
            f"data: {json.dumps({**chunk, 'choices': [choice]})}\n\n"
            for choice in (start, stop)
        )
        + "data: [DONE]\n\n"
    )


def check_online_query_confirmation(ctx):
    calls = []
    proposal_finished = Event()
    confirming = Event()

    def executions():
        return [call for call in calls if "_dataagent_query" in call.get("sql", "")]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/chat/completions":
                if not confirming.is_set():
                    # Keep the initial turn running until the check has proposed.
                    proposal_finished.wait(timeout=300)
                    self.send_error(400, "Initial turn intentionally failed")
                    return
                payload = model_conclusion(request["model"]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            calls.append(request)
            payload = {"data": {"queryKey": "query-81"}}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def do_GET(self):
            self.send_response(200)
            if "/result/" in self.path:
                data = {
                    "progress": 1,
                    "columns": [{"name": "sales", "type": "long"}],
                    "data": [[12345]],
                }
                payload = json.dumps({"data": {"status": "200", "data": data}}).encode()
                self.send_header("Content-Type", "application/json")
            else:
                payload = b"sales\n12345\n"
                self.send_header("Content-Type", "text/csv")
                self.send_header(
                    "Content-Disposition", 'attachment; filename="query-81.csv"'
                )
            self.end_headers()
            self.wfile.write(payload)

    # The local runner connects via loopback and the Docker runner via its bridge.
    bind_host = (
        "127.0.0.1" if os.getenv("DATAAGENT_AGENT_MODE") == "local" else "0.0.0.0"
    )
    server = ThreadingHTTPServer((bind_host, 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        response = ctx.rest.put(
            "/api/v1/plugins/executor/dtb_ai_gateway",
            json={
                "enabled": True,
                "parameters": {
                    "base_url": f"http://127.0.0.1:{server.server_port}",
                    "row_limit": 100,
                    "download_limit": 100,
                    "timeout_seconds": 5,
                },
            },
        )
        ctx.require(response.status_code == 200, response.text)
        ctx.require(
            ctx.rest.put(
                "/api/v1/me/dtb-token", json={"token": "fake-token"}
            ).status_code
            == 200,
            "token setup failed",
        )
        model = "issue-81-model"
        provider = ctx.rest.post(
            "/api/v1/providers",
            json={
                "name": "issue 81 e2e",
                "type": "openai-completions",
                "base_url": f"http://127.0.0.1:{server.server_port}",
                "api_key": "test",
                "models": [model],
            },
        )
        ctx.require(provider.status_code == 201, provider.text)
        with ctx.rest.stream(
            "POST",
            "/api/v1/conversations/ask",
            json={
                "question": "统计 shop.orders 在 dt='2025-01-01' 的订单数。",
                "agent": "pi",
                "provider_id": provider.json()["id"],
                "model": model,
            },
            timeout=600,
        ) as response:
            ctx.require(response.status_code == 200, str(response.status_code))
            initial = events(response.iter_lines())
            info = next(
                (data for name, data in initial if name == "conversation"), None
            )
            ctx.require(info, "ask did not emit the conversation and turn IDs")
            conversation_id, turn_id = info["conversation_id"], info["turn_id"]
            session = ctx.open_mcp(
                ctx.token,
                headers={
                    "x-dataagent-conversation-id": conversation_id,
                    "x-dataagent-turn-id": str(turn_id),
                },
            )
            proposed = session.call_tool(
                "propose_query",
                {
                    "sql": "SELECT COUNT(id) AS sales FROM shop.orders WHERE dt = '2025-01-01'"
                },
            )
            ctx.require(
                not proposed.isError, f"MCP proposal failed: {proposed.content}"
            )
            plan = proposed.structuredContent
            ctx.require(plan and plan.get("id"), f"MCP proposal has no plan ID: {plan}")
            proposal_finished.set()
            for _ in initial:
                pass

        conversation_path = f"/api/v1/conversations/{conversation_id}"
        # The ask stream records this event on agent tool completion. Seed that
        # prerequisite for failed-turn confirmation after the out-of-band proposal.
        with closing(sqlite3.connect(ctx.runtime.db_path)) as connection, connection:
            connection.execute(
                """
                INSERT INTO turn_events (turn_id, seq, type, data)
                SELECT ?, COALESCE(MAX(seq), -1) + 1, 'query_plan', ?
                FROM turn_events WHERE turn_id = ?
                """,
                (turn_id, json.dumps(plan), turn_id),
            )
        detail = ctx.rest.get(conversation_path)
        ctx.require(detail.status_code == 200, detail.text)
        turn = next(item for item in detail.json()["turns"] if item["id"] == turn_id)
        ctx.require(
            turn["status"] == "failed", f"unexpected turn state: {turn['status']}"
        )
        ctx.require(
            any(
                event["type"] == "query_plan"
                and event["data"]["id"] == plan["id"]
                and event["data"].get("execution_status") == "planned"
                for event in turn["events"]
            ),
            "MCP plan is not bound to the ask turn",
        )

        ctx.require(not executions(), f"query ran before confirmation: {calls}")
        screenshot(ctx)
        path = f"{conversation_path}/turns/{turn_id}/queries/{plan['id']}/execute"
        direct = ctx.rest.post(f"/api/v1/queries/{plan['id']}/execute", json={})
        ctx.require(
            direct.status_code == 403 and not executions(),
            "online query bypassed conversation confirmation",
        )
        other = ctx.rest.post(
            "/api/v1/tokens", json={"name": "issue-81-other", "role": "user"}
        )
        ctx.require(other.status_code == 201, other.text)
        rejected = ctx.rest.post(
            path, headers={"Authorization": "Bearer " + other.json()["token"]}
        )
        ctx.require(
            rejected.status_code == 404 and not executions(),
            f"other user confirmation accepted: {rejected.status_code}",
        )
        confirming.set()
        with ctx.rest.stream("POST", path, timeout=600) as response:
            ctx.require(response.status_code == 200, str(response.status_code))
            finished = list(events(response.iter_lines()))
        result = next((data for name, data in finished if name == "query_result"), None)
        ctx.require(
            result and result["columns"] == ["sales"] and result["rows"] == [[12345]],
            f"incorrect result: {result}",
        )
        ctx.require(
            len(executions()) == 1 and executions()[0]["dataSource"] == "doris_ai",
            f"incorrect execution count: {calls}",
        )
        done = next((data for name, data in finished if name == "done"), None)
        ctx.require(
            done and done.get("text"), f"agent conclusion missing: {finished[-3:]}"
        )
        ctx.require(
            ctx.rest.post(path).status_code == 409, "confirmation could be replayed"
        )
        detail = ctx.rest.get(conversation_path)
        ctx.require(
            detail.status_code == 200
            and any(
                e["type"] == "query_result" for e in detail.json()["turns"][0]["events"]
            ),
            "result was not saved",
        )
        ctx.require(
            ctx.rest.get(f"/api/v1/queries/{plan['id']}/download?format=csv").content
            == b"sales\n12345\n",
            "download failed",
        )
        screenshot(ctx, result=True)
        return {
            "conversation_id": conversation_id,
            "rows": result["rows"],
            "conclusion": done["text"],
        }
    finally:
        proposal_finished.set()
        server.shutdown()
        thread.join()
        server.server_close()
