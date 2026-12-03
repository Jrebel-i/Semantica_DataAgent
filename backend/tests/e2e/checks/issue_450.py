"""Phase 3 acceptance through discovery, corrections, builds and knowledge APIs."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from unittest.mock import patch

from checks import issue_446, issue_447
from checks._conversation import parse_sse
from fastapi.testclient import TestClient
from harness import CheckContext

from semantica_dataagent import agent_runner, discovery_executor, knowledge
from semantica_dataagent.agent_types import DONE, AgentEvent
from semantica_dataagent.semantic_overrides import (
    OVERRIDE_RELATIVE_PATH,
    load_overrides_file,
)
from semantica_dataagent.source_directory import git

PROJECT = {"project": "default"}
CORRECTIONS = "/api/v1/corrections"
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "issue_450"
ORDER_SLUG = "order-identifier"
ORDER_FIELD = "field:shop.orders.id"
DISCOVERY_FIELD = "field:shop.dwd_orders.amount"


def _service_database_environment(ctx: CheckContext) -> dict[str, str]:
    service = ctx.runtime.server
    assert service is not None, "harness service is not running"
    environment = dict(
        item.split(b"=", 1)
        for item in Path(f"/proc/{service.pid}/environ").read_bytes().split(b"\0")
        if b"=" in item
    )
    return {
        "DATAAGENT_DB_PATH": str(ctx.runtime.db_path),
        "DATAAGENT_ENCRYPTION_KEY": os.fsdecode(
            environment[b"DATAAGENT_ENCRYPTION_KEY"]
        ),
    }


@contextmanager
def _history_discovery(ctx: CheckContext) -> Iterator[None]:
    rows = [[issue_446.HISTORY_SQL, "EOF", f"caller-{index}"] for index in range(3)]

    async def execute(**kwargs: Any) -> discovery_executor.DiscoveryQueryResult:
        return discovery_executor.DiscoveryQueryResult(
            "fixture", kwargs["sql"], ["sql_text", "exec_status", "caller"], rows, 3, 0
        )

    with (
        patch.dict(
            os.environ,
            {
                **_service_database_environment(ctx),
                "GATEWAY_AGENT_KEY": "fixture-agent-key",
                "DATAAGENT_SYNTH_BATCH_SIZE": "50",
            },
        ),
        patch.object(knowledge, "describe", lambda **_: issue_446._tables()),
        patch.object(knowledge, "search", lambda *args, **kwargs: []),
        patch.object(discovery_executor, "execute_readonly_dtb_query", execute),
        patch.object(
            discovery_executor,
            "resolve_executor_plugin",
            lambda project_id=None: ("fixture", {}),
        ),
    ):
        yield


def _run_history(ctx: CheckContext, slug: str) -> dict[str, Any]:
    me = ctx.rest.get("/api/v1/me")
    ctx.require(me.status_code == 200, me.text)
    proposal = issue_446._proposal()
    proposal["target"] = f"concept:{slug}"
    concepts = proposal["structured_patch"]["concepts"]
    concepts[slug] = concepts.pop(issue_446.SLUG)
    run = issue_446._run(ctx, me.json()["user_id"], lambda _: {"proposals": [proposal]})
    ctx.require(run["status"] == "completed", f"Discovery Run 未完成: {run}")
    return run


def _corrections(ctx: CheckContext) -> list[dict[str, Any]]:
    response = ctx.rest.get(CORRECTIONS, params=PROJECT)
    ctx.require(response.status_code == 200, response.text)
    return response.json()


def _require_queued(
    ctx: CheckContext, target: str, proposal_id: str, *, status: str, source: str
) -> dict[str, Any]:
    matches = [item for item in _corrections(ctx) if item["target"] == target]
    ctx.require(
        [(item["id"], item["status"], item["source"]) for item in matches]
        == [(proposal_id, status, source)],
        f"审批列表应仅有一条 {status} / {source} 的 {target}: {matches}",
    )
    return matches[0]


def check_discovery_queue_and_cooldown(ctx: CheckContext) -> dict[str, Any]:
    slug = issue_446.SLUG
    target = f"concept:{slug}"
    with _history_discovery(ctx):
        first = _run_history(ctx, slug)
        ctx.require(
            first["proposals_created"] == 1 and len(first["proposal_ids"]) == 1,
            f"高频查询应产生一条提案: {first}",
        )
        ctx.require(
            any(
                candidate["target"] == target
                and candidate["decision"] == "proposed"
                and candidate["evidence"].get("sql_clusters")
                for candidate in first["candidates"]
            ),
            f"缺少高频查询来源证据: {first['candidates']}",
        )
        proposal_id = first["proposal_ids"][0]
        _require_queued(ctx, target, proposal_id, status="pending", source="discovery")

        duplicate = _run_history(ctx, slug)
        ctx.require(
            duplicate["duplicates_skipped"] == 1
            and duplicate["proposals_created"] == 0,
            f"待审批期间相同草稿未判重: {duplicate}",
        )
        _require_queued(ctx, target, proposal_id, status="pending", source="discovery")

        rejected = ctx.rest.post(f"{CORRECTIONS}/{proposal_id}/reject", params=PROJECT)
        ctx.require(
            rejected.status_code == 200 and rejected.json()["status"] == "rejected",
            rejected.text,
        )
        cooldown = _run_history(ctx, slug)
        ctx.require(
            cooldown["duplicates_skipped"] == 1 and cooldown["proposals_created"] == 0,
            f"驳回后冷却期内相同草稿未判重: {cooldown}",
        )
        _require_queued(ctx, target, proposal_id, status="rejected", source="discovery")
    return {
        "proposal_id": proposal_id,
        "pending_duplicates_skipped": duplicate["duplicates_skipped"],
        "rejected_duplicates_skipped": cooldown["duplicates_skipped"],
    }


def check_markdown_metric_draft(ctx: CheckContext) -> dict[str, Any]:
    evidence = issue_447.check_markdown_discovery_queues_metric_and_concept_drafts(ctx)
    rows = {item["target"]: item for item in _corrections(ctx)}
    proposal = rows.get(f"metric:{issue_447.METRIC}", {})
    metric = (
        (proposal.get("structured_patch") or {})
        .get("metrics", {})
        .get(issue_447.METRIC)
    )
    expected = {
        "dialect": "doris",
        "table": "shop.orders",
        "expression": "COUNT(DISTINCT id)",
        "concept_ref": issue_447.CONCEPT,
    }
    ctx.require(
        metric is not None
        and all(metric.get(key) == value for key, value in expected.items()),
        f"Markdown 指标草稿缺少预期定义: {metric}",
    )
    concept = rows.get(f"concept:{issue_447.CONCEPT}", {})
    ctx.require(
        issue_447.CONCEPT
        in (concept.get("structured_patch") or {}).get("concepts", {}),
        f"指标 concept_ref 没有对应的概念草稿: {concept}",
    )
    return {**evidence, "metric_proposal_id": proposal["id"], **expected}


def _require_disposable_source(ctx: CheckContext) -> None:
    ctx.require(
        ctx.source_dir.is_relative_to(ctx.config.scratch) and ctx.source_dir != FIXTURE,
        "使用 --source-dir 指定 --scratch 下的 issue_450 夹具副本",
    )


def _approve(ctx: CheckContext, proposal_id: str) -> str:
    _require_disposable_source(ctx)
    response = ctx.rest.post(f"{CORRECTIONS}/{proposal_id}/approve", params=PROJECT)
    ctx.require(response.status_code == 200, response.text)
    proposal = response.json()
    ctx.require(
        proposal["status"] == "approved" and proposal["commit_sha"],
        f"批准后缺少源仓库提交: {proposal}",
    )
    return proposal["commit_sha"]


def _read_concept(ctx: CheckContext, slug: str, field: str) -> dict[str, Any]:
    ref = f"concept:{slug}"
    response = ctx.rest.get(f"/api/v1/concepts/{ref}", params=PROJECT)
    ctx.require(response.status_code == 200, response.text)
    concept = response.json()
    ctx.require(
        concept["ref"] == ref
        and [mapping["ref"] for mapping in concept["maps_to"]] == [field],
        f"图中概念或 MAPS_TO 端点错误: {concept}",
    )
    return concept


def check_approved_discovery_concept_build(ctx: CheckContext) -> dict[str, Any]:
    slug = "phase3-approved-order-amount"
    ref = f"concept:{slug}"
    response = ctx.rest.get(f"/api/v1/concepts/{ref}", params=PROJECT)
    ctx.require(response.status_code == 404, f"新概念已在构建前存在: {response.text}")
    with _history_discovery(ctx):
        run = _run_history(ctx, slug)
    ctx.require(
        run["proposals_created"] == 1 and len(run["proposal_ids"]) == 1,
        f"待批准的发现提案未入队: {run}",
    )

    proposal_id = run["proposal_ids"][0]
    commit = _approve(ctx, proposal_id)
    build = _wait_for_proposal_build(ctx, proposal_id, "succeeded")
    override_path = ctx.source_dir / OVERRIDE_RELATIVE_PATH
    ctx.require(
        git(ctx.source_dir, "show", f"{commit}:{OVERRIDE_RELATIVE_PATH}")
        == override_path.read_bytes(),
        f"批准提交 {commit} 缺少当前覆盖层: {ref}",
    )
    overrides, _ = load_overrides_file(ctx.source_dir)
    ctx.require(slug in overrides["concepts"], f"批准未写入覆盖层: {ref}")
    _read_concept(ctx, slug, DISCOVERY_FIELD)
    return {"proposal_id": proposal_id, "build_id": build["id"], "ref": ref}


def _alias_payload(alias: str) -> dict[str, Any]:
    return {
        "target": f"concept:{ORDER_SLUG}",
        "target_kind": "override",
        "reason": "补充术语页遗漏的业务别名",
        "structured_patch": {
            "version": 1,
            "concepts": {ORDER_SLUG: {"synonyms": ["订购编号", alias]}},
        },
    }


def _submit_alias(ctx: CheckContext, alias: str) -> str:
    response = ctx.rest.post(CORRECTIONS, params=PROJECT, json=_alias_payload(alias))
    ctx.require(response.status_code == 201, response.text)
    proposal = response.json()
    ctx.require(
        proposal["status"] == "pending" and proposal["target_kind"] == "override",
        f"术语纠错未进入待审批: {proposal}",
    )
    return proposal["id"]


def check_term_correction_appears_in_queue(ctx: CheckContext) -> dict[str, Any]:
    alias = "店铺购单号"
    proposal_id = _submit_alias(ctx, alias)
    target = f"concept:{ORDER_SLUG}"
    # Other checks may also submit updates to this concept in the same harness.
    rows = [item for item in _corrections(ctx) if item["id"] == proposal_id]
    ctx.require(
        [
            (item["target"], item["status"], item["source"], item["target_kind"])
            for item in rows
        ]
        == [(target, "pending", "manual", "override")]
        and rows[0]["structured_patch"]["version"] == 1
        and rows[0]["structured_patch"]["concepts"]
        == _alias_payload(alias)["structured_patch"]["concepts"],
        f"审批列表没有术语页提交的原草稿: {rows}",
    )

    payload = _alias_payload(alias)
    del payload["structured_patch"]
    rejected = ctx.rest.post(
        CORRECTIONS, params=PROJECT, json={**payload, "patch": alias}
    )
    ctx.require(
        rejected.status_code == 422
        and "Concept corrections require structured_patch" in rejected.json()["detail"],
        f"仅 patch 的概念纠错应要求 structured_patch: {rejected.status_code} {rejected.text}",
    )
    return {"proposal_id": proposal_id, "patch_only_status": rejected.status_code}


def check_no_separate_concept_approval_api(ctx: CheckContext) -> None:
    from semantica_dataagent.app import app

    paths = app.openapi()["paths"]
    writes = {
        (path, method)
        for path, operations in paths.items()
        if "concept" in path.lower()
        for method in ("post", "put", "patch", "delete")
        if method in operations
    }
    ctx.require(not writes, f"OpenAPI 暴露了独立的概念写接口: {sorted(writes)}")

    for path in ("/api/v1/concepts", "/api/v1/concepts/{ref}"):
        ctx.require("get" in paths.get(path, {}), f"OpenAPI 缺少只读路由: GET {path}")

    detail_path = f"/api/v1/concepts/concept:{ORDER_SLUG}"
    for method, path in (
        ("POST", f"{detail_path}/approve"),
        ("PUT", detail_path),
        ("DELETE", detail_path),
    ):
        response = ctx.rest.request(method, path, params=PROJECT)
        ctx.require(
            response.status_code in {404, 405},
            f"概念写接口现场探测预期 HTTP 404 或 405: "
            f"{method} {path} 返回 HTTP {response.status_code}",
        )


def _current_generation(ctx: CheckContext) -> str:
    response = ctx.rest.get("/api/v1/generations", params=PROJECT)
    ctx.require(response.status_code == 200, response.text)
    [current] = [
        row["name"] for row in response.json()["generations"] if row["current"]
    ]
    return current


def _wait_for_proposal_build(
    ctx: CheckContext, proposal_id: str, expected_status: str
) -> dict[str, Any]:
    deadline = monotonic() + ctx.config.build_timeout
    while monotonic() < deadline:
        response = ctx.rest.get(
            "/api/v1/builds",
            params={**PROJECT, "correction_proposal_id": proposal_id},
        )
        ctx.require(response.status_code == 200, response.text)
        for build in response.json():
            ctx.require(
                build["correction_proposal_id"] == proposal_id
                and build["project_id"] == PROJECT["project"]
                and build["build_type"] == "incremental",
                f"构建关联不符: {build}",
            )
            if build["status"] in {"succeeded", "failed", "cancelled"}:
                ctx.require(build["status"] == expected_status, str(build))
                return build
        sleep(ctx.config.poll_interval)
    raise AssertionError(f"未等到提案 {proposal_id} 的构建进入 {expected_status}")


def check_approved_alias_is_searchable(ctx: CheckContext) -> dict[str, Any]:
    from semantica_dataagent.app import app

    question = "商家交易识别号"
    ref = f"concept:{ORDER_SLUG}"
    model = "fixture"
    provider = ctx.rest.post(
        "/api/v1/providers",
        json={
            "name": "Issue 537 fixture",
            "type": "anthropic-messages",
            "base_url": "http://127.0.0.1:1",
            "models": [model],
        },
    )
    ctx.require(provider.status_code == 201, provider.text)

    class RetrievalRunner:
        agent_id = "pi"

        def available(self):
            return True

        async def run(self, request):
            ctx.require(question in request.prompt, "问答没有收到原问题")
            search = ctx.rest.get(
                "/api/v1/search",
                params={**PROJECT, "scope": "concepts", "query": question, "top_k": 5},
            )
            ctx.require(search.status_code == 200, search.text)
            citations = [
                {"ref": hit["ref"], "type": "concept"}
                for hit in search.json()
                if "alias" in hit["sources"]
            ]
            yield AgentEvent(DONE, {"text": "术语检索完成", "citations": citations})

    def ask(client: TestClient) -> tuple[dict[str, Any], dict[str, Any]]:
        response = client.post(
            "/api/v1/conversations/ask",
            json={
                **PROJECT,
                "question": question,
                "agent": "pi",
                "provider_id": provider.json()["id"],
                "model": model,
            },
        )
        ctx.require(response.status_code == 200, response.text)
        events = parse_sse(response.text)
        ctx.require(bool(events) and events[-1][0] == "done", f"问答失败: {events}")
        done = events[-1][1]
        detail = ctx.rest.get(f"/api/v1/conversations/{done['conversation_id']}")
        ctx.require(detail.status_code == 200, detail.text)
        conversation = detail.json()
        [turn] = conversation["turns"]
        ctx.require(
            conversation["project_id"] == PROJECT["project"]
            and turn["id"] == done["turn_id"]
            and turn["question"] == question
            and turn["citations"] == done["citations"],
            "持久化的问答轮次与回答不一致",
        )
        return conversation, turn

    with (
        patch.dict(os.environ, _service_database_environment(ctx)),
        patch.dict(agent_runner.RUNNERS, {"pi": RetrievalRunner()}),
        closing(
            TestClient(app, headers={"Authorization": f"Bearer {ctx.token}"})
        ) as client,
    ):
        original, original_turn = ask(client)
        ctx.require(
            all(citation["ref"] != ref for citation in original_turn["citations"]),
            f"发布前已命中新增别名 {question}",
        )
        generation = _current_generation(ctx)
        payload = {
            **_alias_payload(question),
            "conversation_id": original["id"],
        }
        response = ctx.rest.post(CORRECTIONS, params=PROJECT, json=payload)
        ctx.require(response.status_code == 201, response.text)
        proposal = response.json()
        proposal_id = proposal["id"]
        ctx.require(
            proposal["conversation_id"] == original["id"]
            and proposal["status"] == "pending",
            "提案没有保留原对话",
        )
        _approve(ctx, proposal_id)
        build = _wait_for_proposal_build(ctx, proposal_id, "succeeded")
        current = _current_generation(ctx)
        ctx.require(current != generation, f"增量构建没有发布新知识代: {current}")
        concept = _read_concept(ctx, ORDER_SLUG, ORDER_FIELD)
        ctx.require(question in concept["synonyms"], "新代概念缺少已批准的别名")
        _, repeated_turn = ask(client)

    ctx.require(
        {"ref": ref, "type": "concept"} in repeated_turn["citations"],
        f"原问题复查没有引用 {ref}: {repeated_turn['citations']}",
    )
    return {
        "proposal_id": proposal_id,
        "build_id": build["id"],
        "generation": current,
        "question": question,
        "original_turn_id": original_turn["id"],
        "repeated_turn_id": repeated_turn["id"],
        "citation": ref,
    }


def check_failed_correction_build_keeps_published_aliases(
    ctx: CheckContext,
) -> dict[str, Any]:
    _require_disposable_source(ctx)
    alias = "渠道成交凭号"
    before = _read_concept(ctx, ORDER_SLUG, ORDER_FIELD)
    ctx.require(alias not in before["synonyms"], f"夹具已有待补别名: {before}")
    generation = _current_generation(ctx)
    proposal_id = _submit_alias(ctx, alias)

    # A malformed canonical file fails the source read. A dangling MAPS_TO
    # would only produce a warning, so it cannot exercise the failure path.
    fields = ctx.source_dir / "fields.json"
    original = fields.read_bytes()
    try:
        fields.write_text("{}", encoding="utf-8")
        _approve(ctx, proposal_id)
        build = _wait_for_proposal_build(ctx, proposal_id, "failed")
        error = build["error"] or ""
        ctx.require(
            "fields.json" in error and "Expected an array" in error,
            f"构建未因预期的输入错误失败: {build}",
        )
    finally:
        fields.write_bytes(original)

    overrides, _ = load_overrides_file(ctx.source_dir)
    ctx.require(
        alias in overrides["concepts"][ORDER_SLUG]["synonyms"],
        "失败场景没有实际批准并写入待发布的别名",
    )
    current = _current_generation(ctx)
    ctx.require(
        current == generation, f"构建失败却切换了知识代: {generation} → {current}"
    )
    after = _read_concept(ctx, ORDER_SLUG, ORDER_FIELD)
    ctx.require(
        after["synonyms"] == before["synonyms"] and alias not in after["synonyms"],
        f"构建失败却改变了已发布别名: {after}",
    )
    return {"proposal_id": proposal_id, "build_id": build["id"], "generation": current}
