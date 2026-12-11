"""REST endpoints for project-level query-history and data-probing discovery config (#303)."""

from __future__ import annotations

import json
import math
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text

from . import (
    discovery_context,
    discovery_doc_source,
    discovery_executor,
    discovery_runner,
    project_context,
)
from .api_time import UtcDatetime
from .auth import Requester, current_requester
from .db import (
    DOCUMENT_MIGRATION_SOURCE,
    DiscoveryCandidate,
    DiscoveryRun,
    Project,
    Provider,
    sessions,
)
from .discovery_executor import DiscoveryStageCount
from .discovery_filters import DiscoveryFilterConfigError, ExcludeSources, ExtraFilters
from .discovery_scheduler import discovery_scheduler
from .project_api import (
    actor_name,
    project_permission_path_scope,
    project_permission_query_scope,
)
from .storage_errors import StorageUnavailable

_discovery_path_scope = project_permission_path_scope(
    "discovery.manage", allow_frozen=True
)
_discovery_query_write_scope = project_permission_query_scope(
    "discovery.manage", allow_frozen=False
)
_discovery_query_read_scope = project_permission_query_scope(
    "discovery.manage", allow_frozen=True
)
from .project_audit import record_project_audit
from .project_context import (
    ARCHIVED_DETAIL,
    DEFAULT_DOC_SOURCE_MAX_CHARS,
    DEFAULT_DOC_SOURCE_MAX_CHUNKS,
    DISCOVERY_CALLER_COLUMN_KEY,
    DISCOVERY_DATABASE_COLUMN_KEY,
    DISCOVERY_DIALECT_COLUMN_KEY,
    DISCOVERY_DOC_SOURCE_CATEGORIES_KEY,
    DISCOVERY_DOC_SOURCE_ENABLED_KEY,
    DISCOVERY_DOC_SOURCE_MAX_CHARS_KEY,
    DISCOVERY_DOC_SOURCE_MAX_CHUNKS_KEY,
    DISCOVERY_EXCLUDE_SOURCES_KEY,
    DISCOVERY_EXTRA_FILTERS_KEY,
    DISCOVERY_FETCH_TIMEOUT_SECONDS_KEY,
    DISCOVERY_LOOKBACK_DAYS_KEY,
    DISCOVERY_MAX_FK_CANDIDATES_KEY,
    DISCOVERY_MAX_QUERIES_KEY,
    DISCOVERY_MIN_FREQUENCY_KEY,
    DISCOVERY_MIN_INCLUSION_RATIO_KEY,
    DISCOVERY_MODEL_KEY,
    DISCOVERY_PROBE_CONCURRENCY_KEY,
    DISCOVERY_PROBE_TIMEOUT_SECONDS_KEY,
    DISCOVERY_PROVIDER_ID_KEY,
    DISCOVERY_SAMPLE_LIMIT_KEY,
    DISCOVERY_SOURCE_TABLE_KEY,
    DISCOVERY_SQL_COLUMN_KEY,
    DISCOVERY_STATUS_COLUMN_KEY,
    DISCOVERY_SUCCESS_STATUSES_KEY,
    DISCOVERY_TIME_COLUMN_KEY,
    DTB_AUDIT_DISCOVERY_PRESET,
    FROZEN_STATUSES,
    MAX_DOC_SOURCE_CHARS,
    MAX_DOC_SOURCE_CHUNKS,
    ProjectContext,
    is_valid_sql_identifier,
    is_valid_status_literal,
    is_valid_table_identifier,
)
from .scheduler import normalize_schedule_cron, validate_timezone

router = APIRouter()

DiscoveryPreset = Literal[
    "doris_audit_log", "dtb_tracking_table", "dtb_execute_query_audit"
]
DOCUMENT_DISCOVERY_DETAIL = "文档型项目不支持知识发现配置"

_TEMPLATE_FIELD_KEYS: tuple[tuple[str, str], ...] = (
    ("source_table", DISCOVERY_SOURCE_TABLE_KEY),
    ("sql_column", DISCOVERY_SQL_COLUMN_KEY),
    ("status_column", DISCOVERY_STATUS_COLUMN_KEY),
    ("time_column", DISCOVERY_TIME_COLUMN_KEY),
    ("database_column", DISCOVERY_DATABASE_COLUMN_KEY),
    ("caller_column", DISCOVERY_CALLER_COLUMN_KEY),
    ("dialect_column", DISCOVERY_DIALECT_COLUMN_KEY),
    ("success_statuses", DISCOVERY_SUCCESS_STATUSES_KEY),
    ("extra_filters", DISCOVERY_EXTRA_FILTERS_KEY),
    ("exclude_sources", DISCOVERY_EXCLUDE_SOURCES_KEY),
)


class DiscoveryPresetTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preset: DiscoveryPreset
    source_table: str
    sql_column: str
    status_column: str
    time_column: str
    database_column: str | None = None
    caller_column: str | None = None
    dialect_column: str | None = None
    success_statuses: list[str]
    extra_filters: ExtraFilters
    exclude_sources: ExcludeSources


class DiscoveryConfigView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preset: DiscoveryPreset
    source_table: str
    sql_column: str
    status_column: str
    time_column: str
    database_column: str | None = None
    caller_column: str | None = None
    dialect_column: str | None = None
    success_statuses: list[str]
    extra_filters: ExtraFilters
    exclude_sources: ExcludeSources
    lookback_days: int
    max_queries: int
    min_frequency: int
    max_fk_candidates: int
    sample_limit: int
    min_inclusion_ratio: float
    fetch_timeout_seconds: int
    probe_timeout_seconds: int
    probe_concurrency: int
    provider_id: str | None = None
    model: str | None = None
    schedule_cron: str | None = None
    timezone: str = "Asia/Shanghai"
    schedule_enabled: bool = False
    doc_source_enabled: bool = False
    doc_source_categories: list[str] = Field(default_factory=lambda: ["*"])
    doc_source_max_chunks: int = DEFAULT_DOC_SOURCE_MAX_CHUNKS
    doc_source_max_chars: int = DEFAULT_DOC_SOURCE_MAX_CHARS
    presets: dict[str, DiscoveryPresetTemplate] = Field(default_factory=dict)


class DiscoveryConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preset: DiscoveryPreset | None = None
    source_table: str | None = None
    sql_column: str | None = None
    status_column: str | None = None
    time_column: str | None = None
    database_column: str | None = None
    caller_column: str | None = None
    dialect_column: str | None = None
    success_statuses: list[str] | None = None
    extra_filters: ExtraFilters = Field(default_factory=list)
    exclude_sources: ExcludeSources = Field(default_factory=list)
    lookback_days: int | None = Field(default=None, ge=1, le=90)
    max_queries: int | None = Field(default=None, ge=50, le=20000)
    min_frequency: int | None = Field(default=None, ge=1, le=500)
    max_fk_candidates: int | None = Field(default=None, ge=0, le=50)
    sample_limit: int | None = Field(default=None, ge=100, le=5000)
    min_inclusion_ratio: float | None = Field(default=None, ge=0.5, le=1.0)
    fetch_timeout_seconds: int | None = Field(default=None, ge=5, le=300)
    probe_timeout_seconds: int | None = Field(default=None, ge=5, le=120)
    probe_concurrency: int | None = Field(default=None, ge=1, le=2)
    provider_id: str | None = None
    model: str | None = None
    schedule_cron: str | None = None
    timezone: str = "Asia/Shanghai"
    schedule_enabled: bool = False
    doc_source_enabled: bool | None = Field(default=None, strict=True)
    doc_source_categories: list[str] | None = None
    doc_source_max_chunks: int | None = Field(
        default=None, ge=1, le=MAX_DOC_SOURCE_CHUNKS, strict=True
    )
    doc_source_max_chars: int | None = Field(
        default=None, ge=1, le=MAX_DOC_SOURCE_CHARS, strict=True
    )

    @field_validator("schedule_cron")
    @classmethod
    def _validate_schedule_cron(cls, value: str | None) -> str | None:
        if value is not None and len(value.split()) != 5:
            raise ValueError("定时发现仅支持 5 段 Cron 表达式")
        return normalize_schedule_cron(value)

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        return validate_timezone(value)

    @field_validator(
        "lookback_days",
        "max_queries",
        "min_frequency",
        "max_fk_candidates",
        "sample_limit",
        "fetch_timeout_seconds",
        "probe_timeout_seconds",
        "probe_concurrency",
        mode="before",
    )
    @classmethod
    def _reject_bool_for_int(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("整数参数不接受布尔值")  # noqa: TRY004 - Pydantic requires ValueError for 422
        return value

    @field_validator("min_inclusion_ratio", mode="before")
    @classmethod
    def _validate_ratio_finite(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("包含度阈值不接受布尔值")  # noqa: TRY004 - Pydantic requires ValueError for 422
        if isinstance(value, (int, float)) and not math.isfinite(float(value)):
            raise ValueError("包含度阈值必须为有限数值")
        return value

    @field_validator("source_table")
    @classmethod
    def _validate_source_table(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_valid_table_identifier(value):
            raise ValueError("source_table 必须为合法的一段、两段或三段 SQL 表标识符")
        return value

    @field_validator("sql_column", "status_column", "time_column")
    @classmethod
    def _validate_required_column(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_valid_sql_identifier(value):
            raise ValueError("列名必须为合法 SQL 标识符，不得包含空格或特殊字符")
        return value

    @field_validator(
        "database_column", "caller_column", "dialect_column", mode="before"
    )
    @classmethod
    def _validate_optional_column(cls, value: Any) -> str | None:
        if value is None or value == "":
            return None
        if not isinstance(value, str) or not is_valid_sql_identifier(value):
            raise ValueError("可选列名必须为合法 SQL 标识符或为空")
        return value

    @field_validator("success_statuses")
    @classmethod
    def _validate_success_statuses(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if not value or len(value) > 20:
            raise ValueError("success_statuses 必须包含 1 到 20 个合法状态值")
        deduped: list[str] = []
        seen: set[str] = set()
        for item in value:
            if not is_valid_status_literal(item):
                raise ValueError(
                    "success_statuses 包含非法状态字面量，不得包含空格、引号或分号"
                )
            if item not in seen:
                seen.add(item)
                deduped.append(item)
        return deduped

    @field_validator("provider_id", "model", mode="before")
    @classmethod
    def _normalize_optional_str(cls, value: Any) -> Any:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


def _require_warehouse_project(scope: ProjectContext) -> None:
    if scope.project_type != "warehouse":
        raise HTTPException(status_code=422, detail=DOCUMENT_DISCOVERY_DETAIL)


def _validate_provider_model(db, provider_id: str | None, model: str | None) -> None:
    if provider_id is None:
        if model is not None:
            raise HTTPException(
                status_code=422,
                detail="model requires provider_id",
            )
        return
    prov = db.get(Provider, provider_id)
    if prov is None:
        raise HTTPException(
            status_code=422, detail=f"discovery provider not found: {provider_id}"
        )
    if model is not None:
        try:
            models = json.loads(prov.models or "[]")
        except ValueError:
            models = []
        if model not in models:
            raise HTTPException(
                status_code=422,
                detail=f"Model {model!r} is not configured on provider {prov.name}",
            )


def _read_discovery_config(project_id: str, db=None) -> dict[str, Any]:
    try:
        return project_context.discovery_config(project_id, db)
    except DiscoveryFilterConfigError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


def _build_config_view(project_id: str, db=None) -> DiscoveryConfigView:
    cfg = _read_discovery_config(project_id, db)
    if discovery_doc_source.uses_default_categories(project_id, db):
        cfg["doc_source_categories"] = ["*"]
    presets = {
        name: DiscoveryPresetTemplate(**tpl)
        for name, tpl in project_context.discovery_presets().items()
    }
    return DiscoveryConfigView(**cfg, presets=presets)


@router.get(
    "/api/v1/projects/{project_id}/discovery-config",
    response_model=DiscoveryConfigView,
)
def get_project_discovery_config(
    project_id: str,
    scope: Annotated[ProjectContext, Depends(_discovery_path_scope)],
):
    _require_warehouse_project(scope)
    return _build_config_view(scope.project_id)


@router.put(
    "/api/v1/projects/{project_id}/discovery-config",
    response_model=DiscoveryConfigView,
)
def put_project_discovery_config(
    project_id: str,
    body: DiscoveryConfigUpdate,
    scope: Annotated[ProjectContext, Depends(_discovery_path_scope)],
    requester: Annotated[Requester, Depends(current_requester)],
):
    if scope.status in FROZEN_STATUSES:
        raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)
    _require_warehouse_project(scope)

    non_nullable_fields = (
        "preset",
        "source_table",
        "sql_column",
        "status_column",
        "time_column",
        "success_statuses",
    )
    for field_name in non_nullable_fields:
        if field_name in body.model_fields_set and getattr(body, field_name) is None:
            raise HTTPException(status_code=422, detail=f"{field_name} 不能为空")

    schedule = body.model_dump(
        include={"schedule_cron", "timezone", "schedule_enabled"}, exclude_unset=True
    )
    with sessions().begin() as db:
        if schedule:
            db.execute(text("BEGIN IMMEDIATE"))
            project = db.get(Project, scope.project_id)
            if project is None:
                raise HTTPException(status_code=404, detail="Project not found")
            if project.status in FROZEN_STATUSES:
                raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)
            try:
                project_context.write_discovery_schedule(db, scope.project_id, schedule)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
        updates: list[tuple[str, str | None]] = []
        preset_changed = False
        if body.preset is not None:
            current_preset = project_context.read_saved_discovery_preset(
                db, scope.project_id
            )
            preset_changed = current_preset != body.preset
            project_context.write_discovery_preset(db, scope.project_id, body.preset)
        if preset_changed:
            for field_name, setting_key in _TEMPLATE_FIELD_KEYS:
                if field_name not in body.model_fields_set:
                    updates.append((setting_key, None))

        for field_name, setting_key in (
            ("source_table", DISCOVERY_SOURCE_TABLE_KEY),
            ("sql_column", DISCOVERY_SQL_COLUMN_KEY),
            ("status_column", DISCOVERY_STATUS_COLUMN_KEY),
            ("time_column", DISCOVERY_TIME_COLUMN_KEY),
        ):
            if field_name in body.model_fields_set:
                updates.append((setting_key, getattr(body, field_name)))

        for field_name, setting_key in (
            ("database_column", DISCOVERY_DATABASE_COLUMN_KEY),
            ("caller_column", DISCOVERY_CALLER_COLUMN_KEY),
            ("dialect_column", DISCOVERY_DIALECT_COLUMN_KEY),
        ):
            if field_name in body.model_fields_set:
                val = getattr(body, field_name)
                # Persist empty string when explicitly cleared so preset defaults do not reappear.
                updates.append((setting_key, "" if val is None else val))

        for field_name, setting_key in (
            ("success_statuses", DISCOVERY_SUCCESS_STATUSES_KEY),
            ("extra_filters", DISCOVERY_EXTRA_FILTERS_KEY),
            ("exclude_sources", DISCOVERY_EXCLUDE_SOURCES_KEY),
        ):
            if field_name in body.model_fields_set:
                updates.append(
                    (
                        setting_key,
                        json.dumps(getattr(body, field_name), ensure_ascii=False),
                    )
                )

        for field_name, setting_key in (
            ("lookback_days", DISCOVERY_LOOKBACK_DAYS_KEY),
            ("max_queries", DISCOVERY_MAX_QUERIES_KEY),
            ("min_frequency", DISCOVERY_MIN_FREQUENCY_KEY),
            ("max_fk_candidates", DISCOVERY_MAX_FK_CANDIDATES_KEY),
            ("sample_limit", DISCOVERY_SAMPLE_LIMIT_KEY),
            ("min_inclusion_ratio", DISCOVERY_MIN_INCLUSION_RATIO_KEY),
            ("fetch_timeout_seconds", DISCOVERY_FETCH_TIMEOUT_SECONDS_KEY),
            ("probe_timeout_seconds", DISCOVERY_PROBE_TIMEOUT_SECONDS_KEY),
            ("probe_concurrency", DISCOVERY_PROBE_CONCURRENCY_KEY),
        ):
            if field_name in body.model_fields_set:
                val = getattr(body, field_name)
                updates.append((setting_key, None if val is None else str(val)))

        if "provider_id" in body.model_fields_set:
            updates.append((DISCOVERY_PROVIDER_ID_KEY, body.provider_id))
        if "model" in body.model_fields_set or (
            "provider_id" in body.model_fields_set and body.provider_id is None
        ):
            updates.append((DISCOVERY_MODEL_KEY, body.model))

        for field_name, setting_key in (
            ("doc_source_enabled", DISCOVERY_DOC_SOURCE_ENABLED_KEY),
            ("doc_source_categories", DISCOVERY_DOC_SOURCE_CATEGORIES_KEY),
            ("doc_source_max_chunks", DISCOVERY_DOC_SOURCE_MAX_CHUNKS_KEY),
            ("doc_source_max_chars", DISCOVERY_DOC_SOURCE_MAX_CHARS_KEY),
        ):
            if field_name in body.model_fields_set:
                value = getattr(body, field_name)
                updates.append(
                    (
                        setting_key,
                        json.dumps(value, ensure_ascii=False)
                        if value is not None
                        else None,
                    )
                )

        for setting_key, val in updates:
            project_context.write_discovery_setting(
                db, scope.project_id, setting_key, val
            )
        db.flush()

        saved = _build_config_view(scope.project_id, db)
        _validate_provider_model(db, saved.provider_id, saved.model)
        record_project_audit(
            db,
            project_id=scope.project_id,
            actor_id=requester.id,
            actor_name=actor_name(db, requester),
            action="project.discovery_config",
            detail=saved.model_dump(mode="json", exclude={"presets"}),
        )
    if schedule:
        discovery_scheduler.wake()
    return saved


class DiscoveryHistoryCheckView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal[
        "readable", "empty", "permission_denied", "table_missing", "timeout", "failed"
    ]
    detail: str


_READABILITY_FAILURES = {
    "permission_denied": ("permission_denied", "当前身份没有读取 DTB 查询审计表的权限"),
    "table_or_catalog": ("table_missing", "DTB 查询审计表不存在"),
    "timeout": ("timeout", "DTB 查询审计表可读性检查超时"),
}
_READABILITY_HTTP_DETAILS = {
    400: "请在个人设置中配置有效的 AI Gov Dev Key",
    401: "AI Gov Dev Key 失效，请在个人设置中更新",
    422: "发现查询配置无效，请重新保存发现配置",
    503: "当前项目的查询执行器不可用，请检查执行器配置",
}
_DORIS_PRESET_HINT = "管理员可改选 Doris 审计日志预设。"


@router.post(
    "/api/v1/projects/{project_id}/discovery-config/check",
    response_model=DiscoveryHistoryCheckView,
)
async def check_project_discovery_history(
    scope: Annotated[ProjectContext, Depends(_discovery_path_scope)],
    requester: Annotated[Requester, Depends(current_requester)],
):
    if scope.status in FROZEN_STATUSES:
        raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)
    _require_warehouse_project(scope)
    try:
        config = project_context.discovery_config(scope.project_id)
        if config["preset"] != DTB_AUDIT_DISCOVERY_PRESET:
            raise HTTPException(
                status_code=422,
                detail=f"请先保存 DTB 查询审计表预设。{_DORIS_PRESET_HINT}",
            )
        has_rows = await discovery_executor.check_query_history_readable(
            owner_id=requester.id, project_id=scope.project_id, config=config
        )
    except DiscoveryFilterConfigError as exc:
        raise HTTPException(
            status_code=422, detail=f"{exc}。{_DORIS_PRESET_HINT}"
        ) from None
    except discovery_executor.DiscoveryExecutionError as exc:
        if exc.status_code in _READABILITY_HTTP_DETAILS:
            detail = _READABILITY_HTTP_DETAILS[exc.status_code]
            raise HTTPException(
                status_code=exc.status_code, detail=f"{detail}。{_DORIS_PRESET_HINT}"
            ) from None
        status, detail = _READABILITY_FAILURES.get(
            exc.category, ("failed", "DTB 查询审计表可读性检查失败")
        )
        return DiscoveryHistoryCheckView(
            status=status, detail=f"{detail}。{_DORIS_PRESET_HINT}"
        )
    if not has_rows:
        return DiscoveryHistoryCheckView(
            status="empty", detail="审计表可读，当前回看窗口无符合条件的记录"
        )
    return DiscoveryHistoryCheckView(status="readable", detail="审计表可读")


DiscoveryRunStatus = Literal["running", "completed", "partial", "failed", "incomplete"]
DiscoveryCandidateKind = Literal[
    "relationship",
    "metric",
    "filter_rule",
    "table",
    "field",
    "concept",
    "override",
    "document",
    "synthesized",
    "historical_ticket",
    "eval_draft",
]
DiscoveryCandidateDecision = Literal[
    "proposed", "skipped", "failed", "deduplicated", "rejected", "merged"
]


class DiscoveryRunTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mine_query_history: bool = True
    enable_fk_probing: bool = False
    probe_relationships: bool | None = None
    generate_eval_drafts: bool = False
    seed_eval_drafts: bool | None = None
    top_templates: int | None = Field(default=None, ge=1, le=100)
    provider_id: str | None = None
    model: str | None = None
    lookback_days: int | None = Field(default=None, ge=1, le=90)
    max_queries: int | None = Field(default=None, ge=50, le=20000)
    min_frequency: int | None = Field(default=None, ge=1, le=500)
    max_fk_candidates: int | None = Field(default=None, ge=0, le=50)
    sample_limit: int | None = Field(default=None, ge=100, le=5000)
    min_inclusion_ratio: float | None = Field(default=None, ge=0.5, le=1.0)
    fetch_timeout_seconds: int | None = Field(default=None, ge=5, le=300)
    probe_timeout_seconds: int | None = Field(default=None, ge=5, le=120)
    probe_concurrency: int | None = Field(default=None, ge=1, le=2)

    @field_validator(
        "top_templates",
        "lookback_days",
        "max_queries",
        "min_frequency",
        "max_fk_candidates",
        "sample_limit",
        "fetch_timeout_seconds",
        "probe_timeout_seconds",
        "probe_concurrency",
        mode="before",
    )
    @classmethod
    def _reject_bool_for_int(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("整数参数不接受布尔值")  # noqa: TRY004 - Pydantic requires ValueError for 422
        return value

    @field_validator("min_inclusion_ratio", mode="before")
    @classmethod
    def _validate_ratio_finite(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("包含度阈值不接受布尔值")  # noqa: TRY004 - Pydantic requires ValueError for 422
        if isinstance(value, (int, float)) and not math.isfinite(float(value)):
            raise ValueError("包含度阈值必须为有限数值")
        return value

    @field_validator("provider_id", "model", mode="before")
    @classmethod
    def _normalize_optional_str(cls, value: Any) -> Any:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


class DiscoveryCandidateView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    run_id: str
    project_id: str
    candidate_kind: DiscoveryCandidateKind
    target: str
    evidence: dict[str, Any] = Field(default_factory=dict)
    decision: DiscoveryCandidateDecision
    reason: str | None = None
    proposal_id: str | None = None
    eval_question_id: str | None = None
    created_at: UtcDatetime


class DiscoveryRunView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    project_id: str
    status: DiscoveryRunStatus
    mine_query_history: bool
    probe_relationships: bool
    enable_fk_probing: bool = False
    seed_eval_drafts: bool
    generate_eval_drafts: bool = False
    top_templates: int = 20
    config_snapshot: dict[str, Any] = Field(default_factory=dict)
    stage_counts: dict[str, DiscoveryStageCount] = Field(default_factory=dict)
    queries_fetched: int = 0
    templates_clustered: int = 0
    templates_synthesized: int = 0
    candidates_recalled: int = 0
    candidates_probed: int = 0
    fk_candidates_probed: int = 0
    candidates_passed: int = 0
    fk_candidates_verified: int = 0
    candidates_skipped: int = 0
    candidates_failed: int = 0
    proposals_created: int = 0
    proposals_merged: int = 0
    merged_proposal_ids: list[str] = Field(default_factory=list)
    duplicates_skipped: int = 0
    l1_rejected: int = 0
    eval_drafts_created: int = 0
    proposal_ids: list[str] = Field(default_factory=list)
    llm_used: bool = False
    llm_error: str | None = None
    summary: str = ""
    error: str | None = None
    created_by: str | None = None
    started_at: UtcDatetime
    finished_at: UtcDatetime | None = None
    created_at: UtcDatetime


class DiscoveryRunDetailView(DiscoveryRunView):
    candidates: list[DiscoveryCandidateView] = Field(default_factory=list)


def _trigger_discovery_run_for_scope(
    scope: ProjectContext,
    requester: Requester,
    body: DiscoveryRunTrigger | None,
) -> DiscoveryRunView:
    if scope.status in FROZEN_STATUSES:
        raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)
    if scope.project_type != "warehouse":
        raise HTTPException(status_code=422, detail="文档型项目不支持知识发现运行")
    req = body or DiscoveryRunTrigger()
    if "enable_fk_probing" in req.model_fields_set:
        effective_fk_probing = req.enable_fk_probing
    elif (
        "probe_relationships" in req.model_fields_set
        and req.probe_relationships is not None
    ):
        effective_fk_probing = req.probe_relationships
    else:
        effective_fk_probing = False

    if "generate_eval_drafts" in req.model_fields_set:
        effective_eval_drafts = req.generate_eval_drafts
    elif (
        "seed_eval_drafts" in req.model_fields_set and req.seed_eval_drafts is not None
    ):
        effective_eval_drafts = req.seed_eval_drafts
    else:
        effective_eval_drafts = False

    document_only = (
        not req.mine_query_history
        and not effective_fk_probing
        and not effective_eval_drafts
    )
    if (
        document_only
        and not _read_discovery_config(scope.project_id)["doc_source_enabled"]
    ):
        raise HTTPException(status_code=422, detail="请至少开启一项知识发现步骤")

    if req.provider_id is not None or req.model is not None:
        with sessions()() as db:
            current_cfg = _read_discovery_config(scope.project_id, db)
            eff_prov = (
                req.provider_id
                if req.provider_id is not None
                else current_cfg.get("provider_id")
            )
            _validate_provider_model(db, eff_prov, req.model)

    overrides = {
        "lookback_days": req.lookback_days,
        "max_queries": req.max_queries,
        "min_frequency": req.min_frequency,
        "max_fk_candidates": req.max_fk_candidates,
        "sample_limit": req.sample_limit,
        "min_inclusion_ratio": req.min_inclusion_ratio,
        "fetch_timeout_seconds": req.fetch_timeout_seconds,
        "probe_timeout_seconds": req.probe_timeout_seconds,
        "probe_concurrency": req.probe_concurrency,
    }
    try:
        created = discovery_runner.create_discovery_run(
            scope.project_id,
            owner_id=requester.id,
            mine_query_history=req.mine_query_history,
            enable_fk_probing=effective_fk_probing,
            generate_eval_drafts=effective_eval_drafts,
            top_templates=req.top_templates,
            provider_id=req.provider_id,
            model=req.model,
            overrides=overrides,
        )
    except DiscoveryFilterConfigError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except discovery_executor.DiscoveryTokenMissingError as exc:
        raise HTTPException(status_code=400, detail=exc.detail) from None
    except discovery_executor.DiscoveryExecutorUnavailableError as exc:
        raise HTTPException(status_code=503, detail=exc.detail) from None
    except discovery_runner.DiscoveryUnsupportedProjectError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except discovery_runner.DiscoveryFrozenError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except discovery_runner.DiscoveryConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None

    if created["status"] == "running":
        discovery_runner.discovery_dispatcher.dispatch_run(created["id"], requester.id)
    return DiscoveryRunView.model_validate(created)


def _list_discovery_runs_for_scope(scope: ProjectContext) -> list[DiscoveryRunView]:
    with sessions()() as db:
        runs = (
            db.query(DiscoveryRun)
            .filter(
                DiscoveryRun.project_id == scope.project_id,
                DiscoveryRun.trigger_type != DOCUMENT_MIGRATION_SOURCE,
            )
            .order_by(DiscoveryRun.created_at.desc(), DiscoveryRun.id.desc())
            .all()
        )
        return [
            DiscoveryRunView.model_validate(discovery_runner.serialize_run(r))
            for r in runs
        ]


def _get_discovery_run_for_scope(
    run_id: str, scope: ProjectContext
) -> DiscoveryRunDetailView:
    with sessions()() as db:
        run = db.get(DiscoveryRun, run_id)
        if (
            run is None
            or run.project_id != scope.project_id
            or run.trigger_type == DOCUMENT_MIGRATION_SOURCE
        ):
            raise HTTPException(status_code=404, detail="Discovery run not found")
        candidates = (
            db.query(DiscoveryCandidate)
            .filter(DiscoveryCandidate.run_id == run_id)
            .order_by(DiscoveryCandidate.created_at.asc(), DiscoveryCandidate.id.asc())
            .all()
        )
        return DiscoveryRunDetailView.model_validate(
            discovery_runner.serialize_run(run, candidates)
        )


@router.post(
    "/api/v1/discovery/runs",
    status_code=202,
    response_model=DiscoveryRunView,
)
def trigger_discovery_run(
    scope: Annotated[ProjectContext, Depends(_discovery_query_write_scope)],
    requester: Annotated[Requester, Depends(current_requester)],
    body: DiscoveryRunTrigger | None = None,
):
    return _trigger_discovery_run_for_scope(scope, requester, body)


@router.post(
    "/api/v1/projects/{project_id}/discovery/runs",
    status_code=202,
    response_model=DiscoveryRunView,
)
def trigger_project_discovery_run(
    project_id: str,
    scope: Annotated[ProjectContext, Depends(_discovery_path_scope)],
    requester: Annotated[Requester, Depends(current_requester)],
    body: DiscoveryRunTrigger | None = None,
):
    return _trigger_discovery_run_for_scope(scope, requester, body)


@router.get("/api/v1/discovery/runs", response_model=list[DiscoveryRunView])
def list_discovery_runs(
    scope: Annotated[ProjectContext, Depends(_discovery_query_read_scope)],
):
    return _list_discovery_runs_for_scope(scope)


@router.get(
    "/api/v1/projects/{project_id}/discovery/runs",
    response_model=list[DiscoveryRunView],
)
def list_project_discovery_runs(
    project_id: str,
    scope: Annotated[ProjectContext, Depends(_discovery_path_scope)],
):
    return _list_discovery_runs_for_scope(scope)


@router.get("/api/v1/discovery/runs/{run_id}", response_model=DiscoveryRunDetailView)
def get_discovery_run(
    run_id: str,
    scope: Annotated[ProjectContext, Depends(_discovery_query_read_scope)],
):
    return _get_discovery_run_for_scope(run_id, scope)


@router.get(
    "/api/v1/projects/{project_id}/discovery/runs/{run_id}",
    response_model=DiscoveryRunDetailView,
)
def get_project_discovery_run(
    project_id: str,
    run_id: str,
    scope: Annotated[ProjectContext, Depends(_discovery_path_scope)],
):
    return _get_discovery_run_for_scope(run_id, scope)


@router.get(
    "/api/v1/discovery/context", response_model=discovery_context.DocumentContext
)
def get_document_discovery_context(
    doc_ref: str,
    scope: Annotated[ProjectContext, Depends(_discovery_query_read_scope)],
):
    try:
        context = discovery_doc_source.preview_context(scope, doc_ref)
    except StorageUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if context is None:
        raise HTTPException(status_code=404, detail="Discovery document not found")
    return context


@router.post(
    "/api/v1/discovery/context/backfill", response_model=discovery_context.BackfillState
)
def backfill_document_discovery_context(
    scope: Annotated[ProjectContext, Depends(_discovery_query_write_scope)],
):
    if not project_context.generation_is_readable(scope.project_id, scope.generation):
        raise HTTPException(status_code=409, detail="No readable knowledge generation")
    try:
        return discovery_context.backfill(scope)
    except StorageUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
