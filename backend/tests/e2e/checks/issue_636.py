"""Exercise reconciliation with real published graph and SQLite approval state."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import yaml
from checks.issue_423 import _build
from semantica_dataagent import (
    discovery_runner,
    evolution_runner,
    knowledge_synthesizer,
)
from semantica_dataagent.db import DiscoveryPlanDecision, sessions

DOC = "document:metrics/orders.md"
STATEMENT = "按订单编号去重统计已创建订单"
DIFFERENCE = {
    "description": {
        "document": STATEMENT,
        "current": "旧订单定义",
        "suggested": STATEMENT,
    }
}
METRIC = {
    "name": "订单数量",
    "expression": "COUNT(id)",
    "dialect": "doris",
    "table": "shop.orders",
    "concept_ref": "issue-636-orders",
}


def check_document_reconciliation(ctx):
    assert ctx.source_dir.is_relative_to(ctx.config.scratch), (
        "Use a disposable source copy inside --scratch"
    )
    source = ctx.source_dir / "concepts.json"
    assert not source.exists()
    source.write_text(
        json.dumps(
            [
                {
                    "ref": "concept:issue-636-orders",
                    "name": "已创建订单",
                    "description": "旧订单定义",
                    "references": [DOC],
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    overrides = ctx.source_dir / "overrides" / "semantic_overrides.yaml"
    assert not overrides.exists()
    overrides.parent.mkdir(exist_ok=True)
    overrides.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "metrics": {"issue-636-count": METRIC},
                "concepts": {
                    "issue-636-obsolete": {
                        "name": "历史废弃概念",
                        "references": [DOC],
                    }
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    _build(ctx, "full")

    response = ctx.rest.get("/api/v1/me")
    response.raise_for_status()
    owner_id = response.json()["user_id"]
    server = ctx.runtime.server
    assert server is not None
    environment = dict(
        item.split(b"=", 1)
        for item in Path(f"/proc/{server.pid}/environ").read_bytes().split(b"\0")
        if b"=" in item
    )

    def llm(payload):
        for index, chunk in enumerate(payload["chunks"]):
            if STATEMENT not in chunk:
                continue
            location = payload["evidence_locations"][index]
            assert location["doc_ref"] == DOC and location["section_ref"]
            base = {
                **location,
                "chunk_index": index,
                "statement": STATEMENT,
                "reason": "依据订单文档对账",
            }
            bad = "COUNT("
            return {
                "proposals": [
                    {
                        **base,
                        "action": "update",
                        "difference": DIFFERENCE,
                        "structured_patch": {
                            "version": 1,
                            "concepts": {
                                "issue-636-orders": {"description": STATEMENT}
                            },
                        },
                    },
                    {
                        **base,
                        "action": "create",
                        "structured_patch": {
                            "version": 1,
                            "concepts": {"issue-636-new": {"name": "新增订单概念"}},
                        },
                    },
                    {
                        **base,
                        "action": "update",
                        "difference": {
                            "expression": {
                                "document": bad,
                                "current": METRIC["expression"],
                                "suggested": bad,
                            }
                        },
                        "structured_patch": {
                            "version": 1,
                            "metrics": {
                                "issue-636-count": {**METRIC, "expression": bad},
                            },
                        },
                    },
                    {**base, "action": "retain"},
                ]
            }
        return {"proposals": []}

    def run(model=llm):
        result = discovery_runner.create_discovery_run(
            "default",
            owner_id=owner_id,
            mine_query_history=False,
            overrides={"doc_source_enabled": True},
        )
        discovery_runner.execute_discovery_run(
            result["id"], owner_id=owner_id, llm_fn=model
        )
        response = ctx.rest.get(
            f"/api/v1/projects/default/discovery/runs/{result['id']}"
        )
        response.raise_for_status()
        detail = response.json()
        assert detail["status"] == "completed", detail
        return detail

    with patch.dict(
        os.environ,
        {
            "DATAAGENT_DB_PATH": str(ctx.runtime.db_path),
            "DATAAGENT_ENCRYPTION_KEY": os.fsdecode(
                environment[b"DATAAGENT_ENCRYPTION_KEY"]
            ),
        },
    ):
        first = run()
        response = ctx.rest.post("/api/v1/discovery/context/backfill")
        response.raise_for_status()
        repeat = run()

        def deprecation_model(payload):
            for index, chunk in enumerate(payload["chunks"]):
                if STATEMENT in chunk:
                    return {
                        "proposals": [
                            {
                                **payload["evidence_locations"][index],
                                "action": "deprecate",
                                "chunk_index": index,
                                "target": target,
                                "statement": "文档现行定义只描述新订单口径",
                            }
                            for target in (
                                "concept:issue-636-obsolete",
                                "concept:issue-636-orders",
                            )
                        ]
                    }
            return {"proposals": []}

        deprecated = run(deprecation_model)
        assert len(deprecated["proposal_ids"]) == 1, deprecated
        assert len(first["proposal_ids"]) == 2, first
        assert not repeat["proposal_ids"], repeat
        with sessions()() as db:
            reports = [row.gate_report for row in db.query(DiscoveryPlanDecision).all()]
        assert any(
            report["evidence"]["reconciliation"]["action"] == "noop"
            and report["evidence"]["reconciliation"]["definition_version"]
            for report in reports
        )
        assert any("无法解析" in str(report["errors"]) for report in reports), reports
        assert any(
            report["evidence"]["reconciliation"].get("disposition")
            == "retain_in_document"
            for report in reports
        )

    def proposals(**params):
        response = ctx.rest.get("/api/v1/corrections", params=params)
        response.raise_for_status()
        return response.json()

    children = [row for row in proposals() if row["id"] in first["proposal_ids"]]
    plan_id = children[0]["plan_id"]
    assert plan_id and {row["plan_id"] for row in children} == {plan_id}
    obsolete = next(
        row for row in proposals() if row["id"] in deprecated["proposal_ids"]
    )
    assert obsolete["target"] == "concept:issue-636-obsolete", obsolete
    assert (
        obsolete["structured_patch"]["concepts"]["issue-636-obsolete"]["deprecated"]
        is True
    )
    update = next(
        row for row in children if row["target"] == "concept:issue-636-orders"
    )
    assert (
        update["evidence"]["trigger_evidence"]["reconciliation"]["difference"]
        == DIFFERENCE
    )
    routing = update["gate_report"]["routing"]
    with patch.dict(
        os.environ,
        {
            "DATAAGENT_DB_PATH": str(ctx.runtime.db_path),
            "DATAAGENT_ENCRYPTION_KEY": os.fsdecode(
                environment[b"DATAAGENT_ENCRYPTION_KEY"]
            ),
        },
    ):
        candidate = knowledge_synthesizer.synthesize_knowledge(
            project_id="default",
            source_type="evolution",
            description="工单建议补充订单概念",
            llm_fn=lambda _: {
                "route": "override",
                "target": "concept:issue-636-other",
                "reason": "工单建议补充订单概念",
                "structured_patch": {
                    "version": 1,
                    "concepts": {"issue-636-other": {"name": "工单订单概念"}},
                },
            },
        )
        persisted = evolution_runner._persist_evolution_proposal(
            project_id="default",
            run_id="issue-636-evolution",
            plugin_id="issue-636",
            actor=discovery_runner._requester_for_owner(owner_id, "default"),
            candidate=candidate,
            batch_trace_ids=["issue-636-trace"],
            batch_session_ids=[],
            window_since=None,
            window_until=None,
            conversation_count=1,
            message_summary=[],
        )
    other = persisted["gate_report"]["routing"]
    assert (
        persisted["evidence"]["trigger_evidence"]["evolution_run_id"]
        == "issue-636-evolution"
    )
    assert routing["model_choice"] == "ontology", routing
    assert other["model_choice"] == "override", other
    assert (routing["source_type"], other["source_type"]) == (
        "document_discovery",
        "evolution",
    )
    assert routing["allowed"] and other["allowed"]
    assert routing["destination"] == other["destination"] == "ontology"
    assert (
        "md" not in routing["allowed_destinations"]
        and "md" in other["allowed_destinations"]
    )

    response = ctx.rest.post(f"/api/v1/corrections/{update['id']}/approve")
    assert response.is_success, response.text
    assert {row["status"] for row in proposals(plan_id=plan_id)} == {
        "approved",
        "pending",
    }
    response = ctx.rest.get(f"/api/v1/discovery/plans/{plan_id}")
    response.raise_for_status()
    assert response.json()["status"] == "partial", response.json()
    response = ctx.rest.post(f"/api/v1/discovery/plans/{plan_id}/approve")
    assert response.is_success, response.text
    assert response.json()["errors"] == {}
    assert response.json()["plan"]["status"] == "completed"
    approved = proposals(plan_id=plan_id)
    assert {row["status"] for row in approved} == {"approved"}
    assert (
        next(row for row in approved if row["id"] == update["id"])["gate_report"][
            "routing"
        ]
        == routing
    )
    return {"plan_id": plan_id, "approved": 2, "repeat_proposals": 0}
