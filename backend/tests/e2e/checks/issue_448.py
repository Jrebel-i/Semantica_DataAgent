"""Verify evolution proposal persistence and project catalog isolation."""

import base64
import json
import os
import time
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from semantica_dataagent import evolution_runner, knowledge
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


@contextmanager
def _evolution_environment(ctx):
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
        yield


def _admin_id(ctx):
    response = ctx.rest.get("/api/v1/me")
    ctx.require(response.is_success, response.text)
    return response.json()["user_id"]


def check_evolution_concept_is_linked_and_visible_in_corrections(ctx):
    with _evolution_environment(ctx):
        result = evolution_runner.run_evolution(
            "default",
            created_by=_admin_id(ctx),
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


def _build_project_with_distinct_order_field(ctx):
    project = ctx.rest.post(
        "/api/v1/projects",
        json={"name": f"{ctx.generation}-partner", "type": "warehouse"},
    )
    ctx.require(project.status_code == 201, project.text)
    project_id = project.json()["id"]
    params = {"project": project_id}
    auto_build = ctx.rest.put(
        f"/api/v1/projects/{project_id}/auto-build", json={"enabled": False}
    )
    ctx.require(auto_build.is_success, auto_build.text)
    table = {"database": "shop", "name": "orders", "comment": "合作方订单"}
    field = {
        "database": "shop",
        "table": "orders",
        "name": "partner_id",
        "type": "bigint",
        "comment": "合作方单号",
        "partition": False,
    }
    uploaded = ctx.rest.post(
        "/api/v1/source/upload",
        params=params,
        json={
            "target": "canonical",
            "files": [
                {
                    "path": filename,
                    "content_base64": base64.b64encode(
                        json.dumps(rows).encode()
                    ).decode(),
                }
                for filename, rows in (
                    ("tables.json", [table]),
                    ("fields.json", [field]),
                )
            ],
        },
    )
    ctx.require(uploaded.is_success, uploaded.text)
    response = ctx.rest.post(
        "/api/v1/builds", params=params, json={"build_type": "full"}
    )
    ctx.require(response.status_code == 202, response.text)
    build_id = response.json()["id"]
    deadline = time.monotonic() + ctx.config.build_timeout
    while time.monotonic() < deadline:
        response = ctx.rest.get(f"/api/v1/builds/{build_id}", params=params)
        ctx.require(response.is_success, response.text)
        build = response.json()
        if build["status"] not in {"queued", "running"}:
            ctx.require(build["status"] == "succeeded", f"项目目录构建失败: {build}")
            return project_id
        time.sleep(ctx.config.poll_interval)
    raise AssertionError(f"项目目录构建超时: {build_id}")


def _field_refs(project_id):
    return {
        field["ref"]
        for table in knowledge.describe(summary=False, project_id=project_id)
        for field in table["fields"]
    }


def check_evolution_mapping_catalog_is_project_scoped(ctx):
    project_id = _build_project_with_distinct_order_field(ctx)
    local_ref = "field:shop.orders.partner_id"
    default_ref = "field:shop.orders.id"

    def fake_llm(_context):
        return {
            "proposals": [
                {
                    "route": "override",
                    "reason": "从对话归纳业务单号对应的订单字段",
                    "structured_patch": {
                        "version": 1,
                        "concepts": {slug: {"name": name, "maps_to": [{"ref": ref}]}},
                    },
                }
                for slug, name, ref in (
                    ("partner-order-number", "合作方单号", local_ref),
                    ("default-order-number", "默认项目单号", default_ref),
                )
            ]
        }

    with _evolution_environment(ctx):
        default_refs = _field_refs("default")
        project_refs = _field_refs(project_id)
        ctx.require(
            default_ref in default_refs and local_ref not in default_refs,
            f"默认项目目录字段异常: {default_refs}",
        )
        ctx.require(
            project_refs == {local_ref},
            f"非默认项目目录字段异常: {project_refs}",
        )
        result = evolution_runner.run_evolution(
            project_id,
            created_by=_admin_id(ctx),
            trace_source=_TraceSource(),
            llm_fn=fake_llm,
        )

    response = ctx.rest.get(
        f"/api/v1/projects/{project_id}/evolution/runs/{result['id']}"
    )
    ctx.require(response.is_success, response.text)
    run = response.json()
    ctx.require(
        run["status"] == "succeeded"
        and run["proposals_generated"] == 2
        and run["proposals_created"] == run["l1_rejected"] == 1
        and run["catalog_retried"]
        == run["catalog_deferred"]
        == run["duplicates_skipped"]
        == run["proposals_unprocessed"]
        == 0,
        f"演化未按项目目录接受和拒绝映射: {run}",
    )
    response = ctx.rest.get("/api/v1/corrections", params={"project": project_id})
    ctx.require(response.is_success, response.text)
    (proposal,) = response.json()
    ctx.require(
        run["proposal_ids"] == [proposal["id"]]
        and proposal["target"] == "concept:partner-order-number"
        and proposal["structured_patch"]["concepts"]["partner-order-number"]["maps_to"]
        == [{"ref": local_ref}],
        f"待审队列缺少本项目映射: {proposal}",
    )
    return {
        "project_id": project_id,
        "run_id": run["id"],
        "accepted_ref": local_ref,
        "rejected_ref": default_ref,
    }
