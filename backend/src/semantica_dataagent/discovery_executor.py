"""Controlled read-only discovery SQL and audited gateway execution."""

from __future__ import annotations

import asyncio
import inspect
import os
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import TYPE_CHECKING, Any, Literal, TypedDict

import sqlglot
from fastapi import HTTPException
from sqlglot import exp

from . import query_api as _query_api
from .crypto import decrypt
from .db import PersonalDtbToken, QueryAudit, sessions
from .discovery_filters import (
    DiscoveryFilterConfigError,
    validate_discovery_filter,
    validate_exclude_sources_caller,
)
from .dtb_ai_gateway import column_names
from .dtb_auth import authentication_failed
from .failure_diagnostics import safe_dtb_category
from .plugins import ExecutorAuthenticationError, ExecutorError
from .project_context import (
    DEFAULT_DISCOVERY_FETCH_TIMEOUT_SECONDS,
    DISCOVERY_PRESET_VERSION,
    DISCOVERY_PRESETS,
    DTB_AUDIT_DISCOVERY_PRESET,
    is_valid_sql_identifier,
    is_valid_status_literal,
    is_valid_table_identifier,
)
from .query_api import _config as _executor_config
from .query_api import _validate_sql as _validate_readonly_query

if TYPE_CHECKING:
    from .query_history_miner import QueryHistorySample

_HISTORY_FETCH_AUDIT_KIND = "discovery_history_service_account"
_HISTORY_SAMPLE_MAX_BYTES = 32 * 1024 * 1024
_HISTORY_ROW_MAX_BYTES = 16 * 1024

_ORIG_EXECUTOR_CONFIG = _executor_config

_EXTRA_FORBIDDEN_NODES = tuple(
    node
    for node in (
        getattr(exp, "Transaction", None),
        getattr(exp, "Commit", None),
        getattr(exp, "Rollback", None),
        getattr(exp, "Pragma", None),
        getattr(exp, "Use", None),
        getattr(exp, "Set", None),
    )
    if node is not None
)


class DiscoveryExecutionError(RuntimeError):
    """Sanitized discovery execution error; never exposes raw external platform text or secrets."""

    def __init__(
        self,
        detail: str,
        *,
        status_code: int = 502,
        category: str = "unknown",
    ):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.category = category


class DiscoverySqlValidationError(DiscoveryExecutionError):
    """Raised when a discovery identifier, value, or generated SQL fails safety validation."""

    def __init__(self, detail: str):
        super().__init__(detail, status_code=422, category="invalid_sql")


class DiscoveryTokenMissingError(DiscoveryExecutionError):
    """Raised when the triggering caller has not configured a personal AI Gov Dev Key."""

    def __init__(self, detail: str = "请先在个人设置中保存 AI Gov Dev Key"):
        super().__init__(detail, status_code=400, category="missing_token")


class DiscoveryHistoryKeyMissingError(DiscoveryExecutionError):
    def __init__(self):
        super().__init__(
            "查询历史服务账号未配置，请联系管理员设置 GATEWAY_AGENT_KEY",
            status_code=503,
            category="missing_token",
        )


class DiscoveryAuthenticationError(DiscoveryExecutionError):
    """Raised when the gateway rejects the credential (401)."""

    def __init__(self, detail: str = "AI Gov Dev Key 失效，请在个人设置中更新"):
        super().__init__(detail, status_code=401, category="authentication")


class DiscoveryExecutorUnavailableError(DiscoveryExecutionError):
    """Raised when no valid DTB executor plugin is enabled."""

    def __init__(
        self,
        detail: str = "当前项目尚未启用查询执行器，仅支持知识问答",
        *,
        status_code: int = 503,
    ):
        super().__init__(
            detail, status_code=status_code, category="executor_unavailable"
        )


class DiscoveryTimeoutError(DiscoveryExecutionError):
    """Raised when a controlled discovery query exceeds its timeout budget."""

    def __init__(self, detail: str = "DTB 查询超时"):
        super().__init__(detail, status_code=504, category="timeout")


@dataclass(frozen=True)
class DiscoveryQueryResult:
    """Result returned by a single audited read-only DTB query."""

    audit_id: str
    sql: str
    columns: list[str]
    rows: list[list[Any]]
    total_rows: int
    elapsed_ms: int


@dataclass(frozen=True)
class QueryHistoryRecord:
    """Normalized raw query-history row prior to SQL scrubbing and fingerprinting."""

    sql: str
    status: str | None = None
    executed_at: str | None = None
    database: str | None = None
    caller: str | None = None
    dialect: str | None = None


class DiscoveryStageCount(TypedDict):
    count: int | Literal["未知"]
    of: int | Literal["未知"]


@dataclass(frozen=True)
class QueryHistoryFetchResult:
    """Bounded service-account sample and its pre-compression row counts."""

    audit_id: str
    sql: str
    records: list[QueryHistorySample]
    raw_row_count: int
    elapsed_ms: int
    stage_counts: dict[str, DiscoveryStageCount] = dataclass_field(default_factory=dict)


def validate_sql_identifier(value: Any, label: str = "标识符") -> str:
    """Validate a single SQL column/table segment against the strict identifier allowlist."""
    if not is_valid_sql_identifier(value):
        raise DiscoverySqlValidationError(f"{label}不合法")
    return str(value)


def validate_table_identifier(
    value: Any, label: str = "源表名"
) -> tuple[str | None, str | None, str]:
    """Validate a 1-, 2-, or 3-part SQL table identifier and return (catalog, db, table)."""
    if not is_valid_table_identifier(value):
        raise DiscoverySqlValidationError(f"{label}不合法")
    parts = str(value).split(".")
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    if len(parts) == 2:
        return None, parts[0], parts[1]
    return None, None, parts[0]


def validate_status_literal(value: Any) -> str:
    """Validate a status filter literal value against the strict allowlist."""
    if not is_valid_status_literal(value):
        raise DiscoverySqlValidationError("成功状态过滤值不合法")
    return str(value)


def build_table_node(table_identifier: str, *, alias: str | None = None) -> exp.Table:
    """Build a quoted sqlglot Table AST node strictly from allowlisted identifiers."""
    catalog, database, name = validate_table_identifier(table_identifier)
    alias_node = (
        exp.TableAlias(
            this=exp.Identifier(
                this=validate_sql_identifier(alias, "表别名"), quoted=True
            )
        )
        if alias is not None
        else None
    )
    return exp.Table(
        this=exp.Identifier(this=name, quoted=True),
        db=exp.Identifier(this=database, quoted=True) if database else None,
        catalog=exp.Identifier(this=catalog, quoted=True) if catalog else None,
        alias=alias_node,
    )


def build_column_node(
    column_name: str, *, table_alias: str | None = None
) -> exp.Column:
    """Build a quoted sqlglot Column AST node strictly from allowlisted identifiers."""
    col = validate_sql_identifier(column_name, "列名")
    if table_alias is not None:
        tbl = validate_sql_identifier(table_alias, "表别名")
        return exp.column(
            exp.Identifier(this=col, quoted=True),
            table=exp.Identifier(this=tbl, quoted=True),
        )
    return exp.column(exp.Identifier(this=col, quoted=True))


def _validate_int_in_range(value: Any, *, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DiscoverySqlValidationError(f"{name} 必须为整数")
    if not (minimum <= value <= maximum):
        raise DiscoverySqlValidationError(f"{name} 超出允许范围 [{minimum}, {maximum}]")
    return value


def ensure_readonly_select_sql(
    sql: str,
    *,
    dialect: str = "doris",
    require_limit: bool = True,
) -> exp.Query:
    """Verify a SQL string is a single read-only SELECT/WITH query (with optional LIMIT)."""
    if not isinstance(sql, str) or not sql.strip():
        raise DiscoverySqlValidationError("SQL 不能为空")
    try:
        tree = _validate_readonly_query(sql)
    except HTTPException as exc:
        raise DiscoverySqlValidationError(str(exc.detail)) from None

    # Double-check with explicit dialect if different from default doris.
    if dialect != "doris":
        try:
            parsed = sqlglot.parse(sql, read=dialect)
        except sqlglot.errors.SqlglotError:
            raise DiscoverySqlValidationError("SQL 无法解析") from None
        if len(parsed) != 1 or not isinstance(parsed[0], exp.Query):
            raise DiscoverySqlValidationError("仅允许单一只读 SELECT 查询")
        tree = parsed[0]

    for node in tree.walk():
        if isinstance(
            node,
            (exp.DML, exp.DDL, exp.Command, exp.Into, exp.Lock)
            + _EXTRA_FORBIDDEN_NODES,
        ):
            raise DiscoverySqlValidationError("仅允许只读 SELECT 查询")

    if require_limit:
        limit_node = tree.args.get("limit")
        if limit_node is None:
            raise DiscoverySqlValidationError("只读查询必须包含明确的 LIMIT 上限")
        limit_expr = limit_node.expression
        if not isinstance(limit_expr, exp.Literal) or limit_expr.is_string:
            raise DiscoverySqlValidationError("LIMIT 必须为正整数常量")
        try:
            limit_val = int(limit_expr.this)
        except (TypeError, ValueError):
            raise DiscoverySqlValidationError("LIMIT 必须为正整数常量") from None
        if limit_val <= 0:
            raise DiscoverySqlValidationError("LIMIT 必须大于 0")
    return tree


_COMPARISON_PREDICATES = {"=": exp.EQ, "!=": exp.NEQ}


def _filter_literal(value: str | int) -> exp.Literal:
    if isinstance(value, str):
        return exp.Literal.string(value)
    return exp.Literal.number(value)


def _filter_predicate(column: str, operator: str, value: Any) -> exp.Expression:
    node = build_column_node(column)
    if operator in _COMPARISON_PREDICATES:
        return _COMPARISON_PREDICATES[operator](
            this=node, expression=_filter_literal(value)
        )
    if operator == "IN":
        return exp.In(this=node, expressions=[_filter_literal(item) for item in value])
    is_null = exp.Is(this=node, expression=exp.Null())
    return exp.Not(this=is_null) if operator == "IS NOT NULL" else is_null


def _dtb_audit_predicates(
    cutoff: datetime, anchor: datetime
) -> tuple[exp.Expression, ...]:
    # day_num is assumed to be a UTC YYYYMMDD string until the D3 verification.
    error = build_column_node("error_message")
    return (
        exp.GTE(
            this=build_column_node("day_num"),
            expression=exp.Literal.string(cutoff.strftime("%Y%m%d")),
        ),
        exp.LTE(
            this=build_column_node("day_num"),
            expression=exp.Literal.string(anchor.strftime("%Y%m%d")),
        ),
        exp.or_(
            exp.Is(this=error, expression=exp.Null()),
            exp.EQ(
                this=exp.Length(this=error.copy()), expression=exp.Literal.number(0)
            ),
        ),
    )


def _doris_audit_predicate(sql_column: str) -> exp.Expression:
    statement = build_column_node(sql_column)
    handshake = exp.And(
        this=exp.Like(
            this=statement, expression=exp.Literal.string("/* mysql-connector%")
        ),
        expression=exp.Like(
            this=statement.copy(), expression=exp.Literal.string("%@@session.%")
        ),
    )
    # A NULL statement makes the predicate UNKNOWN, so WHERE drops it.
    return exp.Not(this=exp.Paren(this=handshake))


def _build_query_history_select(
    config: Mapping[str, Any],
    *,
    now: datetime | None = None,
    database_filter: str | Sequence[str] | None = None,
    window: tuple[datetime, datetime] | None = None,
) -> tuple[exp.Select, datetime, datetime, int]:
    """Build the common projections and validated filters for history reads."""
    source_table = config.get("source_table")
    table_node = build_table_node(str(source_table or ""))

    sql_col = validate_sql_identifier(config.get("sql_column"), "SQL 文本列")
    status_col = validate_sql_identifier(config.get("status_column"), "执行状态列")
    time_col = validate_sql_identifier(config.get("time_column"), "时间/分区列")

    raw_db_col = config.get("database_column")
    db_col = (
        validate_sql_identifier(raw_db_col, "库名列")
        if raw_db_col not in (None, "")
        else None
    )
    raw_caller_col = config.get("caller_column")
    caller_col = (
        validate_sql_identifier(raw_caller_col, "调用方列")
        if raw_caller_col not in (None, "")
        else None
    )
    raw_dialect_col = config.get("dialect_column")
    dialect_col = (
        validate_sql_identifier(raw_dialect_col, "方言列")
        if raw_dialect_col not in (None, "")
        else None
    )

    preset_version = config.get("preset_version")
    preset = config.get("preset")
    if "preset_version" in config:
        if preset_version != DISCOVERY_PRESET_VERSION:
            raise DiscoverySqlValidationError("历史查询预设版本无效")
        if not isinstance(preset, str) or preset not in DISCOVERY_PRESETS:
            raise DiscoverySqlValidationError("历史查询预设无效")
    if preset_version is not None or preset == DTB_AUDIT_DISCOVERY_PRESET:
        for field in ("extra_filters", "exclude_sources"):
            if field not in config:
                raise DiscoverySqlValidationError(f"历史查询配置缺少 {field}")

    try:
        extra_filters = validate_discovery_filter(
            "extra_filters", config.get("extra_filters", [])
        )
        exclude_sources = validate_discovery_filter(
            "exclude_sources", config.get("exclude_sources", [])
        )
        validate_exclude_sources_caller(exclude_sources, caller_col)
    except DiscoveryFilterConfigError as exc:
        raise DiscoverySqlValidationError(str(exc)) from None

    raw_statuses = config.get("success_statuses")
    if not isinstance(raw_statuses, Sequence) or isinstance(raw_statuses, (str, bytes)):
        raise DiscoverySqlValidationError("success_statuses 必须为非空状态列表")
    statuses: list[str] = []
    seen_statuses: set[str] = set()
    for item in raw_statuses:
        validated = validate_status_literal(item)
        if validated not in seen_statuses:
            seen_statuses.add(validated)
            statuses.append(validated)
    if not statuses or len(statuses) > 20:
        raise DiscoverySqlValidationError(
            "success_statuses 必须包含 1 到 20 个合法状态值"
        )

    lookback_days = _validate_int_in_range(
        config.get("lookback_days", 7),
        name="lookback_days",
        minimum=1,
        maximum=90,
    )
    max_queries = _validate_int_in_range(
        config.get("max_queries", 5000),
        name="max_queries",
        minimum=50,
        maximum=20000,
    )

    projections: list[exp.Expression] = [
        exp.alias_(
            build_column_node(sql_col),
            exp.Identifier(this="sql_text", quoted=True),
        ),
        exp.alias_(
            build_column_node(status_col),
            exp.Identifier(this="exec_status", quoted=True),
        ),
        exp.alias_(
            build_column_node(time_col),
            exp.Identifier(this="exec_time", quoted=True),
        ),
    ]
    if db_col is not None:
        projections.append(
            exp.alias_(
                build_column_node(db_col),
                exp.Identifier(this="database_name", quoted=True),
            )
        )
    if caller_col is not None:
        projections.append(
            exp.alias_(
                build_column_node(caller_col),
                exp.Identifier(this="caller", quoted=True),
            )
        )
    if dialect_col is not None:
        projections.append(
            exp.alias_(
                build_column_node(dialect_col),
                exp.Identifier(this="dialect", quoted=True),
            )
        )

    anchor = now if now is not None else datetime.now(UTC)
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=UTC)
    else:
        anchor = anchor.astimezone(UTC)
    cutoff = anchor - timedelta(days=lookback_days)
    if window is not None:
        cutoff, anchor = window

    query = exp.select(*projections).from_(table_node)
    query = query.where(_history_time_bound(time_col, cutoff, exp.GTE))
    if window is not None:
        query = query.where(_history_time_bound(time_col, anchor, exp.LT))
    if len(statuses) == 1:
        query = query.where(
            exp.EQ(
                this=build_column_node(status_col),
                expression=exp.Literal.string(statuses[0]),
            )
        )
    else:
        query = query.where(
            exp.In(
                this=build_column_node(status_col),
                expressions=[exp.Literal.string(st) for st in statuses],
            )
        )

    if database_filter is not None and db_col is not None:
        raw_dbs = (
            [database_filter]
            if isinstance(database_filter, str)
            else list(database_filter)
        )
        validated_dbs = [validate_sql_identifier(d, "库名过滤") for d in raw_dbs]
        if len(validated_dbs) == 1:
            query = query.where(
                exp.EQ(
                    this=build_column_node(db_col),
                    expression=exp.Literal.string(validated_dbs[0]),
                )
            )
        elif validated_dbs:
            query = query.where(
                exp.In(
                    this=build_column_node(db_col),
                    expressions=[exp.Literal.string(d) for d in validated_dbs],
                )
            )

    if config.get("preset") == DTB_AUDIT_DISCOVERY_PRESET:
        last_partition_time = (
            anchor - timedelta(seconds=1) if window is not None else anchor
        )
        query = query.where(*_dtb_audit_predicates(cutoff, last_partition_time))
    elif preset == "doris_audit_log":
        query = query.where(_doris_audit_predicate(sql_col))
    query = query.where(*(_filter_predicate(*item) for item in extra_filters))
    if exclude_sources and caller_col is not None:
        # Retain unknown callers and compare the supplied source names verbatim.
        caller = build_column_node(caller_col)
        excluded = exp.In(
            this=caller.copy(),
            expressions=[exp.Literal.string(value) for value in exclude_sources],
        )
        query = query.where(
            exp.or_(exp.Is(this=caller, expression=exp.Null()), exp.Not(this=excluded))
        )

    return query, cutoff, anchor, max_queries


def _history_time_bound(
    column: str, instant: datetime, operator: type[exp.GTE | exp.LT]
) -> exp.Expression:
    return operator(
        this=build_column_node(column),
        expression=exp.Literal.string(instant.strftime("%Y-%m-%d %H:%M:%S")),
    )


def build_query_history_sql(
    config: Mapping[str, Any],
    *,
    now: datetime | None = None,
    database_filter: str | Sequence[str] | None = None,
) -> str:
    """Build the bounded query used by the one-row source readability check."""
    query, _, _, max_queries = _build_query_history_select(
        config, now=now, database_filter=database_filter
    )
    query = query.order_by(
        exp.Ordered(this=build_column_node(config["time_column"]), desc=True)
    ).limit(max_queries)
    sql = query.sql(dialect="doris")
    ensure_readonly_select_sql(sql, dialect="doris", require_limit=True)
    return sql


def _build_query_history_sample_sql(
    config: Mapping[str, Any],
    *,
    now: datetime | None,
    database_filter: str | Sequence[str] | None,
) -> tuple[str, int, int]:
    query, cutoff, anchor, max_queries = _build_query_history_select(
        config, now=now, database_filter=database_filter
    )
    cutoff = cutoff.replace(microsecond=0)
    anchor = anchor.replace(microsecond=0)
    lookback_days = (anchor - cutoff).days
    bucket_count = min(8, max(4, lookback_days))
    bucket_width = (anchor - cutoff) / bucket_count
    boundaries = [anchor - i * bucket_width for i in range(1, bucket_count)]
    if lookback_days >= bucket_count:
        # Align interior boundaries with UTC day partitions so a day is read by
        # at most one branch. The first and last buckets can contain partial days.
        boundaries = [
            t.replace(hour=0, minute=0, second=0, microsecond=0) for t in boundaries
        ]
    boundaries = [anchor, *boundaries, cutoff]
    quota, remainder = divmod(max_queries, bucket_count)
    row_byte_limit = min(
        _HISTORY_ROW_MAX_BYTES, _HISTORY_SAMPLE_MAX_BYTES // max_queries
    )

    # Doris LENGTH counts bytes. Guard the sum of all projected cells before LIMIT.
    row_bytes: exp.Expression = exp.Literal.number(0)
    for field in query.expressions:
        cell = exp.cast(field.this.copy(), "text")
        length = exp.Length(this=cell, binary=True)
        row_bytes = exp.Add(
            this=row_bytes,
            expression=exp.Coalesce(this=length, expressions=[exp.Literal.number(0)]),
        )
    byte_bound = exp.LTE(this=row_bytes, expression=exp.Literal.number(row_byte_limit))

    branches: list[exp.Select] = []
    for i, (end, start) in enumerate(pairwise(boundaries)):
        # Start from the same filters with the bucket start as the source window cutoff.
        # Rebuilding with a bucket window gives the DTB audit preset direct day_num bounds.
        branch, _, _, _ = _build_query_history_select(
            config, now=anchor, database_filter=database_filter, window=(start, end)
        )
        branch = branch.where(byte_bound.copy()).limit(quota + int(i < remainder))
        # No sort or random ordering is needed for an arbitrary bounded sample within a stratum.
        branches.append(exp.select("*").from_(branch.subquery(f"history_bucket_{i}")))

    sample: exp.Query = branches[0]
    for branch in branches[1:]:
        sample = exp.union(sample, branch, distinct=False)
    bounded = (
        exp.select("*").from_(sample.subquery("history_sample")).limit(max_queries)
    )
    return bounded.sql(dialect="doris"), max_queries, row_byte_limit


def require_personal_dtb_token(owner_id: str) -> str:
    """Decrypt and return the caller's personal AI Gov Dev Key, or raise 400 if absent.

    命名历史遗留，实际语义是「个人 AI Gov Dev Key」（配合 Gov 网关 X-Agent-Key）。
    """
    with sessions()() as db:
        secret = db.get(PersonalDtbToken, owner_id)
    if secret is None or not secret.encrypted_token:
        raise DiscoveryTokenMissingError()
    try:
        token = decrypt(secret.encrypted_token)
    except Exception:  # noqa: BLE001 - never expose crypto internals
        raise DiscoveryTokenMissingError(
            "个人 AI Gov Dev Key 无法解密，请重新保存"
        ) from None
    if not token:
        raise DiscoveryTokenMissingError()
    return token


def _call_executor_config(project_id: str | None = None) -> tuple[Any, dict[str, Any]]:
    if _executor_config is _ORIG_EXECUTOR_CONFIG:
        return _query_api._call_config(project_id)
    try:
        return _executor_config(project_id)
    except TypeError:
        if not inspect.signature(_executor_config).parameters:
            return _executor_config()
        raise


def resolve_executor_plugin(
    project_id: str | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Return the configured and enabled executor plugin for the target project."""
    try:
        return _call_executor_config(project_id)
    except HTTPException as exc:
        raise DiscoveryExecutorUnavailableError(
            str(exc.detail), status_code=exc.status_code
        ) from None


def resolve_discovery_dtb_runtime(
    owner_id: str, project_id: str | None = None
) -> tuple[Any, dict[str, Any], str]:
    """Validate personal AI Gov Dev Key (400) and configured executor plugin (503)."""
    token = require_personal_dtb_token(owner_id)
    plugin, config = resolve_executor_plugin(project_id=project_id)
    return plugin, config, token


def require_discovery_history_key() -> str:
    key = os.environ.get("GATEWAY_AGENT_KEY", "").strip()
    if not key:
        raise DiscoveryHistoryKeyMissingError()
    return key


def _start_audit(
    owner_id: str,
    sql: str,
    kind: str,
    *,
    project_id: str | None,
    run_id: str | None,
    trigger_type: str | None,
) -> str:
    audit_id = uuid.uuid4().hex
    with sessions().begin() as db:
        db.add(
            QueryAudit(
                id=audit_id,
                owner_id=owner_id,
                sql=sql,
                kind=kind,
                project_id=project_id,
                run_id=run_id,
                trigger_type=trigger_type,
                status="running",
                row_count=None,
                elapsed_ms=0,
            )
        )
    return audit_id


def _finish_audit(
    audit_id: str, status: str, row_count: int | None, elapsed_ms: int
) -> None:
    with sessions().begin() as db:
        record = db.get(QueryAudit, audit_id)
        if record is not None:
            record.status = status
            record.row_count = row_count
            record.elapsed_ms = elapsed_ms


async def execute_readonly_dtb_query(
    *,
    owner_id: str,
    sql: str,
    limit: int,
    kind: str = "discovery_history",
    timeout_seconds: float | None = None,
    runtime: tuple[Any, dict[str, Any], str] | None = None,
    require_limit: bool = True,
    project_id: str | None = None,
    run_id: str | None = None,
    trigger_type: str | None = None,
) -> DiscoveryQueryResult:
    """Execute one controlled read-only SELECT with QueryAudit.

    Without an explicit runtime, use the caller's personal AI Gov Dev Key.
    Raw external platform errors, credentials, cookies, and stack traces are never propagated.
    """
    ensure_readonly_select_sql(sql, dialect="doris", require_limit=require_limit)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise DiscoverySqlValidationError("limit 必须为正整数")

    plugin, config, token = (
        runtime
        if runtime is not None
        else resolve_discovery_dtb_runtime(owner_id, project_id=project_id)
    )
    config_timeout = float(config.get("timeout_seconds", 300))
    effective_timeout = (
        min(float(timeout_seconds), config_timeout)
        if timeout_seconds is not None and timeout_seconds > 0
        else config_timeout
    )

    started = time.monotonic()
    audit_id = _start_audit(
        owner_id,
        sql,
        kind,
        project_id=project_id,
        run_id=run_id,
        trigger_type=trigger_type,
    )
    status = "failed"
    row_count: int | None = None
    try:
        executor = plugin.bind(config, token)
        async with asyncio.timeout(effective_timeout):
            key = await executor.submit(sql, limit)
            # The gateway puts the query handle in the poll URL, which HTTP clients log.
            if token and token in key:
                raise DiscoveryExecutionError(
                    "执行器返回的查询标识无效", category="result"
                )
            result = await executor.wait(key)

        if not isinstance(result, dict):
            raise DiscoveryExecutionError(
                "执行器返回结果格式无效", status_code=502, category="result"
            )
        if authentication_failed(None, result):
            raise DiscoveryAuthenticationError()

        names = column_names(result.get("columns"))
        rows = result.get("data")
        cap = int(config.get("download_limit", 100000))
        if not names and kind == _HISTORY_FETCH_AUDIT_KIND:
            raise DiscoveryExecutionError(
                "查询历史结果缺少有效列定义", category="schema"
            )
        if names is None:
            raise DiscoveryExecutionError(
                "执行器返回结果格式无效", status_code=502, category="result"
            )
        if (
            not isinstance(rows, list)
            or len(rows) > cap
            or not all(isinstance(row, list) and len(row) == len(names) for row in rows)
        ):
            raise DiscoveryExecutionError(
                "执行器返回无效结果或超过下载上限",
                status_code=502,
                category="result",
            )

        sliced = rows[:limit]
        status = "succeeded"
        row_count = len(sliced)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return DiscoveryQueryResult(
            audit_id=audit_id,
            sql=sql,
            columns=names,
            rows=sliced,
            total_rows=len(rows),
            elapsed_ms=elapsed_ms,
        )
    except DiscoveryExecutionError:
        raise
    except ExecutorAuthenticationError:
        raise DiscoveryAuthenticationError() from None
    except TimeoutError:
        raise DiscoveryTimeoutError() from None
    except ExecutorError as exc:
        category = safe_dtb_category(getattr(exc, "failure_category", "unknown"))
        detail = (
            "查询历史来源权限不足"
            if kind == _HISTORY_FETCH_AUDIT_KIND and category == "permission_denied"
            else "DTB 查询执行失败"
        )
        raise DiscoveryExecutionError(
            detail, status_code=502, category=category
        ) from None
    except Exception:  # noqa: BLE001 - scrub any unexpected internal/external error
        raise DiscoveryExecutionError(
            "DTB 查询执行失败", status_code=502, category="unknown"
        ) from None
    finally:
        _finish_audit(
            audit_id, status, row_count, int((time.monotonic() - started) * 1000)
        )


def _cell_str(row: Sequence[Any], index: int | None) -> str | None:
    if index is None or index >= len(row):
        return None
    value = row[index]
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _col_index(
    lowered_columns: Sequence[str], preferred: str, fallback: str | None = None
) -> int | None:
    if preferred in lowered_columns:
        return lowered_columns.index(preferred)
    if fallback:
        fb = fallback.lower()
        if fb in lowered_columns:
            return lowered_columns.index(fb)
    return None


async def fetch_query_history(
    *,
    owner_id: str,
    config: Mapping[str, Any],
    now: datetime | None = None,
    database_filter: str | Sequence[str] | None = None,
    project_id: str | None = None,
    run_id: str | None = None,
    trigger_type: str = "manual",
) -> QueryHistoryFetchResult:
    """Sample the configured history window and compress accepted rows in memory."""
    from .query_history_miner import compress_query_history

    sql, max_queries, row_byte_limit = _build_query_history_sample_sql(
        config, now=now, database_filter=database_filter
    )
    timeout_seconds = float(
        config.get("fetch_timeout_seconds", DEFAULT_DISCOVERY_FETCH_TIMEOUT_SECONDS)
    )
    key = require_discovery_history_key()
    plugin, executor_config = resolve_executor_plugin(project_id=project_id)
    try:
        result = await execute_readonly_dtb_query(
            owner_id=owner_id,
            sql=sql,
            limit=max_queries,
            kind=_HISTORY_FETCH_AUDIT_KIND,
            timeout_seconds=timeout_seconds,
            runtime=(plugin, {**executor_config, "data_source": "doris_ai"}, key),
            project_id=project_id,
            run_id=run_id,
            trigger_type=trigger_type,
        )
    except DiscoveryAuthenticationError:
        raise DiscoveryAuthenticationError(
            "查询历史服务账号认证失败，请联系管理员检查 GATEWAY_AGENT_KEY 及网关授权"
        ) from None

    lowered = [c.lower() for c in result.columns]
    idx_sql = _col_index(lowered, "sql_text", str(config.get("sql_column") or ""))
    idx_status = _col_index(
        lowered, "exec_status", str(config.get("status_column") or "")
    )
    idx_time = _col_index(lowered, "exec_time", str(config.get("time_column") or ""))
    idx_db = _col_index(
        lowered, "database_name", str(config.get("database_column") or "") or None
    )
    idx_caller = _col_index(
        lowered, "caller", str(config.get("caller_column") or "") or None
    )
    idx_dialect = _col_index(
        lowered, "dialect", str(config.get("dialect_column") or "") or None
    )

    allowed_statuses = {
        str(s).strip().lower() for s in (config.get("success_statuses") or ())
    }
    if idx_sql is None:
        raise DiscoveryExecutionError("查询历史结果缺少 SQL 列", category="schema")
    if allowed_statuses and idx_status is None:
        raise DiscoveryExecutionError("查询历史结果缺少状态列", category="schema")

    # Reject an executor result that exceeds the expected projected byte budget.
    if any(
        sum(len(str(cell).encode("utf-8")) for cell in row if cell is not None)
        > row_byte_limit
        for row in result.rows
    ):
        raise DiscoveryExecutionError(
            "查询历史结果超过字节预算", status_code=502, category="result"
        )

    records: list[QueryHistoryRecord] = []
    for row in result.rows:
        row_status = _cell_str(row, idx_status)
        if allowed_statuses and (
            row_status is None or row_status.lower() not in allowed_statuses
        ):
            continue
        records.append(
            QueryHistoryRecord(
                sql=_cell_str(row, idx_sql) or "",
                status=row_status,
                executed_at=_cell_str(row, idx_time),
                database=_cell_str(row, idx_db),
                caller=_cell_str(row, idx_caller),
                dialect=_cell_str(row, idx_dialect),
            )
        )

    fetched_count = len(result.rows)
    accepted_count = len(records)
    samples = compress_query_history(records)
    return QueryHistoryFetchResult(
        audit_id=result.audit_id,
        sql=result.sql,
        records=samples,
        raw_row_count=fetched_count,
        elapsed_ms=result.elapsed_ms,
        stage_counts={
            # The bounded sample cannot measure the warehouse populations.
            "rows_before_database_filter": {"count": "未知", "of": "未知"},
            "rows_after_database_filter": {"count": "未知", "of": "未知"},
            "rows_fetched": {"count": fetched_count, "of": "未知"},
            "rows_after_status_filter": {"count": accepted_count, "of": fetched_count},
            "rows_discarded_by_status": {
                "count": fetched_count - accepted_count,
                "of": fetched_count,
            },
            "compressed_samples": {"count": len(samples), "of": accepted_count},
        },
    )


async def check_query_history_readable(
    *, owner_id: str, project_id: str, config: Mapping[str, Any]
) -> bool:
    """Check the configured columns using null flags and a one-row budget."""
    tree = ensure_readonly_select_sql(
        build_query_history_sql(config), require_limit=True
    )
    flags = [
        exp.alias_(exp.Is(this=field.this.copy(), expression=exp.Null()), field.alias)
        for field in tree.expressions
    ]
    check = tree.select(*flags, append=False)
    check.set("order", None)
    result = await execute_readonly_dtb_query(
        owner_id=owner_id,
        project_id=project_id,
        sql=check.limit(1).sql(dialect="doris"),
        limit=1,
        kind="discovery_history_check",
        timeout_seconds=5,
    )
    return bool(result.rows)
