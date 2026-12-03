"""Check discovery concept candidates are queued and deduplicated."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from semantica_dataagent import discovery_executor, discovery_runner, knowledge
from semantica_dataagent.db import CorrectionProposal, User, digest, sessions

HISTORY_SQL = "SELECT SUM(amount) FROM shop.dwd_orders"
RUNS_URL = "/api/v1/projects/default/discovery/runs"
SLUG = "e2e_order_gmv"


def _tables() -> list[dict]:
    return [
        {
            "database": "shop",
            "name": "dwd_orders",
            "ref": "table:shop.dwd_orders",
            "comment": "订单明细表",
            "fields": [
                {
                    "name": "amount",
                    "type": "decimal(18,2)",
                    "comment": "订单金额",
                    "partition": False,
                }
            ],
            "relationships": [],
        }
    ]


def _proposal() -> dict:
    return {
        "route": "override",
        "target": f"concept:{SLUG}",
        "reason": "从高频查询归纳业务概念",
        "structured_patch": {
            "version": 1,
            "concepts": {
                SLUG: {
                    "name": "订单成交金额",
                    "description": "订单实付金额",
                    "synonyms": ["GMV"],
                    "maps_to": [
                        {
                            "ref": "field:shop.dwd_orders.amount",
                            "description": "订单实付金额",
                            "is_primary": True,
                        }
                    ],
                }
            },
        },
    }


def _run(ctx, owner_id: str, llm_fn) -> dict:
    run = discovery_runner.create_discovery_run("default", owner_id=owner_id)
    discovery_runner.execute_discovery_run(run["id"], owner_id=owner_id, llm_fn=llm_fn)
    response = ctx.rest.get(f"{RUNS_URL}/{run['id']}")
    ctx.require(response.status_code == 200, response.text)
    return response.json()


def check_discovery_concept_candidates_are_queued_and_deduplicated(ctx):
    service = ctx.runtime.server
    ctx.require(service is not None, "端到端测试服务未启动")
    environment = dict(
        item.split(b"=", 1)
        for item in Path(f"/proc/{service.pid}/environ").read_bytes().split(b"\0")
        if b"=" in item
    )
    rows = [[HISTORY_SQL, "EOF", f"caller-{index}"] for index in range(3)]

    async def execute(**kwargs):
        return discovery_executor.DiscoveryQueryResult(
            "fixture", kwargs["sql"], ["sql_text", "exec_status", "caller"], rows, 3, 0
        )

    with (
        patch.dict(
            os.environ,
            {
                "DATAAGENT_DB_PATH": str(ctx.runtime.db_path),
                "DATAAGENT_ENCRYPTION_KEY": os.fsdecode(
                    environment[b"DATAAGENT_ENCRYPTION_KEY"]
                ),
                "GATEWAY_AGENT_KEY": "e2e-history-key",
                "DATAAGENT_SYNTH_BATCH_SIZE": "50",
            },
        ),
        patch.object(knowledge, "describe", lambda **_: _tables()),
        patch.object(knowledge, "search", lambda *args, **kwargs: []),
        patch.object(
            discovery_executor,
            "execute_readonly_dtb_query",
            execute,
        ),
        patch.object(
            discovery_executor,
            "resolve_executor_plugin",
            lambda project_id=None: ("fixture", {}),
        ),
    ):
        with sessions()() as db:
            owner_id = (
                db.query(User)
                .filter_by(credential_digest=digest(ctx.token))
                .one_or_none()
                .id
            )
        first = _run(ctx, owner_id, lambda _: {"proposals": [_proposal()]})
        second = _run(ctx, owner_id, lambda _: {"proposals": [_proposal()]})
        with sessions()() as db:
            count = (
                db.query(CorrectionProposal)
                .filter_by(project_id="default", target=f"concept:{SLUG}")
                .count()
            )

    ctx.require(first["status"] == "completed", f"首次发现运行失败: {first}")
    ctx.require(first["proposals_created"] == 1, f"概念提案未入队: {first}")
    candidate = next(
        item for item in first["candidates"] if item["target"] == f"concept:{SLUG}"
    )
    ctx.require(
        candidate["candidate_kind"] == "concept"
        and candidate["decision"] == "proposed",
        f"概念候选类型或状态错误: {candidate}",
    )
    ctx.require(
        bool(candidate["evidence"].get("sql_clusters")),
        f"概念候选缺少高频查询证据: {candidate}",
    )
    response = ctx.rest.get(f"/api/v1/corrections/{first['proposal_ids'][0]}")
    ctx.require(response.status_code == 200, response.text)
    proposal = response.json()
    ctx.require(
        proposal["source"] == "discovery"
        and proposal["target"] == f"concept:{SLUG}"
        and proposal["target_kind"] == "override",
        f"待审批概念提案字段错误: {proposal}",
    )

    ctx.require(second["status"] == "completed", f"重复发现运行失败: {second}")
    ctx.require(second["proposals_created"] == 0, f"重复运行重复入队: {second}")
    repeated = next(
        item for item in second["candidates"] if item["target"] == f"concept:{SLUG}"
    )
    ctx.require(
        repeated["candidate_kind"] == "concept"
        and repeated["decision"] == "deduplicated",
        f"概念候选未去重: {repeated}",
    )
    ctx.require(count == 1, f"概念提案数量应在去重后保持 1，实际 {count}")
    return {
        "candidate_kind": candidate["candidate_kind"],
        "proposal_id": proposal["id"],
        "second_decision": repeated["decision"],
    }
