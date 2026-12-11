"""Resolve the current project and expose its project-level configuration.

This is the single entry point for project-scoped reads.  It currently always
resolves to the default project: the existing business knowledge base.  A
future ticket can add real project records and switch the resolution rule here
without touching every caller.

Project-level values are the knowledge generation, source directory, generation
retention, build schedule, dimension value limit, plugin configuration, build
queue and correction write-back target.  Global values such as the Neo4j and
Milvus connections, embedding service and provider credentials stay where they
are; this module only selects the project-scoped slice.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import shutil
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from types import EllipsisType
from typing import TYPE_CHECKING, Any, Literal, get_args

from cryptography.fernet import Fernet
from sqlalchemy import or_
from sqlalchemy.orm import Session

from .db import (
    Build,
    KnowledgeGeneration,
    MigrationGenerationState,
    PluginConfig,
    Project,
    ProjectDiscoveryConfig,
    ProjectSetting,
    Setting,
    generation_pointer,
    sessions,
)
from .discovery_filters import (
    DiscoveryFilterConfigError,
    validate_discovery_filter,
    validate_exclude_sources_caller,
)

DEFAULT_PROJECT_ID = "default"
DEFAULT_PROJECT_NAME = "业务数据"
DEFAULT_PROJECT_TYPE = "warehouse"
DEFAULT_PROJECT_STATUS = "active"
ACTIVE_STATUS = "active"
ARCHIVED_STATUS = "archived"
DELETING_STATUS = "deleting"
FROZEN_STATUSES = frozenset({ARCHIVED_STATUS, DELETING_STATUS})
ARCHIVED_DETAIL = "项目已归档"

GENERATION_KEY = "knowledge_generation"
SOURCE_DIRECTORY_KEY = "source_directory"
GENERATION_RETENTION_KEY = "generation_retention"
SCHEDULE_INTERVAL_KEY = "schedule_interval_seconds"
SCHEDULE_ENABLED_KEY = "schedule_enabled"
SCHEDULE_CRON_KEY = "schedule_cron"
SCHEDULE_TIMEZONE_KEY = "schedule_timezone"
SCHEDULE_LAST_TRIGGERED_AT_KEY = "schedule_last_triggered_at"
SCHEDULE_UPDATED_AT_KEY = "schedule_updated_at"
DIMENSION_VALUE_LIMIT_KEY = "dimension_value_limit"
PROPOSAL_SUPPRESSION_COOLDOWN_DAYS_KEY = "proposal_suppression_cooldown_days"
DEFAULT_PROPOSAL_SUPPRESSION_COOLDOWN_DAYS = 30
GENERATION_PREFIX_KEY = "generation_prefix"
CORRECTION_REQUIRE_REVIEW_KEY = "correction_require_review"
ONTOLOGY_AUTO_APPLY_ENABLED_KEY = "ontology_auto_apply_enabled"
ONTOLOGY_AUTO_APPLY_BATCH_LIMIT_KEY = "ontology_auto_apply_batch_limit"
DEFAULT_ONTOLOGY_AUTO_APPLY_BATCH_LIMIT = 50
RERANK_ENABLED_KEY = "rerank_enabled"

AUTO_EVOLVE_ENABLED_KEY = "evolution_auto_enabled"
EVOLUTION_PROVIDER_ID_KEY = "evolution_provider_id"
EVOLUTION_MODEL_KEY = "evolution_model"
EVOLUTION_MAX_TRACES_PER_RUN_KEY = "evolution_max_traces_per_run"

DEFAULT_AUTO_EVOLVE_ENABLED = False
DEFAULT_EVOLUTION_MAX_TRACES_PER_RUN = 200

DISCOVERY_PRESET_KEY = "discovery_preset"
DISCOVERY_PRESET_VERSION_KEY = "discovery_preset_version"
DISCOVERY_EXTRA_FILTERS_KEY = "discovery_extra_filters"
DISCOVERY_EXCLUDE_SOURCES_KEY = "discovery_exclude_sources"
DISCOVERY_SOURCE_TABLE_KEY = "discovery_source_table"
DISCOVERY_SQL_COLUMN_KEY = "discovery_sql_column"
DISCOVERY_STATUS_COLUMN_KEY = "discovery_status_column"
DISCOVERY_TIME_COLUMN_KEY = "discovery_time_column"
DISCOVERY_DATABASE_COLUMN_KEY = "discovery_database_column"
DISCOVERY_CALLER_COLUMN_KEY = "discovery_caller_column"
DISCOVERY_DIALECT_COLUMN_KEY = "discovery_dialect_column"
DISCOVERY_SUCCESS_STATUSES_KEY = "discovery_success_statuses"
DISCOVERY_LOOKBACK_DAYS_KEY = "discovery_lookback_days"
DISCOVERY_MAX_QUERIES_KEY = "discovery_max_queries"
DISCOVERY_MIN_FREQUENCY_KEY = "discovery_min_frequency"
DISCOVERY_MAX_FK_CANDIDATES_KEY = "discovery_max_fk_candidates"
DISCOVERY_SAMPLE_LIMIT_KEY = "discovery_sample_limit"
DISCOVERY_MIN_INCLUSION_RATIO_KEY = "discovery_min_inclusion_ratio"
DISCOVERY_FETCH_TIMEOUT_SECONDS_KEY = "discovery_fetch_timeout_seconds"
DISCOVERY_PROBE_TIMEOUT_SECONDS_KEY = "discovery_probe_timeout_seconds"
DISCOVERY_PROBE_CONCURRENCY_KEY = "discovery_probe_concurrency"
DISCOVERY_PROVIDER_ID_KEY = "discovery_provider_id"
DISCOVERY_MODEL_KEY = "discovery_model"
FIDELITY_PROVIDER_ID_KEY = "fidelity_provider_id"
FIDELITY_MODEL_KEY = "fidelity_model"
DEFAULT_FIDELITY_MODEL = "glm-5.3-flash#claude"
DISCOVERY_DOC_SOURCE_ENABLED_KEY = "discovery_doc_source_enabled"
DISCOVERY_DOC_SOURCE_CATEGORIES_KEY = "discovery_doc_source_categories"
DISCOVERY_DOC_SOURCE_MAX_CHUNKS_KEY = "discovery_doc_source_max_chunks"
DISCOVERY_DOC_SOURCE_MAX_CHARS_KEY = "discovery_doc_source_max_chars"

DISCOVERY_SETTING_KEYS = (
    DISCOVERY_PRESET_KEY,
    DISCOVERY_PRESET_VERSION_KEY,
    DISCOVERY_EXTRA_FILTERS_KEY,
    DISCOVERY_EXCLUDE_SOURCES_KEY,
    DISCOVERY_SOURCE_TABLE_KEY,
    DISCOVERY_SQL_COLUMN_KEY,
    DISCOVERY_STATUS_COLUMN_KEY,
    DISCOVERY_TIME_COLUMN_KEY,
    DISCOVERY_DATABASE_COLUMN_KEY,
    DISCOVERY_CALLER_COLUMN_KEY,
    DISCOVERY_DIALECT_COLUMN_KEY,
    DISCOVERY_SUCCESS_STATUSES_KEY,
    DISCOVERY_LOOKBACK_DAYS_KEY,
    DISCOVERY_MAX_QUERIES_KEY,
    DISCOVERY_MIN_FREQUENCY_KEY,
    DISCOVERY_MAX_FK_CANDIDATES_KEY,
    DISCOVERY_SAMPLE_LIMIT_KEY,
    DISCOVERY_MIN_INCLUSION_RATIO_KEY,
    DISCOVERY_FETCH_TIMEOUT_SECONDS_KEY,
    DISCOVERY_PROBE_TIMEOUT_SECONDS_KEY,
    DISCOVERY_PROBE_CONCURRENCY_KEY,
    DISCOVERY_PROVIDER_ID_KEY,
    DISCOVERY_MODEL_KEY,
    DISCOVERY_DOC_SOURCE_ENABLED_KEY,
    DISCOVERY_DOC_SOURCE_CATEGORIES_KEY,
    DISCOVERY_DOC_SOURCE_MAX_CHUNKS_KEY,
    DISCOVERY_DOC_SOURCE_MAX_CHARS_KEY,
)

DEFAULT_DISCOVERY_PRESET = "doris_audit_log"
DTB_AUDIT_DISCOVERY_PRESET = "dtb_execute_query_audit"
DISCOVERY_PRESET_VERSION = "1"
DEFAULT_DISCOVERY_LOOKBACK_DAYS = 7
DEFAULT_DISCOVERY_MAX_QUERIES = 5000
DEFAULT_DISCOVERY_MIN_FREQUENCY = 3
DEFAULT_DISCOVERY_MAX_FK_CANDIDATES = 20
DEFAULT_DISCOVERY_SAMPLE_LIMIT = 1000
DEFAULT_DISCOVERY_MIN_INCLUSION_RATIO = 0.8
DEFAULT_DISCOVERY_FETCH_TIMEOUT_SECONDS = 90
DEFAULT_DISCOVERY_PROBE_TIMEOUT_SECONDS = 30
DEFAULT_DISCOVERY_PROBE_CONCURRENCY = 2
DEFAULT_DOC_SOURCE_MAX_CHUNKS = 20
MAX_DOC_SOURCE_CHUNKS = 100
DEFAULT_DOC_SOURCE_MAX_CHARS = 4000
MAX_DOC_SOURCE_CHARS = 12000

DISCOVERY_PRESETS: dict[str, dict[str, Any]] = {
    "doris_audit_log": {
        "preset": "doris_audit_log",
        "source_table": "__internal_schema.audit_log",
        "sql_column": "stmt",
        "status_column": "state",
        "time_column": "time",
        "database_column": "db",
        "caller_column": "user",
        "dialect_column": None,
        "success_statuses": ["EOF", "OK"],
        "extra_filters": [["is_query", "=", 1]],
        "exclude_sources": [],
    },
    "dtb_tracking_table": {
        "preset": "dtb_tracking_table",
        "source_table": "mysql.data_tool_box_emr.query_history",
        "sql_column": "query_sql",
        "status_column": "status",
        "time_column": "create_time",
        "database_column": "database_name",
        "caller_column": "user_name",
        "dialect_column": "engine_type",
        "success_statuses": ["SUCCESS", "SUCCEEDED", "FINISHED"],
        "extra_filters": [],
        "exclude_sources": [],
    },
    DTB_AUDIT_DISCOVERY_PRESET: {
        "preset": DTB_AUDIT_DISCOVERY_PRESET,
        "source_table": "hive.ods.ods_bd_dtb_execute_query",
        "sql_column": "sql",
        "status_column": "event_phase",
        "time_column": "request_time",
        "database_column": None,
        "caller_column": "source_service",
        "dialect_column": None,
        "success_statuses": ["end"],
        "extra_filters": [["query_entry", "=", "dtb-data-query"]],
        "exclude_sources": [
            "ai-gov",
            "codex",
            "codex-skill",
            "probe",
            "fx-alert-checker",
        ],
    },
}

SQL_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
SQL_TABLE_IDENTIFIER_PATTERN = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]{0,127}(?:\.[A-Za-z_][A-Za-z0-9_]{0,127}){0,2}$"
)
DISCOVERY_STATUS_LITERAL_PATTERN = re.compile(r"^[\w.-]{1,64}$")

PROJECTS_ROOT_ENV = "DATAAGENT_PROJECTS_ROOT"
PROJECT_ID_PATTERN = re.compile(r"[a-z][a-z0-9]{0,23}")
GENERATION_PREFIX_PATTERN = re.compile(r"[a-z0-9_]{1,25}")


def parse_bool_setting(raw: str | None, *, default: bool = True) -> bool:
    """Parse a persisted boolean setting, falling back on unset or blank values."""
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if not normalized:
        return default
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False
    return default


def parse_rerank_enabled(raw: Any) -> bool:
    """Strictly parse per-project rerank toggle; missing, empty, or blank is False."""
    if isinstance(raw, bool):
        return raw
    if not isinstance(raw, str):
        return False
    return parse_bool_setting(raw, default=False)


def read_rerank_enabled(db, project_id: str) -> bool:
    """Read a project's rerank toggle from ProjectSetting without global fallback."""
    project = db.get(Project, project_id)
    if project is None or project.type != "warehouse":
        return False
    row = db.get(ProjectSetting, (project_id, RERANK_ENABLED_KEY))
    return parse_rerank_enabled(row.value if row is not None else None)


def write_rerank_enabled(db, project_id: str, enabled: bool) -> None:
    """Persist a project's rerank toggle uniformly in ProjectSetting."""
    row = db.get(ProjectSetting, (project_id, RERANK_ENABLED_KEY))
    stored = "true" if enabled else "false"
    if row is None:
        db.add(
            ProjectSetting(project_id=project_id, key=RERANK_ENABLED_KEY, value=stored)
        )
    else:
        row.value = stored


def evolution_policy(project_id: str, db=None) -> dict[str, bool]:
    """Return a project's correction review switch."""
    if db is None:
        with sessions()() as own:
            return evolution_policy(project_id, own)
    corr = db.get(ProjectSetting, (project_id, CORRECTION_REQUIRE_REVIEW_KEY))
    return {
        "correction_require_review": parse_bool_setting(
            corr.value if corr is not None else None, default=True
        ),
    }


def _parse_int_setting(
    raw: str | None, *, default: int, minimum: int, maximum: int
) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        parsed = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, min(maximum, parsed))


def _optional_str_setting(raw: str | None) -> str | None:
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped or None


def evolution_config(project_id: str, db=None) -> dict[str, Any]:
    """Return a project's auto-evolution schedule and model settings with safe defaults."""
    if db is None:
        with sessions()() as own:
            return evolution_config(project_id, own)
    keys = (
        AUTO_EVOLVE_ENABLED_KEY,
        EVOLUTION_PROVIDER_ID_KEY,
        EVOLUTION_MODEL_KEY,
        EVOLUTION_MAX_TRACES_PER_RUN_KEY,
    )
    rows = {
        row.key: row.value
        for row in db.query(ProjectSetting)
        .filter(
            ProjectSetting.project_id == project_id,
            ProjectSetting.key.in_(keys),
        )
        .all()
    }
    return {
        "auto_evolve_enabled": parse_bool_setting(
            rows.get(AUTO_EVOLVE_ENABLED_KEY), default=DEFAULT_AUTO_EVOLVE_ENABLED
        ),
        "evolution_provider_id": _optional_str_setting(
            rows.get(EVOLUTION_PROVIDER_ID_KEY)
        ),
        "evolution_model": _optional_str_setting(rows.get(EVOLUTION_MODEL_KEY)),
        "max_traces_per_run": _parse_int_setting(
            rows.get(EVOLUTION_MAX_TRACES_PER_RUN_KEY),
            default=DEFAULT_EVOLUTION_MAX_TRACES_PER_RUN,
            minimum=1,
            maximum=2000,
        ),
    }


def fidelity_config(project_id: str, db=None) -> dict[str, Any]:
    """Return the independent verifier provider/model for the fidelity gate."""
    if db is None:
        with sessions()() as own:
            return fidelity_config(project_id, own)
    keys = (FIDELITY_PROVIDER_ID_KEY, FIDELITY_MODEL_KEY)
    rows = {
        row.key: row.value
        for row in db.query(ProjectSetting)
        .filter(
            ProjectSetting.project_id == project_id,
            ProjectSetting.key.in_(keys),
        )
        .all()
    }
    return {
        "provider_id": _optional_str_setting(rows.get(FIDELITY_PROVIDER_ID_KEY)),
        "model": _optional_str_setting(rows.get(FIDELITY_MODEL_KEY))
        or DEFAULT_FIDELITY_MODEL,
    }


def is_valid_sql_identifier(value: Any) -> bool:
    """Return True if value is a safe single SQL identifier (column or segment)."""
    return isinstance(value, str) and bool(SQL_IDENTIFIER_PATTERN.fullmatch(value))


def is_valid_table_identifier(value: Any) -> bool:
    """Return True if value is a safe 1-, 2-, or 3-part SQL table identifier."""
    return isinstance(value, str) and bool(
        SQL_TABLE_IDENTIFIER_PATTERN.fullmatch(value)
    )


def is_valid_status_literal(value: Any) -> bool:
    """Return True if value is a safe non-empty status literal without injection chars."""
    if not isinstance(value, str) or not value:
        return False
    if any(ch.isspace() for ch in value) or "--" in value:
        return False
    return bool(DISCOVERY_STATUS_LITERAL_PATTERN.fullmatch(value))


def _parse_finite_float_setting(
    raw: str | None, *, default: float, minimum: float, maximum: float
) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        parsed = float(raw.strip())
    except ValueError:
        return default
    if not math.isfinite(parsed):
        return default
    return max(minimum, min(maximum, parsed))


def _parse_discovery_identifier(
    raw: str | None, *, default: str, is_table: bool = False
) -> str:
    if raw is None:
        return default
    cleaned = raw.strip()
    check = is_valid_table_identifier if is_table else is_valid_sql_identifier
    return cleaned if check(cleaned) else default


def _parse_optional_discovery_column(
    rows: Mapping[str, str], key: str, default: str | None
) -> str | None:
    if key not in rows:
        return default
    cleaned = (rows.get(key) or "").strip()
    if not cleaned:
        return None
    return cleaned if is_valid_sql_identifier(cleaned) else default


def _parse_discovery_success_statuses(
    raw: str | None, *, default: list[str]
) -> list[str]:
    if raw is None or not raw.strip():
        return list(default)
    try:
        parsed = json.loads(raw)
    except ValueError:
        return list(default)
    if not isinstance(parsed, list) or not parsed:
        return list(default)
    result: list[str] = []
    seen: set[str] = set()
    for item in parsed:
        if not isinstance(item, str):
            return list(default)
        cleaned = item.strip()
        if not is_valid_status_literal(cleaned):
            return list(default)
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result or list(default)


def discovery_presets() -> dict[str, dict[str, Any]]:
    """Return deep copies of the built-in query-history preset templates."""
    return deepcopy(DISCOVERY_PRESETS)


def resolve_discovery_preset(raw: str | None) -> str:
    preset = _optional_str_setting(raw)
    return (
        preset
        if preset is not None and preset in DISCOVERY_PRESETS
        else DEFAULT_DISCOVERY_PRESET
    )


def read_saved_discovery_preset(db, project_id: str) -> str:
    """Read the original value so a save can replace an invalid preset."""
    row = db.get(ProjectSetting, (project_id, DISCOVERY_PRESET_KEY))
    return row.value if row is not None else DEFAULT_DISCOVERY_PRESET


def write_discovery_setting(db, project_id: str, key: str, value: str | None) -> None:
    row = db.get(ProjectSetting, (project_id, key))
    if value is None:
        if row is not None:
            db.delete(row)
        return
    if row is None:
        db.add(ProjectSetting(project_id=project_id, key=key, value=value))
    else:
        row.value = value


def write_discovery_preset(db, project_id: str, preset: str) -> None:
    write_discovery_setting(db, project_id, DISCOVERY_PRESET_KEY, preset)
    write_discovery_setting(
        db, project_id, DISCOVERY_PRESET_VERSION_KEY, DISCOVERY_PRESET_VERSION
    )


def write_discovery_schedule(db, project_id: str, values: Mapping[str, Any]) -> None:
    row = db.get(ProjectDiscoveryConfig, project_id)
    if row is None:
        row = ProjectDiscoveryConfig(
            project_id=project_id, enabled=False, timezone="Asia/Shanghai"
        )
        db.add(row)
    row.enabled = values.get("schedule_enabled", row.enabled)
    row.schedule_cron = values.get("schedule_cron", row.schedule_cron)
    row.timezone = values.get("timezone", row.timezone)
    if row.enabled and row.schedule_cron is None:
        raise ValueError("启用定时发现时必须设置 Cron 表达式")
    row.updated_at = datetime.now(UTC)


def doc_source_categories(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return []
    return list(dict.fromkeys(item.strip() for item in value if item.strip()))


def _read_doc_source_categories(raw: str | None) -> list[str]:
    if raw is None:
        return ["metrics"]
    try:
        return doc_source_categories(json.loads(raw))
    except ValueError:
        return []


def discovery_config(project_id: str, db=None) -> dict[str, Any]:
    """Return a project's query-history and data-probing config with safe defaults."""
    if db is None:
        with sessions()() as own:
            return discovery_config(project_id, own)
    rows = {
        row.key: row.value
        for row in db.query(ProjectSetting)
        .filter(
            ProjectSetting.project_id == project_id,
            ProjectSetting.key.in_(DISCOVERY_SETTING_KEYS),
        )
        .all()
    }
    preset = resolve_discovery_preset(rows.get(DISCOVERY_PRESET_KEY))
    template = DISCOVERY_PRESETS[preset]
    if DISCOVERY_PRESET_VERSION_KEY in rows and (
        rows[DISCOVERY_PRESET_VERSION_KEY] != DISCOVERY_PRESET_VERSION
        or rows.get(DISCOVERY_PRESET_KEY) not in DISCOVERY_PRESETS
    ):
        raise DiscoveryFilterConfigError("历史查询预设或版本无效，请重新保存发现配置")
    caller_column = _parse_optional_discovery_column(
        rows, DISCOVERY_CALLER_COLUMN_KEY, template["caller_column"]
    )
    filters = {
        field: validate_discovery_filter(field, rows[key], stored=True)
        if key in rows
        else deepcopy(template[field])
        for field, key in (
            ("extra_filters", DISCOVERY_EXTRA_FILTERS_KEY),
            ("exclude_sources", DISCOVERY_EXCLUDE_SOURCES_KEY),
        )
    }
    if filters["exclude_sources"] and DISCOVERY_CALLER_COLUMN_KEY in rows:
        raw_caller = (rows[DISCOVERY_CALLER_COLUMN_KEY] or "").strip()
        if raw_caller and not is_valid_sql_identifier(raw_caller):
            raise DiscoveryFilterConfigError("exclude_sources 的调用方列不合法")
    validate_exclude_sources_caller(filters["exclude_sources"], caller_column)
    schedule = db.get(ProjectDiscoveryConfig, project_id)

    return {
        "schedule_cron": schedule.schedule_cron if schedule else None,
        "timezone": schedule.timezone if schedule else "Asia/Shanghai",
        "schedule_enabled": schedule.enabled if schedule else False,
        "preset": preset,
        "source_table": _parse_discovery_identifier(
            rows.get(DISCOVERY_SOURCE_TABLE_KEY),
            default=template["source_table"],
            is_table=True,
        ),
        "sql_column": _parse_discovery_identifier(
            rows.get(DISCOVERY_SQL_COLUMN_KEY),
            default=template["sql_column"],
        ),
        "status_column": _parse_discovery_identifier(
            rows.get(DISCOVERY_STATUS_COLUMN_KEY),
            default=template["status_column"],
        ),
        "time_column": _parse_discovery_identifier(
            rows.get(DISCOVERY_TIME_COLUMN_KEY),
            default=template["time_column"],
        ),
        "database_column": _parse_optional_discovery_column(
            rows, DISCOVERY_DATABASE_COLUMN_KEY, template["database_column"]
        ),
        "caller_column": caller_column,
        **filters,
        "dialect_column": _parse_optional_discovery_column(
            rows, DISCOVERY_DIALECT_COLUMN_KEY, template["dialect_column"]
        ),
        "success_statuses": _parse_discovery_success_statuses(
            rows.get(DISCOVERY_SUCCESS_STATUSES_KEY),
            default=template["success_statuses"],
        ),
        "lookback_days": _parse_int_setting(
            rows.get(DISCOVERY_LOOKBACK_DAYS_KEY),
            default=DEFAULT_DISCOVERY_LOOKBACK_DAYS,
            minimum=1,
            maximum=90,
        ),
        "max_queries": _parse_int_setting(
            rows.get(DISCOVERY_MAX_QUERIES_KEY),
            default=DEFAULT_DISCOVERY_MAX_QUERIES,
            minimum=50,
            maximum=20000,
        ),
        "min_frequency": _parse_int_setting(
            rows.get(DISCOVERY_MIN_FREQUENCY_KEY),
            default=DEFAULT_DISCOVERY_MIN_FREQUENCY,
            minimum=1,
            maximum=500,
        ),
        "max_fk_candidates": _parse_int_setting(
            rows.get(DISCOVERY_MAX_FK_CANDIDATES_KEY),
            default=DEFAULT_DISCOVERY_MAX_FK_CANDIDATES,
            minimum=0,
            maximum=50,
        ),
        "sample_limit": _parse_int_setting(
            rows.get(DISCOVERY_SAMPLE_LIMIT_KEY),
            default=DEFAULT_DISCOVERY_SAMPLE_LIMIT,
            minimum=100,
            maximum=5000,
        ),
        "min_inclusion_ratio": _parse_finite_float_setting(
            rows.get(DISCOVERY_MIN_INCLUSION_RATIO_KEY),
            default=DEFAULT_DISCOVERY_MIN_INCLUSION_RATIO,
            minimum=0.5,
            maximum=1.0,
        ),
        "fetch_timeout_seconds": _parse_int_setting(
            rows.get(DISCOVERY_FETCH_TIMEOUT_SECONDS_KEY),
            default=DEFAULT_DISCOVERY_FETCH_TIMEOUT_SECONDS,
            minimum=5,
            maximum=300,
        ),
        "probe_timeout_seconds": _parse_int_setting(
            rows.get(DISCOVERY_PROBE_TIMEOUT_SECONDS_KEY),
            default=DEFAULT_DISCOVERY_PROBE_TIMEOUT_SECONDS,
            minimum=5,
            maximum=120,
        ),
        "probe_concurrency": _parse_int_setting(
            rows.get(DISCOVERY_PROBE_CONCURRENCY_KEY),
            default=DEFAULT_DISCOVERY_PROBE_CONCURRENCY,
            minimum=1,
            maximum=2,
        ),
        "provider_id": _optional_str_setting(rows.get(DISCOVERY_PROVIDER_ID_KEY)),
        "model": _optional_str_setting(rows.get(DISCOVERY_MODEL_KEY)),
        "doc_source_enabled": parse_bool_setting(
            rows.get(DISCOVERY_DOC_SOURCE_ENABLED_KEY), default=False
        ),
        "doc_source_categories": _read_doc_source_categories(
            rows.get(DISCOVERY_DOC_SOURCE_CATEGORIES_KEY)
        ),
        "doc_source_max_chunks": _parse_int_setting(
            rows.get(DISCOVERY_DOC_SOURCE_MAX_CHUNKS_KEY),
            default=DEFAULT_DOC_SOURCE_MAX_CHUNKS,
            minimum=1,
            maximum=MAX_DOC_SOURCE_CHUNKS,
        ),
        "doc_source_max_chars": _parse_int_setting(
            rows.get(DISCOVERY_DOC_SOURCE_MAX_CHARS_KEY),
            default=DEFAULT_DOC_SOURCE_MAX_CHARS,
            minimum=1,
            maximum=MAX_DOC_SOURCE_CHARS,
        ),
    }


RetrievalMode = Literal["rag", "hybrid", "structured"]
ReadPurpose = Literal["runtime", "evaluation"]
RETRIEVAL_MODES = get_args(RetrievalMode)
RETRIEVAL_MODE_KEY = "knowledge_retrieval_mode"
STRUCTURED_CATEGORIES_KEY = "structured_categories"
COVERAGE_THRESHOLD_KEY = "structured_coverage_threshold"
DEFAULT_COVERAGE_THRESHOLD = 0.8
REFERENCE_SETTINGS = {
    "doc_source_reference_max_docs": (8, 50),
    "doc_source_reference_max_chars": (6000, 24000),
    "doc_source_reference_depth": (2, 5),
}
AGENT_SETTINGS = {
    "doc_source_agent_wallclock_seconds": (600, 60, 3600),
    "doc_source_agent_max_rounds": (20, 1, 100),
}
MIGRATION_MAX_DOCUMENTS_KEY = "migration_max_documents"
DEFAULT_MIGRATION_MAX_DOCUMENTS = 50
MODE_POLICY_KEY = "knowledge_mode_policy"
ModePolicy = Literal["manual", "follow_migration"]
logger = logging.getLogger(__name__)
_mode_observations: dict[str, RetrievalMode] = {}
_mode_observations_lock = threading.Lock()
RETRIEVAL_SETTING_KEYS = frozenset(
    {
        RETRIEVAL_MODE_KEY,
        MODE_POLICY_KEY,
        STRUCTURED_CATEGORIES_KEY,
        COVERAGE_THRESHOLD_KEY,
        MIGRATION_MAX_DOCUMENTS_KEY,
        *REFERENCE_SETTINGS,
        *AGENT_SETTINGS,
    }
)

if TYPE_CHECKING:
    from .auth import Requester
    from .retrieval_gate import GateSnapshot


def _parse_retrieval_mode(raw: str | None) -> RetrievalMode:
    mode = raw or "rag"
    if mode not in get_args(RetrievalMode):
        raise ValueError("Invalid knowledge_retrieval_mode")
    return mode


def parse_mode_policy(raw: str | None) -> ModePolicy:
    policy = raw if raw is not None else "follow_migration"
    if policy not in get_args(ModePolicy):
        raise ValueError("Invalid knowledge_mode_policy")
    return policy


def read_retrieval_mode(project_id: str) -> RetrievalMode:
    return current_project(project_id).retrieval_mode


def evaluation_search_mode(
    project_id: str, requested: RetrievalMode | None
) -> RetrievalMode | None:
    """Accept explicit sampling only from the bound read-only eval credential."""
    from . import mcp_context

    if (
        mcp_context.evaluation_read_only()
        and mcp_context.current_project_id() == project_id
    ):
        mode = mcp_context.evaluation_retrieval_mode() or requested
        return _parse_retrieval_mode(mode) if mode is not None else None
    return None


def evidence_subject(requester: Requester) -> str:
    return f"{requester.credential_type}:{requester.id}"


class RetrievalForbidden(ValueError):
    """The requested operation is unavailable under the project's retrieval policy."""

    def __init__(self, message: str):
        super().__init__(f"retrieval_mode_forbidden: {message}")


def parse_structured_categories(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    try:
        categories = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError(
            "structured_categories must be a JSON array of category names"
        ) from None
    if not isinstance(categories, list) or any(
        not isinstance(category, str) or not category.strip() for category in categories
    ):
        raise ValueError("structured_categories must be a JSON array of category names")
    return frozenset(categories)


EVIDENCE_TTL_SECONDS = 300
_evidence_fallback_key = secrets.token_bytes(32)


def mcp_retrieval_subject() -> str | None:
    from .mcp_context import current_requester

    try:
        requester = current_requester()
    except RuntimeError:
        return None
    return evidence_subject(requester)


def evidence_token(
    project: ProjectContext,
    subject: str,
    doc_ref: str,
    section_ref: str,
    *,
    expires: int | None = None,
) -> str:
    if expires is None:
        expires = int(time.time()) + EVIDENCE_TTL_SECONDS
    return _sign_evidence(
        project,
        subject,
        doc_ref,
        section_ref,
        expires,
        read_purpose(project.project_id),
    )


def _sign_evidence(
    project: ProjectContext,
    subject: str,
    doc_ref: str,
    section_ref: str,
    expires: int,
    purpose: ReadPurpose,
) -> str:
    configured_key = os.environ.get("DATAAGENT_ENCRYPTION_KEY")
    root_key = configured_key.encode() if configured_key else _evidence_fallback_key
    key = hmac.digest(
        root_key, b"dataagent/retrieval-evidence/signing-key/v1", "sha256"
    )
    payload = json.dumps(
        [
            "retrieval-evidence-v2",
            project.project_id,
            project.generation,
            subject,
            doc_ref,
            section_ref,
            purpose,
            expires,
        ],
        separators=(",", ":"),
    ).encode()
    signature = hmac.new(key, payload, hashlib.sha256).hexdigest()
    return f"{expires}.{signature}"


def valid_evidence_token(
    project: ProjectContext,
    subject: str | None,
    doc_ref: str,
    section_ref: str | None,
    token: str | None,
    *,
    expected_purpose: ReadPurpose = "runtime",
) -> bool:
    if (
        not subject
        or not section_ref
        or not token
        or len(token) > 80
        or not token.isascii()
    ):
        return False
    expiry, separator, _ = token.partition(".")
    if not separator or not expiry.isdigit():
        return False
    expires = int(expiry)
    return int(time.time()) < expires and hmac.compare_digest(
        token,
        _sign_evidence(
            project, subject, doc_ref, section_ref, expires, expected_purpose
        ),
    )


def parse_coverage_threshold(raw: str | None) -> float:
    try:
        threshold = float(raw) if raw else DEFAULT_COVERAGE_THRESHOLD
    except ValueError:
        raise ValueError(
            "structured_coverage_threshold must be a number from 0 to 1"
        ) from None
    if not 0 <= threshold <= 1:
        raise ValueError("structured_coverage_threshold must be a number from 0 to 1")
    return threshold


def parse_migration_max_documents(raw: str | None) -> int:
    if raw is None:
        return DEFAULT_MIGRATION_MAX_DOCUMENTS
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(
            "migration_max_documents must be an integer from 1 to 500"
        ) from None
    if not 1 <= value <= 500:
        raise ValueError("migration_max_documents must be an integer from 1 to 500")
    return value


def parse_reference_setting(key: str, raw: str | None) -> int:
    default, maximum = REFERENCE_SETTINGS[key]
    if raw is None:
        return default
    try:
        value = int(raw)
    except (ValueError, TypeError):
        raise ValueError(f"{key} must be an integer from 0 to {maximum}") from None
    if not 0 <= value <= maximum:
        raise ValueError(f"{key} must be an integer from 0 to {maximum}")
    return value


def parse_agent_setting(key: str, raw: str | None) -> int:
    default, minimum, maximum = AGENT_SETTINGS[key]
    if raw is None:
        return default
    try:
        value = int(raw)
    except (ValueError, TypeError):
        raise ValueError(
            f"{key} must be an integer from {minimum} to {maximum}"
        ) from None
    if not minimum <= value <= maximum:
        raise ValueError(f"{key} must be an integer from {minimum} to {maximum}")
    return value


def validate_retrieval_settings(values: Mapping[str, str | None]) -> None:
    if MODE_POLICY_KEY in values:
        parse_mode_policy(values[MODE_POLICY_KEY])
    mode = values.get(RETRIEVAL_MODE_KEY)
    if mode and mode not in get_args(RetrievalMode):
        raise ValueError("Invalid knowledge_retrieval_mode")
    parse_structured_categories(values.get(STRUCTURED_CATEGORIES_KEY))
    parse_coverage_threshold(values.get(COVERAGE_THRESHOLD_KEY))
    parse_migration_max_documents(values.get(MIGRATION_MAX_DOCUMENTS_KEY))
    for key in REFERENCE_SETTINGS:
        parse_reference_setting(key, values.get(key))
    for key in AGENT_SETTINGS:
        parse_agent_setting(key, values.get(key))


PROJECT_SETTING_KEYS = frozenset(
    {
        GENERATION_KEY,
        SOURCE_DIRECTORY_KEY,
        GENERATION_RETENTION_KEY,
        SCHEDULE_INTERVAL_KEY,
        SCHEDULE_ENABLED_KEY,
        SCHEDULE_CRON_KEY,
        SCHEDULE_TIMEZONE_KEY,
        SCHEDULE_LAST_TRIGGERED_AT_KEY,
        SCHEDULE_UPDATED_AT_KEY,
        DIMENSION_VALUE_LIMIT_KEY,
        PROPOSAL_SUPPRESSION_COOLDOWN_DAYS_KEY,
        ONTOLOGY_AUTO_APPLY_ENABLED_KEY,
    }
)

STORAGE_PREFIX = "sda_"
_GENERATION_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")

_bound_generations: ContextVar[dict[str, str] | None] = ContextVar(
    "project_bound_generations", default=None
)
_evaluation_project: ContextVar[str | None] = ContextVar(
    "evaluation_read_project", default=None
)


def read_purpose(project_id: str) -> ReadPurpose:
    return "evaluation" if _evaluation_project.get() == project_id else "runtime"


@contextmanager
def bind_evaluation_read(project_id: str, generation: str | None = None):
    """Mark a read after the entry point has verified evaluation credentials."""
    token = _evaluation_project.set(project_id)
    try:
        with bind_generation(project_id, generation) if generation else nullcontext():
            yield
    finally:
        _evaluation_project.reset(token)


def read_generation(
    project_id: str, pointer: str | None | EllipsisType = ...
) -> str | None:
    """Use the bound generation or the project's serving pointer."""
    bound = bound_generation(project_id)
    if bound is not None:
        return bound
    if pointer is ...:
        with sessions()() as db:
            serving = generation_pointer(db, project_id)
            return serving.generation if serving else None
    return pointer


def bound_generation(project_id: str) -> str | None:
    """Return the generation pinned by the caller, when one is bound."""
    overrides = _bound_generations.get()
    return overrides.get(project_id) if overrides is not None else None


@contextmanager
def bind_generation(project_id: str, generation: str):
    """Temporarily aim all reads for ``project_id`` at an isolated generation."""
    current = dict(_bound_generations.get() or {})
    current[project_id] = generation
    token = _bound_generations.set(current)
    try:
        yield
    finally:
        _bound_generations.reset(token)


class ProjectNotFound(LookupError):
    """Raised when a caller asks for a project that has no record."""


def neo4j_password(values: Mapping[str, Any]) -> str | None:
    encrypted = values.get("neo4j_password")
    if encrypted:
        return (
            Fernet(os.environ["DATAAGENT_ENCRYPTION_KEY"].encode())
            .decrypt(encrypted.encode())
            .decode()
        )
    user, separator, password = os.environ.get("DATAAGENT_NEO4J_AUTH", "").partition(
        "/"
    )
    if separator and password and user == values.get("neo4j_user"):
        return password
    return None


def _read_settings(db, project_id: str = DEFAULT_PROJECT_ID) -> dict[str, str]:
    values = {row.key: row.value for row in db.query(Setting).all()}
    values.pop(RERANK_ENABLED_KEY, None)
    values.pop("_project_type", None)
    if project_id != DEFAULT_PROJECT_ID:
        for key in (
            SCHEDULE_INTERVAL_KEY,
            SCHEDULE_ENABLED_KEY,
            SCHEDULE_CRON_KEY,
            SCHEDULE_TIMEZONE_KEY,
            SCHEDULE_LAST_TRIGGERED_AT_KEY,
            SCHEDULE_UPDATED_AT_KEY,
            PROPOSAL_SUPPRESSION_COOLDOWN_DAYS_KEY,
            *RETRIEVAL_SETTING_KEYS,
        ):
            values.pop(key, None)
        values.update(
            {
                row.key: row.value
                for row in db.query(ProjectSetting)
                .filter(ProjectSetting.project_id == project_id)
                .all()
            }
        )
    rerank_row = db.get(ProjectSetting, (project_id, RERANK_ENABLED_KEY))
    values[RERANK_ENABLED_KEY] = (
        "true"
        if parse_rerank_enabled(rerank_row.value if rerank_row is not None else None)
        else "false"
    )
    project_row = db.get(Project, project_id)
    if project_row is not None:
        values["_project_type"] = project_row.type
    else:
        values.pop("_project_type", None)
    pointer = generation_pointer(db, project_id)
    if pointer:
        values[GENERATION_KEY] = pointer.generation
    values["_project_id"] = project_id
    return values


def impact_lineage_max_depth(values: Mapping[str, Any]) -> int:
    """Read the impact traversal limit, with a deploy-time default override."""
    raw = values.get("impact_lineage_max_depth") or os.environ.get(
        "DATAAGENT_IMPACT_LINEAGE_MAX_DEPTH", "2"
    )
    try:
        depth = int(raw)
    except (TypeError, ValueError):
        return 2
    return depth if depth >= 1 else 2


def normalize_values(values: Mapping[str, Any]) -> dict[str, Any]:
    """Apply the defaults and secret handling previously done by settings()."""
    result = dict(values)
    password = neo4j_password(result)
    if password:
        result["neo4j_password"] = password
    result.setdefault("embedding_model", "model/bge-m3")
    result.setdefault(GENERATION_KEY, DEFAULT_PROJECT_ID)
    if not _GENERATION_PATTERN.fullmatch(result[GENERATION_KEY]):
        raise ValueError("Invalid generation")
    return result


def resolve_project_id(
    project_id: str | None = None,
    *,
    request: Any = None,
    token: Any = None,
    conversation: Any = None,
) -> str:
    """Resolve an explicit project id; requests, tokens and conversations stay default."""
    if project_id is None:
        return DEFAULT_PROJECT_ID
    with sessions()() as db:
        if db.get(Project, project_id) is None:
            raise ProjectNotFound(project_id)
    return project_id


@dataclass(frozen=True)
class ProjectContext:
    """Project identity plus the rules that derive project-scoped resources."""

    project_id: str
    _values: Mapping[str, Any]
    name: str = DEFAULT_PROJECT_NAME
    project_type: str = DEFAULT_PROJECT_TYPE
    status: str = DEFAULT_PROJECT_STATUS
    _trusted_project_type: bool | None = None

    @classmethod
    def from_values(
        cls,
        values: Mapping[str, Any],
        project_id: str = DEFAULT_PROJECT_ID,
        *,
        name: str = DEFAULT_PROJECT_NAME,
        project_type: str | None = None,
        status: str = DEFAULT_PROJECT_STATUS,
    ) -> ProjectContext:
        raw_type = values.get("_project_type")
        has_values_type = raw_type in ("warehouse", "document")
        trusted = project_type is not None or has_values_type
        resolved_type = (
            project_type
            if project_type is not None
            else (raw_type if has_values_type else DEFAULT_PROJECT_TYPE)
        )
        return cls(
            project_id,
            dict(values),
            name,
            resolved_type,
            status,
            _trusted_project_type=trusted,
        )

    @property
    def configured_retrieval_mode(self) -> RetrievalMode:
        return _parse_retrieval_mode(self._values.get(RETRIEVAL_MODE_KEY))

    @property
    def mode_policy(self) -> ModePolicy:
        return parse_mode_policy(self._values.get(MODE_POLICY_KEY))

    @property
    def policy_mode(self) -> RetrievalMode:
        if self.mode_policy == "manual":
            return self.configured_retrieval_mode
        states = self._values.get("_migration_states", {})
        adopted = {
            name for name, entry in states.items() if entry["state"] == "adopted"
        }
        if any(entry["state"] == "degraded" for entry in states.values()):
            return "hybrid"
        if not adopted:
            return "rag"
        admitted = self._values.get("_migration_admitted", frozenset())
        if adopted - admitted:
            return "hybrid"
        return "structured"

    @property
    def structured_categories(self) -> frozenset[str]:
        return parse_structured_categories(self._values.get(STRUCTURED_CATEGORIES_KEY))

    @property
    def coverage_threshold(self) -> float:
        return parse_coverage_threshold(self._values.get(COVERAGE_THRESHOLD_KEY))

    @property
    def migration_max_documents(self) -> int:
        return parse_migration_max_documents(
            self._values.get(MIGRATION_MAX_DOCUMENTS_KEY)
        )

    @cached_property
    def retrieval_gate(self) -> GateSnapshot:
        from .retrieval_gate import assess

        return assess(self)

    @property
    def migration_exclusive(self) -> bool:
        return bool(self._values.get("_migration_exclusive"))

    @property
    def active_structured_categories(self) -> frozenset[str]:
        if self.migration_exclusive:
            if self.mode_policy == "follow_migration":
                states = self._values.get("_migration_states", {})
                return frozenset(
                    name
                    for name in self._values.get("_migration_admitted", ())
                    if states.get(name, {}).get("state") == "adopted"
                )
            return frozenset()
        if evaluation_search_mode(self.project_id, None) is not None:
            return frozenset()
        if self.policy_mode != "structured":
            return frozenset()
        if self.mode_policy == "follow_migration":
            states = self._values.get("_migration_states", {})
            return frozenset(
                name
                for name in self._values.get("_migration_admitted", ())
                if states.get(name, {}).get("state") == "adopted"
            )
        return self.retrieval_gate.admitted_categories

    @property
    def retrieval_mode(self) -> RetrievalMode:
        if self.migration_exclusive:
            if (
                self.mode_policy == "follow_migration"
                and "_migration_states" in self._values
            ):
                return self.policy_mode
            configured = self.configured_retrieval_mode
            return "hybrid" if configured == "structured" else configured
        sample = evaluation_search_mode(self.project_id, None)
        if sample is not None:
            return sample
        configured = self.policy_mode
        if configured == "structured" and not self.active_structured_categories:
            return "hybrid"
        return configured

    def search_mode_before_gate(self, requested: RetrievalMode | None) -> RetrievalMode:
        """Resolve the sampling mode before category gating is applied."""
        configured = self.policy_mode
        if self.migration_exclusive:
            if (
                self.mode_policy == "follow_migration"
                and "_migration_states" in self._values
            ):
                return configured
            configured = self.configured_retrieval_mode
            return "hybrid" if configured == "structured" else configured
        sample = evaluation_search_mode(self.project_id, requested)
        if sample is not None and (
            configured == "hybrid"
            or sample == "structured"
            or evaluation_search_mode(self.project_id, None) is not None
        ):
            return sample
        return configured

    def resolve_retrieval_policy(
        self, requested: RetrievalMode | None = None, category: str | None = None
    ) -> tuple[RetrievalMode, frozenset[str]]:
        mode = self.search_mode_before_gate(requested)
        if mode != "structured":
            return mode, frozenset()
        if (
            not self.migration_exclusive
            and evaluation_search_mode(self.project_id, requested) == "structured"
        ):
            return mode, frozenset({category}) if category is not None else frozenset()
        rollout = self.active_structured_categories
        if not rollout or (category is not None and category not in rollout):
            return "hybrid", frozenset()
        return mode, rollout

    def resolve_retrieval_mode(
        self, requested: RetrievalMode | None = None, category: str | None = None
    ) -> RetrievalMode:
        return self.resolve_retrieval_policy(requested, category)[0]

    def uses_structured_evidence(self, categories: Iterable[str]) -> bool:
        return self.retrieval_mode == "structured" and (
            (
                not self.migration_exclusive
                and evaluation_search_mode(self.project_id, None) == "structured"
            )
            or self.active_structured_categories.issuperset(categories)
        )

    @property
    def rerank_enabled(self) -> bool:
        """Whether rerank is explicitly enabled for this verified warehouse project."""
        trusted = (
            self._trusted_project_type
            if self._trusted_project_type is not None
            else self._values.get("_project_type") in ("warehouse", "document")
        )
        if not trusted or self.project_type != "warehouse":
            return False
        return parse_rerank_enabled(self._values.get(RERANK_ENABLED_KEY))

    @property
    def values(self) -> dict[str, Any]:
        return dict(self._values)

    @property
    def generation(self) -> str:
        return self._values[GENERATION_KEY]

    @property
    def generation_prefix(self) -> str:
        value = self._values.get(GENERATION_PREFIX_KEY)
        if isinstance(value, str) and value:
            return value
        return self.project_id + "_"

    def new_generation(self) -> str:
        """Create a fresh generation name that keeps the project's prefix."""
        prefix = self.generation_prefix
        base = self.generation
        if self.project_id == DEFAULT_PROJECT_ID:
            return base[:30] + "_" + uuid.uuid4().hex
        if not base.startswith(prefix):
            base = prefix + base
        return base[:30] + "_" + uuid.uuid4().hex

    @property
    def source_directory_value(self) -> str | None:
        value = self._values.get(SOURCE_DIRECTORY_KEY)
        return value or None

    @property
    def source_directory(self) -> Path:
        return Path(self._values[SOURCE_DIRECTORY_KEY]).resolve()

    @property
    def generation_retention(self) -> int:
        return int(self._values.get(GENERATION_RETENTION_KEY, "2"))

    @property
    def schedule_interval_seconds(self) -> int:
        if SCHEDULE_INTERVAL_KEY not in self._values:
            return 0
        return int(self._values[SCHEDULE_INTERVAL_KEY])

    @property
    def dimension_value_limit(self) -> str:
        return self._values.get(DIMENSION_VALUE_LIMIT_KEY, "1000")

    @property
    def dimension_value_limit_int(self) -> int:
        return int(self.dimension_value_limit)

    def collection_name(self, generation: str | None = None) -> str:
        return STORAGE_PREFIX + (generation or self.generation)

    @classmethod
    def index_name(cls, name: str) -> str:
        return STORAGE_PREFIX + name

    @classmethod
    def label(cls, name: str) -> str:
        return "SDA" + name

    def plugin_configs(self) -> dict[tuple[str, str], tuple[bool, dict]]:
        return plugin_configs(self.project_id)

    def plugin_config(self, category: str, plugin_id: str) -> tuple[bool, dict] | None:
        return plugin_config(category, plugin_id, self.project_id)

    def upsert_plugin_config(
        self,
        db,
        category: str,
        plugin_id: str,
        enabled: bool,
        parameters: Mapping[str, Any],
    ):
        return upsert_plugin_config(
            db, category, plugin_id, enabled, parameters, self.project_id
        )

    def enqueue_build(self, build_type: str, triggered_by: str, *, notify: bool = True):
        return enqueue_build(
            build_type,
            triggered_by,
            project_id=self.project_id,
            notify=notify,
        )

    def add_queued_build(
        self,
        db,
        build_type: str,
        triggered_by: str,
        correction_proposal_id: str | None = None,
    ) -> int:
        return add_queued_build(
            db,
            build_type,
            triggered_by,
            correction_proposal_id=correction_proposal_id,
            project_id=self.project_id,
        )

    def wake_build_queue(self) -> None:
        wake_build_queue()

    def configure_schedule(self, interval: int) -> None:
        configure_schedule(interval, self.project_id)

    def start_schedule(self) -> None:
        from .scheduler import scheduler

        scheduler.start(self.schedule_interval_seconds, project_id=self.project_id)

    @contextmanager
    def source_repository(self):
        from .source_directory import repository

        directory = self.source_directory_value
        if directory is None:
            raise ValueError("Source directory is not configured")
        with repository(directory) as root:
            yield root


def current_project(
    project_id: str | None = None,
    *,
    request: Any = None,
    token: Any = None,
    conversation: Any = None,
) -> ProjectContext:
    """Load the resolved project's values and metadata."""
    from .migration_category_state import (
        admitted_categories,
        category_states,
        eligible,
        managed_categories,
    )

    resolved = resolve_project_id(
        project_id, request=request, token=token, conversation=conversation
    )
    with sessions()() as db:
        project = db.get(Project, resolved)
        if project is None:
            raise ProjectNotFound(resolved)
        values = _read_settings(db, resolved)
        states = category_states(db, resolved)
        values["_migration_states"] = states
        values["_migration_exclusive"] = bool(managed_categories(states))
    generation = read_generation(resolved, values.get(GENERATION_KEY))
    if generation is not None:
        values[GENERATION_KEY] = generation
    values = normalize_values(values)
    values["_project_type"] = project.type
    context = ProjectContext(
        resolved,
        values,
        project.name,
        project.type,
        project.status,
        _trusted_project_type=True,
    )
    if context.mode_policy == "follow_migration" and any(
        entry["state"] == "adopted" for entry in states.values()
    ):
        with sessions()() as db:
            if eligible(db, resolved, generation, exclusive=True):
                values["_migration_admitted"] = admitted_categories(
                    db, context, generation
                )
    if read_purpose(resolved) == "runtime" and bound_generation(resolved) is None:
        _observe_mode(context)
    return context


def _observe_mode(project: ProjectContext) -> None:
    """Log transitions observed in this process, excluding evaluation samples."""
    mode = project.policy_mode
    if mode == "structured" and not project.active_structured_categories:
        mode = "hybrid"
    with _mode_observations_lock:
        previous = _mode_observations.get(project.project_id)
        _mode_observations[project.project_id] = mode
        if previous is not None and previous != mode:
            reason = (
                "manual_settings"
                if project.mode_policy == "manual"
                else {
                    "rag": "no_adopted",
                    "hybrid": "admission_lost",
                    "structured": "all_admitted",
                }[mode]
            )
            logger.info(
                "retrieval_mode_changed project_id=%s from=%s to=%s reason=%s",
                project.project_id,
                previous,
                mode,
                reason,
            )


def project_status(project_id: str = DEFAULT_PROJECT_ID, db=None) -> str:
    """Return a project's lifecycle status."""
    if db is None:
        with sessions()() as own:
            return project_status(project_id, own)
    project = db.get(Project, project_id)
    if project is None:
        raise ProjectNotFound(project_id)
    return project.status


def project_is_frozen(project_id: str = DEFAULT_PROJECT_ID, db=None) -> bool:
    """Archived and deleting projects reject project-scoped work."""
    try:
        return project_status(project_id, db) in FROZEN_STATUSES
    except ProjectNotFound:
        return True


def project_type(project_id: str | None = None) -> str:
    """Return a project's immutable type, defaulting the default project."""
    resolved = resolve_project_id(project_id)
    if resolved == DEFAULT_PROJECT_ID:
        return DEFAULT_PROJECT_TYPE
    with sessions()() as db:
        project = db.get(Project, resolved)
        if project is None:
            raise ProjectNotFound(resolved)
        return project.type


def from_values(
    values: Mapping[str, Any],
    project_id: str | None = None,
    *,
    name: str = DEFAULT_PROJECT_NAME,
    project_type: str | None = None,
    status: str = DEFAULT_PROJECT_STATUS,
) -> ProjectContext:
    resolved = project_id or values.get("_project_id") or DEFAULT_PROJECT_ID
    return ProjectContext.from_values(
        values,
        resolved,
        name=name,
        project_type=project_type,
        status=status,
    )


def with_generation(values: Mapping[str, Any], generation: str) -> dict[str, Any]:
    """Return a copy of settings values aimed at another generation."""
    result = dict(values)
    result[GENERATION_KEY] = generation
    return result


def with_source_directory(
    values: Mapping[str, Any], directory: str | Path
) -> dict[str, Any]:
    """Return a copy of settings values aimed at an isolated source working copy."""
    result = dict(values)
    result[SOURCE_DIRECTORY_KEY] = str(Path(directory).resolve())
    return result


def index_name(name: str) -> str:
    return ProjectContext.index_name(name)


def label(name: str) -> str:
    return ProjectContext.label(name)


def source_directory_value(project_id: str | None = None) -> str | None:
    resolved = resolve_project_id(project_id)
    with sessions()() as db:
        if resolved != DEFAULT_PROJECT_ID:
            row = db.get(ProjectSetting, (resolved, SOURCE_DIRECTORY_KEY))
            return row.value if row is not None and row.value else None
        row = db.get(Setting, SOURCE_DIRECTORY_KEY)
        return row.value if row is not None and row.value else None


def projects_root() -> Path:
    configured = os.environ.get(PROJECTS_ROOT_ENV)
    if configured:
        return Path(configured).expanduser().resolve()
    database = Path(os.environ.get("DATAAGENT_DB_PATH", "data/app.db"))
    return database.expanduser().resolve().parent / "projects"


def project_source_directory(project_id: str) -> Path:
    return projects_root() / project_id / "source"


def candidate_generations_dir(project_id: str) -> Path:
    """Directory holding isolated temporary working copies for candidate generations."""
    return projects_root() / project_id / ".candidates"


def project_eval_directory(project_id: str) -> Path:
    """Return the source-isolated eval directory for a project."""
    root = projects_root().resolve()
    project_dir = (root / project_id).resolve()
    if project_dir.parent != root or project_dir == root:
        raise ValueError(f"Invalid project directory for eval questions: {project_id}")
    return project_dir / "eval"


def eval_questions_path(project_id: str) -> Path:
    """Return the per-project questions.yaml path, verified outside source_directory."""
    target = (project_eval_directory(project_id) / "questions.yaml").resolve()
    candidates = [project_source_directory(project_id)]
    configured_source = source_directory_value(project_id)
    if configured_source:
        candidates.append(Path(configured_source))
    if project_id == DEFAULT_PROJECT_ID and os.environ.get("DATAAGENT_SOURCE_DIR"):
        candidates.append(Path(os.environ["DATAAGENT_SOURCE_DIR"]))
    for source_path in candidates:
        source_root = source_path.expanduser().resolve()
        if target == source_root or target.is_relative_to(source_root):
            raise RuntimeError(
                f"Eval questions path {target} must stay isolated outside source directory {source_root}"
            )
    return target


def delete_project_eval_directory(project_id: str) -> None:
    """Remove a project's source-isolated eval directory if present."""
    eval_dir = project_eval_directory(project_id)
    if eval_dir.is_symlink():
        eval_dir.unlink()
    elif eval_dir.exists():
        shutil.rmtree(eval_dir)


def generation_access_error(row: KnowledgeGeneration, project_id: str) -> str | None:
    if row.project_id != project_id:
        return "Generation belongs to another project"
    if row.deleting:
        return "Generation is being deleted"
    return None


def successful_generation_build(db: Session, row: KnowledgeGeneration) -> Build | None:
    if not row.build_id:
        return None
    build = db.get(Build, row.build_id)
    if (
        build is not None
        and build.status == "succeeded"
        and build.project_id == row.project_id
        and build.generation == row.name
    ):
        return build
    return None


def _generation_is_readable(
    db: Session,
    project_id: str,
    generation: str,
    *,
    allow_candidate: bool,
    allow_legacy: bool = False,
) -> bool:
    row = db.get(KnowledgeGeneration, generation)
    if row is None or generation_access_error(row, project_id) is not None:
        return False
    lifecycle = db.get(MigrationGenerationState, (project_id, generation))
    if lifecycle is not None and lifecycle.abandoned_at is not None:
        return False
    if row.build_id is None:
        # 0009 registered the default project's current generation. 0010
        # left both fields NULL when no matching successful build existed.
        if (
            not allow_legacy
            or project_id != DEFAULT_PROJECT_ID
            or row.created_at is not None
        ):
            return False
        pointer = generation_pointer(db, project_id)
        setting = db.get(Setting, GENERATION_KEY)
        if (
            pointer is None
            or pointer.generation != generation
            or setting is None
            or setting.value != generation
        ):
            return False
        # Older incremental attempts recorded the input generation before
        # planning. The in-place writer persisted affected_files before writes.
        latest = (
            db.query(Build)
            .filter(
                Build.project_id == project_id,
                Build.generation == generation,
                or_(
                    Build.build_type.is_distinct_from("incremental"),
                    Build.status == "succeeded",
                    Build.affected_files.is_not(None),
                ),
            )
            .order_by(Build.id.desc())
            .first()
        )
        return latest is None or latest.status == "succeeded"
    if row.build_id == 0:
        return allow_candidate
    return successful_generation_build(db, row) is not None


def generation_is_readable(project_id: str, generation: str) -> bool:
    """Check the resolved generation before querying a knowledge store."""
    with sessions()() as db:
        return _generation_is_readable(
            db,
            project_id,
            generation,
            allow_candidate=bound_generation(project_id) == generation,
            allow_legacy=True,
        )


def generation_is_built(project_id: str, generation: str) -> bool:
    """Check an explicitly requested evaluation generation before binding it."""
    with sessions()() as db:
        return _generation_is_readable(db, project_id, generation, allow_candidate=True)


def recover_projects() -> None:
    """Remove half-created project directories and restore missing source dirs."""
    root = projects_root()
    if not root.exists():
        return
    with sessions()() as db:
        known = {row.id: row.status for row in db.query(Project).all()}
    for entry in root.iterdir():
        if not entry.is_dir() or entry.is_symlink():
            continue
        if entry.name.startswith(".creating-"):
            shutil.rmtree(entry, ignore_errors=True)
            continue
        status = known.get(entry.name)
        if status is None:
            try:
                entry.rmdir()
            except OSError:
                pass
            continue
        if status == DELETING_STATUS:
            shutil.rmtree(entry, ignore_errors=True)
            continue
        if entry.name != DEFAULT_PROJECT_ID:
            source = entry / "source"
            if not source.exists():
                source.mkdir(parents=True, exist_ok=True)
    for project_id, status in known.items():
        if project_id == DEFAULT_PROJECT_ID or status == DELETING_STATUS:
            continue
        project_source_directory(project_id).mkdir(parents=True, exist_ok=True)
    try:
        root.rmdir()
    except OSError:
        pass


def plugin_configs(
    project_id: str = DEFAULT_PROJECT_ID,
) -> dict[tuple[str, str], tuple[bool, dict]]:
    with sessions()() as db:
        return {
            (row.category, row.plugin_id): (row.enabled, json.loads(row.parameters))
            for row in db.query(PluginConfig)
            .filter(PluginConfig.project_id == project_id)
            .all()
        }


def plugin_intervals(category: str, plugin_id: str) -> dict[str, int]:
    """Enabled intervals for one plugin, keyed by project id."""
    with sessions()() as db:
        rows = (
            db.query(PluginConfig)
            .filter(
                PluginConfig.category == category,
                PluginConfig.plugin_id == plugin_id,
                PluginConfig.enabled.is_(True),
            )
            .all()
        )
    result = {}
    for row in rows:
        try:
            parameters = json.loads(row.parameters)
        except (TypeError, ValueError):
            continue
        value = parameters.get("interval_seconds", 0)
        if isinstance(value, int) and value > 0:
            result[row.project_id] = value
    return result


def plugin_config(
    category: str,
    plugin_id: str,
    project_id: str = DEFAULT_PROJECT_ID,
) -> tuple[bool, dict] | None:
    with sessions()() as db:
        row = db.get(PluginConfig, (project_id, category, plugin_id))
        if row is None:
            return None
        return row.enabled, json.loads(row.parameters)


def upsert_plugin_config(
    db,
    category: str,
    plugin_id: str,
    enabled: bool,
    parameters: Mapping[str, Any],
    project_id: str = DEFAULT_PROJECT_ID,
):
    row = db.get(PluginConfig, (project_id, category, plugin_id))
    if row is None:
        row = PluginConfig(
            project_id=project_id,
            category=category,
            plugin_id=plugin_id,
            enabled=enabled,
            parameters=json.dumps(parameters),
        )
        db.add(row)
    else:
        row.enabled = enabled
        row.parameters = json.dumps(parameters)
    return row


def delete_plugin_configs(db, project_id: str) -> None:
    """Remove every adapter/puller configuration row owned by a project."""
    db.query(PluginConfig).filter(PluginConfig.project_id == project_id).delete(
        synchronize_session=False
    )


def plugin_secret(project_id: str, key: str) -> str | None:
    """Read a project-scoped plugin secret, falling back to the legacy global row."""
    with sessions()() as db:
        row = db.get(ProjectSetting, (project_id, key))
        if row is None and project_id == DEFAULT_PROJECT_ID:
            row = db.get(Setting, key)
        return row.value if row is not None else None


def set_plugin_secret(db, project_id: str, key: str, value: str | None) -> None:
    row = db.get(ProjectSetting, (project_id, key))
    legacy = db.get(Setting, key) if project_id == DEFAULT_PROJECT_ID else None
    if not value:
        if row is not None:
            db.delete(row)
        if legacy is not None:
            db.delete(legacy)
        return
    if row is None:
        db.add(ProjectSetting(project_id=project_id, key=key, value=value))
    else:
        row.value = value
    if project_id == DEFAULT_PROJECT_ID:
        if legacy is None:
            db.add(Setting(key=key, value=value))
        else:
            legacy.value = value


def add_queued_build(
    db,
    build_type: str,
    triggered_by: str,
    correction_proposal_id: str | None = None,
    project_id: str = DEFAULT_PROJECT_ID,
) -> int:
    from .build_queue import add_queued_build as _add_queued_build

    return _add_queued_build(
        db,
        build_type,
        triggered_by,
        correction_proposal_id=correction_proposal_id,
        project_id=project_id,
    )


def enqueue_build(
    build_type: str,
    triggered_by: str,
    *,
    project_id: str = DEFAULT_PROJECT_ID,
    notify: bool = True,
    dedupe: bool = False,
) -> int:
    # Scheduled requests use dedupe; explicit requests can release a held batch.
    if not dedupe:
        from .auto_build import enqueue_manual_build

        build_id = enqueue_manual_build(project_id, build_type, triggered_by)
        if notify:
            wake_build_queue()
        return build_id

    from .build_queue import enqueue_build as _enqueue_build

    return _enqueue_build(
        build_type,
        triggered_by,
        project_id=project_id,
        notify=notify,
        dedupe=dedupe,
    )


def wake_build_queue() -> None:
    from .build_queue import build_queue

    build_queue.enqueue()


def parse_proposal_suppression_cooldown_days(raw: str | None) -> int:
    """Parse the API value, with missing and empty values restoring the default."""
    if raw is None or raw == "":
        return DEFAULT_PROPOSAL_SUPPRESSION_COOLDOWN_DAYS
    if raw.isascii() and raw.isdigit():
        digits = raw.lstrip("0") or "0"
        if len(digits) <= 4 and (days := int(digits)) <= 3650:
            return days
    raise ValueError("Invalid proposal suppression cooldown")


def read_proposal_suppression_cooldown_days(db, project_id: str) -> int:
    raw = read_project_setting_value(
        db, project_id, PROPOSAL_SUPPRESSION_COOLDOWN_DAYS_KEY
    )
    try:
        return parse_proposal_suppression_cooldown_days(raw)
    except ValueError:
        return DEFAULT_PROPOSAL_SUPPRESSION_COOLDOWN_DAYS


def read_project_setting_value(db, project_id: str, key: str) -> str | None:
    if project_id == DEFAULT_PROJECT_ID:
        row = db.get(Setting, key)
    else:
        row = db.get(ProjectSetting, (project_id, key))
    return row.value if row is not None else None


def ontology_auto_apply_enabled(db, project_id: str) -> bool:
    row = db.get(ProjectSetting, (project_id, ONTOLOGY_AUTO_APPLY_ENABLED_KEY))
    raw = (
        row.value
        if row is not None
        else read_project_setting_value(db, project_id, ONTOLOGY_AUTO_APPLY_ENABLED_KEY)
    )
    return (
        raw is None
        or not raw.strip()
        or raw.strip().lower() in {"true", "1", "on", "yes"}
    )


def ontology_auto_apply_batch_limit(db) -> int:
    row = db.get(Setting, ONTOLOGY_AUTO_APPLY_BATCH_LIMIT_KEY)
    raw = (
        row.value
        if row is not None
        else os.environ.get("DATAAGENT_ONTOLOGY_AUTO_APPLY_BATCH_LIMIT")
    )
    if raw is None or not raw.strip():
        return DEFAULT_ONTOLOGY_AUTO_APPLY_BATCH_LIMIT
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def write_project_setting_value(
    db, project_id: str, key: str, value: str | None
) -> None:
    if project_id == DEFAULT_PROJECT_ID:
        row = db.get(Setting, key)
        if value is None:
            if row is not None:
                db.delete(row)
        elif row is None:
            db.add(Setting(key=key, value=value))
        else:
            row.value = value
        return
    row = db.get(ProjectSetting, (project_id, key))
    if value is None:
        if row is not None:
            db.delete(row)
    elif row is None:
        db.add(ProjectSetting(project_id=project_id, key=key, value=value))
    else:
        row.value = value


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except ValueError:
        return None


@dataclass(frozen=True)
class BuildScheduleState:
    project_id: str
    interval_seconds: int
    enabled: bool
    schedule_cron: str | None
    timezone: str
    last_triggered_at: datetime | None
    created_at: datetime | None
    legacy_interval: bool
    next_run_at: datetime | None


def read_build_schedule(
    db, project_id: str, *, now_utc: datetime | None = None
) -> BuildScheduleState:
    from .scheduler import next_scheduled_slot, validate_timezone

    raw_interval = read_project_setting_value(db, project_id, SCHEDULE_INTERVAL_KEY)
    interval = int(raw_interval) if raw_interval else 0
    raw_enabled = read_project_setting_value(db, project_id, SCHEDULE_ENABLED_KEY)
    raw_cron = read_project_setting_value(db, project_id, SCHEDULE_CRON_KEY)
    schedule_cron = (raw_cron or "").strip() or None
    raw_tz = read_project_setting_value(db, project_id, SCHEDULE_TIMEZONE_KEY)
    try:
        tz = validate_timezone(raw_tz)
    except ValueError:
        tz = "Asia/Shanghai"
    enabled = raw_enabled == "1" and schedule_cron is not None
    legacy_interval = interval > 0 and raw_enabled is None and schedule_cron is None
    last_triggered = _parse_iso_dt(
        read_project_setting_value(db, project_id, SCHEDULE_LAST_TRIGGERED_AT_KEY)
    )
    updated_at = _parse_iso_dt(
        read_project_setting_value(db, project_id, SCHEDULE_UPDATED_AT_KEY)
    )
    next_run: datetime | None = None
    if enabled and schedule_cron:
        try:
            next_run = next_scheduled_slot(
                schedule_cron, tz, now_utc or datetime.now(UTC)
            )
        except ValueError:
            next_run = None
    return BuildScheduleState(
        project_id=project_id,
        interval_seconds=interval,
        enabled=enabled,
        schedule_cron=schedule_cron,
        timezone=tz,
        last_triggered_at=last_triggered,
        created_at=updated_at,
        legacy_interval=legacy_interval,
        next_run_at=next_run,
    )


def save_build_schedule(
    db,
    project_id: str,
    *,
    enabled: bool | None = None,
    schedule_cron: str | None = None,
    cron_provided: bool = False,
    timezone: str | None = None,
    tz_provided: bool = False,
    now_utc: datetime | None = None,
) -> BuildScheduleState:
    from .scheduler import normalize_schedule_cron, validate_timezone

    current = read_build_schedule(db, project_id, now_utc=now_utc)
    next_enabled = current.enabled if enabled is None else bool(enabled)
    next_cron = (
        normalize_schedule_cron(schedule_cron)
        if cron_provided
        else current.schedule_cron
    )
    next_tz = validate_timezone(timezone) if tz_provided else current.timezone
    if next_enabled and not next_cron:
        raise ValueError("启用定时增量构建时必须填写 Cron 表达式")

    now_norm = (now_utc or datetime.now(UTC)).astimezone(UTC)
    write_project_setting_value(db, project_id, SCHEDULE_INTERVAL_KEY, "0")
    write_project_setting_value(
        db, project_id, SCHEDULE_ENABLED_KEY, "1" if next_enabled else "0"
    )
    write_project_setting_value(db, project_id, SCHEDULE_CRON_KEY, next_cron)
    write_project_setting_value(db, project_id, SCHEDULE_TIMEZONE_KEY, next_tz)
    write_project_setting_value(
        db, project_id, SCHEDULE_UPDATED_AT_KEY, now_norm.isoformat()
    )
    if next_enabled and (
        not current.enabled
        or next_cron != current.schedule_cron
        or next_tz != current.timezone
    ):
        write_project_setting_value(
            db, project_id, SCHEDULE_LAST_TRIGGERED_AT_KEY, now_norm.isoformat()
        )
    return read_build_schedule(db, project_id, now_utc=now_norm)


def mark_build_schedule_triggered(db, project_id: str, triggered_at: datetime) -> None:
    write_project_setting_value(
        db,
        project_id,
        SCHEDULE_LAST_TRIGGERED_AT_KEY,
        triggered_at.astimezone(UTC).isoformat(),
    )


def scheduled_cron_projects(
    db, *, now_utc: datetime | None = None
) -> list[BuildScheduleState]:
    project_ids = [
        row.id
        for row in db.query(Project).filter(Project.status == ACTIVE_STATUS).all()
    ]
    if DEFAULT_PROJECT_ID not in project_ids:
        default_row = db.get(Project, DEFAULT_PROJECT_ID)
        if default_row is not None and default_row.status == ACTIVE_STATUS:
            project_ids.append(DEFAULT_PROJECT_ID)
    items: list[BuildScheduleState] = []
    for project_id in sorted(set(project_ids)):
        state = read_build_schedule(db, project_id, now_utc=now_utc)
        if state.enabled and state.schedule_cron:
            items.append(state)
    return items


def schedule_interval(project_id: str = DEFAULT_PROJECT_ID) -> int:
    with sessions()() as db:
        raw = read_project_setting_value(db, project_id, SCHEDULE_INTERVAL_KEY)
        return int(raw) if raw else 0


def project_schedule_intervals() -> dict[str, int]:
    """Read every project's interval; a broken project does not hide the others."""
    with sessions()() as db:
        project_ids = [row.id for row in db.query(Project).all()]
    result = {DEFAULT_PROJECT_ID: schedule_interval(DEFAULT_PROJECT_ID)}
    for project_id in project_ids:
        if project_id == DEFAULT_PROJECT_ID:
            continue
        try:
            result[project_id] = schedule_interval(project_id)
        except Exception:
            import logging

            logging.getLogger(__name__).exception(
                "Could not read schedule for project %s", project_id
            )
            result[project_id] = 0
    return result


def configure_schedule(interval: int, project_id: str = DEFAULT_PROJECT_ID) -> None:
    from .scheduler import scheduler

    scheduler.configure(interval, project_id=project_id)


def start_schedule() -> None:
    from .scheduler import scheduler

    intervals = project_schedule_intervals()
    scheduler.start(intervals.pop(DEFAULT_PROJECT_ID, 0))
    for project_id, interval in intervals.items():
        scheduler.configure(interval, project_id=project_id)
