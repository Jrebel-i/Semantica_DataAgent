"""Verify Markdown chunks from a real knowledge build produce pending drafts."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from semantica_dataagent import discovery_runner, knowledge, project_context
from semantica_dataagent.db import User, digest, sessions

DOCUMENT_REF = "document:metrics/orders.md"
CONCEPT = "e2e-created-orders"
METRIC = "e2e-order-count"


def check_markdown_discovery_queues_metric_and_concept_drafts(ctx):
    service = ctx.runtime.server
    ctx.require(service is not None, "端到端测试服务未启动")
    environment = dict(
        item.split(b"=", 1)
        for item in Path(f"/proc/{service.pid}/environ").read_bytes().split(b"\0")
        if b"=" in item
    )

    def llm(payload):
        ctx.require(
            all(
                "foreign-generation-447" not in text
                and "generated-document-447" not in text
                for text in payload["chunks"]
            ),
            "文档来源读到了跨代或生成的文档块",
        )
        candidates = [
            index
            for index, text in enumerate(payload["chunks"])
            if "按订单编号去重统计已创建订单" in text
        ]
        return {
            "proposals": [
                {
                    "chunk_index": index,
                    "reason": "按 Markdown 口径统计已创建订单",
                    "structured_patch": {
                        "version": 1,
                        "concepts": {CONCEPT: {"name": "已创建订单"}},
                        "metrics": {
                            METRIC: {
                                "name": "已创建订单数",
                                "expression": "COUNT(DISTINCT id)",
                                "dialect": "doris",
                                "table": "shop.orders",
                                "concept_ref": CONCEPT,
                            }
                        },
                    },
                }
                for index in candidates
            ]
        }

    with patch.dict(
        os.environ,
        {
            "DATAAGENT_DB_PATH": str(ctx.runtime.db_path),
            "DATAAGENT_ENCRYPTION_KEY": os.fsdecode(
                environment[b"DATAAGENT_ENCRYPTION_KEY"]
            ),
        },
    ):
        with sessions()() as db:
            owner_id = (
                db.query(User)
                .filter_by(credential_digest=digest(ctx.token))
                .one_or_none()
                .id
            )
        project = project_context.current_project("default")
        # Reuse the harness's reserved pre-build generation so its cleanup
        # removes both ends of the deliberately cross-generation fixtures.
        knowledge.execute(
            knowledge.read_graph(project.values),
            """
            MATCH (doc:SDADocument {generation:$current, ref:$ref})
            MATCH (doc)-[:HAS_CHUNK]->(chunk:SDAChunk {generation:$current})
            WHERE chunk.ref = $chunk_ref
            CREATE (foreignChunk:SDAEntity:SDAChunk {
                generation:$foreign, category:'metrics', ref:'foreign-chunk',
                section:'foreign', start_line:0, content:'foreign-generation-447'
            })
            CREATE (foreignDoc:SDAEntity:SDADocument {
                generation:$foreign, category:'metrics', ref:'foreign-doc'
            })
            CREATE (foreignDoc)-[:HAS_CHUNK]->(chunk)
            CREATE (doc)-[:HAS_CHUNK]->(foreignChunk)
            CREATE (generatedDoc:SDAEntity:SDADocument {
                generation:$current, category:'metrics', ref:'generated-doc', generated:true
            })
            CREATE (generatedChunk:SDAEntity:SDAChunk {
                generation:$current, category:'metrics', ref:'generated-chunk',
                section:'generated', start_line:0, content:'generated-document-447'
            })
            CREATE (generatedDoc)-[:HAS_CHUNK]->(generatedChunk)
            """,
            {
                "current": project.generation,
                "foreign": ctx.runtime.config.generation,
                "ref": DOCUMENT_REF,
                "chunk_ref": f"{DOCUMENT_REF}#chunk-2",
            },
        )
        run = discovery_runner.create_discovery_run(
            "default",
            owner_id=owner_id,
            mine_query_history=False,
            overrides={"doc_source_enabled": True},
        )
        discovery_runner.execute_discovery_run(run["id"], owner_id=owner_id, llm_fn=llm)

    response = ctx.rest.get(f"/api/v1/projects/default/discovery/runs/{run['id']}")
    ctx.require(response.status_code == 200, response.text)
    run = response.json()
    ctx.require(run["status"] == "completed", f"发现运行失败: {run}")
    targets = {f"concept:{CONCEPT}", f"metric:{METRIC}"}
    ctx.require(run["proposals_created"] == 2, f"入队数不符: {run}")
    ctx.require(len(run["candidates"]) == 2, "文档来源产生了跨代重复候选")
    ctx.require(run["stage_counts"]["doc_chunks_selected"]["count"] > 0, "未统计文档块")

    ctx.require(
        {c["target"] for c in run["candidates"] if c["decision"] == "proposed"}
        == targets,
        f"候选目标或状态不符: {run['candidates']}",
    )
    for proposal_id in run["proposal_ids"]:
        response = ctx.rest.get(f"/api/v1/corrections/{proposal_id}")
        ctx.require(response.status_code == 200, response.text)
        proposal = response.json()
        targets.remove(proposal["target"])
        ctx.require(
            proposal["status"] == "pending"
            and proposal["source"] == "discovery"
            and proposal["target_kind"] == "override"
            and proposal["gate_report"]["passed"] is True,
            f"草稿状态或 L1 校验不符: {proposal}",
        )
        evidence = proposal["gate_report"]["evidence"]["trigger_evidence"]
        ctx.require(
            evidence["document_ref"] == DOCUMENT_REF
            and evidence["chunk_ref"] == f"{DOCUMENT_REF}#chunk-2"
            and evidence["section"] == "订单数",
            f"文档证据不符: {evidence}",
        )
    ctx.require(not targets, f"审批队列缺少草稿: {targets}")
    return {"proposals": run["proposals_created"], "document_ref": DOCUMENT_REF}
