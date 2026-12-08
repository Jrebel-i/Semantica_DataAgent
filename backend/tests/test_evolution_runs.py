"""Tests for TraceSource-based evolution_runner pipeline, watermark, isolation, and recovery."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import pytest
from cryptography.fernet import Fernet
from semantica.utils.exceptions import ProcessingError

from semantica_dataagent.storage_errors import StorageUnavailable


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATAAGENT_AGENT_MODE", "local")
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("DATAAGENT_DTB_CONFIG_DIR", str(tmp_path / "dtb"))
    from semantica_dataagent.cli import initialize

    initialize()


def _admin_id() -> str:
    from semantica_dataagent.db import User, sessions

    with sessions()() as db:
        user = db.query(User).order_by(User.created_at.asc()).first()
        assert user is not None
        return user.id


def _init_git_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Init",
            "-c",
            "user.email=init@example.com",
            "commit",
            "-qm",
            "initial",
        ],
        cwd=root,
        check=True,
    )
    return (
        subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root).decode().strip()
    )


def _seed_project(
    project_id: str,
    *,
    source_dir: Path,
    project_type: str = "warehouse",
) -> None:
    from semantica_dataagent.db import (
        GenerationPointer,
        KnowledgeGeneration,
        Project,
        ProjectSetting,
        sessions,
    )

    with sessions().begin() as db:
        if db.get(Project, project_id) is None:
            db.add(
                Project(
                    id=project_id,
                    name=f"Proj {project_id}",
                    type=project_type,
                    status="active",
                )
            )
        gen = f"{project_id}_v1"
        if db.get(KnowledgeGeneration, gen) is None:
            db.add(KnowledgeGeneration(name=gen, project_id=project_id, build_id=1))
        ptr = db.query(GenerationPointer).filter_by(project_id=project_id).first()
        if ptr is None:
            db.add(GenerationPointer(project_id=project_id, generation=gen))
        else:
            ptr.generation = gen
        row = db.get(ProjectSetting, (project_id, "source_directory"))
        if row is None:
            db.add(
                ProjectSetting(
                    project_id=project_id,
                    key="source_directory",
                    value=str(source_dir),
                )
            )
        else:
            row.value = str(source_dir)


def _mock_graph(
    monkeypatch: pytest.MonkeyPatch,
    docs: list[dict],
    tables: list[dict],
    *,
    project_id: str,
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
    catalog_project_id = project_id
    monkeypatch.setattr(
        knowledge,
        "describe",
        lambda summary=False, project_id=None, *, generation=...: (
            tables if project_id == catalog_project_id else []
        ),
    )
    monkeypatch.setattr(knowledge, "search", lambda *a, **kw: [])


def test_startup_recovery_marks_running_runs_incomplete_without_advancing_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _setup_env(tmp_path, monkeypatch)
    from semantica_dataagent import evolution_runner
    from semantica_dataagent.db import EvolutionRun, ProjectEvolutionConfig, sessions

    wm = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    now = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    with sessions().begin() as db:
        db.add(
            ProjectEvolutionConfig(
                project_id="default",
                enabled=True,
                trace_source_plugin="langfuse",
                last_trace_timestamp=wm,
                created_at=now,
                updated_at=now,
            )
        )
        db.add(
            EvolutionRun(
                id="interrupted-run",
                project_id="default",
                trigger_type="manual",
                status="running",
                started_at=now,
                created_at=now,
            )
        )

    assert evolution_runner.recover_interrupted_evolution_runs() == 1
    assert evolution_runner.recover_interrupted_evolution_runs() == 0

    with sessions()() as db:
        run = db.get(EvolutionRun, "interrupted-run")
        assert run is not None
        assert run.status == "incomplete"
        assert run.stop_reason == "interrupted"
        assert run.finished_at is not None

        cfg = db.get(ProjectEvolutionConfig, "default")
        assert cfg is not None
        assert cfg.last_trace_timestamp.replace(tzinfo=UTC) == wm


def test_missing_trace_source_fails_with_actionable_error_without_watermark_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _setup_env(tmp_path, monkeypatch)
    from semantica_dataagent import evolution_runner

    res = evolution_runner.run_evolution(
        "default", trigger_type="manual", created_by=_admin_id()
    )
    assert res["status"] == "failed"
    assert res["stop_reason"] == "config_error"
    assert "未配置对话追踪源" in (res["error"] or "")


def test_zero_trace_noop_advances_watermark_and_global_langfuse_fallback_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _setup_env(tmp_path, monkeypatch)
    from semantica_dataagent import crypto, evolution_runner, plugins
    from semantica_dataagent.db import ProjectEvolutionConfig, Setting, sessions
    from semantica_dataagent.plugins import TraceBatch

    seen_queries = []

    class _FakeLangfuse:
        id = "langfuse"
        version = "1.0"
        display_name = "Langfuse"
        parameters_schema: ClassVar[dict] = {
            "type": "object",
            "properties": {
                "base_url": {"type": "string"},
                "public_key": {"type": "string"},
                "secret_key": {"type": "string", "format": "password"},
            },
            "required": ["base_url", "public_key", "secret_key"],
        }

        def fetch_traces(self, query):
            pytest.fail("expected statistics capability")

        def fetch_traces_with_stats(self, query):
            seen_queries.append(query)
            return TraceBatch([], complete=True, trace_total=0)

    base = dict(plugins.discover())
    base[("trace_source", "langfuse")] = _FakeLangfuse()
    monkeypatch.setattr(plugins, "discover", lambda: dict(base))

    with sessions().begin() as db:
        db.add_all(
            [
                Setting(key="langfuse_enabled", value="true"),
                Setting(key="langfuse_url", value="https://lf.global.example"),
                Setting(key="langfuse_public_key", value="pk-global"),
                Setting(
                    key="langfuse_secret_key", value=crypto.encrypt("sk-global-secret")
                ),
            ]
        )

    t_now = datetime(2026, 11, 24, 10, 0, tzinfo=UTC)
    res = evolution_runner.run_evolution(
        "default", trigger_type="manual", created_by=_admin_id(), now=t_now
    )
    assert res["status"] == "succeeded", (
        f"error={res.get('error')} summary={res.get('summary')}"
    )
    assert res["stop_reason"] == "no_traces"
    assert res["traces_fetched"] == 0
    assert res["proposals_created"] == 0
    assert res["trace_source_plugin"] == "langfuse"
    assert len(seen_queries) == 1
    assert seen_queries[0].parameters["base_url"] == "https://lf.global.example"
    assert seen_queries[0].secrets["secret_key"] == "sk-global-secret"

    with sessions()() as db:
        cfg = db.get(ProjectEvolutionConfig, "default")
        assert cfg is not None
        assert cfg.last_trace_timestamp.replace(tzinfo=UTC) == t_now


def test_trace_evolution_synthesizes_pending_proposals_dedups_and_isolates_legacy_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _setup_env(tmp_path, monkeypatch)
    from semantica_dataagent import (
        crypto,
        evolution_runner,
        knowledge_synthesizer,
        plugins,
    )
    from semantica_dataagent.db import (
        CorrectionProposal,
        ProjectEvolutionConfig,
        sessions,
    )
    from semantica_dataagent.plugins import TraceConversation, TraceMessage

    src = tmp_path / "src_evo"
    init_sha = _init_git_repo(
        src,
        {
            "knowledge/metrics/gmv.md": "# GMV 口径\n\n统计已支付订单金额。\n",
        },
    )
    _seed_project("projalpha", source_dir=src, project_type="warehouse")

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
                {"name": "status", "type": "string", "comment": "状态"},
                {"name": "amount", "type": "decimal", "comment": "金额"},
            ],
        }
    ]
    _mock_graph(monkeypatch, docs, tables, project_id="projalpha")

    secret_val = "sk-proj-alpha-secret-xyz"
    wm0 = datetime(2026, 11, 24, 1, 0, tzinfo=UTC)
    run_time = datetime(2026, 11, 24, 5, 0, tzinfo=UTC)

    with sessions().begin() as db:
        db.add(
            ProjectEvolutionConfig(
                project_id="projalpha",
                enabled=True,
                trace_source_plugin="fake-ts",
                trace_source_parameters=json.dumps({"endpoint": "https://ts.local"}),
                trace_source_encrypted_secrets=json.dumps(
                    {"api_key": crypto.encrypt(secret_val)}
                ),
                last_trace_timestamp=wm0,
                created_at=wm0,
                updated_at=wm0,
            )
        )

    recorded_queries = []

    class _FakeTraceSource:
        id = "fake-ts"
        version = "1.0"
        display_name = "Fake TraceSource"
        parameters_schema: ClassVar[dict] = {
            "type": "object",
            "properties": {
                "endpoint": {"type": "string"},
                "api_key": {"type": "string", "format": "password"},
            },
            "required": ["endpoint", "api_key"],
        }

        def fetch_traces(self, query):
            recorded_queries.append(query)
            return [
                # Wrong project -> MUST be dropped by defense-in-depth filter
                TraceConversation(
                    trace_id="tr-other-proj",
                    project_id="other_proj",
                    started_at=wm0 + timedelta(minutes=10),
                    messages=[TraceMessage(role="user", content="OTHER_PROJ_SECRET")],
                ),
                # Target project trace 1
                TraceConversation(
                    trace_id="tr-a1",
                    project_id="projalpha",
                    session_id="sess-1",
                    started_at=wm0 + timedelta(minutes=20),
                    ended_at=wm0 + timedelta(minutes=21),
                    messages=[
                        TraceMessage(
                            role="user",
                            content=f"GMV口径要剔除测试单，请勿泄露 {secret_val}",
                        ),
                        TraceMessage(
                            role="assistant",
                            content="好的，shop.orders.status 需要排除 test。",
                        ),
                    ],
                ),
                # Target project trace 2
                TraceConversation(
                    trace_id="tr-a2",
                    project_id="projalpha",
                    session_id="sess-2",
                    started_at=wm0 + timedelta(minutes=30),
                    ended_at=wm0 + timedelta(minutes=31),
                    messages=[
                        TraceMessage(
                            role="user", content="需要新建跨表退款净额规则文档"
                        ),
                    ],
                ),
            ]

    base = dict(plugins.discover())
    base[("trace_source", "fake-ts")] = _FakeTraceSource()
    monkeypatch.setattr(plugins, "discover", lambda: dict(base))

    llm_contexts: list[dict] = []

    def fake_llm(ctx: dict) -> dict:
        llm_contexts.append(ctx)
        assert ctx["source_type"] == "evolution"
        assert ctx["project_id"] == "projalpha"
        assert "OTHER_PROJ_SECRET" not in json.dumps(ctx, ensure_ascii=False)
        assert secret_val not in json.dumps(ctx, ensure_ascii=False)
        return {
            "proposals": [
                # 1. Valid override
                {
                    "route": "override",
                    "reason": "补充订单状态字段使用约束，剔除测试状态",
                    "structured_patch": {
                        "version": 1,
                        "fields": {
                            "shop.orders.status": {
                                "database": "shop",
                                "table": "orders",
                                "name": "status",
                                "instructions": "统计 GMV 时剔除 test 测试单",
                            }
                        },
                    },
                },
                # 2. Valid merge into existing MD
                {
                    "route": "existing_document",
                    "target": "document:metrics/gmv.md",
                    "reason": "在 GMV 文档补充测试单剔除说明",
                    "patch": "# GMV 口径\n\n统计已支付订单金额。\n\n## 测试单剔除\n\n剔除 status=test。\n",
                },
                # 3. Valid new MD
                {
                    "route": "new_document",
                    "new_doc_path": "knowledge/rules/refund_net.md",
                    "reason": "新建跨表退款净额计算规则文档",
                    "patch": "# 退款净额规则\n\nGMV 减去退款成功金额。\n",
                },
                # 4. Duplicate of #1 inside same batch -> skipped!
                {
                    "route": "override",
                    "reason": "重复订单状态说明",
                    "structured_patch": {
                        "version": 1,
                        "fields": {
                            "shop.orders.status": {
                                "database": "shop",
                                "table": "orders",
                                "name": "status",
                                "instructions": "统计 GMV 时剔除 test 测试单",
                            }
                        },
                    },
                },
                # 5. Nonexistent column -> rejected by L1 static gate!
                {
                    "route": "override",
                    "reason": "无效字段",
                    "structured_patch": {
                        "version": 1,
                        "fields": {
                            "shop.orders.no_such_col": {
                                "database": "shop",
                                "table": "orders",
                                "name": "no_such_col",
                                "comment": "bad",
                            }
                        },
                    },
                },
            ]
        }

    # First run: incremental from wm0 -> run_time
    res = evolution_runner.run_evolution(
        "projalpha",
        trigger_type="scheduler",
        llm_fn=fake_llm,
        now=run_time,
    )
    assert res["status"] == "succeeded", (
        f"error={res.get('error')} summary={res.get('summary')}"
    )
    assert res["traces_fetched"] == 2
    assert res["proposals_created"] == 3
    assert res["duplicates_skipped"] == 1
    assert res["l1_rejected"] == 1
    assert len(res["proposal_ids"]) == 3
    assert res["window_since"] == wm0
    assert res["window_until"] == run_time

    assert len(recorded_queries) == 1
    assert recorded_queries[0].project_id == "projalpha"
    assert recorded_queries[0].secrets == {"api_key": secret_val}
    assert recorded_queries[0].since == wm0
    assert recorded_queries[0].until == run_time

    with sessions()() as db:
        cfg = db.get(ProjectEvolutionConfig, "projalpha")
        assert cfg is not None
        assert cfg.last_trace_timestamp.replace(tzinfo=UTC) == wm0

        props = [db.get(CorrectionProposal, pid) for pid in res["proposal_ids"]]
        assert all(p is not None for p in props)
        # Strictly pending, never auto-approved
        assert all(p.status == "pending" for p in props)
        assert all(p.source == "evolution" for p in props)
        for p in props:
            gate = json.loads(p.gate_report or "{}")
            ev = gate["evidence"]
            assert ev["source_type"] == "evolution"
            assert ev["trigger_evidence"]["trace_ids"] == ["tr-a1", "tr-a2"]
            assert ev["trigger_evidence"]["evolution_run_id"] == res["id"]
            assert ev["trigger_evidence"]["llm_rationale"] == p.reason
            assert secret_val not in (p.gate_report or "")

    # Source Git repo MUST remain completely untouched while pending!
    head_now = (
        subprocess.check_output(["git", "-C", str(src), "rev-parse", "HEAD"])
        .decode()
        .strip()
    )
    assert head_now == init_sha

    # Second run: manual historical replay BEFORE watermark with same LLM output -> all deduplicated against pending, watermark NOT moved backward!
    hist_since = wm0 - timedelta(hours=2)
    hist_until = wm0 - timedelta(hours=1)
    res_hist = evolution_runner.run_evolution(
        "projalpha",
        trigger_type="manual",
        created_by=_admin_id(),
        since=hist_since,
        until=hist_until,
        llm_fn=fake_llm,
        now=run_time + timedelta(minutes=10),
    )
    assert res_hist["status"] == "succeeded"
    assert res_hist["proposals_created"] == 0
    assert res_hist["duplicates_skipped"] == 4
    assert res_hist["stop_reason"] == "no_proposals"
    assert "重复或 L1 校验未通过" in res_hist["summary"]
    with sessions()() as db:
        cfg = db.get(ProjectEvolutionConfig, "projalpha")
        assert cfg.last_trace_timestamp.replace(tzinfo=UTC) == wm0

    for candidate_index, expected_message in [
        (0, "模型返回的提案全部重复。"),
        (4, "模型返回的提案全部未通过 L1 校验。"),
    ]:

        def single_proposal(ctx, index=candidate_index):
            return {"proposals": [fake_llm(ctx)["proposals"][index]]}

        outcome = evolution_runner.run_evolution(
            "projalpha",
            created_by=_admin_id(),
            llm_fn=single_proposal,
            now=run_time,
        )
        assert outcome["stop_reason"] == "no_proposals"
        assert outcome["proposals_generated"] == 1
        assert outcome["summary"] == expected_message

    # The model failure leaves the watermark unchanged.
    def failing_llm(_ctx: dict):
        raise knowledge_synthesizer.LLMUnavailableError("LLM timeout")

    res_fail = evolution_runner.run_evolution(
        "projalpha",
        trigger_type="manual",
        created_by=_admin_id(),
        llm_fn=failing_llm,
        now=run_time + timedelta(hours=1),
    )
    assert res_fail["status"] == "failed"
    assert res_fail["stop_reason"] == "no_proposals"
    assert "模型不可用" in res_fail["summary"]
    assert res_fail["proposals_generated"] is None
    with sessions()() as db:
        cfg = db.get(ProjectEvolutionConfig, "projalpha")
        assert cfg.last_trace_timestamp.replace(tzinfo=UTC) == wm0


def test_legacy_truncation_preserves_watermark_and_scheduled_claim_is_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _setup_env(tmp_path, monkeypatch)
    from semantica_dataagent import evolution_runner, plugins
    from semantica_dataagent.db import EvolutionRun, ProjectEvolutionConfig, sessions
    from semantica_dataagent.plugins import TraceConversation, TraceMessage

    wm0 = datetime(2026, 11, 24, 1, 0, tzinfo=UTC)
    created_at = datetime(2026, 11, 24, 0, 30, tzinfo=UTC)
    run_now = datetime(2026, 11, 24, 5, 0, tzinfo=UTC)

    with sessions().begin() as db:
        db.add(
            ProjectEvolutionConfig(
                project_id="default",
                enabled=True,
                trace_source_plugin="trunc-ts",
                schedule_cron="0 2 * * *",
                timezone="UTC",
                last_trace_timestamp=wm0,
                created_at=created_at,
                updated_at=created_at,
            )
        )

    # 1. Atomic scheduled claim: two claims for the same due slot -> second MUST raise EvolutionConflictError
    # even after first run finishes!
    first_sched = evolution_runner.create_evolution_run(
        "default",
        trigger_type="scheduler",
        created_by="scheduler",
        claim_scheduled_at=run_now,
    )
    with sessions().begin() as db:
        db.get(EvolutionRun, first_sched["id"]).status = "succeeded"
    with pytest.raises(evolution_runner.EvolutionConflictError):
        evolution_runner.create_evolution_run(
            "default",
            trigger_type="scheduler",
            created_by="scheduler",
            claim_scheduled_at=run_now + timedelta(minutes=1),
        )

    # The capped legacy response provides no coverage proof, even when a
    # trace from another project is filtered out before synthesis.
    t_conv1 = wm0 + timedelta(minutes=20)
    t_other = wm0 + timedelta(minutes=25)

    class _TruncatingTraceSource:
        id = "trunc-ts"
        version = "1.0"
        display_name = "Truncating TS"
        parameters_schema: ClassVar[dict] = {"type": "object", "properties": {}}

        def fetch_traces(self, query):
            if query.since == wm0:
                return [
                    TraceConversation(
                        trace_id="tr-1",
                        project_id="default",
                        started_at=t_conv1,
                        ended_at=t_conv1,
                        messages=[TraceMessage(role="user", content="Q1")],
                    ),
                    TraceConversation(
                        trace_id="tr-other",
                        project_id="other_proj",
                        started_at=t_other,
                        ended_at=t_other,
                        messages=[TraceMessage(role="user", content="OTHER")],
                    ),
                ]
            # Second scenario: hit_limit=True with 0 surviving conversations for target project
            return [
                TraceConversation(
                    trace_id="tr-other-1",
                    project_id="other_proj",
                    started_at=t_conv1 + timedelta(minutes=10),
                    messages=[TraceMessage(role="user", content="OTHER1")],
                ),
                TraceConversation(
                    trace_id="tr-other-2",
                    project_id="other_proj",
                    started_at=t_other + timedelta(minutes=10),
                    messages=[TraceMessage(role="user", content="OTHER2")],
                ),
            ]

    base = dict(plugins.discover())
    base[("trace_source", "trunc-ts")] = _TruncatingTraceSource()
    monkeypatch.setattr(plugins, "discover", lambda: dict(base))

    res1 = evolution_runner.run_evolution(
        "default",
        trigger_type="manual",
        created_by=_admin_id(),
        max_traces=2,
        llm_fn=lambda _ctx: {"proposals": []},
        now=run_now,
    )
    assert res1["status"] == "succeeded"
    assert res1["traces_fetched"] == 1
    with sessions()() as db:
        wm1 = db.get(ProjectEvolutionConfig, "default").last_trace_timestamp.replace(
            tzinfo=UTC
        )
        assert wm1 == wm0

    # The same applies when every returned trace is for a different project.
    res2 = evolution_runner.run_evolution(
        "default",
        trigger_type="manual",
        created_by=_admin_id(),
        since=wm0 + timedelta(minutes=1),
        max_traces=2,
        llm_fn=lambda _ctx: {"proposals": []},
        now=run_now,
    )
    assert res2["status"] == "succeeded"
    assert res2["traces_fetched"] == 0
    with sessions()() as db:
        wm2 = db.get(ProjectEvolutionConfig, "default").last_trace_timestamp.replace(
            tzinfo=UTC
        )
        assert wm2 == wm0


def _run_with_langfuse(monkeypatch, handler, *, page_size=1):
    from test_trace_sources import _make_source

    from semantica_dataagent import evolution_runner

    source = _make_source(handler)
    monkeypatch.setattr(
        evolution_runner,
        "resolve_trace_source",
        lambda _project: (
            source,
            "langfuse",
            {
                "base_url": "https://lf.example",
                "public_key": "pk",
                "page_size": page_size,
            },
            {"secret_key": "sk"},
        ),
    )


def _trace(trace_id, started, **fields):
    return {
        "id": trace_id,
        "timestamp": started.isoformat(),
        "tags": ["project:default"],
        "metadata": {"project_id": "default"},
        **fields,
    }


@pytest.mark.parametrize(
    ("rows", "reason", "no_content"),
    [(0, "no_traces", 0), (1, "no_content", 1), (2, "no_proposals", 1)],
)
def test_langfuse_run_reports_scan_terminal_state(
    tmp_path, monkeypatch, rows, reason, no_content
):
    import httpx

    from semantica_dataagent import evolution_runner, knowledge_synthesizer

    _setup_env(tmp_path, monkeypatch)
    now = datetime(2026, 11, 24, 5, tzinfo=UTC)
    calls = []
    model_inputs = []
    started = now - timedelta(seconds=1)

    def handler(request):
        calls.append(request.url.params.get("cursor"))
        if request.url.params.get("cursor"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        _trace(
                            "visible",
                            started,
                            input=[
                                {
                                    "role": "user",
                                    "content": [
                                        {"type": "thinking", "thinking": "HIDDEN"},
                                        {"type": "thinking", "text": "HIDDEN-THINKING"},
                                        {"type": "text", "text": "Visible question"},
                                    ],
                                },
                            ],
                        ),
                        _trace(
                            "conflict",
                            started,
                            metadata={"project_id": "other"},
                            input="CONFLICT",
                        ),
                        _trace(
                            "foreign",
                            started,
                            tags=["project:other"],
                            metadata={"project_id": "other"},
                            input="FOREIGN",
                        ),
                        _trace(
                            "unscoped",
                            started,
                            metadata=None,
                            tags=[],
                            input="UNSCOPED",
                        ),
                        _trace(
                            "reverse-conflict",
                            started,
                            tags=["project:other"],
                            input="REVERSE_CONFLICT",
                        ),
                        _trace(
                            "ambiguous-tag",
                            started,
                            metadata=None,
                            tags=["project:default", "project:other"],
                            input="AMBIGUOUS_TAG",
                        ),
                        _trace("empty", started),
                    ],
                    "meta": {"nextCursor": None, "totalItems": 7},
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [_trace("empty", started)] if rows else [],
                "meta": {"nextCursor": "page-2" if rows == 2 else None},
            },
        )

    def synthesize(**kwargs):
        model_inputs.append(kwargs["raw_evidence"])
        return []

    _run_with_langfuse(monkeypatch, handler, page_size=7)
    monkeypatch.setattr(knowledge_synthesizer, "synthesize_proposals", synthesize)
    result = evolution_runner.run_evolution("default", created_by=_admin_id(), now=now)
    assert result["stop_reason"] == reason
    assert result["trace_total"] == (7 if rows == 2 else rows)
    assert result["no_content_count"] == no_content
    assert result["conversations_after_filter"] == int(rows == 2)
    assert result["proposals_generated"] == 0
    assert calls == ([None, "page-2"] if rows == 2 else [None])
    assert len(model_inputs) == int(rows == 2)
    if model_inputs:
        prompt = json.dumps(model_inputs)
        assert "Visible question" in prompt
        for forbidden in (
            "HIDDEN-THINKING",
            "HIDDEN",
            "CONFLICT",
            "FOREIGN",
            "UNSCOPED",
            "REVERSE_CONFLICT",
            "AMBIGUOUS_TAG",
        ):
            assert forbidden not in prompt
    if rows == 1:
        assert "langfuse_capture_content" in result["summary"]


def test_delayed_update_cannot_skip_older_page_and_same_second_traces(
    tmp_path, monkeypatch
):
    import httpx

    from semantica_dataagent import evolution_runner
    from semantica_dataagent.db import (
        CorrectionProposal,
        ProjectEvolutionConfig,
        sessions,
    )

    _setup_env(tmp_path, monkeypatch)
    source_dir = tmp_path / "source"
    _init_git_repo(source_dir, {"knowledge/metrics/overview.md": "# Overview\n"})
    _seed_project("default", source_dir=source_dir)
    _mock_graph(monkeypatch, [], [], project_id="default")
    start = datetime(2026, 11, 24, 1, tzinfo=UTC)
    shared = start + timedelta(minutes=10)
    delayed = start + timedelta(minutes=15)
    now = start + timedelta(minutes=20)
    traces = [
        _trace("delayed", delayed, updatedAt=now.isoformat(), input="late update"),
        _trace("same-b", shared, input="second"),
        _trace("same-a", shared, updatedAt=now.isoformat(), input="first"),
    ]
    analyzed = []
    notes = {
        "same-a": "# Inventory valuation\n\nExclude quarantined units.",
        "same-b": "# Refund reconciliation\n\nJoin settled credits by reference.",
        "arrived-late": "# Shipment promise\n\nRequire carrier handoff confirmation.",
        "delayed": "# Payment exposure\n\nRetain authorized funds separately.",
    }
    with sessions().begin() as db:
        db.add(
            ProjectEvolutionConfig(
                project_id="default",
                last_trace_timestamp=start,
                created_at=start,
                updated_at=start,
            )
        )

    def handler(request):
        params = request.url.params
        lower = datetime.fromisoformat(params["fromTimestamp"])
        upper = datetime.fromisoformat(params["toTimestamp"])
        available = [
            trace
            for trace in traces
            if lower <= datetime.fromisoformat(trace["timestamp"]) < upper
        ]
        page = int(params.get("page", "1"))
        return httpx.Response(
            200,
            json={
                "data": available[page - 1 : page],
                "meta": {"page": page, "totalPages": len(available)},
            },
        )

    def fake_llm(context):
        trace_ids = context["evidence"]["trace_ids"]
        analyzed.extend(trace_ids)
        return {
            "proposals": [
                {
                    "route": "new_document",
                    "new_doc_path": f"knowledge/rules/{trace_id.replace('-', '_')}.md",
                    "reason": notes[trace_id].splitlines()[0][2:],
                    "patch": notes[trace_id] + "\n",
                }
                for trace_id in trace_ids
            ]
        }

    _run_with_langfuse(monkeypatch, handler)
    first = evolution_runner.run_evolution(
        "default", created_by=_admin_id(), now=now, max_traces=1, llm_fn=fake_llm
    )
    assert first["status"] == "succeeded"
    with sessions()() as db:
        watermark = db.get(ProjectEvolutionConfig, "default").last_trace_timestamp
    assert watermark.replace(tzinfo=UTC) == shared
    assert analyzed == ["same-a"]
    assert first["proposals_created"] == 1

    traces.append(
        _trace("arrived-late", shared - timedelta(seconds=30), input="late arrival")
    )
    second = evolution_runner.run_evolution(
        "default",
        created_by=_admin_id(),
        now=now + timedelta(minutes=1),
        max_traces=3,
        llm_fn=fake_llm,
    )
    assert second["status"] == "succeeded"
    assert analyzed == ["same-a", "arrived-late", "same-b", "delayed"]
    assert second["proposals_created"] == 3
    with sessions()() as db:
        proposals = (
            db.query(CorrectionProposal)
            .filter_by(project_id="default", status="pending")
            .all()
        )
        assert {row.id for row in proposals} == set(
            first["proposal_ids"] + second["proposal_ids"]
        )
        assert len(proposals) == 4

    replay = evolution_runner.execute_evolution_run(
        first["id"], now=now, llm_fn=fake_llm
    )
    assert replay == first
    assert analyzed == ["same-a", "arrived-late", "same-b", "delayed"]


@pytest.mark.parametrize("legacy_method", ["fetch_traces", "fetch_conversations"])
def test_legacy_empty_result_preserves_unknown_statistics(
    tmp_path, monkeypatch, legacy_method
):
    from importlib.metadata import EntryPoint

    from semantica_dataagent import evolution_runner, plugins
    from semantica_dataagent.db import ProjectEvolutionConfig, sessions

    _setup_env(tmp_path, monkeypatch)
    source = type(
        "LegacySource",
        (),
        {
            "id": "legacy",
            "version": "1",
            "display_name": "Legacy source",
            "parameters_schema": {"type": "object"},
            legacy_method: lambda self, query: [],
        },
    )
    entry_point = EntryPoint(
        "legacy", f"{__name__}:LegacySource", plugins.GROUPS["trace_source"]
    )
    monkeypatch.setattr(__import__(__name__), "LegacySource", source, raising=False)
    entry_points = plugins.entry_points
    monkeypatch.setattr(
        plugins,
        "entry_points",
        lambda *, group: (
            [entry_point]
            if group == plugins.GROUPS["trace_source"]
            else entry_points(group=group)
        ),
    )
    now = datetime(2026, 11, 24, 1, tzinfo=UTC)
    with sessions().begin() as db:
        db.add(
            ProjectEvolutionConfig(
                project_id="default",
                trace_source_plugin="legacy",
                created_at=now,
                updated_at=now,
            )
        )
    result = evolution_runner.run_evolution("default", created_by=_admin_id(), now=now)
    assert result["summary"] == "未返回可用对话，来源未提供统计"
    assert result.get("trace_total") is None
    assert result["stop_reason"] != "no_traces"
    with sessions()() as db:
        cfg = db.get(ProjectEvolutionConfig, "default")
        assert cfg is None or cfg.last_trace_timestamp is None


def test_stats_fetch_failure_does_not_fall_back_or_report_zero(tmp_path, monkeypatch):
    from semantica_dataagent import evolution_runner

    _setup_env(tmp_path, monkeypatch)

    class Source:
        def fetch_traces(self, query):
            pytest.fail("unexpected legacy fetch")

        def fetch_traces_with_stats(self, query):
            raise ValueError("gateway unavailable")

    result = evolution_runner.run_evolution(
        "default", created_by=_admin_id(), trace_source=Source()
    )
    assert result["status"] == "failed"
    assert result["trace_total"] is None
    assert result["error"] == "gateway unavailable"


def test_cursor_loop_splits_windows_and_preserves_contiguous_coverage(
    tmp_path, monkeypatch
):
    import httpx

    from semantica_dataagent import (
        evolution_runner,
        knowledge_synthesizer,
        trace_sources,
    )
    from semantica_dataagent.db import ProjectEvolutionConfig, sessions

    _setup_env(tmp_path, monkeypatch)
    start = datetime(2026, 11, 24, 1, tzinfo=UTC)
    end = start + timedelta(minutes=8)
    boundary = start + timedelta(minutes=3, seconds=30)
    initial_lower = start - timedelta(minutes=1)
    overlap_lower = boundary - timedelta(minutes=1)
    traces = [
        _trace("a", start + timedelta(minutes=3), input="A"),
        _trace("b", start + timedelta(minutes=6), input="B"),
    ]
    analyzed = []
    intervals = []
    next_run = False
    monkeypatch.setattr(trace_sources, "_MAX_SCAN_PAGES", 4)
    with sessions().begin() as db:
        db.add(
            ProjectEvolutionConfig(
                project_id="default",
                last_trace_timestamp=start,
                created_at=start,
                updated_at=start,
            )
        )

    def handler(request):
        p = request.url.params
        lower = datetime.fromisoformat(p["fromTimestamp"])
        upper = datetime.fromisoformat(p["toTimestamp"])
        intervals.append((lower, upper))
        if not next_run and upper == end:
            return httpx.Response(
                200, json={"data": [traces[1]], "meta": {"nextCursor": "loop"}}
            )
        available = [
            trace
            for trace in traces
            if lower <= datetime.fromisoformat(trace["timestamp"]) < upper
        ]
        page = int(p.get("page", "1"))
        return httpx.Response(
            200,
            json={
                "data": available[page - 1 : page],
                "meta": {"page": page, "totalPages": len(available)},
            },
        )

    def synthesize(**kwargs):
        analyzed.extend(kwargs["raw_evidence"]["trace_ids"])
        return []

    _run_with_langfuse(monkeypatch, handler)
    monkeypatch.setattr(knowledge_synthesizer, "synthesize_proposals", synthesize)
    first = evolution_runner.run_evolution("default", created_by=_admin_id(), now=end)
    assert first["status"] == "incomplete"
    assert first["traces_fetched"] == 1
    assert first["trace_total"] == 2
    with sessions()() as db:
        assert (
            db.get(ProjectEvolutionConfig, "default").last_trace_timestamp.replace(
                tzinfo=UTC
            )
            == boundary
        )
    assert intervals[:3] == [
        (initial_lower, end),
        (initial_lower, end),
        (initial_lower, boundary),
    ]
    assert analyzed == ["a"]

    next_run = True
    traces.append(_trace("late", boundary - timedelta(seconds=10), input="Late"))
    evolution_runner.run_evolution(
        "default", created_by=_admin_id(), now=end + timedelta(minutes=1)
    )
    assert intervals[4][0] == overlap_lower
    assert analyzed == ["a", "late", "b"]


@pytest.mark.parametrize("has_stats", [False, True])
def test_later_batch_failure_retains_earlier_batch_progress(
    tmp_path, monkeypatch, has_stats
):
    from types import SimpleNamespace

    from semantica_dataagent import evolution_runner, knowledge_synthesizer
    from semantica_dataagent.plugins import TraceBatch, TraceConversation, TraceMessage

    _setup_env(tmp_path, monkeypatch)
    now = datetime(2026, 11, 24, 1, tzinfo=UTC)
    conversations = [
        TraceConversation(
            trace_id=trace_id,
            project_id="default",
            started_at=now,
            messages=[TraceMessage(role="user", content=trace_id)],
        )
        for trace_id in ["first", "second"]
    ]
    analyzed = []
    fail = True

    def synthesize(**kwargs):
        [trace_id] = kwargs["raw_evidence"]["trace_ids"]
        analyzed.append(trace_id)
        if trace_id == "second" and fail:
            if has_stats:
                raise ValueError("batch failed")
            raise knowledge_synthesizer.LLMUnavailableError("model unavailable")
        return [SimpleNamespace(is_duplicate=True)]

    source = SimpleNamespace(fetch_traces=lambda query: conversations)
    if has_stats:
        source.fetch_traces_with_stats = lambda query: TraceBatch(
            conversations, complete=True, trace_total=2
        )
    monkeypatch.setattr(knowledge_synthesizer, "synthesize_proposals", synthesize)
    created = evolution_runner.create_evolution_run("default", created_by=_admin_id())
    result = evolution_runner.execute_evolution_run(
        created["id"], trace_source=source, now=now, batch_size=1
    )
    assert result["status"] == "failed"
    assert result["proposals_generated"] == 1
    assert result["duplicates_skipped"] == 1
    if has_stats:
        fail = False
        created = evolution_runner.create_evolution_run(
            "default", created_by=_admin_id()
        )
        retried = evolution_runner.execute_evolution_run(
            created["id"], trace_source=source, now=now, batch_size=1
        )
        assert retried["status"] == "succeeded"
        assert analyzed == ["first", "second", "second"]


@pytest.fixture
def run_concept_evolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from semantica_dataagent import (
        corrections,
        evolution_runner,
        knowledge,
        project_context,
    )
    from semantica_dataagent.plugins import TraceConversation, TraceMessage

    _setup_env(tmp_path, monkeypatch)
    src = tmp_path / "src_concepts"
    from override_fixtures import seed_override_entries

    seed_override_entries(
        src,
        {
            "version": 1,
            "concepts": {
                "order-value": {
                    "name": "订单金额",
                    "maps_to": [{"ref": "field:hive.shop.orders.amount"}],
                }
            },
        },
        commit=True,
        author="Init",
    )
    tables = []
    for catalog, name in (
        ("hive", "orders"),
        ("spark", "orders"),
        ("hive", "refunds"),
        (None, "payments"),
        (None, "orders"),
    ):
        table = {"catalog": catalog, "database": "shop", "name": name}
        fields = []
        for column in ("amount", "net_amount"):
            field = {**table, "table": name, "name": column}
            fields.append({**field, "ref": knowledge.reference("field", field)})
        tables.append(
            {**table, "ref": knowledge.reference("table", table), "fields": fields}
        )
    _mock_graph(monkeypatch, [], tables, project_id="concepts")

    class TraceSource:
        def fetch_traces(self, query):
            return [
                TraceConversation(
                    trace_id="order-value-trace",
                    project_id=query.project_id,
                    started_at=query.until - timedelta(minutes=1),
                    messages=[
                        TraceMessage(role="user", content="成交金额按订单净额统计"),
                        TraceMessage(
                            role="assistant",
                            content="对应 hive.shop.orders.net_amount 字段。",
                        ),
                    ],
                )
            ]

    def run(proposals, *, project_type="warehouse", documents=(), **options):
        project_id = "conceptdocs" if project_type == "document" else "concepts"
        _seed_project(project_id, source_dir=src, project_type=project_type)
        for document in documents:
            path = src / document["source_file"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(document["content"], encoding="utf-8")
        if documents:
            _mock_graph(monkeypatch, list(documents), tables, project_id=project_id)
        result = evolution_runner.run_evolution(
            project_id,
            trace_source=options.pop("trace_source", TraceSource()),
            **options,
            llm_fn=lambda ctx: proposals(ctx) if callable(proposals) else proposals,
            created_by=_admin_id(),
        )
        queued = corrections.list_proposals(project_context.current_project(project_id))
        return result, queued

    return run


def _concept_proposal(slug, **concept):
    return {
        "route": "override",
        "reason": "根据对话中的字段用法补充业务概念",
        "structured_patch": {"version": 1, "concepts": {slug: concept}},
    }


@pytest.mark.parametrize(
    ("slug", "concept"),
    [
        (
            "net-order-value",
            {
                "name": "成交金额",
                "synonyms": ["订单净额"],
                "maps_to": [{"ref": "field:hive.shop.orders.net_amount"}],
            },
        ),
        (
            "order-value",
            {
                "maps_to": [
                    {"ref": "field:hive.shop.orders.amount"},
                    {"ref": "field:hive.shop.orders.net_amount"},
                ],
            },
        ),
        ("order-value", {"maps_to": []}),
        ("net-order-value", {"name": "成交金额"}),
        (
            "payment-value",
            {"name": "支付金额", "maps_to": [{"ref": "field:shop.payments.amount"}]},
        ),
    ],
    ids=["new", "update", "clear-mappings", "unmapped", "catalogless"],
)
def test_trace_evolution_queues_linked_concept_proposal(
    run_concept_evolution, slug, concept
):
    result, queued = run_concept_evolution(
        {"proposals": [_concept_proposal(slug, **concept)]}
    )
    assert result["status"] == "succeeded", result
    assert result["proposals_created"] == 1
    assert result["l1_rejected"] == 0
    (proposal,) = queued
    assert result["proposal_ids"] == [proposal.id]
    assert proposal.status == "pending"
    assert proposal.source == "evolution"
    assert proposal.target == f"concept:{slug}"
    assert proposal.target_kind == "override"
    assert proposal.structured_patch["version"] == 1
    assert proposal.structured_patch["concepts"] == {slug: concept}
    assert all(
        not proposal.structured_patch.get(section)
        for section in ("tables", "fields", "relationships", "metrics")
    )
    assert (
        proposal.gate_report["evidence"]["trigger_evidence"]["evolution_run_id"]
        == (result["id"])
    )


def test_trace_evolution_asks_for_concepts_from_conversations(run_concept_evolution):
    requests = []

    def fake_llm(context):
        requests.append(context)
        return {"proposals": [_concept_proposal("net-order-value", name="成交金额")]}

    result, _ = run_concept_evolution(fake_llm)
    assert result["status"] == "succeeded", result
    (request,) = requests
    assert "业务概念、同义词与字段映射" in request["description"]
    assert "成交金额按订单净额统计" in request["description"]


def test_trace_evolution_counts_pending_concept_and_noop_as_duplicates(
    run_concept_evolution,
):
    new_concept = _concept_proposal("net-order-value", name="成交金额")
    first, _ = run_concept_evolution({"proposals": [new_concept]})
    assert first["proposals_created"] == 1
    noop = _concept_proposal(
        "order-value", maps_to=[{"ref": "field:hive.shop.orders.amount"}]
    )
    result, queued = run_concept_evolution({"proposals": [new_concept, noop]})
    assert result["status"] == "succeeded", result
    assert result["duplicates_skipped"] == 2
    assert result["proposals_created"] == 0
    assert result["l1_rejected"] == 0
    assert [proposal.id for proposal in queued] == first["proposal_ids"]


@pytest.mark.parametrize(
    "ref",
    [
        "table:shop.missing",
        "field:hive.shop.orders.missing",
        "field:extra.hive.shop.orders.amount",
        "field:shop.orders.amount",
        "table:missing.shop.orders",
        "field:shop.refunds.amount",
        "field:hive.shop.orders.AMOUNT",
    ],
    ids=[
        "missing-table",
        "missing-field",
        "extra-segment",
        "ambiguous",
        "wrong-catalog",
        "omitted-catalog",
        "wrong-case",
    ],
)
def test_trace_evolution_rejects_invalid_concept_mapping(run_concept_evolution, ref):
    proposal = _concept_proposal(
        "net-order-value", name="成交金额", maps_to=[{"ref": ref}]
    )
    result, queued = run_concept_evolution({"proposals": [proposal]})
    assert result["status"] == "succeeded", result
    assert result["l1_rejected"] == 1
    assert result["proposal_ids"] == []
    assert queued == []


@pytest.mark.parametrize("with_mapping", [True, False], ids=["mapped", "unmapped"])
def test_trace_evolution_requires_schema_only_for_concept_mappings(
    run_concept_evolution, monkeypatch, with_mapping
):
    from semantica_dataagent import knowledge

    def unavailable(*args, **kwargs):
        raise StorageUnavailable("schema unavailable")

    monkeypatch.setattr(knowledge, "describe", unavailable)
    concept: dict[str, Any] = {"name": "成交金额"}
    if with_mapping:
        concept["maps_to"] = [{"ref": "field:hive.shop.orders.net_amount"}]
    result, queued = run_concept_evolution(
        {"proposals": [_concept_proposal("net-order-value", **concept)]}
    )
    if with_mapping:
        assert result["status"] == "incomplete", result
        assert "schema unavailable" in result["error"]
        assert result["proposal_ids"] == []
        assert queued == []
    else:
        assert result["status"] == "succeeded", result
        assert [proposal.id for proposal in queued] == result["proposal_ids"]
        assert len(queued) == 1


@pytest.mark.parametrize(
    ("schema_error", "malformed_rows", "error_text"),
    [
        pytest.param(
            StorageUnavailable, None, "schema unavailable", id="storage-unavailable"
        ),
        pytest.param(ProcessingError, None, "schema unavailable", id="failed-query"),
        pytest.param(KeyError, None, "schema unavailable", id="missing-config"),
        pytest.param(ValueError, None, "schema unavailable", id="invalid-config"),
        pytest.param(
            None,
            [{"database": "shop", "name": "orders"}],
            "ref",
            id="missing-table-ref",
        ),
        pytest.param(
            None,
            [{"ref": "table:shop.orders", "fields": [{"name": "id"}]}],
            "ref",
            id="missing-field-ref",
        ),
    ],
)
def test_trace_evolution_preserves_document_proposal_when_schema_is_unavailable(
    run_concept_evolution, monkeypatch, schema_error, malformed_rows, error_text
):
    from semantica_dataagent import knowledge

    def unreadable(*args, **kwargs):
        if schema_error is not None:
            raise schema_error("schema unavailable")
        return malformed_rows

    monkeypatch.setattr(knowledge, "describe", unreadable)
    result, queued = run_concept_evolution(
        {
            "proposals": [
                _concept_proposal(
                    "net-order-value",
                    name="成交金额",
                    maps_to=[{"ref": "field:hive.shop.orders.net_amount"}],
                ),
                {
                    "route": "new_document",
                    "new_doc_path": "knowledge/rules/order-value.md",
                    "reason": "记录成交金额的定义",
                    "patch": "# 成交金额\n\n成交金额按订单净额统计。\n",
                },
            ]
        }
    )
    assert result["status"] == "incomplete", result
    assert error_text in result["error"]
    assert result["stop_reason"] == "catalog_retry_pending"
    assert result["catalog_deferred"] == 1
    assert result["catalog_pending_batches"] == 1
    assert result["l1_rejected"] == 0
    assert result["proposals_created"] == 1
    assert result.get("proposals_unprocessed") == 0
    assert result["proposals_generated"] == (
        result["proposals_created"]
        + result["duplicates_skipped"]
        + result["l1_rejected"]
        + result["catalog_deferred"]
    )
    (proposal,) = queued
    assert result["proposal_ids"] == [proposal.id]
    assert proposal.target_kind == "document"
    assert proposal.status == "pending"


def _retry_document(path, patch):
    return {
        "route": "new_document",
        "new_doc_path": f"knowledge/rules/{path}.md",
        "reason": patch,
        "patch": patch,
    }


def test_evolution_accounts_for_candidates_left_by_unexpected_enqueue_failure(
    run_concept_evolution, monkeypatch
):
    from semantica_dataagent import evolution_runner

    persist = evolution_runner._persist_evolution_proposal

    def fail_after_first(**kwargs):
        if kwargs["candidate"].resolved_path.endswith("/middle.md"):
            raise RuntimeError("enqueue failed")
        return persist(**kwargs)

    monkeypatch.setattr(
        evolution_runner, "_persist_evolution_proposal", fail_after_first
    )
    result, queued = run_concept_evolution(
        {
            "proposals": [
                _retry_document("first", "# Amounts\n\nRecord the total."),
                _retry_document("middle", "# Refunds\n\nKeep the receipt."),
                _retry_document("last", "# Reconciliation\n\nUse the debit ledger."),
            ]
        }
    )

    assert result["status"] == "failed", result
    assert result["error"] == "enqueue failed"
    assert result["proposals_generated"] == 3
    assert result["proposals_created"] == len(queued) == 1
    assert result.get("proposals_unprocessed") == 2
    assert (
        result["duplicates_skipped"]
        == result["l1_rejected"]
        == result["catalog_deferred"]
        == 0
    )


def test_catalog_retry_deduplicates_rewritten_documents(
    run_concept_evolution, monkeypatch
):
    from semantica_dataagent import knowledge

    def unavailable(*args, **kwargs):
        raise StorageUnavailable("schema unavailable")

    monkeypatch.setattr(knowledge, "describe", unavailable)
    mapping = _concept_proposal(
        "net-order-value",
        name="成交金额",
        maps_to=[{"ref": "field:hive.shop.orders.net_amount"}],
    )
    first, queued = run_concept_evolution(
        {"proposals": [mapping, _retry_document("net", "# 净额\n\n扣掉退款。")]}
    )
    assert first["proposals_created"] == 1
    assert len(queued) == 1

    second, queued = run_concept_evolution(
        {
            "proposals": [
                _retry_document(
                    "net", "# Settlement\n\nReconcile with payable totals."
                ),
                _retry_document("refunds", "# Refunds\n\nUse the debit ledger."),
            ]
        },
        since=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert len(queued) == 2
    assert second["proposals_created"] == 1
    assert second["duplicates_skipped"] == 1


@pytest.mark.parametrize("legacy_id", [False, True], ids=["stable-id", "legacy-id"])
def test_document_replay_after_success_keeps_distinct_sections(
    run_concept_evolution, legacy_id
):
    from semantica_dataagent.db import CorrectionProposal, sessions

    document = {
        "ref": "document:rules/amounts.md",
        "source_file": "knowledge/rules/amounts.md",
        "content": "# 净额\n\n甲。\n\n# 退款\n\n乙。\n",
    }

    def change(patch, reason):
        return {
            "route": "existing_document",
            "target": document["ref"],
            "patch": patch,
            "reason": reason,
        }

    first, _ = run_concept_evolution(
        {"proposals": [change("# 净额\n\n扣掉退款。\n\n# 退款\n\n乙。\n", "净额定义")]},
        documents=[document],
    )
    (prior_id,) = first["proposal_ids"]
    assert first["status"] == "succeeded"
    if legacy_id:
        with sessions().begin() as db:
            row = db.get(CorrectionProposal, prior_id)
            assert row is not None
            row.id = prior_id = "legacy-random-id"

    second, queued = run_concept_evolution(
        {
            "proposals": [
                change(
                    "# 净额\n\nSum the settled ledger after returns.\n\n# 退款\n\n乙。\n",
                    "Settlement basis",
                ),
                change(
                    "# 净额\n\n甲。\n\n# 退款\n\nRequire a debit receipt.\n",
                    "Refund evidence",
                ),
            ]
        }
    )
    assert second["status"] == "succeeded", second
    assert second["proposals_generated"] == 2
    assert second["proposals_created"] == 1
    assert second["duplicates_skipped"] == 1
    assert sorted(proposal.id for proposal in queued) == sorted(
        [prior_id, *second["proposal_ids"]]
    )


def test_catalog_retry_keeps_later_batches_moving(run_concept_evolution, monkeypatch):
    from semantica_dataagent import knowledge
    from semantica_dataagent.db import ProjectEvolutionConfig, sessions
    from semantica_dataagent.plugins import TraceBatch, TraceConversation, TraceMessage

    started = datetime(2026, 1, 1, tzinfo=UTC)

    class TraceSource:
        id = "catalog-retry"

        def fetch_traces_with_stats(self, query):
            return TraceBatch(
                [
                    TraceConversation(
                        trace_id=name,
                        project_id=query.project_id,
                        started_at=stamp,
                        messages=[TraceMessage(role="user", content=name)],
                    )
                    for name, stamp in (
                        ("mapping", started),
                        ("document", started + timedelta(seconds=1)),
                    )
                    if (query.since is None or stamp >= query.since)
                    and stamp < query.until
                ],
                complete=True,
                trace_total=2,
            )

    catalog = knowledge.describe
    catalog_attempts: set[int] = set()

    def flaky_catalog(*args, **kwargs):
        catalog_attempts.add(attempt)
        if attempt <= 2:
            raise StorageUnavailable("schema unavailable")
        return catalog(*args, **kwargs)

    monkeypatch.setattr(knowledge, "describe", flaky_catalog)
    responses = iter(
        [
            {
                "proposals": [
                    _concept_proposal(
                        "net-order-value",
                        name="成交金额",
                        maps_to=[{"ref": "field:hive.shop.orders.net_amount"}],
                    ),
                    _retry_document("net", "# 净额\n\n扣掉退款。"),
                ]
            },
            {
                "proposals": [
                    _retry_document("refunds", "# Refunds\n\nUse the debit ledger.")
                ]
            },
        ]
    )
    source = TraceSource()
    for attempt, (status, new, generated, deferred, retried, queued_count) in enumerate(
        [
            ("incomplete", 2, 3, 1, 0, 2),
            ("incomplete", 0, 0, 1, 1, 2),
            ("succeeded", 1, 0, 0, 1, 3),
        ],
        start=1,
    ):
        now = started + timedelta(minutes=attempt * 2)
        result, queued = run_concept_evolution(
            lambda _: next(responses), trace_source=source, now=now, batch_size=1
        )
        assert result["proposals_created"] == new, result
        assert result["status"] == status, result
        assert result["proposals_generated"] == generated
        assert result["catalog_deferred"] == deferred
        assert result["catalog_retried"] == retried
        assert result["proposals_unprocessed"] == 0
        assert generated + retried == (
            new + result["duplicates_skipped"] + result["l1_rejected"] + deferred
        )
        assert len(queued) == queued_count
        with sessions()() as db:
            config = db.get(ProjectEvolutionConfig, "concepts")
            assert config is not None
            assert config.last_trace_timestamp.replace(tzinfo=UTC) == now
    assert catalog_attempts == {1, 2, 3}


def test_trace_evolution_document_project_skips_concept_override(run_concept_evolution):
    concept = _concept_proposal(
        "net-order-value",
        name="成交金额",
        maps_to=[{"ref": "field:hive.shop.orders.net_amount"}],
    )
    result, queued = run_concept_evolution(
        {"proposals": [concept]}, project_type="document"
    )
    assert result["status"] == "failed"
    assert result["stop_reason"] == "no_proposals"
    assert result["proposal_ids"] == []
    assert queued == []


def test_trace_evolution_document_project_keeps_supported_proposal(
    run_concept_evolution,
):
    concept = _concept_proposal("net-order-value", name="成交金额")
    document = {
        "route": "new_document",
        "new_doc_path": "knowledge/rules/order-value.md",
        "reason": "记录成交金额的定义",
        "patch": "# 成交金额\n\n成交金额按订单净额统计。\n",
    }
    result, queued = run_concept_evolution(
        {"proposals": [concept, document]}, project_type="document"
    )
    assert result["status"] == "succeeded", result
    assert result["proposals_created"] == 1
    (proposal,) = queued
    assert result["proposal_ids"] == [proposal.id]
    assert proposal.target_kind == "document"
    assert proposal.status == "pending"
