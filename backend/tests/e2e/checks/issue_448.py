"""Verify evolution concept proposals through the real corrections API."""

import os
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from semantica_dataagent import evolution_runner
from semantica_dataagent.plugins import TraceConversation, TraceMessage

_TRACE_ID = "e2e-order-number"
_TARGET = "concept:order-number"
_CONCEPTS = {
    "order-number": {
        "name": "业务单号",
        "synonyms": ["订单号"],
        "maps_to": [{"ref": "field:shop.orders.id"}],
    }
}


class _TraceSource:
    id = "issue-448-fixture"

    def fetch_traces(self, query):
        return [
            TraceConversation(
                trace_id=_TRACE_ID,
                project_id=query.project_id,
                started_at=query.until - timedelta(minutes=1),
                messages=[
                    TraceMessage(role="user", content="按业务单号统计订单"),
                    TraceMessage(
                        role="assistant", content="业务单号对应 shop.orders.id。"
                    ),
                ],
            )
        ]


def _fake_llm(_context):
    return {
        "proposals": [
            {
                "route": "override",
                "reason": "从对话归纳业务单号对应的订单字段",
                "structured_patch": {"version": 1, "concepts": _CONCEPTS},
            }
        ]
    }


def check_evolution_concept_is_linked_and_visible_in_corrections(ctx):
    response = ctx.rest.get("/api/v1/me")
    ctx.require(response.is_success, response.text)
    admin_id = response.json()["user_id"]

    server = ctx.runtime.server
    ctx.require(server is not None, "端到端测试服务未启动")
    server_env = dict(
        item.split(b"=", 1)
        for item in Path(f"/proc/{server.pid}/environ").read_bytes().split(b"\0")
        if b"=" in item
    )
    with patch.dict(
        os.environ,
        {
            key: os.fsdecode(server_env[os.fsencode(key)])
            for key in ("DATAAGENT_DB_PATH", "DATAAGENT_ENCRYPTION_KEY")
        },
    ):
        result = evolution_runner.run_evolution(
            "default",
            created_by=admin_id,
            trace_source=_TraceSource(),
            llm_fn=_fake_llm,
        )

    run_id = result["id"]
    ctx.require(result["status"] == "succeeded", f"演化运行失败: {result}")
    response = ctx.rest.get(f"/api/v1/projects/default/evolution/runs/{run_id}")
    ctx.require(response.is_success, response.text)
    run = response.json()
    ctx.require(
        run["proposals_created"] == 1
        and run["l1_rejected"] == 0
        and len(run["proposal_ids"]) == 1
        and run["proposal_ids"] == result["proposal_ids"],
        f"演化运行缺少已持久化的提案关联: {run}",
    )
    proposal_id = run["proposal_ids"][0]
    response = ctx.rest.get("/api/v1/corrections", params={"project": "default"})
    ctx.require(response.is_success, response.text)
    proposal = next(
        (item for item in response.json() if item["id"] == proposal_id), None
    )
    ctx.require(proposal is not None, f"待审批列表缺少提案 {proposal_id}")
    ctx.require(
        proposal["target"] == _TARGET
        and proposal["target_kind"] == "override"
        and proposal["destination_kind"] == "semantic_override"
        and proposal["source"] == "evolution"
        and proposal["status"] == "pending"
        and proposal["structured_patch"]["concepts"] == _CONCEPTS
        and bool(proposal["diff"]),
        f"提案缺少 CorrectionsPage 所需字段: {proposal}",
    )
    evidence = proposal["evidence"]["trigger_evidence"]
    ctx.require(
        evidence["evolution_run_id"] == run_id and evidence["trace_ids"] == [_TRACE_ID],
        f"提案缺少演化运行证据: {evidence}",
    )
    return {"run_id": run_id, "proposal_id": proposal_id, "target": _TARGET}
