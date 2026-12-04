"""Check sample fallback over MCP with real test storage and a fake AI Gov gateway."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread


def check_sample_engine_fallback(ctx):
    submissions = []
    polls = []

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, data):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": data}).encode())

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            submissions.append(body)
            self.reply({"queryKey": str(len(submissions))})

        def do_GET(self):
            key = int(self.path.rsplit("/", 1)[-1])
            polls.append(key)
            request = submissions[key - 1]
            sql, engine = request["sql"], request["dataSource"]
            if "metadata_table" in sql:
                data = {
                    "columns": [{"name": "partition_name"}],
                    "data": [["dt=2025-01-03"]],
                }
            elif engine == "doris_ai" and "sales_fact" in sql:
                data = {
                    "errorMessage": "Table [sales_fact] does not exist in database [dm]"
                }
            elif engine == "presto" and "`" in sql:
                data = {
                    "errorMessage": "line 2:8: backquoted identifiers are not supported; "
                    "use double quotes to quote identifiers"
                }
            else:
                data = {"columns": [{"name": "id"}], "data": [[key]]}
            self.reply({"status": "200", "data": {"progress": 1, **data}})

    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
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
                "/api/v1/me/dtb-token", json={"token": "sample-fixture"}
            ).raise_for_status()
            arguments = {"columns": ["id"], "limit": 1}
            mounted = ctx.mcp_call(
                "sample_table_data", {"table": "shop.orders", **arguments}
            )
            fallback = ctx.mcp_call(
                "sample_table_data", {"table": "dm.sales_fact", **arguments}
            )

            ctx.require(mounted["data_source"] == "doris_ai", mounted)
            ctx.require(mounted["fallback_occurred"] is False, mounted)
            ctx.require(mounted["rows"] == [[2]], mounted)
            ctx.require(fallback["data_source"] == "presto", fallback)
            ctx.require(fallback["fallback_occurred"] is True, fallback)
            ctx.require(fallback["rows"] == [[5]], fallback)
            ctx.require(polls == [1, 2, 3, 4, 5], polls)
            d_metadata, d_sample, d_fact_metadata, d_fact, p_fact = submissions
            ctx.require(
                all(request["dataSource"] == "doris_ai" for request in submissions[:4]),
                submissions,
            )
            ctx.require("metadata_table" in d_metadata["sql"], d_metadata)
            ctx.require("metadata_table" in d_fact_metadata["sql"], d_fact_metadata)
            ctx.require(
                d_sample["sql"]
                == "SELECT id FROM shop.orders WHERE dt = '2025-01-03' LIMIT 1",
                d_sample,
            )
            ctx.require(
                d_fact["sql"]
                == "SELECT id FROM dm.sales_fact WHERE dt = '2025-01-03' LIMIT 1",
                d_fact,
            )
            ctx.require(p_fact == {**d_fact, "dataSource": "presto"}, p_fact)
            audit = ctx.rest.get("/api/v1/query-audit").raise_for_status().json()
            samples = {row["sql"]: row for row in audit if row["kind"] == "sample"}
            for result in (mounted, fallback):
                row = samples[result["sql"]]
                ctx.require(row["status"] == "succeeded" and row["row_count"] == 1, row)
                ctx.require(row.get("execution_failure") is None, row)
            return {
                "mounted": mounted["data_source"],
                "fallback": fallback["data_source"],
                "sample_rows": [mounted["row_count"], fallback["row_count"]],
            }
        finally:
            server.shutdown()
            thread.join()
