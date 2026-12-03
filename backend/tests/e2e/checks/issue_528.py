"""Exercise deferred evolution work with the test graph and corrections API."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from semantica_dataagent import evolution_runner, knowledge
from semantica_dataagent.plugins import TraceBatch, TraceConversation, TraceMessage
from semantica_dataagent.storage_errors import StorageUnavailable


class _TraceSource:
    id = "issue-528-fixture"

    def __init__(self, started):
        self.started = started

    def fetch_traces_with_stats(self, query):
        traces = [
            TraceConversation(
                project_id=query.project_id,
                trace_id=trace_id,
                started_at=stamp,
                messages=[TraceMessage(role="user", content=message)],
            )
            for trace_id, stamp, message in (
                ("order-number", self.started, "业务单号对应 shop.orders.id"),
                (
                    "refund-policy",
                    self.started + timedelta(seconds=1),
                    "退款需要原始凭证",
                ),
            )
            if (query.since is None or stamp >= query.since) and stamp < query.until
        ]
        return TraceBatch(traces, complete=True, trace_total=len(traces))


def _document(path, heading, body):
    return {
        "route": "new_document",
        "new_doc_path": f"knowledge/rules/{path}.md",
        "reason": body,
        "patch": f"# {heading}\n\n{body}\n",
    }


def check_catalog_retry_advances_watermark_and_preserves_queue(ctx):
    me = ctx.rest.get("/api/v1/me")
    ctx.require(me.is_success, me.text)
    admin_id = me.json()["user_id"]

    server = ctx.runtime.server
    ctx.require(server is not None, "端到端测试服务未启动")
    server_env = dict(
        item.split(b"=", 1)
        for item in Path(f"/proc/{server.pid}/environ").read_bytes().split(b"\0")
        if b"=" in item
    )
    responses = iter(
        [
            {
                "proposals": [
                    {
                        "route": "override",
                        "reason": "业务单号在订单表中对应 id 字段",
                        "structured_patch": {
                            "version": 1,
                            "concepts": {
                                "order-number": {
                                    "name": "业务单号",
                                    "maps_to": [{"ref": "field:shop.orders.id"}],
                                }
                            },
                        },
                    },
                    _document("order-id", "订单标识", "对账时记录业务单号。"),
                ]
            },
            {
                "proposals": [
                    _document("refund-policy", "退款凭证", "退款需要原始凭证。")
                ]
            },
        ]
    )

    started = datetime.now(UTC) - timedelta(hours=1)
    source = _TraceSource(started)
    describe = knowledge.describe
    attempt = 0

    def flaky_catalog(*args, **kwargs):
        if attempt <= 2:
            raise StorageUnavailable("injected catalog outage")
        return describe(*args, **kwargs)

    watermarks = []
    run_ids = []
    with (
        patch.dict(
            os.environ,
            {
                key: os.fsdecode(server_env[os.fsencode(key)])
                for key in ("DATAAGENT_DB_PATH", "DATAAGENT_ENCRYPTION_KEY")
            },
        ),
        patch.object(knowledge, "describe", flaky_catalog),
    ):
        for attempt, (status, counts) in enumerate(
            [
                ("incomplete", (3, 0, 2, 1, 1)),
                ("incomplete", (0, 1, 0, 1, 1)),
                ("succeeded", (0, 1, 1, 0, 0)),
            ],
            start=1,
        ):
            now = started + timedelta(minutes=2 * attempt)
            result = evolution_runner.run_evolution(
                "default",
                created_by=admin_id,
                trace_source=source,
                llm_fn=lambda _: next(responses),
                batch_size=1,
                now=now,
            )
            run_id = result["id"]
            run_ids.append(run_id)
            response = ctx.rest.get(f"/api/v1/projects/default/evolution/runs/{run_id}")
            ctx.require(response.is_success, response.text)
            run = response.json()
            observed = tuple(
                run[key]
                for key in (
                    "proposals_generated",
                    "catalog_retried",
                    "proposals_created",
                    "catalog_deferred",
                    "catalog_pending_batches",
                )
            )
            ctx.require(
                run["status"] == status and observed == counts, f"运行结果异常: {run}"
            )
            ctx.require(datetime.fromisoformat(run["watermark_after"]) == now, str(run))
            response = ctx.rest.get("/api/v1/projects/default/evolution/config")
            ctx.require(response.is_success, response.text)
            watermark = response.json()["last_trace_timestamp"]
            ctx.require(datetime.fromisoformat(watermark) == now, str(response.json()))
            watermarks.append(watermark)

    response = ctx.rest.get("/api/v1/corrections", params={"project": "default"})
    ctx.require(response.is_success, response.text)
    proposals = response.json()
    targets = sorted(item["target"] for item in proposals)
    ctx.require(
        targets
        == [
            "concept:order-number",
            "document:knowledge/rules/order-id.md",
            "document:knowledge/rules/refund-policy.md",
        ],
        f"实际待审目标: {targets}",
    )
    ctx.require(all(item["status"] == "pending" for item in proposals), str(targets))
    return {"run_ids": run_ids, "watermarks": watermarks, "targets": targets}
