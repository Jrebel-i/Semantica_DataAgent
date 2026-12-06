"""Exercise metric deprecation through REST, Git, SQLite and published storage."""

import json
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from checks.issue_423 import _build

SLUG = "issue-647-orders"
REF = f"metric:{SLUG}"
SQL = "SELECT COUNT(id) AS value FROM shop.orders WHERE dt = '2025-01-01'"
ENTRY = {
    "name": "历史订单数",
    "expression": "COUNT(id)",
    "dialect": "doris",
    "table": "shop.orders",
}


def _json(response):
    assert response.is_success, response.text
    return response.json()


def _approve(ctx, entry):
    proposal = _json(
        ctx.rest.post(
            "/api/v1/corrections",
            json={
                "target": REF,
                "reason": "复核历史订单统计指标",
                "structured_patch": {"metrics": {SLUG: entry}},
            },
        )
    )
    result = _json(ctx.rest.post(f"/api/v1/corrections/{proposal['id']}/approve"))
    assert result["status"] == "approved", result
    return result


def _gateway(submitted):
    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, payload):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            submitted.append(request["sql"])
            self.reply({"data": {"queryKey": str(len(submitted))}})

        def do_GET(self):
            sql = submitted[int(self.path.rsplit("/", 1)[-1]) - 1]
            with closing(sqlite3.connect(":memory:")) as db:
                db.execute("ATTACH DATABASE ':memory:' AS shop")
                db.execute("CREATE TABLE shop.orders(id, dt)")
                db.executemany(
                    "INSERT INTO shop.orders VALUES (?, ?)",
                    [(1, "2025-01-01"), (2, "2025-01-01"), (3, "2025-01-02")],
                )
                rows = db.execute(sql).fetchall()
            self.reply(
                {
                    "data": {
                        "status": "200",
                        "data": {
                            "progress": 1,
                            "columns": [{"name": "value"}],
                            "data": rows,
                        },
                    },
                }
            )

    return Gateway


def _history_bytes(ctx, query_id):
    with closing(
        sqlite3.connect(ctx.runtime.db_path.as_uri() + "?mode=ro", uri=True)
    ) as db:
        return db.execute(
            """SELECT q.sql, q.plan_data, q.rows, b.version, b.metric_snapshot
               FROM query_executions q JOIN query_plan_bindings b ON b.query_id = q.id
               WHERE q.id = ? AND b.metric_ref = ?""",
            (query_id, REF),
        ).fetchone()


def check_deprecation_preserves_bound_sql(ctx):
    ctx.require(
        ctx.source_dir.is_relative_to(ctx.config.scratch), "disposable source required"
    )
    _json(ctx.rest.put("/api/v1/projects/default/auto-build", json={"enabled": False}))
    submitted = []
    with ThreadingHTTPServer(("127.0.0.1", 0), _gateway(submitted)) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            _json(
                ctx.rest.put(
                    "/api/v1/plugins/executor/dtb_ai_gateway",
                    json={
                        "enabled": True,
                        "parameters": {
                            "base_url": f"http://127.0.0.1:{server.server_port}",
                            "timeout_seconds": 5,
                        },
                    },
                )
            )
            _json(
                ctx.rest.put(
                    "/api/v1/me/dtb-token", json={"token": "issue-647-fixture"}
                )
            )
            _approve(ctx, ENTRY)
            _build(ctx, "incremental")

            plans = [
                _json(
                    ctx.rest.post(
                        "/api/v1/queries/plan", json={"sql": SQL, "metric_refs": [REF]}
                    )
                )["id"]
                for _ in range(2)
            ]
            history, pending = plans
            _json(ctx.rest.post(f"/api/v1/queries/{history}/execute", json={}))
            path = f"/api/v1/queries/{history}/provenance"
            old = ctx.rest.get(path)
            old.raise_for_status()
            stored = _history_bytes(ctx, history)
            assert json.loads(stored[2])["data"] == [[2]], stored[2]
            assert len(submitted) == 1

            deprecated = {**ENTRY, "deprecated": True}
            approved = _approve(ctx, deprecated)
            impact = approved["gate_report"]["metric_binding_impact"][REF]
            assert {item["query_id"]: item["status"] for item in impact["queries"]} == {
                pending: "planned",
                history: "succeeded",
            }
            assert [replay["status"] for replay in impact["replays"]] == [
                "consistent"
            ], impact
            assert impact["new_selection"] == "excluded"
            _build(ctx, "incremental")
            new = ctx.rest.post(
                "/api/v1/queries/plan", json={"sql": SQL, "metric_refs": [REF]}
            )
            assert (
                new.status_code == 422
                and new.json()["detail"]["code"] == "metric_deprecated"
            ), new.text

            changed = _approve(ctx, {**deprecated, "expression": "COUNT(DISTINCT id)"})
            replay = changed["gate_report"]["metric_binding_impact"][REF]["replays"][0]
            assert replay["status"] == "different", replay
            assert replay["checks"]["proposed"] == "binding_mismatch", replay
            _build(ctx, "incremental")
            response = ctx.rest.post(f"/api/v1/queries/{pending}/execute", json={})
            assert (
                response.status_code == 409
                and response.json()["detail"]["code"] == "replan_required"
            ), response.text
            assert ctx.rest.get(path).content == old.content
            assert _history_bytes(ctx, history) == stored
            assert len(submitted) == 1
            return {
                "affected_queries": 2,
                "replays": ["consistent", "different"],
                "history_unchanged": True,
            }
        finally:
            server.shutdown()
            thread.join()
