"""TraceSource-based offline knowledge evolution runner and crash recovery (ADR-0013)."""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from itertools import chain
from typing import Any

from cryptography.fernet import InvalidToken
from semantica.utils.exceptions import ProcessingError
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError

from . import (
    corrections,
    knowledge,
    knowledge_synthesizer,
    plugins,
    project_context,
    pull_instances,
    scheduler,
    trace_sources,
)
from .api_time import as_utc as _as_utc
from .auth import Requester
from .crypto import decrypt
from .db import (
    EvolutionRun,
    ProjectEvolutionConfig,
    Setting,
    sessions,
)
from .discovery_runner import _concept_mapping_gate_errors
from .mcp_context import bind_mcp_context
from .permissions import (
    SCHEDULED_EVOLUTION_PRINCIPAL_ID,
    BackgroundAuthorizationError,
    SystemPrincipal,
    authorize_background_initiator,
    authorize_scheduled_principal,
)
from .plugins import TraceBatch, TraceConversation, TraceMessage, TraceQuery
from .refs import bounded_ref
from .semantic_overrides import GateValidationError

logger = logging.getLogger(__name__)

EVOLUTION_SCHEDULER_ID = SCHEDULED_EVOLUTION_PRINCIPAL_ID
_SCHEDULED_TRIGGERS = frozenset({"scheduler", "scheduled"})
DEFAULT_BATCH_SIZE = 10
_TRACE_OVERLAP = timedelta(minutes=1)
_MAX_MESSAGE_CHARS = 1500
_MAX_SUMMARY_EXCERPT_CHARS = 240
_MAX_SUMMARY_MESSAGES = 6
_SQL_FENCE_RE = re.compile(r"```(?:sql)?\s*\n([\s\S]*?)```", re.IGNORECASE)
_EMPTY_PROPOSALS_MSG = "大模型未返回可用的知识提案，请重试或切换为手工编辑"


class EvolutionConflictError(RuntimeError):
    """Raised when attempting to start a concurrent evolution run on one project."""


class EvolutionFrozenError(RuntimeError):
    """Raised when attempting to run evolution on an archived or deleting project."""


class EvolutionConfigError(ValueError):
    """Raised when trace source configuration or credentials are missing/invalid."""


def _loads_json(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return _as_utc(dt).isoformat().replace("+00:00", "Z")


def _parse_utc(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return _as_utc(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    text_val = raw.strip()
    if text_val.endswith("Z"):
        text_val = text_val[:-1] + "+00:00"
    try:
        return _as_utc(datetime.fromisoformat(text_val))
    except ValueError:
        return None


def _scrub_error(exc: Exception | str, secrets: Mapping[str, str] | None = None) -> str:
    secret_vals = tuple(str(v) for v in (secrets or {}).values() if v)
    cleaned = trace_sources.scrub_trace_text(str(exc), secret_vals)
    return (cleaned or type(exc).__name__)[:500]


def serialize_run(row: EvolutionRun) -> dict[str, Any]:
    """Serialize an EvolutionRun ORM row into the clean ADR-0013 run view."""
    summary_data = _loads_json(row.signal_summary, {})
    if not isinstance(summary_data, dict):
        summary_data = {}
    proposal_ids = summary_data.get("proposal_ids")
    if not isinstance(proposal_ids, list):
        proposal_ids = [row.proposal_id] if row.proposal_id else []
    else:
        proposal_ids = [str(item) for item in proposal_ids if item]

    return {
        "id": row.id,
        "project_id": row.project_id,
        "trigger_type": row.trigger_type,
        "status": row.status,
        "trace_source_plugin": summary_data.get("trace_source_plugin"),
        "traces_fetched": int(summary_data.get("traces_fetched", 0) or 0),
        "proposals_created": int(summary_data.get("proposals_created", 0) or 0),
        "trace_total": summary_data.get("trace_total"),
        "no_content_count": summary_data.get("no_content_count"),
        "conversations_after_filter": summary_data.get("conversations_after_filter"),
        "proposals_generated": summary_data.get("proposals_generated"),
        "proposals_unprocessed": summary_data.get("proposals_unprocessed"),
        "duplicates_skipped": summary_data.get("duplicates_skipped"),
        "l1_rejected": summary_data.get("l1_rejected"),
        "catalog_deferred": summary_data.get("catalog_deferred"),
        "catalog_retried": summary_data.get("catalog_retried"),
        "catalog_pending_batches": summary_data.get("catalog_pending_batches"),
        "watermark_after": _parse_utc(summary_data.get("watermark_after")),
        "proposal_ids": proposal_ids,
        "proposal_id": row.proposal_id,
        "window_since": _parse_utc(summary_data.get("window_since")),
        "window_until": _parse_utc(summary_data.get("window_until")),
        "summary": str(summary_data.get("summary") or ""),
        "stop_reason": row.stop_reason,
        "error": row.error,
        "created_by": row.created_by,
        "started_at": _as_utc(row.started_at),
        "finished_at": _as_utc(row.finished_at),
        "created_at": _as_utc(row.created_at),
    }


def recover_interrupted_evolution_runs() -> int:
    """Mark leftover running evolution runs as incomplete on application startup."""
    now = datetime.now(UTC)
    with sessions().begin() as db:
        result = db.execute(
            update(EvolutionRun)
            .where(EvolutionRun.status == "running")
            .values(
                status="incomplete",
                stop_reason="interrupted",
                error="Evolution run interrupted by application restart",
                finished_at=now,
            )
        )
        return int(result.rowcount or 0)


def has_global_langfuse_fallback(db=None) -> bool:
    """Return True if global Langfuse settings are enabled and complete."""
    if db is None:
        with sessions()() as own:
            return has_global_langfuse_fallback(own)
    keys = (
        "langfuse_enabled",
        "langfuse_url",
        "langfuse_public_key",
        "langfuse_secret_key",
    )
    vals = {
        row.key: row.value
        for row in db.query(Setting).filter(Setting.key.in_(keys)).all()
    }
    return (
        vals.get("langfuse_enabled") == "true"
        and bool((vals.get("langfuse_url") or "").strip())
        and bool((vals.get("langfuse_public_key") or "").strip())
        and bool((vals.get("langfuse_secret_key") or "").strip())
    )


def resolve_trace_source(
    project_id: str,
    *,
    discovered_plugins: Mapping[tuple[str, str], Any] | None = None,
) -> tuple[Any, str, dict[str, Any], dict[str, str]]:
    """Resolve the active TraceSourcePlugin, public parameters, and decrypted secrets."""
    registry = (
        discovered_plugins if discovered_plugins is not None else plugins.discover()
    )

    with sessions()() as db:
        cfg = db.get(ProjectEvolutionConfig, project_id)
        plugin_id = (
            (cfg.trace_source_plugin or "").strip() if cfg is not None else ""
        ) or None
        if plugin_id:
            plugin = registry.get(("trace_source", plugin_id))
            if plugin is None:
                raise EvolutionConfigError(
                    f"未安装对话追踪源插件：{plugin_id}，请检查插件安装或更换项目配置"
                )
            raw_params = _loads_json(cfg.trace_source_parameters if cfg else "{}", {})
            if not isinstance(raw_params, dict):
                raw_params = {}
            secret_keys = plugins.secret_parameter_keys(plugin.parameters_schema)
            public_params = {
                k: v for k, v in raw_params.items() if k not in secret_keys
            }
            try:
                secrets = pull_instances.decrypt_instance_secrets(
                    cfg.trace_source_encrypted_secrets if cfg else "{}"
                )
            except (InvalidToken, ValueError) as exc:
                raise EvolutionConfigError(
                    "对话追踪源凭据解密失败，请在项目演化设置中重新保存密钥"
                ) from exc
            return plugin, plugin_id, public_params, secrets

        keys = (
            "langfuse_enabled",
            "langfuse_url",
            "langfuse_public_key",
            "langfuse_secret_key",
        )
        vals = {
            row.key: row.value
            for row in db.query(Setting).filter(Setting.key.in_(keys)).all()
        }
        if (
            vals.get("langfuse_enabled") == "true"
            and (vals.get("langfuse_url") or "").strip()
            and (vals.get("langfuse_public_key") or "").strip()
            and (vals.get("langfuse_secret_key") or "").strip()
        ):
            plugin = registry.get(("trace_source", "langfuse"))
            if plugin is None:
                raise EvolutionConfigError(
                    "全局 Langfuse 已启用，但未安装 langfuse 对话追踪源插件"
                )
            try:
                secret_key = decrypt(vals["langfuse_secret_key"])
            except (InvalidToken, ValueError) as exc:
                raise EvolutionConfigError(
                    "全局 Langfuse Secret Key 解密失败，请重新配置全局或项目级 Langfuse 凭据"
                ) from exc
            return (
                plugin,
                "langfuse",
                {
                    "base_url": vals["langfuse_url"].strip().rstrip("/"),
                    "public_key": vals["langfuse_public_key"].strip(),
                },
                {"secret_key": secret_key},
            )

    raise EvolutionConfigError(
        "未配置对话追踪源：请在项目演化设置中配置 TraceSource 插件（如 Langfuse），或先启用全局 Langfuse 配置"
    )


def _filter_and_scrub_conversations(
    raw_items: Sequence[TraceConversation],
    *,
    project_id: str,
    secrets: Mapping[str, str],
) -> list[TraceConversation]:
    secret_tuple = tuple(str(v) for v in (secrets or {}).values() if v)
    clean: list[TraceConversation] = []
    seen_ids: set[str] = set()
    for conv in raw_items:
        if not isinstance(conv, TraceConversation):
            continue
        if conv.project_id != project_id:
            continue
        if conv.metadata.get("source") == "eval":
            continue
        if not conv.trace_id or conv.trace_id in seen_ids:
            continue
        msgs: list[TraceMessage] = []
        for msg in conv.messages:
            if msg.role not in {"user", "assistant"}:
                continue
            cleaned_text = trace_sources.scrub_trace_text(msg.content, secret_tuple)
            if not cleaned_text:
                continue
            msgs.append(
                TraceMessage(
                    role=msg.role,
                    content=cleaned_text[:_MAX_MESSAGE_CHARS],
                    timestamp=_as_utc(msg.timestamp) if msg.timestamp else None,
                )
            )
        if not msgs:
            continue
        seen_ids.add(conv.trace_id)
        clean.append(
            replace(
                conv,
                messages=msgs,
                started_at=_as_utc(conv.started_at) if conv.started_at else None,
                ended_at=_as_utc(conv.ended_at) if conv.ended_at else None,
            )
        )
    epoch_min = datetime.min.replace(tzinfo=UTC)
    clean.sort(key=lambda c: (c.started_at or epoch_min, c.trace_id))
    return clean


def _fetch_conversations(plugin: Any, query: TraceQuery) -> list[TraceConversation]:
    fetch_fn = getattr(plugin, "fetch_traces", None)
    if not callable(fetch_fn):
        fetch_fn = getattr(plugin, "fetch_conversations", None)
    if not callable(fetch_fn):
        raise EvolutionConfigError(
            f"对话追踪源插件 {getattr(plugin, 'id', 'unknown')} 缺少 fetch_traces 方法"
        )
    return list(fetch_fn(query) or ())


def _processed_trace_ids(
    project_id: str, plugin_id: str, candidate_ids: set[str]
) -> set[str]:
    """Look up completed batches for this source, including overlap and same-time ties."""
    if not candidate_ids:
        return set()
    processed: set[str] = set()
    with sessions()() as db:
        summaries = db.scalars(
            select(EvolutionRun.signal_summary)
            .where(
                EvolutionRun.project_id == project_id,
                EvolutionRun.signal_summary.contains('"processed_trace_ids"'),
            )
            .execution_options(yield_per=100)
        )
        for raw_summary in summaries:
            summary = _loads_json(raw_summary, {})
            if (
                not isinstance(summary, dict)
                or summary.get("trace_source_plugin") != plugin_id
            ):
                continue
            ids = summary.get("processed_trace_ids")
            if isinstance(ids, list):
                processed.update(
                    trace_id
                    for trace_id in ids
                    if isinstance(trace_id, str) and trace_id in candidate_ids
                )
            if processed == candidate_ids:
                break
    return processed


def _load_catalog_backlog(project_id: str, plugin_id: str) -> dict[str, Any]:
    """Read the latest durable retry snapshot for this project and trace source."""
    with sessions()() as db:
        summaries = db.scalars(
            select(EvolutionRun.signal_summary)
            .where(
                EvolutionRun.project_id == project_id,
                EvolutionRun.signal_summary.contains('"catalog_backlog"'),
            )
            .order_by(EvolutionRun.created_at.desc(), EvolutionRun.id.desc())
            .execution_options(yield_per=100)
        )
        for raw in summaries:
            summary = json.loads(raw)
            if (
                summary.get("trace_source_plugin") == plugin_id
                and "catalog_backlog" in summary
            ):
                return dict(summary["catalog_backlog"])
    return {}


def _compute_next_watermark(
    *,
    prev_watermark: datetime | None,
    window_since: datetime | None,
    covered_until: datetime | None,
) -> datetime | None:
    if covered_until is None:
        return None
    candidate = _as_utc(covered_until)
    if prev_watermark is None:
        return candidate
    if window_since is not None and _as_utc(window_since) > prev_watermark:
        # A manual future window leaves a gap before its start.
        return None
    return candidate if candidate > prev_watermark else None


def _empty_run_outcome(
    scan: TraceBatch, conversations_after_filter: int, *, has_stats: bool
) -> tuple[str, str]:
    if not has_stats:
        return "no_conversations", "未返回可用对话，来源未提供统计"
    if not scan.complete:
        return "scan_incomplete", "追踪扫描未完成，暂无法确认窗口内是否有可用对话。"
    if scan.trace_total == 0:
        return "no_traces", "时间窗内没有对话追踪记录。"
    if conversations_after_filter:
        return "no_new_traces", "时间窗内的可用对话已分析。"
    if scan.no_content_count:
        return (
            "no_content",
            "追踪记录没有可用对话内容，可检查 langfuse_capture_content 设置。",
        )
    return "no_conversations", "时间窗内未返回符合条件的可用对话。"


def _no_proposals_summary(generated: int, duplicates: int, rejected: int) -> str:
    if not generated:
        return "大模型未返回提案。"
    if duplicates == generated:
        return "模型返回的提案全部重复。"
    if rejected == generated:
        return "模型返回的提案全部未通过 L1 校验。"
    return "模型返回的提案均因重复或 L1 校验未通过而跳过。"


def _build_batch_inputs(
    batch: Sequence[TraceConversation],
    *,
    window_since: datetime | None,
    window_until: datetime,
) -> tuple[str, dict[str, Any], list[dict[str, str]], list[str], list[dict[str, Any]]]:
    trace_ids: list[str] = []
    session_ids: list[str] = []
    seen_sessions: set[str] = set()
    sql_blocks: list[dict[str, str]] = []
    seen_sql: set[str] = set()
    convo_lines: list[str] = []
    message_summary: list[dict[str, Any]] = []

    for conv in batch:
        trace_ids.append(conv.trace_id)
        if conv.session_id and conv.session_id not in seen_sessions:
            seen_sessions.add(conv.session_id)
            session_ids.append(conv.session_id)
        convo_lines.append(
            f"### Trace {conv.trace_id} ({_iso_utc(conv.started_at) or 'unknown'})"
        )
        excerpts: list[dict[str, str]] = []
        for msg in conv.messages:
            convo_lines.append(f"[{msg.role}]: {msg.content}")
            if len(excerpts) < _MAX_SUMMARY_MESSAGES:
                excerpts.append(
                    {
                        "role": msg.role,
                        "content": msg.content[:_MAX_SUMMARY_EXCERPT_CHARS],
                    }
                )
            for sql_match in _SQL_FENCE_RE.findall(msg.content):
                cleaned_sql = sql_match.strip()
                if cleaned_sql and cleaned_sql not in seen_sql and len(sql_blocks) < 10:
                    seen_sql.add(cleaned_sql)
                    sql_blocks.append({"sql": cleaned_sql, "dialect": "doris"})
        message_summary.append(
            {
                "trace_id": conv.trace_id,
                "started_at": _iso_utc(conv.started_at),
                "messages": excerpts,
            }
        )

    description = (
        f"基于 {len(batch)} 条线上人机对话追踪记录（时间窗 {_iso_utc(window_since) or '起始'} ~ "
        f"{_iso_utc(window_until)}），归纳高频业务指标口径、用户隐性纠偏与缺失表/字段说明。"
        "从对话归纳用户说法对应的业务概念、同义词与字段映射，据此提出新增概念或更新已有概念的映射：\n\n"
        + "\n".join(convo_lines)
    )
    raw_evidence = {
        "trace_ids": trace_ids,
        "session_ids": session_ids,
        "window_since": _iso_utc(window_since),
        "window_until": _iso_utc(window_until),
        "conversation_count": len(batch),
        "message_summary": message_summary,
    }
    return description, raw_evidence, sql_blocks, trace_ids, message_summary


def _persist_evolution_proposal(
    *,
    project_id: str,
    run_id: str,
    plugin_id: str,
    actor: Requester,
    candidate: knowledge_synthesizer.SynthesizedProposal,
    batch_trace_ids: Sequence[str],
    batch_session_ids: Sequence[str],
    window_since: datetime | None,
    window_until: datetime,
    conversation_count: int,
    message_summary: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    trigger_evidence = {
        "evolution_run_id": run_id,
        "trace_source_plugin": plugin_id,
        "trace_ids": list(batch_trace_ids),
        "session_ids": list(batch_session_ids),
        "window_since": _iso_utc(window_since),
        "window_until": _iso_utc(window_until),
        "conversation_count": conversation_count,
        "message_summary": list(message_summary),
        "llm_rationale": candidate.reason,
    }
    extra_gate = {
        "routing": candidate.gate_report.get("routing"),
        "checks": [
            c
            for c in (candidate.gate_report.get("checks") or [])
            if isinstance(c, Mapping) and c.get("name") == "anti_duplication"
        ],
        "provenance": {
            "evolution_run_id": run_id,
            "trace_ids": list(batch_trace_ids),
        },
    }
    eval_candidate = (
        {"reference_sql": candidate.reference_sql} if candidate.reference_sql else None
    )

    def _submit(target_value: str) -> dict[str, Any]:
        with bind_mcp_context(actor), corrections.trusted_evolution_source():
            return corrections.propose_in_project(
                project_id,
                target=target_value,
                patch=candidate.patch,
                reason=candidate.reason,
                source="evolution",
                target_kind=candidate.target_kind,
                structured_patch=candidate.structured_patch,
                eval_candidate=eval_candidate,
                extra_gate_report=extra_gate,
                evidence=trigger_evidence,
            )

    try:
        return _submit(candidate.target)
    except ValueError as exc:
        if (
            candidate.target_kind == "document"
            and candidate.resolved_path
            and "Document target must live under" in str(exc)
        ):
            fallback_target = f"document:{candidate.resolved_path}"
            if fallback_target != candidate.target:
                return _submit(fallback_target)
        raise


def _mark_run_failed(
    run_id: str,
    *,
    stop_reason: str,
    error: str,
    extra_summary: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    finished = datetime.now(UTC)
    with sessions().begin() as db:
        run = db.get(EvolutionRun, run_id)
        if run is None:
            raise LookupError(f"Evolution run {run_id} not found")
        summary_data = _loads_json(run.signal_summary, {})
        if not isinstance(summary_data, dict):
            summary_data = {}
        if extra_summary:
            summary_data.update(extra_summary)
            proposal_ids = extra_summary.get("proposal_ids")
            if proposal_ids:
                run.proposal_id = proposal_ids[0]
        summary_data.setdefault("summary", error)
        run.status = "failed"
        run.stop_reason = stop_reason
        run.error = error
        run.signal_summary = json.dumps(summary_data, ensure_ascii=False)
        run.finished_at = finished
        db.flush()
        return serialize_run(run)


def create_evolution_run(
    project_id: str,
    *,
    trigger_type: str = "manual",
    created_by: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    max_traces: int | None = None,
    provider_id: str | None = None,
    model: str | None = None,
    claim_scheduled_at: datetime | None = None,
) -> dict[str, Any]:
    """Atomically reserve one running evolution slot for ``project_id``."""
    now = datetime.now(UTC)
    cfg = project_context.evolution_config(project_id)
    eff_max_traces = (
        max(1, min(2000, int(max_traces)))
        if max_traces is not None
        else int(cfg["max_traces_per_run"])
    )
    init_summary: dict[str, Any] = {
        "explicit_since": _iso_utc(since),
        "explicit_until": _iso_utc(until),
        "max_traces": eff_max_traces,
        "provider_id": provider_id.strip()
        if isinstance(provider_id, str) and provider_id.strip()
        else None,
        "model": model.strip() if isinstance(model, str) and model.strip() else None,
        "traces_fetched": 0,
        "proposals_created": 0,
        "proposal_ids": [],
        "window_since": _iso_utc(since),
        "window_until": _iso_utc(until),
        "summary": "",
    }

    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        if project_context.project_is_frozen(project_id):
            raise EvolutionFrozenError(project_context.ARCHIVED_DETAIL)
        active = (
            db.query(EvolutionRun)
            .filter(
                EvolutionRun.project_id == project_id,
                EvolutionRun.status == "running",
            )
            .first()
        )
        if active is not None:
            raise EvolutionConflictError("该项目已有正在进行的演化运行")
        if claim_scheduled_at is not None:
            claim_utc = _as_utc(claim_scheduled_at)
            evo_cfg = db.get(ProjectEvolutionConfig, project_id)
            if evo_cfg is None or not scheduler.is_instance_due(evo_cfg, claim_utc):
                raise EvolutionConflictError(
                    "该项目本轮定时演化已触发或不再满足调度条件"
                )
            evo_cfg.last_triggered_at = claim_utc
            evo_cfg.updated_at = now
        effective_created_by = (
            EVOLUTION_SCHEDULER_ID
            if trigger_type in _SCHEDULED_TRIGGERS
            else created_by
        )
        run = EvolutionRun(
            id=uuid.uuid4().hex,
            project_id=project_id,
            trigger_type=trigger_type,
            status="running",
            signal_summary=json.dumps(init_summary, ensure_ascii=False),
            created_by=effective_created_by,
            started_at=now,
            created_at=now,
        )
        db.add(run)
        try:
            db.flush()
        except IntegrityError as exc:
            raise EvolutionConflictError("该项目已有正在进行的演化运行") from exc
        return serialize_run(run)


def execute_evolution_run(
    run_id: str,
    *,
    trace_source: Any | None = None,
    llm_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    now: datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """Execute one TraceSource-based knowledge evolution run."""
    with sessions()() as db:
        run_row = db.get(EvolutionRun, run_id)
        if run_row is None:
            raise LookupError(f"Evolution run {run_id} not found")
        if run_row.status != "running":
            return serialize_run(run_row)
        project_id = run_row.project_id
        trigger_type = run_row.trigger_type
        created_by = run_row.created_by
        init_summary: dict[str, Any] = _loads_json(run_row.signal_summary, {})
        if not isinstance(init_summary, dict):
            init_summary = {}
        evo_cfg = db.get(ProjectEvolutionConfig, project_id)
        prev_watermark = (
            _as_utc(evo_cfg.last_trace_timestamp)
            if evo_cfg is not None and evo_cfg.last_trace_timestamp is not None
            else None
        )
        cfg_dict = project_context.evolution_config(project_id, db)

    explicit_since = _parse_utc(init_summary.get("explicit_since"))
    explicit_until = _parse_utc(init_summary.get("explicit_until"))
    run_now = _as_utc(now) if now is not None else datetime.now(UTC)
    window_since = explicit_since if explicit_since is not None else prev_watermark
    window_until = explicit_until if explicit_until is not None else run_now
    effective_limit = int(
        init_summary.get("max_traces") or cfg_dict["max_traces_per_run"]
    )
    provider_override = init_summary.get("provider_id")
    model_override = init_summary.get("model")

    secrets: dict[str, str] = {}
    plugin_id: str | None = None
    summary_payload: dict[str, Any] = {}
    proposal_ids: list[str] = []
    processed_ids: list[str] = []
    proposals_generated = 0
    duplicates_skipped = 0
    l1_rejected = 0
    catalog_retried = 0
    catalog_deferred = 0
    catalog_backlog: dict[str, Any] | None = None
    initial_backlog: dict[str, Any] = {}
    candidate_counts_known = False

    def proposal_progress(*, known: bool) -> dict[str, Any]:
        progress: dict[str, Any] = {
            "proposals_generated": proposals_generated if known else None,
            "proposals_created": len(proposal_ids),
            "proposals_unprocessed": (
                proposals_generated
                + catalog_retried
                - len(proposal_ids)
                - duplicates_skipped
                - l1_rejected
                - catalog_deferred
                if known
                else None
            ),
            "duplicates_skipped": duplicates_skipped if known else None,
            "l1_rejected": l1_rejected if known else None,
            "proposal_ids": proposal_ids,
        }
        if catalog_backlog is not None:
            progress.update(
                catalog_pending_batches=len(catalog_backlog),
                catalog_deferred=catalog_deferred,
                catalog_retried=catalog_retried,
            )
            if catalog_backlog != initial_backlog:
                progress["catalog_backlog"] = catalog_backlog
        if processed_ids:
            progress["processed_trace_ids"] = processed_ids
        return progress

    system_principal = (
        SystemPrincipal(
            id=EVOLUTION_SCHEDULER_ID,
            task="scheduled_evolution",
            project_id=project_id,
        )
        if trigger_type in _SCHEDULED_TRIGGERS
        else None
    )

    def _authorize_stage() -> Requester:
        with sessions()() as db:
            if system_principal is not None:
                return authorize_scheduled_principal(
                    db,
                    system_principal,
                    project_id=project_id,
                    task="scheduled_evolution",
                )
            return authorize_background_initiator(
                db,
                user_id=created_by,
                permission="evolution.manage",
                project_id=project_id,
            )

    try:
        actor = _authorize_stage()
        if trace_source is not None:
            plugin = trace_source
            plugin_id = str(getattr(trace_source, "id", "custom"))
            params: dict[str, Any] = {}
            secrets = {}
        else:
            plugin, plugin_id, params, secrets = resolve_trace_source(project_id)

        fetch_with_stats = getattr(plugin, "fetch_traces_with_stats", None)
        initial_backlog = _load_catalog_backlog(project_id, plugin_id)
        catalog_backlog = initial_backlog.copy()
        has_stats = callable(fetch_with_stats)
        if has_stats and explicit_since is None and prev_watermark is not None:
            window_since = prev_watermark - min(
                _TRACE_OVERLAP, prev_watermark - datetime.min.replace(tzinfo=UTC)
            )
        query = TraceQuery(
            project_id=project_id,
            parameters=params,
            secrets=secrets,
            since=window_since,
            until=window_until,
            limit=effective_limit,
        )
        scan = (
            fetch_with_stats(query)
            if callable(fetch_with_stats)
            else TraceBatch(_fetch_conversations(plugin, query), complete=False)
        )
        conversations = _filter_and_scrub_conversations(
            scan.conversations, project_id=project_id, secrets=secrets
        )
        conversations_after_filter = len(conversations)
        covered_until = window_until if scan.complete else scan.covered_until
        if covered_until is not None:
            covered_until = min(window_until, _as_utc(covered_until))
            if window_since is not None and covered_until < window_since:
                covered_until = None
        # Pending candidates have their own durable evidence. Overlap scans can
        # still return those traces, including through legacy trace sources.
        deferred_ids = {
            trace_id
            for entry in catalog_backlog.values()
            for trace_id in entry["evidence"]["batch_trace_ids"]
        }
        if explicit_since is None:
            conversations = [
                conv for conv in conversations if conv.trace_id not in deferred_ids
            ]

        if has_stats:
            processed = _processed_trace_ids(
                project_id, plugin_id, {conv.trace_id for conv in conversations}
            )
            conversations = [
                conv for conv in conversations if conv.trace_id not in processed
            ]
            if len(conversations) > effective_limit:
                conversations = conversations[:effective_limit]
                last_started = conversations[-1].started_at
                # Leave equal timestamps in the next window. IDs already processed
                # at the boundary are discarded before applying the next run's cap.
                covered_until = (
                    min(covered_until, last_started)
                    if covered_until is not None and last_started is not None
                    else None
                )

        traces_fetched = len(conversations)
        summary_payload = {
            **init_summary,
            "trace_source_plugin": plugin_id,
            "trace_total": scan.trace_total,
            "no_content_count": scan.no_content_count,
            "conversations_after_filter": conversations_after_filter,
            "traces_fetched": traces_fetched,
            "window_since": _iso_utc(window_since),
            "window_until": _iso_utc(window_until),
        }

        chunk_size = max(1, int(batch_size))

        tables = None
        endpoint_refs: set[str] = set()
        schema_error: Exception | None = None
        retries = [(key, None) for key in catalog_backlog]
        new_batches = ((None, start) for start in range(0, traces_fetched, chunk_size))
        for retry_key, start in chain(retries, new_batches):
            _authorize_stage()
            if retry_key is not None:
                entry = catalog_backlog[retry_key]
                batch_key = retry_key
                evidence = entry["evidence"]
                synthesized = [
                    knowledge_synthesizer.SynthesizedProposal(**item)
                    for item in entry["candidates"]
                ]
                catalog_retried += len(synthesized)
            else:
                assert start is not None
                batch = conversations[start : start + chunk_size]
                description, raw_evidence, sql_blocks, trace_ids, message_summary = (
                    _build_batch_inputs(
                        batch,
                        window_since=window_since,
                        window_until=window_until,
                    )
                )
                evidence = {
                    "batch_trace_ids": trace_ids,
                    "batch_session_ids": raw_evidence["session_ids"],
                    "window_since": _iso_utc(window_since),
                    "window_until": _iso_utc(window_until),
                    "conversation_count": len(batch),
                    "message_summary": message_summary,
                }
                batch_key = json.dumps(sorted(trace_ids))
                try:
                    synthesized = knowledge_synthesizer.synthesize_proposals(
                        project_id=project_id,
                        source_type="evolution",
                        description=description,
                        raw_evidence=raw_evidence,
                        sql_blocks=sql_blocks,
                        provider_id=provider_override,
                        model=model_override,
                        allow_multi=True,
                        skip_duplicates=False,
                        llm_fn=llm_fn,
                    )
                except knowledge_synthesizer.LLMUnavailableError as exc:
                    if exc.message == _EMPTY_PROPOSALS_MSG:
                        synthesized = []
                    else:
                        error = _scrub_error(exc.message, secrets)
                        return _mark_run_failed(
                            run_id,
                            stop_reason="no_proposals"
                            if not proposal_ids
                            else "llm_unavailable",
                            error=error,
                            extra_summary={
                                **summary_payload,
                                **proposal_progress(known=candidate_counts_known),
                                "summary": "模型不可用，演化未完成。",
                            },
                        )

                proposals_generated += len(synthesized)
            candidate_counts_known = True
            deferred = []
            for cand in synthesized:
                if cand.is_duplicate:
                    duplicates_skipped += 1
                    continue
                if not cand.gate_report.get("passed", False):
                    l1_rejected += 1
                    continue
                concepts = (cand.structured_patch or {}).get("concepts", {})
                mapping_refs = {
                    bounded_ref(mapping["ref"])
                    for concept in concepts.values()
                    for mapping in concept.get("maps_to", ())
                }
                if mapping_refs:
                    if tables is None:
                        # The model sees a shortlist, which can hide catalog ambiguity.
                        try:
                            tables = knowledge.describe(
                                summary=False, project_id=project_id
                            )
                            endpoint_refs = {
                                endpoint["ref"]
                                for table in tables
                                for endpoint in (table, *(table.get("fields") or ()))
                            }
                        except (
                            KeyError,
                            OSError,
                            ProcessingError,
                            RuntimeError,
                            ValueError,
                        ) as exc:
                            # Documents and unmapped concepts can continue without the catalog.
                            schema_error = exc
                            tables = []
                    if schema_error is not None:
                        deferred.append(
                            asdict(replace(cand, new_keys=None, evidence={}))
                        )
                        continue
                    # The graph attaches mappings using the stored ref verbatim.
                    if _concept_mapping_gate_errors(cand, tables) or not (
                        mapping_refs <= endpoint_refs
                    ):
                        l1_rejected += 1
                        continue
                try:
                    actor = _authorize_stage()
                    created = _persist_evolution_proposal(
                        project_id=project_id,
                        run_id=run_id,
                        plugin_id=plugin_id,
                        actor=actor,
                        candidate=cand,
                        batch_trace_ids=evidence["batch_trace_ids"],
                        batch_session_ids=evidence["batch_session_ids"],
                        window_since=_parse_utc(evidence["window_since"]),
                        window_until=datetime.fromisoformat(evidence["window_until"]),
                        conversation_count=evidence["conversation_count"],
                        message_summary=evidence["message_summary"],
                    )
                    if created.get("already_enqueued"):
                        duplicates_skipped += 1
                    else:
                        proposal_ids.append(str(created["id"]))
                except GateValidationError:
                    l1_rejected += 1
                except ValueError as exc:
                    if "does not change" in str(exc):
                        duplicates_skipped += 1
                    else:
                        raise

            if deferred:
                catalog_backlog[batch_key] = {
                    "evidence": evidence,
                    "candidates": deferred,
                }
                # Count deferrals when the batch contributes to the saved backlog.
                catalog_deferred += len(deferred)
            elif retry_key is not None:
                del catalog_backlog[retry_key]
            if has_stats and retry_key is None:
                processed_ids.extend(evidence["batch_trace_ids"])

        next_wm = _compute_next_watermark(
            prev_watermark=prev_watermark,
            window_since=window_since,
            covered_until=covered_until,
        )
        if catalog_backlog:
            stop_reason = "catalog_retry_pending"
            summary_msg = (
                f"目录读取失败，{len(catalog_backlog)} 个批次保留待重试候选。"
                f"本轮重试 {catalog_retried} 条，暂缓 {catalog_deferred} 条，"
                f"新入队 {len(proposal_ids)} 条。下次运行重新校验目录。"
            )
        elif not traces_fetched and not catalog_retried:
            stop_reason, summary_msg = _empty_run_outcome(
                scan, conversations_after_filter, has_stats=has_stats
            )
        elif not proposal_ids:
            stop_reason = "no_proposals"
            summary_msg = _no_proposals_summary(
                proposals_generated + catalog_retried, duplicates_skipped, l1_rejected
            )
        else:
            stop_reason = "completed"
            summary_msg = (
                f"已分析 {traces_fetched} 条对话追踪记录，"
                f"生成 {len(proposal_ids)} 条待审批纠错提案。"
            )
        if catalog_retried and not catalog_backlog:
            summary_msg += f"已重新校验 {catalog_retried} 条暂缓候选。"
        if has_stats and not scan.complete and stop_reason != "scan_incomplete":
            summary_msg += "追踪扫描未完成，仅处理已覆盖的连续时间窗。"

        finished = datetime.now(UTC)
        progress = proposal_progress(known=True)
        assert progress["proposals_unprocessed"] == 0
        summary_payload.update(
            progress,
            summary=summary_msg,
            watermark_after=_iso_utc(next_wm or prev_watermark),
        )
        with sessions().begin() as db:
            if system_principal is not None:
                authorize_scheduled_principal(
                    db,
                    system_principal,
                    project_id=project_id,
                    task="scheduled_evolution",
                )
            else:
                authorize_background_initiator(
                    db,
                    user_id=created_by,
                    permission="evolution.manage",
                    project_id=project_id,
                )
            run = db.get(EvolutionRun, run_id)
            if run is None:
                raise LookupError(f"Evolution run {run_id} not found")
            run.status = (
                "incomplete"
                if catalog_backlog or (has_stats and not scan.complete)
                else "succeeded"
            )
            run.stop_reason = stop_reason
            run.error = _scrub_error(schema_error, secrets) if schema_error else None
            run.proposal_id = proposal_ids[0] if proposal_ids else None
            run.signal_summary = json.dumps(summary_payload, ensure_ascii=False)
            run.finished_at = finished
            if next_wm is not None:
                cfg_row = db.get(ProjectEvolutionConfig, project_id)
                if cfg_row is None:
                    db.add(
                        ProjectEvolutionConfig(
                            project_id=project_id,
                            enabled=False,
                            last_trace_timestamp=next_wm,
                            created_at=finished,
                            updated_at=finished,
                        )
                    )
                else:
                    cfg_row.last_trace_timestamp = next_wm
                    cfg_row.updated_at = finished
            db.flush()
            return serialize_run(run)

    except BackgroundAuthorizationError as exc:
        err_text = _scrub_error(exc.reason, secrets)
        return _mark_run_failed(
            run_id,
            stop_reason=exc.code,
            error=err_text,
            extra_summary={
                **summary_payload,
                **proposal_progress(known=candidate_counts_known),
                "trace_source_plugin": plugin_id,
                "window_since": _iso_utc(window_since),
                "window_until": _iso_utc(window_until),
                "blocked_reason": exc.code,
                "summary": err_text,
            },
        )
    except EvolutionConfigError as exc:
        return _mark_run_failed(
            run_id,
            stop_reason="config_error",
            error=_scrub_error(exc, secrets),
            extra_summary={
                **summary_payload,
                **proposal_progress(known=candidate_counts_known),
                "trace_source_plugin": plugin_id,
                "window_since": _iso_utc(window_since),
                "window_until": _iso_utc(window_until),
            },
        )
    except Exception as exc:  # noqa: BLE001 - persist scrubbed run failure instead of leaving run stuck running
        logger.warning(
            "Evolution run %s failed: %s",
            run_id,
            type(exc).__name__,
        )
        return _mark_run_failed(
            run_id,
            stop_reason="error",
            error=_scrub_error(exc, secrets),
            extra_summary={
                **summary_payload,
                **proposal_progress(known=candidate_counts_known),
                "trace_source_plugin": plugin_id,
                "window_since": _iso_utc(window_since),
                "window_until": _iso_utc(window_until),
            },
        )


def run_evolution(
    project_id: str = project_context.DEFAULT_PROJECT_ID,
    *,
    trigger_type: str = "manual",
    created_by: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    max_traces: int | None = None,
    provider_id: str | None = None,
    model: str | None = None,
    trace_source: Any | None = None,
    llm_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    now: datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """Synchronously reserve and execute one full evolution run."""
    created = create_evolution_run(
        project_id,
        trigger_type=trigger_type,
        created_by=created_by,
        since=since,
        until=until,
        max_traces=max_traces,
        provider_id=provider_id,
        model=model,
    )
    return execute_evolution_run(
        created["id"],
        trace_source=trace_source,
        llm_fn=llm_fn,
        now=now,
        batch_size=batch_size,
    )
