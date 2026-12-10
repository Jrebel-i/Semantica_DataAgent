"""Unit and integration tests for the unified LLM knowledge synthesizer."""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("DATAAGENT_AGENT_MODE", "local")
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    from semantica_dataagent.cli import initialize

    return initialize()


def _seed_project(
    project_id: str,
    *,
    project_type: str = "warehouse",
    source_dir: Path | None = None,
) -> None:
    from semantica_dataagent.db import (
        GenerationPointer,
        KnowledgeGeneration,
        Project,
        ProjectSetting,
        sessions,
    )

    with sessions().begin() as db:
        db.add(
            Project(
                id=project_id,
                name=f"Synth {project_id}",
                type=project_type,
                status="active",
            )
        )
        gen = f"{project_id}_g1"
        db.add(KnowledgeGeneration(name=gen, project_id=project_id, build_id=1))
        db.add(GenerationPointer(project_id=project_id, generation=gen))
        if source_dir is not None:
            source_dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "-C", str(source_dir), "init", "-q"], check=True)
            db.add(
                ProjectSetting(
                    project_id=project_id,
                    key="source_directory",
                    value=str(source_dir),
                )
            )


def _mock_warehouse_graph(
    monkeypatch: pytest.MonkeyPatch, docs: list[dict], tables: list[dict]
):
    from semantica_dataagent import knowledge

    def fake_execute(_store, query, params):
        if "SDADocument" in query and "coalesce(d.generated" in query:
            return docs
        if "SDAEntity" in query and params.get("ref"):
            for d in docs:
                if d["ref"] == params["ref"]:
                    return [{"node": dict(d)}]
        return []

    monkeypatch.setattr(knowledge, "read_graph", lambda _v: object())
    monkeypatch.setattr(knowledge, "execute", fake_execute)
    monkeypatch.setattr(
        knowledge, "describe", lambda summary=False, project_id=None, *, generation=...: tables
    )
    monkeypatch.setattr(knowledge, "search", lambda *a, **kw: [])


def test_synthesizer_auto_routes_override_existing_md_and_new_md(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent import knowledge_synthesizer

    _setup_env(tmp_path, monkeypatch)
    src = tmp_path / "src_route"
    _seed_project("projroute", project_type="warehouse", source_dir=src)
    (src / "knowledge" / "metrics").mkdir(parents=True)
    (src / "knowledge" / "metrics" / "gmv.md").write_text(
        "# GMV 口径\n\n统计已支付订单金额。\n", encoding="utf-8"
    )

    docs = [
        {
            "ref": "document:metrics/gmv.md",
            "category": "metrics",
            "path": "gmv.md",
            "source_file": "knowledge/metrics/gmv.md",
            "title": "GMV 口径",
            "content": "# GMV 口径\n\n统计已支付订单金额。\n",
        }
    ]
    tables = [
        {
            "database": "shop",
            "name": "orders",
            "comment": "订单表",
            "fields": [
                {"name": "id", "type": "bigint", "comment": "主键"},
                {"name": "status", "type": "string", "comment": "状态"},
                {"name": "amount", "type": "decimal", "comment": "金额"},
            ],
        },
        {
            "database": "shop",
            "name": "users",
            "comment": "用户表",
            "fields": [{"name": "id", "type": "bigint", "comment": "用户ID"}],
        },
    ]
    _mock_warehouse_graph(monkeypatch, docs, tables)

    captured: list[dict] = []

    def stub_llm(ctx: dict) -> dict:
        captured.append(ctx)
        desc = ctx["description"]
        if "新规则文档" in desc:
            return {
                "route": "new_document",
                "new_doc_path": "knowledge/rules/cross_table_refund.md",
                "reason": "新建跨表退款核销规则文档",
                "patch": "# 跨表退款核销规则\n\n关联 orders 与 refunds 表计算净额。\n",
            }
        if "GMV" in desc:
            return {
                "route": "existing_document",
                "target": "document:metrics/gmv.md",
                "reason": "更新 GMV 已有口径文档补充剔除测试账号",
                "patch": "# GMV 口径\n\n统计已支付订单金额。\n\n## 过滤条件\n\n剔除测试账号。\n",
            }
        return {
            "route": "override",
            "reason": "补充订单状态字段同义词与约束",
            "structured_patch": {
                "version": 1,
                "fields": {
                    "shop.orders.status": {
                        "database": "shop",
                        "table": "orders",
                        "name": "status",
                        "synonyms": ["订单状态码"],
                        "instructions": "仅统计 paid 状态",
                    }
                },
            },
        }

    # 1) Single field constraint -> overrides/semantic_overrides.yaml
    res_override = knowledge_synthesizer.synthesize_knowledge(
        project_id="projroute",
        source_type="evolution",
        description="shop.orders.status 别名叫订单状态码，统计只看 paid",
        raw_evidence={"trace_ids": ["tr-1"]},
        llm_fn=stub_llm,
    )
    assert res_override.target == "field:shop.orders.status"
    assert res_override.target_kind == "override"
    assert res_override.resolved_path == "model/overrides"
    assert res_override.is_new_file is False
    assert res_override.gate_report["passed"] is True
    assert res_override.evidence["source_type"] == "evolution"
    assert res_override.evidence["trigger_evidence"] == {"trace_ids": ["tr-1"]}
    assert captured[0]["tables"] and captured[0]["documents"]

    # 2) Topic caliber -> merge into existing Markdown document
    res_existing = knowledge_synthesizer.synthesize_knowledge(
        project_id="projroute",
        source_type="manual",
        description="GMV 口径需要剔除测试账号",
        llm_fn=stub_llm,
    )
    assert res_existing.target == "document:metrics/gmv.md"
    assert res_existing.target_kind == "document"
    assert res_existing.resolved_path == "knowledge/metrics/gmv.md"
    assert res_existing.is_new_file is False
    assert "+剔除测试账号。" in res_existing.diff
    assert res_existing.gate_report["passed"] is True

    # 3) No matching doc -> create new Markdown document with /dev/null -> b/... diff
    res_new = knowledge_synthesizer.synthesize_knowledge(
        project_id="projroute",
        source_type="discovery",
        description="沉淀新规则文档：跨表退款核销规则",
        llm_fn=stub_llm,
    )
    assert res_new.target == "document:knowledge/rules/cross_table_refund.md"
    assert res_new.target_kind == "document"
    assert res_new.resolved_path == "knowledge/rules/cross_table_refund.md"
    assert res_new.is_new_file is True
    assert "--- /dev/null" in res_new.diff
    assert "+++ b/knowledge/rules/cross_table_refund.md" in res_new.diff
    assert res_new.gate_report["passed"] is True


def test_synthesizer_anti_duplication_against_existing_and_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent import knowledge_synthesizer
    from semantica_dataagent.db import CorrectionProposal, sessions

    _setup_env(tmp_path, monkeypatch)
    src = tmp_path / "src_dup"
    _seed_project("projdup", project_type="warehouse", source_dir=src)
    from override_fixtures import seed_override_entries

    seed_override_entries(
        src,
        {
            "version": 1,
            "tables": {
                "shop.orders": {
                    "database": "shop",
                    "name": "orders",
                    "comment": "订单主表",
                }
            },
        },
    )
    (src / "knowledge" / "metrics").mkdir(parents=True)
    (src / "knowledge" / "metrics" / "gmv.md").write_text(
        "# GMV\n\n已包含退款剔除规则。\n", encoding="utf-8"
    )
    tables = [
        {"database": "shop", "name": "orders", "fields": [{"name": "amount"}]},
    ]
    _mock_warehouse_graph(monkeypatch, [], tables)

    # Seed a pending proposal for metric daily_gmv
    with sessions().begin() as db:
        db.add(
            CorrectionProposal(
                id="pend-1",
                project_id="projdup",
                owner_id="u1",
                target="metric:daily_gmv",
                patch="version: 1\n",
                original="",
                diff="diff",
                reason="新增日 GMV 指标",
                status="pending",
                source="evolution",
                target_kind="override",
                structured_patch=json.dumps(
                    {
                        "version": 1,
                        "metrics": {
                            "daily_gmv": {
                                "name": "daily_gmv",
                                "expression": "SUM(orders.amount)",
                                "dialect": "doris",
                                "tables": ["shop.orders"],
                            }
                        },
                    }
                ),
            )
        )

    def batch_llm(_ctx: dict) -> dict:
        return {
            "proposals": [
                # Duplicate of existing semantic_overrides.yaml
                {
                    "route": "override",
                    "reason": "重复表注释",
                    "structured_patch": {
                        "version": 1,
                        "tables": {
                            "shop.orders": {
                                "database": "shop",
                                "name": "orders",
                                "comment": "订单主表",
                            }
                        },
                    },
                },
                # Duplicate of pending proposal pend-1
                {
                    "route": "override",
                    "reason": "再次提交同指标",
                    "structured_patch": {
                        "version": 1,
                        "metrics": {
                            "daily_gmv": {
                                "name": "daily_gmv",
                                "expression": "SUM(orders.amount)",
                                "dialect": "doris",
                                "tables": ["shop.orders"],
                            }
                        },
                    },
                },
                # Duplicate of existing markdown content
                {
                    "route": "existing_document",
                    "target": "document:metrics/gmv.md",
                    "reason": "重复文档内容",
                    "patch": "# GMV\n\n已包含退款剔除规则。\n",
                },
                # Novel valid proposal
                {
                    "route": "override",
                    "reason": "新增实付金额说明",
                    "structured_patch": {
                        "version": 1,
                        "fields": {
                            "shop.orders.amount": {
                                "database": "shop",
                                "table": "orders",
                                "name": "amount",
                                "instructions": "单位为分",
                            }
                        },
                    },
                },
            ]
        }

    all_items = knowledge_synthesizer.synthesize_proposals(
        project_id="projdup",
        source_type="discovery",
        description="批量归纳 SQL 模板",
        allow_multi=True,
        skip_duplicates=False,
        llm_fn=batch_llm,
    )
    assert len(all_items) == 4
    assert all_items[0].is_duplicate is True
    assert all_items[0].duplicate_of == "existing_knowledge"
    assert all_items[1].is_duplicate is True
    assert all_items[1].duplicate_of == "pending_proposal:pend-1"
    assert all_items[2].is_duplicate is True
    assert all_items[2].duplicate_of == "existing_knowledge"
    assert all_items[3].is_duplicate is False

    filtered = knowledge_synthesizer.synthesize_proposals(
        project_id="projdup",
        source_type="discovery",
        description="批量归纳 SQL 模板",
        allow_multi=True,
        skip_duplicates=True,
        llm_fn=batch_llm,
    )
    assert len(filtered) == 1
    assert filtered[0].target == "field:shop.orders.amount"


def test_synthesizer_l1_rejects_bad_schema_and_unsafe_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent import knowledge_synthesizer

    _setup_env(tmp_path, monkeypatch)
    src = tmp_path / "src_l1"
    _seed_project("projl1", project_type="warehouse", source_dir=src)
    tables = [{"database": "shop", "name": "orders", "fields": [{"name": "amount"}]}]
    _mock_warehouse_graph(monkeypatch, [], tables)

    # Nonexistent column in physical schema
    bad_field = knowledge_synthesizer.synthesize_knowledge(
        project_id="projl1",
        source_type="manual",
        description="不存在的列",
        llm_fn=lambda _c: {
            "route": "override",
            "reason": "bad field",
            "structured_patch": {
                "version": 1,
                "fields": {
                    "shop.orders.nonexistent": {
                        "database": "shop",
                        "table": "orders",
                        "name": "nonexistent",
                        "comment": "x",
                    }
                },
            },
        },
    )
    assert bad_field.gate_report["passed"] is False
    assert any("does not exist" in e for e in bad_field.gate_report["errors"])

    # Path traversal in new document
    bad_path = knowledge_synthesizer.synthesize_knowledge(
        project_id="projl1",
        source_type="manual",
        description="路径穿越",
        llm_fn=lambda _c: {
            "route": "new_document",
            "new_doc_path": "knowledge/../etc/passwd.md",
            "reason": "bad path",
            "patch": "# evil\n",
        },
    )
    assert bad_path.gate_report["passed"] is False

    # Non-markdown extension in new document
    bad_ext = knowledge_synthesizer.synthesize_knowledge(
        project_id="projl1",
        source_type="manual",
        description="非md文件",
        llm_fn=lambda _c: {
            "route": "new_document",
            "new_doc_path": "knowledge/rules/script.py",
            "reason": "bad ext",
            "patch": "print(1)\n",
        },
    )
    assert bad_ext.gate_report["passed"] is False


def test_synthesizer_resolves_default_and_override_providers_and_raises_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent import knowledge_synthesizer
    from semantica_dataagent.crypto import encrypt
    from semantica_dataagent.db import Provider, Setting, sessions

    _setup_env(tmp_path, monkeypatch)
    src = tmp_path / "src_prov"
    _seed_project("projprov", project_type="document", source_dir=src)
    _mock_warehouse_graph(monkeypatch, [], [])

    # 1) Unconfigured -> LLMUnavailableError
    with pytest.raises(knowledge_synthesizer.LLMUnavailableError) as exc_info:
        knowledge_synthesizer.synthesize_knowledge(
            project_id="projprov",
            source_type="manual",
            description="没有模型",
        )
    assert exc_info.value.code == "llm_unavailable"
    assert exc_info.value.manual_edit_recommended is True

    # 2) Seed two providers and set p2 as assistant default
    with sessions().begin() as db:
        db.add(
            Provider(
                id="p1",
                name="A-OpenAI",
                type="openai-completions",
                base_url="http://127.0.0.1:9991",
                api_key=encrypt("key-1"),
                models=json.dumps(["gpt-4o", "gpt-4o-mini"]),
            )
        )
        db.add(
            Provider(
                id="p2",
                name="B-Anthropic",
                type="anthropic-messages",
                base_url="http://127.0.0.1:9992",
                api_key=encrypt("key-2"),
                models=json.dumps(["claude-sonnet"]),
            )
        )
        db.add(Setting(key="assistant_provider_id", value="p2"))
        db.add(Setting(key="assistant_model", value="claude-sonnet"))

    resolved_default = knowledge_synthesizer.resolve_llm_provider("projprov")
    assert resolved_default is not None
    assert resolved_default["id"] == "p2"
    assert resolved_default["model"] == "claude-sonnet"
    assert resolved_default["api_key"] == "key-2"

    resolved_override = knowledge_synthesizer.resolve_llm_provider(
        "projprov", provider_id="p1", model="gpt-4o-mini"
    )
    assert resolved_override is not None
    assert resolved_override["id"] == "p1"
    assert resolved_override["model"] == "gpt-4o-mini"

    # 3) Test generate_with_llm via mocked httpx.post for openai-completions
    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "route": "new_document",
                                    "new_doc_path": "knowledge/faq/guide.md",
                                    "reason": "整理文档型项目指南",
                                    "patch": "# 指南\n\n规范说明。\n",
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            }

    monkeypatch.setattr(
        knowledge_synthesizer.httpx, "post", lambda *a, **kw: FakeResp()
    )
    out = knowledge_synthesizer.synthesize_knowledge(
        project_id="projprov",
        source_type="manual",
        description="整理平台使用规范",
        provider_id="p1",
        model="gpt-4o-mini",
    )
    assert out.used_llm is True
    assert out.is_new_file is True
    assert out.target == "document:knowledge/faq/guide.md"
    assert out.resolved_path == "knowledge/faq/guide.md"


@pytest.mark.parametrize(
    ("env_value", "expected"),
    [
        (None, 32768),
        ("32768", 32768),
        ("8192", 8192),
        ("invalid", 32768),
        ("0", 32768),
        ("-1", 32768),
    ],
)
def test_anthropic_synthesis_request_max_tokens(monkeypatch, env_value, expected):
    from semantica_dataagent import knowledge_synthesizer

    if env_value is None:
        monkeypatch.delenv("DATAAGENT_LLM_MAX_TOKENS", raising=False)
    else:
        monkeypatch.setenv("DATAAGENT_LLM_MAX_TOKENS", env_value)

    def fake_post(url, *, json, **_kwargs):
        assert url == "https://provider.example/v1/messages"
        assert json["max_tokens"] == expected
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "content": [{"type": "text", "text": '{"proposals": []}'}],
                "stop_reason": "end_turn",
                "usage": {"output_tokens": 8},
            },
        )

    monkeypatch.setattr(knowledge_synthesizer.httpx, "post", fake_post)
    provider = {
        "type": "anthropic-messages",
        "base_url": "https://provider.example",
        "model": "deepseek-v4.1-flash-0.4#claude",
    }
    assert knowledge_synthesizer.invoke_llm_json(provider, "Synthesize", {}) == {
        "proposals": []
    }


@pytest.mark.parametrize("usage", [{"output_tokens": 8192}, None])
def test_anthropic_synthesis_logs_truncated_json(monkeypatch, caplog, usage):
    from semantica_dataagent import knowledge_synthesizer

    response = {
        "content": [{"type": "text", "text": '{"proposals": ['}],
        "stop_reason": "max_tokens",
    }
    if usage is not None:
        response["usage"] = usage

    def fake_post(url, **_kwargs):
        return httpx.Response(200, request=httpx.Request("POST", url), json=response)

    monkeypatch.setattr(knowledge_synthesizer.httpx, "post", fake_post)
    provider = {
        "type": "anthropic-messages",
        "base_url": "https://provider.example",
        "model": "deepseek-v4.1-flash-0.4#claude",
    }

    with caplog.at_level("WARNING", logger=knowledge_synthesizer.__name__):
        assert knowledge_synthesizer.invoke_llm_json(provider, "Synthesize", {}) is None

    output_tokens = None if usage is None else usage["output_tokens"]
    assert any(
        record.name == knowledge_synthesizer.__name__
        and record.levelno == logging.WARNING
        and f"(stop_reason=max_tokens, output_tokens={output_tokens})"
        in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize(
    ("provider_type", "path", "response"),
    [
        pytest.param(
            "anthropic-messages",
            "/v1/messages",
            {
                "content": [{"type": "text", "text": '{"proposals": ['}],
                "stop_reason": "end_turn",
            },
            id="anthropic-end-turn",
        ),
        pytest.param(
            "openai-completions",
            "/chat/completions",
            {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"role": "assistant", "content": '{"proposals": ['},
                    }
                ],
            },
            id="openai-length",
        ),
    ],
)
def test_synthesis_logs_json_decode_error(
    monkeypatch, caplog, provider_type, path, response
):
    from semantica_dataagent import knowledge_synthesizer

    base_url = "https://provider.example"

    def fake_post(url, **_kwargs):
        assert url == base_url + path
        return httpx.Response(200, request=httpx.Request("POST", url), json=response)

    monkeypatch.setattr(knowledge_synthesizer.httpx, "post", fake_post)
    provider = {"type": provider_type, "base_url": base_url, "model": "test-model"}

    with caplog.at_level(logging.WARNING, logger=knowledge_synthesizer.__name__):
        assert knowledge_synthesizer.invoke_llm_json(provider, "Synthesize", {}) is None

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == knowledge_synthesizer.__name__
        and record.levelno == logging.WARNING
    ]
    assert "Knowledge synthesizer LLM call failed: JSONDecodeError" in warnings
    assert all(
        "stop_reason=max_tokens" not in record.getMessage() for record in caplog.records
    )


def test_anthropic_synthesis_parses_valid_json_at_token_limit(monkeypatch, caplog):
    from semantica_dataagent import knowledge_synthesizer

    expected = {"proposals": []}
    response = {
        "content": [{"type": "text", "text": json.dumps(expected)}],
        "stop_reason": "max_tokens",
    }

    def fake_post(url, **_kwargs):
        return httpx.Response(200, request=httpx.Request("POST", url), json=response)

    monkeypatch.setattr(knowledge_synthesizer.httpx, "post", fake_post)
    provider = {
        "type": "anthropic-messages",
        "base_url": "https://provider.example",
        "model": "test-model",
    }

    with caplog.at_level(logging.WARNING, logger=knowledge_synthesizer.__name__):
        assert (
            knowledge_synthesizer.invoke_llm_json(provider, "Synthesize", {})
            == expected
        )

    assert all(
        "stop_reason=max_tokens" not in record.getMessage() for record in caplog.records
    )


def test_synthesizer_scrubs_evidence_without_json_bypass_or_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from datetime import UTC, datetime

    from semantica_dataagent import knowledge_synthesizer

    _setup_env(tmp_path, monkeypatch)
    src = tmp_path / "src_scrub"
    _seed_project("projscrub", project_type="document", source_dir=src)
    _mock_warehouse_graph(monkeypatch, [], [])

    captured: list[dict] = []

    def stub_llm(ctx: dict) -> dict:
        captured.append(ctx)
        return {
            "route": "new_document",
            "new_doc_path": "knowledge/faq/safe_guide.md",
            "reason": "脱敏后归纳",
            "patch": "# 安全指南\n\n规范说明。\n",
        }

    res = knowledge_synthesizer.synthesize_knowledge(
        project_id="projscrub",
        source_type="manual",
        description="整理安全说明",
        raw_evidence={
            "description": 'password="mysecret123"',
            "broken": 'password=abcd"ef',
            "recorded_at": datetime(2026, 1, 1, tzinfo=UTC),
        },
        llm_fn=stub_llm,
    )
    assert res.gate_report["passed"] is True
    ev_dump = json.dumps(captured[0]["evidence"], ensure_ascii=False)
    assert "mysecret123" not in ev_dump
    assert "abcd" not in ev_dump
    assert "[REDACTED]" in ev_dump


def test_synthesizer_rejects_index_md_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent import knowledge_synthesizer

    _setup_env(tmp_path, monkeypatch)
    src = tmp_path / "src_idx"
    _seed_project("projidx", project_type="document", source_dir=src)
    _mock_warehouse_graph(monkeypatch, [], [])

    out = knowledge_synthesizer.synthesize_knowledge(
        project_id="projidx",
        source_type="manual",
        description="新建目录索引",
        llm_fn=lambda _c: {
            "route": "new_document",
            "new_doc_path": "knowledge/metrics/index.md",
            "reason": "覆盖索引页",
            "patch": "# 索引\n",
        },
    )
    assert out.gate_report["passed"] is False
    assert any("index.md" in e for e in out.gate_report["errors"])


def test_synthesizer_metric_update_not_false_duplicate_and_batch_dedup_resilience(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent import knowledge_synthesizer

    _setup_env(tmp_path, monkeypatch)
    src = tmp_path / "src_batch"
    _seed_project("projbatch", project_type="warehouse", source_dir=src)
    from override_fixtures import seed_override_entries

    seed_override_entries(
        src,
        {
            "version": 1,
            "metrics": {
                "daily_gmv": {
                    "name": "daily_gmv",
                    "expression": "SUM(orders.amount)",
                    "dialect": "doris",
                    "tables": ["shop.orders"],
                }
            },
        },
    )
    tables = [
        {
            "database": "shop",
            "name": "orders",
            "fields": [{"name": "amount"}, {"name": "status"}],
        }
    ]
    _mock_warehouse_graph(monkeypatch, [], tables)

    def resilient_batch_llm(_ctx: dict) -> dict:
        return {
            "proposals": [
                # Malformed item -> skipped instead of aborting batch
                {"route": "override", "reason": "missing patch"},
                # Metric update adding filters to existing daily_gmv -> NOT a duplicate
                {
                    "route": "override",
                    "reason": "为 daily_gmv 增加已支付过滤条件",
                    "structured_patch": {
                        "version": 1,
                        "metrics": {
                            "daily_gmv": {
                                "name": "daily_gmv",
                                "expression": "SUM(orders.amount)",
                                "dialect": "doris",
                                "tables": ["shop.orders"],
                                "filters": ["orders.status = 'paid'"],
                            }
                        },
                    },
                },
                # Intra-batch duplicate of the previous item -> skipped
                {
                    "route": "override",
                    "reason": "重复归纳 daily_gmv 过滤条件",
                    "structured_patch": {
                        "version": 1,
                        "metrics": {
                            "daily_gmv": {
                                "name": "daily_gmv",
                                "expression": "SUM(orders.amount)",
                                "dialect": "doris",
                                "tables": ["shop.orders"],
                                "filters": ["orders.status = 'paid'"],
                            }
                        },
                    },
                },
                # Distinct second valid item -> kept
                {
                    "route": "override",
                    "reason": "补充 status 说明",
                    "structured_patch": {
                        "version": 1,
                        "fields": {
                            "shop.orders.status": {
                                "database": "shop",
                                "table": "orders",
                                "name": "status",
                                "comment": "订单状态",
                            }
                        },
                    },
                },
            ]
        }

    items = knowledge_synthesizer.synthesize_proposals(
        project_id="projbatch",
        source_type="evolution",
        description="批量归纳指标与字段",
        allow_multi=True,
        skip_duplicates=True,
        llm_fn=resilient_batch_llm,
    )
    assert [i.target for i in items] == ["metric:daily_gmv", "field:shop.orders.status"]
    assert all(not i.is_duplicate for i in items)

    # All-malformed batch still raises LLMUnavailableError
    with pytest.raises(knowledge_synthesizer.LLMUnavailableError):
        knowledge_synthesizer.synthesize_proposals(
            project_id="projbatch",
            source_type="evolution",
            description="全畸形批次",
            allow_multi=True,
            skip_duplicates=True,
            llm_fn=lambda _c: {"proposals": [{"route": "override"}]},
        )


def test_synthesizer_fallback_provider_ignores_mismatched_system_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent import knowledge_synthesizer
    from semantica_dataagent.db import Provider, Setting, sessions

    _setup_env(tmp_path, monkeypatch)
    _seed_project("projfb", project_type="document")
    with sessions().begin() as db:
        db.add(
            Provider(
                id="p-openai",
                name="OpenAI",
                type="openai-completions",
                base_url="http://127.0.0.1:9993",
                models=json.dumps(["gpt-4o", "gpt-4o-mini"]),
            )
        )
        # No assistant_provider_id (or deleted provider), mismatched assistant_model
        db.add(Setting(key="assistant_provider_id", value="deleted-provider"))
        db.add(Setting(key="assistant_model", value="claude-sonnet"))

    resolved = knowledge_synthesizer.resolve_llm_provider("projfb")
    assert resolved is not None
    assert resolved["id"] == "p-openai"
    assert resolved["model"] == "gpt-4o"


def test_corrupt_discovery_filters_only_block_query_history(tmp_path, monkeypatch):
    from semantica_dataagent import (
        discovery_executor,
        knowledge_synthesizer,
        project_context,
    )
    from semantica_dataagent.db import Provider, Setting, sessions
    from semantica_dataagent.discovery_filters import DiscoveryFilterConfigError

    _setup_env(tmp_path, monkeypatch)
    _seed_project("filtercorrupt")
    with sessions().begin() as db:
        for provider_id in ("project-model", "system-model"):
            db.add(
                Provider(
                    id=provider_id,
                    name=provider_id,
                    type="openai-completions",
                    base_url="http://127.0.0.1:1",
                    models=json.dumps([provider_id]),
                )
            )
        db.add(Setting(key="assistant_provider_id", value="system-model"))
        project_context.write_discovery_setting(
            db, "filtercorrupt", "discovery_provider_id", "project-model"
        )
    config = project_context.discovery_config("filtercorrupt")
    assert (
        knowledge_synthesizer.resolve_llm_provider(
            "filtercorrupt", source_type="discovery"
        )["id"]
        == "project-model"
    )

    with sessions().begin() as db:
        project_context.write_discovery_setting(
            db, "filtercorrupt", "discovery_extra_filters", "[invalid"
        )
    with pytest.raises(DiscoveryFilterConfigError):
        project_context.discovery_config("filtercorrupt")
    with pytest.raises(discovery_executor.DiscoverySqlValidationError):
        discovery_executor.build_query_history_sql(
            {**config, "extra_filters": "[invalid"}
        )

    resolved = knowledge_synthesizer.resolve_llm_provider(
        "filtercorrupt", source_type="discovery"
    )
    assert resolved is not None
    assert (resolved["id"], resolved["model"]) == ("system-model", "system-model")


@pytest.fixture
def discovery_synthesis(tmp_path, monkeypatch):
    from semantica_dataagent.discovery_runner import _build_synthesis_inputs
    from semantica_dataagent.fk_probing import FkCandidate, FkProbeOutcome
    from semantica_dataagent.query_history_miner import QueryTemplateCluster

    _setup_env(tmp_path, monkeypatch)
    _seed_project("projbatch", source_dir=tmp_path / "src")
    _mock_warehouse_graph(monkeypatch, [], [])
    clusters = [
        QueryTemplateCluster(
            fingerprint=f"fixture-{i}",
            template_sql=f"SELECT COUNT(*) FROM shop.orders_{i} WHERE dt = ?",
            tables=[f"shop.orders_{i}"],
            execution_count=3,
            sample_size=18,
            distinct_callers=2,
        )
        for i in range(6)
    ]

    probe = FkProbeOutcome(
        candidate=FkCandidate(
            from_table="shop.orders_0",
            from_catalog=None,
            from_database="shop",
            from_table_name="orders_0",
            from_columns=["user_id"],
            to_table="shop.dim_user",
            to_catalog=None,
            to_database="shop",
            to_table_name="dim_user",
            to_columns=["id"],
        ),
        decision="passed",
        probing_status="passed",
        overlap_ratio=1.0,
        join_matched=True,
    )

    def inputs(count):
        description, evidence, sql_blocks, *_ = _build_synthesis_inputs(
            run_id="fixture-run",
            top_clusters=clusters[:count],
            total_clusters=len(clusters),
            top_n=count,
            history_sample_size=18,
            mining_result=None,
            passed_outcomes=[probe],
            enable_fk_probing=True,
        )
        shared = {
            "source_fingerprints": ["fixture-0", "fixture-1"],
            "expression": "COUNT(*)",
        }
        for key in ("metrics_signals", "filter_rule_signals"):
            evidence[key] = [
                shared,
                {"source_fingerprints": ["fixture-2"], "expression": "SUM(amount)"},
            ]
        return {
            "project_id": "projbatch",
            "source_type": "discovery",
            "description": description,
            "raw_evidence": evidence,
            "sql_blocks": sql_blocks,
            "allow_multi": True,
        }

    return inputs


def _discovery_document(cluster, *, extra=""):
    slug = cluster["fingerprint"]
    return {
        "route": "new_document",
        "new_doc_path": f"knowledge/guides/{slug}.md",
        "reason": f"记录 `{cluster['tables'][0]}` 的订单统计查询",
        "patch": f"# 订单统计\n\n查询 `{cluster['tables'][0]}` 的订单量。\n{extra}",
    }


@pytest.mark.parametrize(
    ("setting", "sizes"),
    [
        (None, [1, 1, 1]),
        ("1", [1, 1, 1]),
        ("2", [2, 1]),
        ("3", [3]),
        ("9", [3]),
        ("invalid", [1, 1, 1]),
        ("", [1, 1, 1]),
        ("0", [1, 1, 1]),
        ("-1", [1, 1, 1]),
    ],
)
def test_discovery_synthesis_batch_size(
    discovery_synthesis, monkeypatch, setting, sizes
):
    from semantica_dataagent import knowledge_synthesizer

    if setting is None:
        monkeypatch.delenv("DATAAGENT_SYNTH_BATCH_SIZE", raising=False)
    else:
        monkeypatch.setenv("DATAAGENT_SYNTH_BATCH_SIZE", setting)
    inputs = discovery_synthesis(3)
    calls = []

    def llm(ctx):
        calls.append(ctx)
        return {
            "proposals": [
                _discovery_document(c) for c in ctx["evidence"]["sql_clusters"]
            ]
        }

    results = knowledge_synthesizer.synthesize_proposals(**inputs, llm_fn=llm)
    assert [len(call["sql"]) for call in calls] == sizes
    assert [result.target for result in results] == [
        f"document:knowledge/guides/fixture-{i}.md" for i in range(3)
    ]
    if len(sizes) == 1:
        assert calls[0]["description"] == inputs["description"]
        assert calls[0]["evidence"] == inputs["raw_evidence"]
        assert all(r.reference_sql == calls[0]["sql"][-1] for r in results)
    else:
        for index, call in enumerate(calls):
            evidence = call["evidence"]
            assert len(evidence["fk_probe_evidence"]) == (1 if index == 0 else 0)
            assert ("数据探活已核验通过" in call["description"]) == (index == 0)
            clusters = evidence["sql_clusters"]
            fingerprints = {cluster["fingerprint"] for cluster in clusters}
            assert evidence["templates_synthesized"] == len(clusters)
            assert call["sql"] == [cluster["template_sql"] for cluster in clusters]
            assert "请结合现有表字段元数据" in call["description"]
            for block in inputs["sql_blocks"]:
                assert (block["sql"] in call["description"]) == (
                    block["sql"] in call["sql"]
                )
            for key in ("metrics_signals", "filter_rule_signals"):
                assert {
                    fp
                    for signal in evidence[key]
                    for fp in signal["source_fingerprints"]
                } == fingerprints
        assert all(r.reference_sql in r.caliber for r in results)


def test_discovery_synthesis_single_proposal_keeps_all_templates(
    discovery_synthesis, monkeypatch
):
    from semantica_dataagent import knowledge_synthesizer

    monkeypatch.setenv("DATAAGENT_SYNTH_BATCH_SIZE", "1")
    inputs = discovery_synthesis(3)
    inputs["allow_multi"] = False
    calls = []

    def llm(ctx):
        calls.append(ctx)
        return {
            "proposals": [
                _discovery_document(c) for c in ctx["evidence"]["sql_clusters"]
            ]
        }

    (result,) = knowledge_synthesizer.synthesize_proposals(**inputs, llm_fn=llm)
    (call,) = calls
    assert call["sql"] == [block["sql"] for block in inputs["sql_blocks"]]
    assert call["description"] == inputs["description"]
    assert call["evidence"] == inputs["raw_evidence"]
    assert result.target == "document:knowledge/guides/fixture-0.md"


@pytest.mark.parametrize(
    "response",
    [None, ["bad shape"], {"proposals": []}, {"proposals": [{"route": "override"}]}],
)
def test_discovery_synthesis_continues_after_failed_batch(
    discovery_synthesis, monkeypatch, response
):
    from semantica_dataagent import knowledge_synthesizer

    monkeypatch.setenv("DATAAGENT_SYNTH_BATCH_SIZE", "1")

    def llm(ctx):
        cluster = ctx["evidence"]["sql_clusters"][0]
        if cluster["fingerprint"] == "fixture-1":
            return response
        return {"proposals": [_discovery_document(cluster)]}

    results = knowledge_synthesizer.synthesize_proposals(
        **discovery_synthesis(3), llm_fn=llm
    )
    assert [result.target for result in results] == [
        "document:knowledge/guides/fixture-0.md",
        "document:knowledge/guides/fixture-2.md",
    ]


@pytest.mark.parametrize("response", [None, {"proposals": []}])
def test_discovery_synthesis_raises_after_all_batches_fail(
    discovery_synthesis, monkeypatch, response
):
    from semantica_dataagent import knowledge_synthesizer

    monkeypatch.setenv("DATAAGENT_SYNTH_BATCH_SIZE", "1")
    calls = []

    def llm(ctx):
        calls.append(ctx)
        return response

    with pytest.raises(knowledge_synthesizer.LLMUnavailableError):
        knowledge_synthesizer.synthesize_proposals(
            **discovery_synthesis(3), llm_fn=llm, skip_duplicates=True
        )
    assert [len(call["sql"]) for call in calls] == [1, 1, 1]


@pytest.mark.parametrize("skip_duplicates", [False, True])
def test_discovery_synthesis_checks_duplicates_across_batches(
    discovery_synthesis, monkeypatch, skip_duplicates
):
    from semantica_dataagent import knowledge_synthesizer

    monkeypatch.setenv("DATAAGENT_SYNTH_BATCH_SIZE", "1")
    inputs = discovery_synthesis(2)
    proposal = _discovery_document(inputs["raw_evidence"]["sql_clusters"][0])
    calls = []

    def llm(ctx):
        calls.append(ctx)
        return {"proposals": [proposal]}

    results = knowledge_synthesizer.synthesize_proposals(
        **inputs, llm_fn=llm, skip_duplicates=skip_duplicates
    )
    assert [result.is_duplicate for result in results] == (
        [False] if skip_duplicates else [False, True]
    )
    assert len(calls) == 2
    if not skip_duplicates:
        assert results[1].duplicate_reason
        assert any(
            c["name"] == "anti_duplication" and c["passed"] is False
            for c in results[1].gate_report["checks"]
        )


def test_discovery_synthesis_six_templates_with_limited_output(
    discovery_synthesis, monkeypatch
):
    from semantica_dataagent import knowledge_synthesizer

    monkeypatch.setenv("DATAAGENT_LLM_MAX_TOKENS", "8192")
    monkeypatch.setattr(
        knowledge_synthesizer,
        "resolve_llm_provider",
        lambda *_, **__: {
            "type": "anthropic-messages",
            "base_url": "https://provider.example",
            "model": "fixture-model",
        },
    )
    token_usage = []

    json_codec = json

    def fake_post(url, *, json, **_kwargs):
        context = json_codec.loads(json["messages"][0]["content"])
        clusters = context["evidence"]["sql_clusters"]
        text = json_codec.dumps(
            {
                "proposals": [
                    _discovery_document(
                        c, extra="COUNT orders by day and status.\n" * 210
                    )
                    for c in clusters
                ]
            }
        )
        budget = json["max_tokens"]
        assert budget == 8192
        # Four output characters per simulated token, with a real Anthropic response envelope.
        actual = (len(text) + 3) // 4
        token_usage.append(actual)
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "content": [{"type": "text", "text": text[: budget * 4]}],
                "stop_reason": "max_tokens" if actual > budget else "end_turn",
                "usage": {"output_tokens": min(actual, budget)},
            },
        )

    monkeypatch.setattr(knowledge_synthesizer.httpx, "post", fake_post)
    inputs = discovery_synthesis(6)
    monkeypatch.setenv("DATAAGENT_SYNTH_BATCH_SIZE", "6")
    with pytest.raises(knowledge_synthesizer.LLMUnavailableError):
        knowledge_synthesizer.synthesize_proposals(**inputs)
    assert len(token_usage) == 1 and token_usage[0] > 8192

    monkeypatch.delenv("DATAAGENT_SYNTH_BATCH_SIZE")
    results = knowledge_synthesizer.synthesize_proposals(**inputs)
    assert len(results) == 6
    assert all(r.gate_report["passed"] and not r.is_duplicate for r in results)
    assert len(token_usage) == 7
    assert all(usage < 8192 for usage in token_usage[1:])


@pytest.mark.parametrize("batch_size", [1, 2])
def test_discovery_synthesis_merges_override_coverage(
    discovery_synthesis, monkeypatch, batch_size
):
    from semantica_dataagent import knowledge_synthesizer

    monkeypatch.setenv("DATAAGENT_SYNTH_BATCH_SIZE", str(batch_size))
    _mock_warehouse_graph(
        monkeypatch,
        [],
        [{"database": "shop", "name": "orders_0", "fields": [{"name": "amount"}]}],
    )
    inputs = discovery_synthesis(2)
    key = "shop.orders_0"
    field_key = f"{key}.amount"

    def item(comment, *, add_field):
        patch = {
            "tables": {
                key: {"database": "shop", "name": "orders_0", "comment": comment}
            }
        }
        if add_field:
            patch["fields"] = {
                field_key: {
                    "database": "shop",
                    "table": "orders_0",
                    "name": "amount",
                    "comment": "实付金额",
                }
            }
        return {"route": "override", "reason": comment, "structured_patch": patch}

    items = [
        item("订单明细表", add_field=False),
        item("每笔交易的账务流水", add_field=True),
    ]
    results = knowledge_synthesizer.synthesize_proposals(
        **inputs,
        llm_fn=lambda _: {
            "proposals": items[:2] if batch_size == 2 else [items.pop(0)]
        },
    )
    assert len(results) == 1
    proposal = results[0]
    assert not proposal.is_duplicate
    assert proposal.gate_report["passed"]
    assert proposal.structured_patch["tables"][key]["comment"] == "订单明细表"
    assert proposal.structured_patch["fields"][field_key]["comment"] == "实付金额"
    assert field_key in proposal.patch and field_key in proposal.diff
    assert "合并" in proposal.reason


def test_pending_coverage_uses_all_matching_proposals(tmp_path, monkeypatch):
    from semantica_dataagent import knowledge_synthesizer
    from semantica_dataagent.db import CorrectionProposal, sessions

    _setup_env(tmp_path, monkeypatch)
    src = tmp_path / "src"
    _seed_project("coverage", source_dir=src)
    _mock_warehouse_graph(
        monkeypatch,
        [],
        [
            {
                "catalog": "hive",
                "database": "shop",
                "name": "orders",
                "fields": [{"name": "amount"}, {"name": "user_id"}],
            },
            {
                "catalog": "hive",
                "database": "shop",
                "name": "users",
                "fields": [{"name": "id"}],
            },
        ],
    )
    relation = {
        "name": "orders_to_users",
        "from_database": "shop",
        "from_table": "orders",
        "from_columns": ["user_id"],
        "to_database": "shop",
        "to_table": "users",
        "to_columns": ["id"],
    }
    metric = {
        "name": "gross",
        "expression": "SUM(amount)",
        "dialect": "doris",
        "tables": ["shop.orders"],
    }
    patches = {
        "table": {
            "tables": {
                "hive.shop.orders": {
                    "catalog": "hive",
                    "database": "shop",
                    "name": "orders",
                    "comment": "订单明细",
                }
            },
        },
        "join": {"relationships": {"orders_to_users": relation}},
        "metric": {"metrics": {"gross": metric}},
    }
    with sessions().begin() as db:
        for prop_id, patch in patches.items():
            db.add(
                CorrectionProposal(
                    id=prop_id,
                    project_id="coverage",
                    owner_id="fixture",
                    target="table:shop.orders",
                    target_kind="override",
                    status="pending",
                    patch="",
                    original="",
                    diff="",
                    reason="原始说明",
                    structured_patch=json.dumps(patch),
                )
            )

    candidate = {
        "tables": {
            "shop.orders": {
                "database": "shop",
                "name": "orders",
                "comment": "每笔交易的账务流水",
            }
        },
        "relationships": {
            "users_to_orders": {
                **relation,
                "name": "users_to_orders",
                "from_table": "users",
                "from_columns": ["id"],
                "to_table": "orders",
                "to_columns": ["user_id"],
            }
        },
        "metrics": {
            "revenue": {**metric, "name": "revenue", "expression": "sum(amount)"}
        },
    }

    def check():
        return knowledge_synthesizer.check_duplicate_candidate(
            "coverage",
            target="table:shop.orders",
            target_kind="override",
            resolved_path="model/overrides",
            patch="",
            structured_patch=candidate,
            reason="补充说明",
        )

    covered = check()
    assert covered.is_duplicate
    assert covered.duplicate_of in {
        "pending_proposal:table",
        "pending_proposal:join",
        "pending_proposal:metric",
    }

    candidate["fields"] = {
        "shop.orders.amount": {
            "database": "shop",
            "table": "orders",
            "name": "amount",
            "comment": "实付金额",
        }
    }
    partial = check()
    assert not partial.is_duplicate
    assert partial.merge_proposal_id in patches
    assert partial.new_keys == {("fields", "shop.orders.amount")}


@pytest.mark.parametrize("base", ["absent", "invalid", "existing"])
def test_concept_duplication_against_existing(tmp_path, monkeypatch, base):
    from semantica_dataagent import knowledge_synthesizer as synth

    _setup_env(tmp_path, monkeypatch)
    src = tmp_path / "src"
    _seed_project("concepts", source_dir=src if base != "absent" else None)
    if base == "invalid":
        path = src / "model" / "overrides" / "override-invalid.yaml"
        path.parent.mkdir(parents=True)
        path.write_text(
            "id: override-invalid\n"
            "section: concepts\n"
            "key: booking\n"
            "value:\n"
            "  name: 航班预订\n"
            "unexpected: true\n",
            encoding="utf-8",
        )
    elif base == "existing":
        from override_fixtures import seed_override_entries

        seed_override_entries(
            src,
            {
                "version": 1,
                "concepts": {
                    "booking": {
                        "name": "航班预订",
                        "description": "已出票订单",
                        "synonyms": ["订座"],
                    }
                },
            },
        )

    def check(concepts):
        return synth.check_duplicate_candidate(
            "concepts",
            target="concept:booking",
            target_kind="override",
            resolved_path="model/overrides",
            patch="",
            structured_patch={"version": 1, "concepts": concepts},
            reason="补充预订定义",
        )

    entry = {"name": "航班预订", "description": "已出票订单"}
    match = check({"booking": entry})
    assert match.is_duplicate is (base == "existing")
    assert match.duplicate_of == ("existing_knowledge" if base == "existing" else None)
    assert not check(
        {"booking": {**entry, "description": "包含未出票订单"}}
    ).is_duplicate
    assert not check({"booking": entry, "reservation": entry}).is_duplicate


def test_concept_overlap_uses_slug():
    from semantica_dataagent import knowledge_synthesizer as synth

    booking = {"concepts": {"booking": {"name": "航班预订", "synonyms": ["订座"]}}}
    updated = {"concepts": {"booking": {"description": "按出票统计"}}}
    other = {"concepts": {"reservation": booking["concepts"]["booking"]}}

    assert synth._overrides_overlap(booking, updated)
    assert synth._overrides_overlap(updated, booking)
    assert not synth._overrides_overlap(booking, other)


def test_concept_target_uses_first_slug():
    from semantica_dataagent import knowledge_synthesizer as synth

    patch = {"version": 1, "concepts": {"booking": {}, "amendment": {}}}
    assert synth._derive_override_target(patch) == "concept:booking"


@pytest.mark.parametrize("status", ["pending", "rejected"])
def test_concept_synthesis_preserves_novel_content_and_detects_duplicates(
    tmp_path, monkeypatch, status
):
    from semantica_dataagent import knowledge_synthesizer as synth
    from semantica_dataagent.db import CorrectionProposal, sessions

    _setup_env(tmp_path, monkeypatch)
    _seed_project("concepts", source_dir=tmp_path / "src")
    _mock_warehouse_graph(monkeypatch, [], [])
    entry = {"name": "航班预订", "description": "已出票订单"}
    patch = {"version": 1, "concepts": {"booking": entry}}

    def synthesize(*patches, skip_duplicates=False):
        return synth.synthesize_proposals(
            project_id="concepts",
            source_type="discovery",
            description="归纳航班预订",
            allow_multi=True,
            skip_duplicates=skip_duplicates,
            llm_fn=lambda _: {
                "proposals": [{"structured_patch": item} for item in patches]
            },
        )

    original, same_batch = synthesize(patch, patch)
    assert original.target == "concept:booking"
    assert original.target_kind == "override"
    assert original.gate_report["passed"]
    assert not original.is_duplicate
    assert same_batch.duplicate_of == "batch_proposal:concept:booking"

    with sessions().begin() as db:
        db.add(
            CorrectionProposal(
                id="booking-proposal",
                project_id="concepts",
                owner_id="fixture",
                target=original.target,
                target_kind=original.target_kind,
                patch=original.patch,
                original="",
                diff=original.diff,
                reason=original.reason,
                status=status,
                structured_patch=json.dumps(patch),
            )
        )

    changed = {
        "version": 1,
        "concepts": {"booking": {**entry, "description": "全部订单"}},
    }
    extended = {"version": 1, "concepts": {"booking": entry, "reservation": entry}}
    duplicate, update, mixed = synthesize(patch, changed, extended)
    prefix = "pending" if status == "pending" else "suppressed"
    assert duplicate.is_duplicate
    assert duplicate.duplicate_of == f"{prefix}_proposal:booking-proposal"
    assert not update.is_duplicate
    assert not mixed.is_duplicate
    [kept] = synthesize(patch, changed, skip_duplicates=True)
    assert kept.structured_patch["concepts"] == changed["concepts"]

    malformed = {**patch, "tables": ["shop.orders"]}
    invalid, valid = synthesize(malformed, changed)
    assert not invalid.gate_report["passed"]
    assert not invalid.is_duplicate
    assert valid.gate_report["passed"]
    assert not valid.is_duplicate
    invalid_version = {**patch, "version": 2}
    items = synthesize(invalid_version, skip_duplicates=True)
    assert len(items) == 1
    [invalid] = items
    assert not invalid.is_duplicate
    assert not invalid.gate_report["passed"]

    same_content = {**changed, "tables": ["shop.orders"]}
    invalid, valid = synthesize(same_content, changed)
    assert not invalid.gate_report["passed"]
    assert valid.gate_report["passed"]
    assert not valid.is_duplicate


def test_concept_explicit_target(tmp_path, monkeypatch):
    from semantica_dataagent import knowledge_synthesizer as synth

    _setup_env(tmp_path, monkeypatch)
    _seed_project("concepts", source_dir=tmp_path / "src")
    _mock_warehouse_graph(monkeypatch, [], [])
    patch = {"version": 1, "concepts": {"booking": {"name": "航班预订"}}}

    def llm(context):
        assert context["target_kind"] == "override"
        return {
            "route": "new_document",
            "target": "document:knowledge/terms/booking.md",
            "patch": "# 航班预订\n\n按已出票订单统计。",
            "structured_patch": patch,
        }

    [candidate] = synth.synthesize_proposals(
        project_id="concepts",
        source_type="manual",
        description="新增航班预订概念",
        target="concept:booking",
        llm_fn=llm,
    )
    assert candidate.target == "concept:booking"
    assert candidate.target_kind == "override"
    assert candidate.gate_report["passed"]


def test_concept_prompt_routes_to_structured_patch():
    from semantica_dataagent import knowledge_synthesizer as synth

    prompt = synth._build_system_prompt(allow_multi=False)
    assert '"version": 1, "concepts"' in prompt
    assert "concept:<slug>" in prompt


def test_concept_matching_checks_each_slug_and_supplied_field():
    from semantica_dataagent import knowledge_synthesizer as synth

    existing = {"concepts": {"booking": {"name": "航班预订", "synonyms": ["订座"]}}}

    assert synth._override_matches_existing(
        existing, {"concepts": {"booking": {"name": "航班预订"}}}
    )
    for concepts in (
        {"booking": {"synonyms": []}},
        {"booking": {"name": "航班预订"}, "reservation": {}},
        {"booking": "航班预订"},
        ["booking"],
    ):
        assert not synth._override_matches_existing(existing, {"concepts": concepts})
    assert not synth._override_matches_existing(
        {"concepts": ["booking"]}, {"concepts": {"booking": {}}}
    )
    assert not synth._overrides_overlap({"concepts": ["booking"]}, existing)
    assert not synth._overrides_overlap(existing, {"concepts": ["booking"]})


def test_mixed_concept_coverage_requires_all_entries():
    from semantica_dataagent import knowledge_synthesizer as synth

    concept = {"concepts": {"booking": {"name": "航班预订"}}}
    mixed = {
        **concept,
        "tables": {
            "shop.orders": {"database": "shop", "name": "orders", "comment": "订单"}
        },
    }

    assert synth.override_coverage(mixed, concept, None) == (frozenset(), frozenset())
    assert synth.override_coverage(mixed, mixed, None) == (
        frozenset({("concepts", "booking"), ("tables", "shop.orders")}),
        frozenset(),
    )
    changed_table = {
        **mixed,
        "tables": {
            "shop.orders": {**mixed["tables"]["shop.orders"], "comment": "订单明细"}
        },
    }
    assert synth.override_coverage(mixed, changed_table, None) == (
        frozenset(),
        frozenset(),
    )


def test_ticket_synthesis_approval_writes_override_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from fastapi.testclient import TestClient
    from override_fixtures import run_build_and_collect, seed_override_entries

    from semantica_dataagent import revisions, source_directory
    from semantica_dataagent.app import app
    from semantica_dataagent.semantic_overrides import (
        apply_overrides_detailed,
        load_overrides_file,
        override_entry_path,
    )

    token = _setup_env(tmp_path, monkeypatch)
    src = tmp_path / "src_ticket"
    _seed_project("projticket", project_type="warehouse", source_dir=src)
    seed_override_entries(
        src,
        {
            "version": 1,
            "concepts": {
                "booking": {
                    "name": "航班预订",
                    "description": "已出票订单",
                }
            },
        },
    )
    _mock_warehouse_graph(monkeypatch, [], [])

    def stub_llm(_ctx: dict) -> dict:
        return {
            "route": "override",
            "reason": "补充改签说明",
            "structured_patch": {
                "version": 1,
                "concepts": {
                    "booking": {
                        "name": "航班预订",
                        "description": "已出票订单，含改签",
                    }
                },
            },
        }

    from semantica_dataagent import knowledge_synthesizer

    candidate = knowledge_synthesizer.synthesize_knowledge(
        project_id="projticket",
        source_type="manual",
        description="补充 booking 定义中的改签说明",
        llm_fn=stub_llm,
    )
    assert candidate.target_kind == "override"
    assert candidate.resolved_path == "model/overrides"
    assert candidate.target == "concept:booking"
    assert "已出票订单" in candidate.diff

    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {token}"}
        created = client.post(
            "/api/v1/corrections?project=projticket",
            headers=headers,
            json={
                "target": candidate.target,
                "reason": candidate.reason,
                "structured_patch": candidate.structured_patch,
                "target_kind": "override",
            },
        )
        assert created.status_code == 201, created.text
        proposal = created.json()

        approved = client.post(
            f"/api/v1/corrections/{proposal['id']}/approve?project=projticket",
            headers=headers,
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "approved"
        assert approved.json()["commit_sha"]

    path = override_entry_path("concepts", "booking")
    history = revisions.history(src, path)
    assert len(history) == 2
    assert history[-1].supersedes_rev == history[0].rev
    assert history[-1].data["value"]["description"] == "已出票订单，含改签"
    assert source_directory.git(src, "status", "--porcelain") == b""

    document, _ = load_overrides_file(src)
    assert document["concepts"]["booking"]["description"] == "已出票订单，含改签"
    (concept,) = apply_overrides_detailed([], source_dir=src).records
    assert concept.data["ref"] == "concept:booking"
    assert concept.data["description"] == "已出票订单，含改签"
    built = run_build_and_collect("projticket", monkeypatch)
    assert any(
        record.kind == "concept"
        and record.data["ref"] == "concept:booking"
        and record.data["description"] == "已出票订单，含改签"
        for record in built
    )


def test_adopted_document_category_routes_valid_concept_candidate(
    tmp_path, monkeypatch
):
    from semantica_dataagent import knowledge_synthesizer as synth
    from semantica_dataagent.db import ProjectSetting, sessions

    _setup_env(tmp_path, monkeypatch)
    src = tmp_path / "source"
    _seed_project("routing", source_dir=src)
    doc = {
        "ref": "document:metrics/gmv.md",
        "category": "metrics",
        "path": "gmv.md",
        "source_file": "knowledge/metrics/gmv.md",
        "title": "GMV",
        "content": "# GMV\n",
    }
    _mock_warehouse_graph(monkeypatch, [doc], [])
    with sessions().begin() as db:
        db.add(
            ProjectSetting(
                project_id="routing",
                key="migration_category_state",
                value=json.dumps({"metrics": {"state": "adopted"}}),
            )
        )
    candidate = synth.synthesize_knowledge(
        project_id="routing",
        source_type="manual",
        description="更新 GMV",
        target=doc["ref"],
        llm_fn=lambda _: {
            "route": "existing_document",
            "patch": "# GMV\n金额合计\n",
            "structured_patch": {
                "version": 1,
                "concepts": {"gmv": {"name": "GMV", "description": "金额合计"}},
            },
        },
    )
    assert candidate.target_kind == "override"
    assert candidate.target == "concept:gmv"


def test_invalid_category_state_json_defaults_to_pending(tmp_path, monkeypatch):
    from semantica_dataagent import knowledge_synthesizer as synth
    from semantica_dataagent.db import ProjectSetting, sessions

    _setup_env(tmp_path, monkeypatch)
    _seed_project("badstate", source_dir=tmp_path / "source")
    with sessions().begin() as db:
        db.add(
            ProjectSetting(
                project_id="badstate", key="migration_category_state", value="{"
            )
        )
    assert synth._migration_category_state("badstate", "metrics") == "pending"
