"""Check discovery credentials through REST against a built test project."""

import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from semantica_dataagent import discovery_runner
from semantica_dataagent.db import User, digest, sessions

HISTORY_KEY = "issue-445-history-fixture"
RUNS_URL = "/api/v1/projects/default/discovery/runs"


class HistoryGateway(BaseHTTPRequestHandler):
    """Serve an empty audit window without contacting a real warehouse."""

    def do_POST(self):
        if not self._authorized("/async-execute"):
            return
        self.rfile.read(int(self.headers["Content-Length"]))
        self._reply({"data": {"queryKey": "issue-445-history"}})

    def do_GET(self):
        if not self._authorized("/result/issue-445-history"):
            return
        self._reply(
            {
                "data": {
                    "status": "200",
                    "data": {
                        "progress": 1,
                        "columns": [
                            {"name": "sql_text", "type": "string"},
                            {"name": "exec_status", "type": "string"},
                        ],
                        "data": [],
                    },
                }
            }
        )

    def _authorized(self, path):
        if self.path != path:
            self.send_error(404)
            return False
        if self.headers.get("X-Agent-Key") != HISTORY_KEY:
            self.send_error(401)
            return False
        return True

    def _reply(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def check_run_without_warehouse_queries(ctx):
    # REST requires at least one existing discovery stage. Exercise the runner's
    # no-query path on the same project and verify its persisted result over REST.
    service = ctx.runtime.server
    ctx.require(service is not None, "端到端测试服务未启动")
    environment = dict(
        item.split(b"=", 1)
        for item in Path(f"/proc/{service.pid}/environ").read_bytes().split(b"\0")
        if b"=" in item
    )
    with patch.dict(
        os.environ,
        {
            "DATAAGENT_DB_PATH": str(ctx.runtime.db_path),
            "DATAAGENT_ENCRYPTION_KEY": os.fsdecode(
                environment[b"DATAAGENT_ENCRYPTION_KEY"]
            ),
            "GATEWAY_AGENT_KEY": "",
        },
    ):
        with sessions()() as db:
            owner_id = (
                db.query(User)
                .filter_by(credential_digest=digest(ctx.token))
                .one_or_none()
                .id
            )
        run = discovery_runner.create_discovery_run(
            "default", owner_id=owner_id, mine_query_history=False
        )
        discovery_runner.execute_discovery_run(run["id"], owner_id=owner_id)

    response = ctx.rest.get(f"{RUNS_URL}/{run['id']}")
    ctx.require(
        response.status_code == 200 and response.json()["status"] == "completed",
        f"不查询数仓的发现运行应在无凭据和执行器时完成，实际为 {response.text}",
    )
    return {"status": "completed"}


def check_history_runs_without_personal_dtb_token(ctx):
    token = ctx.rest.get("/api/v1/me/dtb-token")
    ctx.require(
        token.status_code == 200 and token.json()["configured"] is False,
        "预期测试管理员没有个人 DTB Token",
    )
    history_only = {"mine_query_history": True, "enable_fk_probing": False}
    unavailable = ctx.rest.post(RUNS_URL, json=history_only)
    ctx.require(
        unavailable.status_code == 503,
        f"未配置执行器的历史取数应返回 503，实际为 {unavailable.status_code}",
    )

    with ThreadingHTTPServer(("127.0.0.1", 0), HistoryGateway) as gateway:
        worker = Thread(target=gateway.serve_forever)
        worker.start()
        try:
            executor = ctx.rest.put(
                "/api/v1/plugins/executor/dtb_ai_gateway",
                json={
                    "enabled": True,
                    "parameters": {
                        "base_url": f"http://127.0.0.1:{gateway.server_port}"
                    },
                },
            )
            ctx.require(executor.status_code == 200, executor.text)
            probing = ctx.rest.post(
                RUNS_URL,
                json={"mine_query_history": False, "enable_fk_probing": True},
            )
            ctx.require(
                probing.status_code == 400 and "个人设置" in probing.json()["detail"],
                f"缺个人 DTB Token 时外键探活应被拒绝，实际为 {probing.text}",
            )
            created = ctx.rest.post(RUNS_URL, json=history_only)
            ctx.require(
                created.status_code == 202 and created.json()["status"] == "running",
                f"缺个人 DTB Token 时仍应创建历史挖掘运行，实际为 {created.text}",
            )
            run_id = created.json()["id"]
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                response = ctx.rest.get(f"{RUNS_URL}/{run_id}")
                ctx.require(response.status_code == 200, response.text)
                detail = response.json()
                if detail["status"] != "running":
                    ctx.require(
                        detail["status"] == "completed"
                        and detail["queries_fetched"] == 0,
                        f"历史服务账号应成功取回空窗口，实际为 {detail}",
                    )
                    return {"history_status": "completed", "probing_http": 400}
                time.sleep(0.1)
            raise AssertionError(f"历史挖掘运行 {run_id} 超时")
        finally:
            gateway.shutdown()
            worker.join()
