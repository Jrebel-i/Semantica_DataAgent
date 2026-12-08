"""Query plans, execution limits and audit for caller-owned queries."""

import asyncio
import csv
import hashlib
import hmac
import inspect
import io
import json
import logging
import os
import time
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from functools import cache
from itertools import groupby, pairwise
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import sqlglot
import yaml
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select, update
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from . import knowledge, project_context
from .api_time import UtcDatetime
from .auth import Requester, _authenticated, admin, bearer, current_requester
from .crypto import decrypt
from .db import (
    AgentCredential,
    Build,
    Conversation,
    CorrectionProposal,
    DocumentExtractionJob,
    DocumentExtractionWatermark,
    PersonalDtbToken,
    Project,
    QueryAudit,
    QueryExecution,
    QueryPlanBinding,
    RevokedCredentialDigest,
    Turn,
    User,
    digest,
    sessions,
)
from .dtb_ai_gateway import (
    DtbAiGatewayExecutor,
    column_names,
    query_engine_details,
    wait_for_query_result,
)
from .failure_diagnostics import safe_dtb_category, safe_query_stage
from .permissions import QUERY_PROVENANCE_PERMISSION, effective_permissions, evaluate
from .plan_gate import (
    BoundMetricSnapshot,
    PlanSource,
    evaluate_plan_gate,
    metric_source_paths,
    project_revision,
    replacement_metric_ref,
    replay_metric_bindings,
    resolve_plan_bindings,
)
from .plugins import ExecutorAuthenticationError, ExecutorError, configured
from .project_api import require_query_project_access
from .project_context import DEFAULT_PROJECT_ID, ProjectNotFound, project_is_frozen
from .project_context import project_type as _project_type
from .proposal_suppression import trigger_evidence
from .semantic_overrides import (
    OVERRIDE_RELATIVE_PATH,
    normalize_override_document,
    override_entry_path,
    override_metric_ref,
    read_model_overrides_at,
)
from .source_directory import git
from .table_catalog import (
    executable_name,
    match_table,
    same_physical_table,
    table_lookup,
)

router = APIRouter()
logger = logging.getLogger(__name__)


class PlanInput(BaseModel):
    sql: str = Field(min_length=1, max_length=100000)
    metric_refs: list[Annotated[str, Field(min_length=1, max_length=2048)]] | None = (
        Field(default=None, min_length=1, max_length=100)
    )
    semantic_mode: Literal["semantic", "manual"] = "semantic"


class ExecuteInput(BaseModel):
    limit: int | None = Field(default=None, ge=1)


def _validate_sql(sql):
    try:
        expressions = sqlglot.parse(sql, read="doris")
    except sqlglot.errors.SqlglotError as exc:
        raise HTTPException(422, "SQL 无法解析") from exc
    if len(expressions) != 1 or not isinstance(expressions[0], exp.Query):
        raise HTTPException(422, "仅允许 SELECT 或 WITH 查询")
    tree = expressions[0]
    if any(
        isinstance(node, (exp.DML, exp.DDL, exp.Command, exp.Into, exp.Lock))
        for node in tree.walk()
    ):
        raise HTTPException(422, "仅允许 SELECT 或 WITH 查询")
    return tree


def _query_failure(stage, category):
    return {
        "stage": safe_query_stage(stage),
        "category": safe_dtb_category(category),
    }


def _annotate_query_failure(exc, stage, category):
    failure = _query_failure(stage, category)
    exc.failure_stage = failure["stage"]
    exc.failure_category = failure["category"]
    return exc


def _record_execution_failure(db, row, stage, category):
    """Persist only the fixed diagnostic fields on the existing plan JSON."""
    if row is None or not row.plan_data:
        return
    try:
        plan = json.loads(row.plan_data)
    except (TypeError, ValueError):
        return
    if not isinstance(plan, dict):
        return
    plan["execution_failure"] = _query_failure(stage, category)
    row.plan_data = json.dumps(plan, ensure_ascii=False)


def _validate_executor_url(url: object) -> None:
    if not isinstance(url, str):
        raise HTTPException(503, "执行器地址无效")
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise HTTPException(503, "执行器地址无效")


def _config(project_id: str | None = None):
    resolved_project_id = project_id or DEFAULT_PROJECT_ID
    try:
        ptype = _project_type(resolved_project_id)
    except ProjectNotFound as exc:
        raise HTTPException(404, "Project not found") from exc
    if ptype == "document":
        raise HTTPException(422, "文档型项目不支持查询执行器，仅支持知识问答")
    for category, plugin, enabled, params in configured(
        resolved_project_id, project_type=ptype
    ):
        if category == "executor" and enabled:
            schema_props = (
                getattr(plugin, "parameters_schema", {}).get("properties", {})
                if isinstance(getattr(plugin, "parameters_schema", None), dict)
                else {}
            )
            if (
                getattr(plugin, "id", None) in {"dtb", "dtb_ai_gateway"}
                or "base_url" in params
                or "base_url" in schema_props
            ):
                _validate_executor_url(params.get("base_url", ""))
            elif "endpoint" in params or "endpoint" in schema_props:
                _validate_executor_url(params.get("endpoint", ""))
            return plugin, params
    raise HTTPException(503, "当前项目尚未启用查询执行器，仅支持知识问答")


def _call_config(project_id: str | None = None):
    try:
        return _config(project_id)
    except TypeError:
        if not inspect.signature(_config).parameters:
            return _config()
        raise


def _partition_terms(where):
    terms = []

    def collect(node):
        if isinstance(node, exp.Paren):
            collect(node.this)
        elif isinstance(node, exp.And):
            collect(node.this)
            collect(node.expression)
        elif not isinstance(node, (exp.Or, exp.Not)):
            terms.append(node)

    if where:
        collect(where.this)
    return terms


def _constant_partition_value(node):
    """Accept only literal date expressions and their parser-generated wrappers."""
    allowed = (
        exp.Literal,
        exp.Var,
        exp.Interval,
        exp.Neg,
        exp.Mul,
        exp.CurrentDate,
        exp.DateAdd,
        exp.DateSub,
        exp.TsOrDsAdd,
        exp.TimeToStr,
        exp.TimeStrToTime,
        exp.Paren,
    )
    if isinstance(node, exp.Anonymous):
        if node.name.upper() != "NOW":
            return False
    elif not isinstance(node, allowed):
        return False
    return all(_constant_partition_value(child) for child in node.iter_expressions())


def _join_partition_terms(scope):
    terms = {alias.lower(): [] for alias in scope.selected_sources}
    locations = {}
    from_ = scope.expression.args.get("from_")
    left = {from_.this.alias_or_name.lower()} if from_ and from_.this else set()
    for join in scope.expression.args.get("joins") or []:
        right = {join.this.alias_or_name.lower()} if join.this else set()
        side = (join.args.get("side") or "").upper()
        eligible = (
            right
            if side == "LEFT"
            else left
            if side == "RIGHT"
            else set()
            if side == "FULL"
            else left | right
        )
        on = join.args.get("on")
        for alias in eligible:
            terms.setdefault(alias, []).extend(
                _partition_terms(exp.Where(this=on.copy())) if on else []
            )
        if side == "LEFT":
            locations.update(
                {alias: "LEFT JOIN 的右侧表请在该 JOIN 的 ON 中" for alias in right}
            )
        elif side == "RIGHT":
            locations.update(
                {alias: "RIGHT JOIN 的左侧表请在该 JOIN 的 ON 中" for alias in left}
            )
        elif side == "FULL":
            locations.update(
                {
                    alias: "FULL JOIN 的两侧表请在 WHERE 中或通过改写"
                    for alias in left | right
                }
            )
        left |= right
    return terms, locations


def _latest_partition_subquery(term, field, alias, scope, table, metadata, lookup):
    if not isinstance(term, exp.EQ):
        return None
    column = term.this
    if not isinstance(column, exp.Column) or column.name.lower() != field:
        return None
    if column.table and column.table.lower() != alias.lower():
        return None
    if not column.table and len(scope.selected_sources) != 1:
        return None
    subquery = term.expression
    if not isinstance(subquery, exp.Subquery):
        return None
    select = subquery.this
    if not isinstance(select, exp.Select):
        return None
    if any(
        select.args.get(key)
        for key in (
            "with_",
            "distinct",
            "where",
            "group",
            "having",
            "qualify",
            "windows",
            "order",
            "limit",
            "offset",
            "fetch",
            "joins",
            "connect",
            "match",
            "sample",
            "pivot",
            "unpivot",
            "lateral",
            "prewhere",
            "cluster",
            "distribute",
            "sort",
        )
    ):
        return None
    if len(select.expressions) != 1:
        return None
    projection = select.expressions[0]
    if (
        not isinstance(projection, exp.Max)
        or projection.args.get("expressions")
        or projection.args.get("over")
        or not isinstance(projection.this, exp.Column)
        or projection.this.name.lower() != field
    ):
        return None
    from_ = select.args.get("from_")
    if not isinstance(from_, exp.From) or not isinstance(from_.this, exp.Table):
        return None
    inner_table = from_.this
    if not same_physical_table(inner_table, table, metadata, lookup):
        return None
    max_column = projection.this
    if max_column.table and max_column.table.lower() not in {
        inner_table.alias_or_name.lower(),
        inner_table.name.lower(),
    }:
        return None
    return select


def _partition_issues(tree, tables):
    """Return table names, latest-partition usage and actionable problems.

    ``tables`` uses the same shape as ``knowledge.describe()``.  Keeping the
    rules in one place lets ``validate_sql`` show the same rejection that the
    execution path would raise, instead of maintaining a second copy.
    """
    lookup = table_lookup(tables)
    names = []
    records = []
    problems = []
    for scope in traverse_scope(tree):
        # A predicate beneath OR or NOT cannot prove the partition is constrained.
        terms = _partition_terms(scope.expression.args.get("where"))
        join_terms, locations = _join_partition_terms(scope)
        for alias, source in scope.selected_sources.items():
            table = source[1]
            if not isinstance(table, exp.Table):
                continue
            if not isinstance(table.this, exp.Identifier):
                problems.append(
                    (
                        422,
                        {
                            "kind": "partition_metadata",
                            "table": "<unsupported>",
                            "condition": "<unsupported>",
                            "message": "不支持此表来源",
                            "suggestion": (
                                "只使用 catalog.database.table 或 database.table "
                                "形式的物理表。"
                            ),
                        },
                    )
                )
                continue
            metadata, reason = match_table(table, lookup)
            if metadata is None:
                if reason == "ambiguous":
                    message = "无法确定表在哪个目录下"
                    suggestion = (
                        "存在多个目录下的同名表，请使用 catalog.database.table。"
                    )
                elif reason == "unqualified":
                    message = "SQL 省略了表的目录，无法确认与知识库中的表一致"
                    suggestion = (
                        "请使用 catalog.database.table 完整限定表名"
                        "（目录以 describe_tables 返回的 catalog 为准）；"
                        "省略目录可能落到默认目录。"
                    )
                elif reason == "catalog":
                    message = "无法确认表的目录元数据"
                    suggestion = (
                        "知识库没有该目录的元数据；请使用 database.table，"
                        "不要猜测目录。"
                    )
                else:
                    message = "无法确定表的分区元数据"
                    suggestion = "确认知识库中存在唯一的 database.table 元数据。"
                problems.append(
                    (
                        422,
                        {
                            "kind": "partition_metadata",
                            "table": "<unknown>",
                            "message": message,
                            "suggestion": suggestion,
                        },
                    )
                )
                continue
            name = executable_name(metadata, table)
            fields = metadata.get("fields")
            if (
                not isinstance(fields, list)
                or not fields
                or any(
                    not isinstance(f, dict)
                    or not isinstance(f.get("name"), str)
                    or not isinstance(f.get("partition"), bool)
                    for f in fields
                )
            ):
                problems.append(
                    (
                        503,
                        {
                            "kind": "partition_metadata",
                            "table": name,
                            "message": f"无法确定表的分区元数据: {name}",
                            "suggestion": "重新构建知识库，确保字段带有 partition 布尔标记。",
                        },
                    )
                )
                continue
            if name not in names:
                names.append(name)
            partitions = [f["name"].lower() for f in fields if f.get("partition")]
            records.append(
                (
                    scope,
                    terms + join_terms.get(alias.lower(), []),
                    alias,
                    table,
                    name,
                    partitions,
                    metadata,
                    locations.get(alias.lower()),
                )
            )

    latest_runtime = False
    allowed = set()
    for scope, terms, alias, table, _, partitions, metadata, _ in records:
        for field in partitions:
            for term in terms:
                inner = _latest_partition_subquery(
                    term, field, alias, scope, table, metadata, lookup
                )
                if inner is not None:
                    allowed.add(id(inner))
                    latest_runtime = True

    for scope, terms, alias, table, name, partitions, metadata, location in records:
        if id(scope.expression) in allowed:
            continue
        for field in partitions:

            def valid(
                term,
                field=field,
                alias=alias,
                scope=scope,
                table=table,
                metadata=metadata,
            ):
                if _latest_partition_subquery(
                    term, field, alias, scope, table, metadata, lookup
                ):
                    return True
                if not isinstance(
                    term,
                    (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between, exp.In),
                ):
                    return False
                column = term.this
                reversed_comparison = False
                if isinstance(
                    term, (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
                ) and isinstance(term.expression, exp.Column):
                    column = term.expression
                    reversed_comparison = True
                if not isinstance(column, exp.Column) or column.name.lower() != field:
                    return False
                if column.table and column.table.lower() != alias.lower():
                    return False
                if not column.table and len(scope.selected_sources) != 1:
                    return False
                if reversed_comparison:
                    value = term.this
                    upper = isinstance(term, (exp.GT, exp.GTE))
                    return _constant_partition_value(value) and (
                        not upper or isinstance(value, exp.Literal)
                    )
                values = [
                    value
                    for key, value in term.args.items()
                    if key != "this" and value is not None
                ]
                flat = [
                    item
                    for value in values
                    for item in (value if isinstance(value, list) else [value])
                ]
                if isinstance(term, (exp.LT, exp.LTE)) and any(
                    not isinstance(value, exp.Literal) for value in flat
                ):
                    return False
                return bool(flat) and all(
                    _constant_partition_value(value) for value in flat
                )

            if not any(valid(term) for term in terms):
                qualified = ".".join(part for part in (table.db, table.name) if part)
                problems.append(
                    (
                        422,
                        {
                            "kind": "partition",
                            "table": name,
                            "field": field,
                            "message": f"分区表 {name} 缺少分区条件: {field}",
                            "suggestion": (
                                f"{location or '在 WHERE 中'}限定 {field}：快照表用 "
                                f"{field} = (SELECT MAX({field}) FROM {qualified})；"
                                f"增量表用 {field} 的范围条件，如 "
                                f"{field} >= '2025-01-01'。"
                                "不确定时按快照处理；业务时间范围请加在业务时间列上，"
                                "不要把快照表的分区列当业务时间。"
                            ),
                        },
                    )
                )
    return names, latest_runtime, problems


def _partition_analysis(tree, project_id=None):
    try:
        generation = project_context.read_generation(project_id or DEFAULT_PROJECT_ID)
        tables = knowledge.describe(project_id=project_id, generation=generation)
    except Exception as exc:
        raise _annotate_query_failure(
            HTTPException(503, "无法读取分区元数据"), "table_catalog", "data_source"
        ) from exc
    names, latest_runtime, problems = _partition_issues(tree, tables)
    if problems:
        status, issue = problems[0]
        raise HTTPException(status, issue["message"])
    return names, latest_runtime


def _tables_and_partitions(tree, project_id=None):
    names, _ = _partition_analysis(tree, project_id=project_id)
    return names


def _cleanup_expired_conversation_results(query_id: str, user: Requester) -> None:
    """Retention ends access to conversation results, not just listing them."""
    with sessions()() as db:
        row = db.get(QueryExecution, query_id)
        conversation_id = (
            row.conversation_id if row is not None and row.owner_id == user.id else None
        )
    if conversation_id:
        from .conversation_api import cleanup_expired_sessions

        cleanup_expired_sessions()
    else:
        from .conversation_api import retention_cutoff

        with sessions().begin() as db:
            row = db.get(QueryExecution, query_id)
            cutoff = retention_cutoff(db)
            plan = {}
            if row is not None and row.owner_id == user.id and row.plan_data:
                try:
                    parsed = json.loads(row.plan_data)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict):
                    plan = parsed
            if (
                plan.get("source") == "mcp"
                and row.created_at.replace(tzinfo=UTC) < cutoff
            ):
                db.delete(row)


def _resolve_plan_project_id(db, project_id: str | None, user: Requester) -> str:
    if project_id is not None:
        return project_id
    accessible = [
        row.id
        for row in db.query(Project).order_by(Project.created_at, Project.id).all()
        if "project.read" in effective_permissions(db, user.id, row.id)
    ]
    if DEFAULT_PROJECT_ID in accessible:
        return DEFAULT_PROJECT_ID
    if len(accessible) == 1:
        return accessible[0]
    raise HTTPException(status_code=422, detail="请指定项目")


def _require_sql_execute_permission(
    user: Requester,
    project_id: str,
    *,
    not_found_detail: str = "Project not found",
) -> None:
    with sessions()() as db:
        require_query_project_access(
            db,
            project_id,
            user,
            permission="sql.execute",
            not_found_detail=not_found_detail,
        )


@router.post("/api/v1/queries/plan")
async def plan(
    body: PlanInput,
    user: Annotated[Requester, Depends(current_requester)],
    request: Request,
):
    project = request.query_params.get("project")
    with sessions()() as db:
        resolved_project_id = _resolve_plan_project_id(db, project, user)
    from .mcp_context import (
        EVAL_BASELINE_HEADER,
        EVAL_HEADER,
        EVAL_MODE_HEADER,
        generation_bound_eval_credential,
    )

    expected_generation = None
    baseline_generation = None
    is_evaluation = EVAL_MODE_HEADER in request.headers
    if is_evaluation:
        credential = generation_bound_eval_credential(
            request.headers.get(EVAL_HEADER), resolved_project_id
        )
        expected_generation = credential.generation
        baseline_generation = request.headers.get(EVAL_BASELINE_HEADER) or None
    evaluation = (
        project_context.bind_evaluation_read(resolved_project_id, expected_generation)
        if is_evaluation
        else nullcontext()
    )
    with evaluation:
        return await _create_plan(
            body,
            user,
            source="rest",
            project_id=resolved_project_id,
            expected_generation=expected_generation,
            baseline_generation=baseline_generation,
        )


async def _create_plan(
    body: PlanInput,
    user: Requester,
    conversation_id=None,
    turn_id=None,
    *,
    source: PlanSource,
    project_id=None,
    expected_generation: str | None = None,
    baseline_generation: str | None = None,
):
    resolved_project_id = project_id or DEFAULT_PROJECT_ID
    _require_sql_execute_permission(
        user, resolved_project_id, not_found_detail="Project not found"
    )
    tree = _validate_sql(body.sql)
    with sessions()() as db:
        db.connection().exec_driver_sql("BEGIN")
        revision = project_revision(db, resolved_project_id)
        expected_baseline = baseline_generation or expected_generation
        if expected_generation is not None and revision.generation != expected_baseline:
            raise HTTPException(
                409,
                {
                    "code": "evaluation_generation_changed",
                    "message": "评测发布代已切换",
                },
            )
    if expected_generation is not None and not project_context.generation_is_built(
        resolved_project_id, expected_generation
    ):
        raise HTTPException(404, "Generation not found")
    try:
        tables, latest_partition = _partition_analysis(tree, project_id=project_id)
    except HTTPException:
        _call_config(resolved_project_id)
        raise
    plugin, config = _call_config(resolved_project_id)
    bindings, gate_warnings = resolve_plan_bindings(
        tree,
        resolved_project_id,
        revision,
        source=source,
        allow_manual=user.credential_type == "user",
        requested_mode=body.semantic_mode,
        metric_refs=body.metric_refs,
        generation=expected_generation,
    )
    with sessions().begin() as db:
        db.connection().exec_driver_sql("BEGIN")
        evaluate_plan_gate(
            db,
            resolved_project_id,
            bindings,
            revision.token(),
            generation=expected_generation,
        )
    estimate = await plugin.bind(config, "").estimate(body.sql)
    query_id = uuid.uuid4().hex
    from .change_impact_service import stale_query_warnings

    warnings = gate_warnings + stale_query_warnings(
        resolved_project_id, tables, body.sql
    )
    plan_data = {
        "id": query_id,
        "sql": body.sql,
        "data_source": "doris_ai",
        "tables": tables,
        "estimated_partitions": estimate.get("partitions"),
        "estimated_rows": estimate.get("rows"),
        "row_limit": config.get("row_limit", 1000),
        "execution_limit": config.get("download_limit", 100000),
        "project_id": resolved_project_id,
    }
    if warnings:
        plan_data["warnings"] = warnings
    if latest_partition:
        plan_data["partition_selection"] = "latest_at_runtime"
    if source == "mcp":
        plan_data["source"] = source
    with sessions().begin() as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        evaluate_plan_gate(
            db,
            resolved_project_id,
            bindings,
            revision.token(),
            generation=expected_generation,
        )
        require_query_project_access(
            db, resolved_project_id, user, permission="sql.execute"
        )
        if conversation_id is not None:
            conversation = db.get(Conversation, conversation_id)
            turn = db.get(Turn, turn_id) if turn_id else None
            if (
                conversation is None
                or conversation.owner_id != user.id
                or turn is None
                or turn.conversation_id != conversation_id
                or turn.status != "running"
            ):
                raise ValueError("Active conversation turn not found")
        db.add(
            QueryExecution(
                id=query_id,
                owner_id=user.id,
                sql=body.sql,
                status="planned",
                conversation_id=conversation_id,
                turn_id=turn_id,
                plan_data=json.dumps(
                    {
                        **plan_data,
                        "project_revision": revision.token(),
                        **(
                            {"evaluation_generation": expected_generation}
                            if expected_generation
                            else {}
                        ),
                    },
                    ensure_ascii=False,
                ),
            )
        )
        if bindings:
            db.flush()
            db.add_all(
                QueryPlanBinding(
                    query_id=query_id,
                    metric_ref=binding.metric_ref,
                    version=binding.version,
                    binding_source=binding.binding_source,
                    metric_snapshot=binding.snapshot.model_dump(),
                )
                for binding in bindings
            )
    return plan_data


async def propose_query(
    sql: str, project_id: str | None = None, metric_refs: list[str] | None = None
) -> dict:
    """Propose a validated Doris SQL query for the questioner to confirm.

    This creates a plan only; it does not execute the query. After proposing,
    stop and wait for the questioner to confirm execution.
    """
    from . import sql_validation
    from .mcp_context import current_conversation_id, current_requester, current_turn_id
    from .mcp_contract import ToolInvalidInput, ToolUnavailable

    if not isinstance(sql, str) or not sql.strip():
        raise ToolInvalidInput("sql 参数不能为空")
    resolved_project_id = project_id or DEFAULT_PROJECT_ID
    user = current_requester()
    try:
        _require_sql_execute_permission(
            user, resolved_project_id, not_found_detail="项目不存在"
        )
    except HTTPException as exc:
        raise ToolInvalidInput(str(exc.detail)) from exc
    validation = (
        sql_validation.validate_sql(sql, dialect="doris")
        if project_id in (None, "default")
        else sql_validation.validate_sql(sql, dialect="doris", project_id=project_id)
    )
    if validation.get("status") != "pass":
        details = "; ".join(
            str(issue.get("message") or issue.get("kind"))
            for issue in validation.get("issues", [])
            if isinstance(issue, dict)
        )
        message = "SQL validation did not pass"
        if details:
            message += ": " + details
        raise ToolInvalidInput(message[:4000])
    conversation_id = current_conversation_id()
    supplied_turn = current_turn_id()
    if conversation_id and (
        not supplied_turn
        or not supplied_turn.isascii()
        or not supplied_turn.isdecimal()
    ):
        raise ToolInvalidInput("Active conversation turn not found")
    try:
        return await _create_plan(
            PlanInput(sql=sql, metric_refs=metric_refs),
            user,
            conversation_id,
            int(supplied_turn) if supplied_turn else None,
            source="conversation_mcp" if conversation_id else "mcp",
            project_id=project_id,
        )
    except HTTPException as exc:
        if 400 <= exc.status_code < 500:
            raise ToolInvalidInput(str(exc.detail)) from exc
        if exc.status_code == 503:
            raise ToolUnavailable(str(exc.detail)) from exc
        raise


async def execute_query(
    sql: str | None = None,
    confirmation_id: str | None = None,
    project_id: str | None = None,
    metric_refs: list[str] | None = None,
) -> dict:
    """Plan SQL, then execute only after the user explicitly confirms the plan.

    First supply only sql. Show the returned plan to the user and wait for their
    confirmation. Then supply only confirmation_id. Signed download links are
    short-lived bearer credentials. Never confirm on behalf of the user.
    """
    from .conversation_api import public_base_url
    from .mcp_context import current_conversation_id, current_requester
    from .mcp_contract import ToolInvalidInput, ToolUnavailable

    if bool(sql) == bool(confirmation_id) or (
        confirmation_id and metric_refs is not None
    ):
        raise ToolInvalidInput("请只提供 SQL 或确认 id")
    if current_conversation_id():
        raise ToolInvalidInput("在线查询须在会话中确认")
    resolved_project_id = project_id or DEFAULT_PROJECT_ID
    user = current_requester()
    try:
        if sql:
            return await _create_plan(
                PlanInput(sql=sql, metric_refs=metric_refs),
                user,
                source="mcp",
                project_id=project_id,
            )
        _cleanup_expired_conversation_results(confirmation_id, user)
        with sessions()() as db:
            row = db.get(QueryExecution, confirmation_id)
            if (
                row is None
                or row.owner_id != user.id
                or row.conversation_id is not None
            ):
                raise HTTPException(404, "查询不存在")
        result = await _execute_with_audit(
            confirmation_id,
            ExecuteInput(),
            user,
            kind="mcp",
            expected_project_id=project_id,
        )
        can_download = False
        with sessions()() as db:
            project_row = db.get(Project, resolved_project_id)
            if project_row is not None:
                can_download = evaluate(
                    db,
                    user.id,
                    "result.download",
                    project_row.id,
                    project_type=project_row.type,
                    project_frozen=project_row.status in ("archived", "deleting"),
                ).allowed
        if can_download:
            result["download_urls"] = _download_links(
                confirmation_id, user, public_base_url()
            )
        else:
            result["download_urls"] = {}
        return result
    except HTTPException as exc:
        if exc.status_code == 503:
            raise ToolUnavailable(str(exc.detail)) from exc
        raise ToolInvalidInput(str(exc.detail)) from exc


def _claim_context(db, query_id, user, expected_project_id):
    row = db.get(QueryExecution, query_id)
    if row is None or row.owner_id != user.id:
        raise HTTPException(404, "查询不存在")
    saved_plan, project_id = _resolved_plan_project(db, row)
    if expected_project_id is not None and project_id != expected_project_id:
        raise HTTPException(404, "查询不存在")
    require_query_project_access(db, project_id, user, permission="sql.execute")
    return row, saved_plan, project_id


async def _execute(
    query_id: str,
    body: ExecuteInput,
    user: Requester,
    audit_id: str,
    *,
    expected_project_id: str | None = None,
):
    # Resolve executor plugins before acquiring SQLite's writer lock.
    with sessions()() as db:
        _, _, configured_project = _claim_context(
            db, query_id, user, expected_project_id
        )
    plugin, config = _call_config(configured_project)
    with sessions().begin() as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        row, saved_plan, project_id = _claim_context(
            db, query_id, user, configured_project
        )
        limit = body.limit if body.limit is not None else config.get("row_limit", 1000)
        if limit > config.get("row_limit", 1000):
            raise HTTPException(422, "超过返回行数上限")
        cutoff = datetime.now(UTC) - timedelta(
            seconds=config.get("confirmation_ttl_seconds", 1800)
        )
        if row.created_at.replace(tzinfo=UTC) <= cutoff:
            raise HTTPException(410, "查询确认已过期")
        if row.status == "failed":
            raise HTTPException(
                409, {"code": "replan_required", "message": "执行失败，请重新规划"}
            )
        if row.status != "planned":
            raise HTTPException(
                409, {"code": "plan_already_claimed", "message": "查询已执行"}
            )
        bindings = db.scalars(
            select(QueryPlanBinding).where(QueryPlanBinding.query_id == query_id)
        ).all()
        evaluate_plan_gate(
            db,
            project_id,
            bindings,
            saved_plan.get("project_revision"),
            claim=True,
            generation=saved_plan.get("evaluation_generation"),
        )
        secret = db.get(PersonalDtbToken, user.id)
        if secret is None:
            raise HTTPException(400, "请先在个人设置中保存 DTB / AI Gov Dev Key")
        token = decrypt(secret.encrypted_token)
        sql = row.sql
        is_conversation_query = row.conversation_id is not None
        claimed = db.execute(
            update(QueryExecution)
            .where(
                QueryExecution.id == query_id,
                QueryExecution.status == "planned",
                QueryExecution.created_at > cutoff,
            )
            .values(status="running")
            .execution_options(synchronize_session=False)
        ).rowcount
        if not claimed:
            raise HTTPException(
                409, {"code": "plan_claim_conflict", "message": "无法认领查询计划"}
            )
    started = time.monotonic()
    status, result, key = "failed", None, None
    stage, category = "unknown", "unknown"
    try:
        stage = "validate_sql"
        tree = _validate_sql(sql)
        stage = "table_catalog"
        generation = saved_plan.get("evaluation_generation")
        knowledge_snapshot = (
            project_context.bind_evaluation_read(project_id, generation)
            if generation is not None
            else nullcontext()
        )
        with knowledge_snapshot:
            tables = _tables_and_partitions(tree, project_id=project_id)
        cap = min(
            config.get("download_limit", 100000),
            saved_plan.get("execution_limit", config.get("download_limit", 100000)),
        )

        def bounded_sql(dialect: str) -> str:
            statement = tree.sql(
                dialect=dialect,
                unsupported_level=(
                    sqlglot.ErrorLevel.RAISE
                    if dialect == "presto"
                    else sqlglot.ErrorLevel.WARN
                ),
            )
            return f"SELECT * FROM ({statement}) AS _dataagent_query LIMIT {cap}"

        executor = plugin.bind(config, token)
        gateway = isinstance(executor, DtbAiGatewayExecutor)
        bounded = bounded_sql(
            "presto" if gateway and executor.data_source == "presto" else "doris"
        )
        async with asyncio.timeout(config.get("timeout_seconds", 300)):
            stage = "submit"
            key = await executor.submit(bounded, cap)
            stage = "wait"
            key, result = await wait_for_query_result(
                executor, key, bounded, cap, fallback_sql=lambda: bounded_sql("presto")
            )
        stage = "result"
        columns, rows = result.get("columns"), result.get("data")
        names = column_names(columns)
        if names is None:
            raise ExecutorError("执行器返回结果格式无效")
        if (
            not isinstance(rows, list)
            or len(rows) > cap
            or not all(isinstance(r, list) and len(r) == len(names) for r in rows)
        ):
            raise ExecutorError("执行器返回无效结果或超过下载上限")
        status = "succeeded"
        from .change_impact_service import stale_query_warnings

        payload = {
            "id": query_id,
            "columns": names,
            "rows": rows[:limit],
            "row_count": len(rows),
            "possibly_truncated": len(rows) >= min(limit, cap),
            **query_engine_details(result),
        }
        if gateway and is_conversation_query:
            payload["executed_sql"] = {
                "sql": result["executed_sql"],
                "executed": True,
                "dialect": "hive" if result["data_source"] == "presto" else "doris",
            }
        warnings = stale_query_warnings(project_id, tables, sql)
        if warnings:
            payload["warnings"] = warnings
        return payload
    except ExecutorAuthenticationError as exc:
        category = "authentication"
        executor_stage = getattr(exc, "failure_stage", None)
        if executor_stage == "submit":
            stage = "submit"
        elif executor_stage == "poll":
            stage = "wait"
        raise _annotate_query_failure(
            HTTPException(
                401,
                str(exc) or "DTB / AI Gov Dev Key 失效，请在个人设置中更新",
            ),
            stage,
            category,
        ) from None
    except TimeoutError:
        category = "timeout"
        raise _annotate_query_failure(
            HTTPException(504, "查询超时"), stage, category
        ) from None
    except ExecutorError as exc:
        category = getattr(exc, "failure_category", "unknown")
        executor_stage = getattr(exc, "failure_stage", None)
        if executor_stage in {"submit", "poll", "download"}:
            stage = {"submit": "submit", "poll": "wait", "download": "result"}[
                executor_stage
            ]
        raise _annotate_query_failure(
            HTTPException(502, "查询执行失败"), stage, category
        ) from None
    except HTTPException as exc:
        failure_stage = getattr(exc, "failure_stage", None)
        if failure_stage is not None:
            stage = safe_query_stage(failure_stage)
        failure_category = getattr(exc, "failure_category", None)
        category = (
            safe_dtb_category(failure_category)
            if failure_category is not None
            else "unknown"
        )
        if category == "unknown":
            category = "sql" if stage == "validate_sql" else "table_or_catalog"
        detail = {
            "validate_sql": "SQL 校验失败",
            "table_catalog": "查询未通过目录或分区校验",
        }.get(stage, "查询执行失败")
        raise _annotate_query_failure(
            HTTPException(exc.status_code, detail), stage, category
        ) from None
    except Exception:  # noqa: BLE001 - unknown failures degrade to a fixed category
        category = "unknown"
        raise _annotate_query_failure(
            HTTPException(502, "查询执行失败"), stage, category
        ) from None
    finally:
        with sessions().begin() as db:
            row = db.get(QueryExecution, query_id)
            row.status = status
            row.elapsed_ms = int((time.monotonic() - started) * 1000)
            record = db.get(QueryAudit, audit_id)
            record.status = status
            record.elapsed_ms = row.elapsed_ms
            record.row_count = len(result["data"]) if status == "succeeded" else None
            if status == "succeeded":
                row.rows = json.dumps(result, ensure_ascii=False)
                row.row_count = len(result["data"])
            if key is not None:
                row.query_key = key
            if status != "succeeded":
                _record_execution_failure(db, row, stage, category)


def audit_revoked_token_attempt(
    credentials: HTTPAuthorizationCredentials | None,
    kind: str,
    query_id: str | None = None,
    *,
    stage: str | None = None,
) -> None:
    """Audit an entry rejected because the bearer token was revoked.

    Unknown credentials are not audited: there is no real identity to attach
    the attempt to.  Only the digest is looked up; the credential, digest and
    request body are never stored or logged.  Callers that cannot prove a
    query id, such as the MCP transport, omit it rather than trusting the
    request.
    """
    if credentials is None or credentials.scheme.lower() != "bearer":
        return
    token_digest = digest(credentials.credentials)
    with sessions().begin() as db:
        credential_version: int | None = None
        user = db.query(User).filter(User.credential_digest == token_digest).first()
        if user is not None:
            if user.status == "active":
                return
            owner_id = user.id
            credential_version = user.credential_version
        else:
            revoked = db.get(RevokedCredentialDigest, token_digest)
            if revoked is not None:
                owner_id = revoked.user_id
                credential_version = revoked.credential_version
            else:
                scoped = db.get(AgentCredential, token_digest)
                if scoped is None:
                    return
                owner = db.get(User, scoped.owner_id)
                if owner is None:
                    return
                owner_id = owner.id
                credential_version = scoped.credential_version
        detail: dict[str, object] = {"entry": kind}
        if query_id is not None:
            detail["query_id"] = query_id
        if stage is not None:
            detail["stage"] = stage
        if credential_version is not None:
            detail["credential_version"] = credential_version
        db.add(
            QueryAudit(
                id=uuid.uuid4().hex,
                owner_id=owner_id,
                sql=json.dumps(detail, ensure_ascii=False),
                kind=kind,
                status="rejected_401",
                row_count=None,
                elapsed_ms=0,
            )
        )


def _audit_mcp_rejection(
    db,
    owner_id: str,
    status_code: int,
    stage: str,
    *,
    credential_version: int | None = None,
) -> None:
    detail: dict[str, object] = {"entry": "mcp", "stage": stage}
    if credential_version is not None:
        detail["credential_version"] = credential_version
    db.add(
        QueryAudit(
            id=uuid.uuid4().hex,
            owner_id=owner_id,
            sql=json.dumps(detail, ensure_ascii=False),
            kind="mcp",
            status=f"rejected_{status_code}",
            row_count=None,
            elapsed_ms=0,
        )
    )


def audit_mcp_authentication_rejection(
    credentials: HTTPAuthorizationCredentials | None,
    status_code: int,
    *,
    conversation_id: str | None = None,
    turn_id: str | None = None,
) -> None:
    """Audit an MCP rejection that happens before tool dispatch.

    The identity always comes from the credential record, never from request
    headers or the body.  A 401 needs a disabled user's token, a replaced login
    digest in ``revoked_credential_digests``, or a real agent credential whose
    owner is disabled or rotated credentials; a 409 needs an agent credential
    whose stored conversation and turn match the request and whose stored
    project is frozen.  Unknown credentials and forged header values write no
    audit.  No query id can be proven at this stage, so none is stored.
    """
    if status_code not in (401, 409):
        return
    if credentials is None or credentials.scheme.lower() != "bearer":
        return
    token_digest = digest(credentials.credentials)
    with sessions().begin() as db:
        credential_version: int | None = None
        user = db.query(User).filter(User.credential_digest == token_digest).first()
        if user is not None:
            if status_code != 401 or user.status == "active":
                return
            owner_id = user.id
        else:
            revoked = db.get(RevokedCredentialDigest, token_digest)
            if revoked is not None:
                if status_code != 401:
                    return
                owner_id = revoked.user_id
                credential_version = revoked.credential_version
            else:
                scoped = db.get(AgentCredential, token_digest)
                if scoped is None:
                    return
                if status_code == 409 and (
                    scoped.conversation_id != conversation_id
                    or str(scoped.turn_id) != turn_id
                    or not project_is_frozen(scoped.project_id)
                ):
                    return
                owner = db.get(User, scoped.owner_id)
                if owner is None:
                    return
                if status_code == 401 and (
                    owner.status == "active"
                    and owner.credential_version == scoped.credential_version
                ):
                    return
                owner_id = owner.id
                if (
                    status_code == 401
                    and owner.credential_version != scoped.credential_version
                ):
                    credential_version = scoped.credential_version
        _audit_mcp_rejection(
            db,
            owner_id,
            status_code,
            "authentication",
            credential_version=credential_version,
        )


def audit_mcp_project_rejection(owner_id: str, status_code: int) -> None:
    """Audit a project-resolution rejection for an authenticated MCP caller."""
    if status_code not in (404, 409):
        return
    with sessions().begin() as db:
        if db.get(User, owner_id) is None:
            return
        _audit_mcp_rejection(db, owner_id, status_code, "project_resolution")


def _query_requester_dependency(kind: str):
    def dependency(
        query_id: str,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> Requester:
        try:
            return _authenticated(credentials)
        except HTTPException as exc:
            if exc.status_code == 401:
                try:
                    audit_revoked_token_attempt(credentials, kind, query_id)
                except Exception:
                    logger.exception("failed to audit a revoked token attempt")
            raise

    return dependency


query_requester = _query_requester_dependency("query")
download_requester = _query_requester_dependency("download")
download_link_requester = _query_requester_dependency("download_link_created")


@router.post("/api/v1/queries/{query_id}/execute")
async def execute(
    query_id: str,
    body: ExecuteInput,
    user: Annotated[Requester, Depends(query_requester)],
):
    with sessions()() as db:
        row = db.get(QueryExecution, query_id)
        if row is None or row.owner_id != user.id:
            raise HTTPException(404, "查询不存在")
        if row.conversation_id is not None:
            raise HTTPException(403, "在线查询需要在会话中确认")
    return await _execute_with_audit(query_id, body, user)


async def execute_for_turn(
    query_id: str, user: Requester, conversation_id: str, turn_id: int
):
    with sessions()() as db:
        row = db.get(QueryExecution, query_id)
        if (
            row is None
            or row.owner_id != user.id
            or row.conversation_id != conversation_id
            or row.turn_id != turn_id
        ):
            raise HTTPException(404, "查询不存在")
    return await _execute_with_audit(query_id, ExecuteInput(), user)


async def _execute_with_audit(
    query_id: str,
    body: ExecuteInput,
    user: Requester,
    kind="query",
    *,
    expected_project_id: str | None = None,
):
    with sessions()() as db:
        row = db.get(QueryExecution, query_id)
        if row is None or row.owner_id != user.id:
            raise HTTPException(404, "查询不存在")
        sql = row.sql
    started = time.monotonic()
    audit_id = uuid.uuid4().hex
    with sessions().begin() as db:
        db.add(
            QueryAudit(
                id=audit_id,
                owner_id=user.id,
                sql=sql,
                kind=kind,
                status="running",
                row_count=None,
                elapsed_ms=0,
            )
        )
    status, count = "failed", None
    try:
        result = await _execute(
            query_id,
            body,
            user,
            audit_id,
            expected_project_id=expected_project_id,
        )
        status, count = "succeeded", result["row_count"]
        return result
    except HTTPException as exc:
        status = f"rejected_{exc.status_code}"
        raise
    finally:
        with sessions().begin() as db:
            record = db.get(QueryAudit, audit_id)
            record.status = status
            record.row_count = count
            record.elapsed_ms = int((time.monotonic() - started) * 1000)


@router.get("/api/v1/query-audit")
def audit(_: Annotated[str, Depends(admin)]):
    with sessions()() as db:
        return [
            {
                "id": row.id,
                "owner_id": row.owner_id,
                "sql": row.sql,
                "status": row.status,
                "kind": row.kind,
                "type": "取样" if row.kind == "sample" else "查询",
                "row_count": row.row_count,
                "elapsed_ms": row.elapsed_ms,
            }
            for row in db.query(QueryAudit)
            .order_by(QueryAudit.created_at.desc())
            .limit(1000)
        ]


def _owned_query_history(db, query_id, user, *, permission):
    row = db.get(QueryExecution, query_id)
    if row is None or row.owner_id != user.id:
        raise HTTPException(404, "查询不存在")
    saved_plan, project_id = _resolved_plan_project(db, row)
    try:
        require_query_project_access(
            db, project_id, user, permission=permission, allow_archived=True
        )
    except HTTPException as exc:
        if exc.status_code == 403:
            raise HTTPException(404, "查询不存在") from None
        raise
    return row, saved_plan, project_id


@router.get("/api/v1/queries/{query_id}")
def get_result(query_id: str, user: Annotated[Requester, Depends(current_requester)]):
    _cleanup_expired_conversation_results(query_id, user)
    with sessions()() as db:
        row, saved_plan, project_id = _owned_query_history(
            db, query_id, user, permission="history.read_own"
        )
        result = json.loads(row.rows) if row.rows else None
        row_limit = saved_plan.get("row_limit", 1000)
        try:
            _, config = _call_config(project_id)
            row_limit = config.get("row_limit", row_limit)
        except HTTPException as exc:
            if exc.status_code not in (422, 503):
                raise
        return {
            "id": row.id,
            "status": row.status,
            "row_count": row.row_count,
            "elapsed_ms": row.elapsed_ms,
            "columns": result.get("columns") if result else None,
            "rows": result["data"][:row_limit] if result else None,
            **query_engine_details(result),
        }


_MISSING_PLAN_PROJECT = object()


def _plan_dict(row, *, not_found_detail: str) -> dict:
    if row.plan_data is None:
        return {}
    try:
        plan = json.loads(row.plan_data)
    except (TypeError, ValueError):
        raise HTTPException(404, not_found_detail) from None
    if not isinstance(plan, dict):
        raise HTTPException(404, not_found_detail)
    return plan


def _bound_conversation_project(db, row, *, not_found_detail: str) -> str | None:
    if row.conversation_id is None:
        return None
    conversation = db.get(Conversation, row.conversation_id)
    if conversation is None or conversation.owner_id != row.owner_id:
        raise HTTPException(404, not_found_detail)
    project_id = conversation.project_id
    if (
        not isinstance(project_id, str)
        or not project_id
        or project_id != project_id.strip()
    ):
        raise HTTPException(404, not_found_detail)
    return project_id


def _resolved_plan_project(
    db, row, *, not_found_detail: str = "查询不存在"
) -> tuple[dict, str]:
    """Return the plan's own project, failing closed when it is not provable.

    ``plan_data.project_id`` is the only authorization source (#232).  The
    field arrived with project scoping in #178 (4be73d2); every later writer
    stores it unconditionally.  A plan without it therefore predates project
    scoping, when REST, conversation and MCP plan creation all targeted the
    default project.  That code history is the only compatibility path.

    A bound conversation is an integrity check, never an authorization source.
    A non-default conversation on a plan without ``project_id`` cannot have
    been produced by a known writer, so it is denied instead of being used to
    grant access to the conversation's project.  Invalid JSON, a non-object
    plan, a malformed project id, an unknown source or a conflicting
    conversation also fail closed.
    """
    plan = _plan_dict(row, not_found_detail=not_found_detail)
    planned_project = plan.get("project_id", _MISSING_PLAN_PROJECT)
    if planned_project is not _MISSING_PLAN_PROJECT:
        if (
            not isinstance(planned_project, str)
            or not planned_project
            or planned_project != planned_project.strip()
        ):
            raise HTTPException(404, not_found_detail)
        bound_project = _bound_conversation_project(
            db, row, not_found_detail=not_found_detail
        )
        if bound_project is not None and bound_project != planned_project:
            raise HTTPException(404, not_found_detail)
        return plan, planned_project

    # #81 introduced conversation_id and plan_data together.  A bound row with
    # no plan cannot come from that writer and is treated as damaged.
    if row.plan_data is None and row.conversation_id is not None:
        raise HTTPException(404, not_found_detail)
    if plan.get("source") not in (None, "", "mcp"):
        raise HTTPException(404, not_found_detail)
    bound_project = _bound_conversation_project(
        db, row, not_found_detail=not_found_detail
    )
    if bound_project is not None and bound_project != "default":
        raise HTTPException(404, not_found_detail)
    return plan, "default"


_METRIC_CALCULATION_FIELDS = frozenset(
    {
        "expression",
        "dialect",
        "filters",
        "grain",
        "dependencies",
        "concept_ref",
        "table",
        "tables",
    }
)


def metric_binding_impact(db, project_id, generation, metrics, previous=None):
    """Read the reverse index and replay one query per SQL and binding set."""
    previous = previous or {}
    patches = {}
    report = {}
    for slug, patch in sorted(metrics.items()):
        ref = override_metric_ref(slug)
        old = previous.get(slug, {})
        removed = (old.keys() - patch.keys()) & _METRIC_CALCULATION_FIELDS
        if not patch.get("deprecated") and not any(
            patch.get(key) != old.get(key) for key in _METRIC_CALCULATION_FIELDS
        ):
            continue
        patches[ref] = (patch, removed)
        report[ref] = {
            "new_selection": "excluded"
            if patch.get("deprecated")
            else "current_definition",
            "old_binding": "preserve_snapshot_replan_on_version_change",
            "replaced_by": replacement_metric_ref(patch.get("replaced_by")),
            "rollback": "revert_proposal_and_publish",
            "queries": [],
            "replays": [],
        }
    if not report:
        return report

    affected = (
        select(QueryPlanBinding.query_id)
        .where(QueryPlanBinding.metric_ref.in_(report))
        .distinct()
    )
    rows = db.execute(
        select(QueryExecution, QueryPlanBinding)
        .join(QueryPlanBinding, QueryExecution.id == QueryPlanBinding.query_id)
        .where(QueryExecution.id.in_(affected))
        .order_by(QueryExecution.id, QueryPlanBinding.metric_ref)
    )
    seen = {}
    for query_id, records in groupby(rows, key=lambda record: record[0].id):
        pairs = list(records)
        query = pairs[0][0]
        try:
            planned_project = _plan_project_id(db, query)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            continue
        if planned_project != project_id:
            continue
        historical = {
            binding.metric_ref: (binding.version, binding.metric_snapshot)
            for _, binding in pairs
        }
        key = (query.sql, json.dumps(historical, sort_keys=True))
        if key not in seen:
            try:
                tree = _validate_sql(query.sql)
            except HTTPException:
                replay = {"status": "unavailable", "reason": "invalid_saved_sql"}
            else:
                try:
                    replay = replay_metric_bindings(
                        tree, project_id, generation, historical, patches
                    )
                except (
                    knowledge.StorageUnavailable,
                    RuntimeError,
                    ValueError,
                    OSError,
                ):
                    logger.warning(
                        "Unable to replay metric bindings for query %s", query_id
                    )
                    replay = {
                        "status": "unavailable",
                        "reason": "definition_unavailable",
                    }
            seen[key] = query_id
            for ref in historical.keys() & report.keys():
                report[ref]["replays"].append({"query_id": query_id, **replay})
        for ref in historical.keys() & report.keys():
            report[ref]["queries"].append(
                {
                    "query_id": query_id,
                    "status": query.status,
                    "version": historical[ref][0],
                    "replay_query_id": seen[key],
                }
            )
    return report


def _plan_project_id(db, row, *, not_found_detail: str = "查询不存在") -> str:
    _, project_id = _resolved_plan_project(db, row, not_found_detail=not_found_detail)
    return project_id


def _require_query_project_access(
    db, row, user: Requester, *, permission: str = "result.download"
) -> str:
    """All query access follows the project recorded on the plan itself."""
    project_id = _plan_project_id(db, row)
    require_query_project_access(db, project_id, user, permission=permission)
    return project_id


DOWNLOAD_LINK_TTL_SECONDS = 30 * 60
DOWNLOAD_FORMATS = ("csv", "xlsx", "json")


def _download_signature(query_id: str, format: str, expires: int) -> str:
    message = f"{query_id}:{format}:{expires}".encode()
    key = hmac.new(
        os.environ["DATAAGENT_ENCRYPTION_KEY"].encode(),
        b"semantica-dataagent/download-link/v1",
        hashlib.sha256,
    ).digest()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def _audit_download(
    owner_id: str, query_id: str, format: str, kind: str, status="succeeded"
) -> None:
    with sessions().begin() as db:
        db.add(
            QueryAudit(
                id=uuid.uuid4().hex,
                owner_id=owner_id,
                sql=json.dumps({"query_id": query_id, "format": format}),
                kind=kind,
                status=status,
                row_count=None,
                elapsed_ms=0,
            )
        )


def _download_links(query_id: str, user: Requester, base: str) -> dict[str, str]:
    _cleanup_expired_conversation_results(query_id, user)
    denial = None
    with sessions()() as db:
        row = db.get(QueryExecution, query_id)
        if row is None or row.owner_id != user.id or row.status != "succeeded":
            raise HTTPException(404, "查询结果不存在")
        try:
            _require_query_project_access(db, row, user)
        except HTTPException as exc:
            denial = exc
    if denial is not None:
        _audit_download(
            user.id,
            query_id,
            "all",
            "download_link_created",
            f"rejected_{denial.status_code}",
        )
        raise denial
    expires = int(time.time()) + DOWNLOAD_LINK_TTL_SECONDS
    links = {}
    for fmt in DOWNLOAD_FORMATS:
        signature = _download_signature(query_id, fmt, expires)
        links[fmt] = (
            f"{base}/api/v1/queries/{query_id}/download-link/{fmt}/{expires}/{signature}"
        )
        _audit_download(user.id, query_id, fmt, "download_link_created")
    return links


@router.post("/api/v1/queries/{query_id}/download-links")
def create_download_links(
    query_id: str, user: Annotated[Requester, Depends(download_link_requester)]
):
    return _download_links(query_id, user, "")


@router.get("/api/v1/queries/{query_id}/download-link/{format}/{expires}/{signature}")
async def download_link(query_id: str, format: str, expires: str, signature: str):
    if not expires.isascii() or not expires.isdigit() or len(expires) > 12:
        raise HTTPException(404, "查询结果不存在")
    deadline = int(expires)
    if (
        format not in DOWNLOAD_FORMATS
        or deadline <= int(time.time())
        or not signature.isascii()
        or not hmac.compare_digest(
            _download_signature(query_id, format, deadline), signature
        )
    ):
        raise HTTPException(404, "查询结果不存在")
    denial = None
    owner_id = None
    with sessions()() as db:
        row = db.get(QueryExecution, query_id)
        if row is None:
            raise HTTPException(404, "查询结果不存在")
        owner_id = row.owner_id
        owner = db.get(User, owner_id)
        user = Requester(
            id=owner_id,
            role=owner.role if owner is not None else "",
            token="",
        )
        try:
            _require_query_project_access(db, row, user, permission="result.download")
        except HTTPException as exc:
            denial = exc
    if denial is not None:
        _audit_download(
            owner_id,
            query_id,
            format,
            "download_link_used",
            f"rejected_{denial.status_code}",
        )
        raise denial
    response = await download(query_id, user, format)
    _audit_download(user.id, query_id, format, "download_link_used")
    return response


@router.get("/api/v1/queries/{query_id}/download")
async def download(
    query_id: str,
    user: Annotated[Requester, Depends(download_requester)],
    format: Literal["csv", "xlsx", "json"] = "csv",
):
    _cleanup_expired_conversation_results(query_id, user)
    denial = None
    project_id: str | None = None
    with sessions()() as db:
        row = db.get(QueryExecution, query_id)
        if row is None or row.owner_id != user.id or row.status != "succeeded":
            raise HTTPException(404, "查询结果不存在")
        try:
            project_id = _require_query_project_access(db, row, user)
        except HTTPException as exc:
            denial = exc
        if denial is None:
            if row.rows and (
                row.conversation_id is not None
                or (row.plan_data and json.loads(row.plan_data).get("source") == "mcp")
            ):
                saved = json.loads(row.rows)
                names = column_names(saved["columns"])
                values = saved["data"]
                if format == "json":
                    content = json.dumps(
                        {"columns": names, "rows": values}, ensure_ascii=False
                    ).encode()
                    content_type = "application/json"
                elif format == "csv":
                    buffer = io.StringIO(newline="")
                    writer = csv.writer(buffer, lineterminator="\n")
                    writer.writerow(names)
                    writer.writerows(values)
                    content, content_type = (
                        buffer.getvalue().encode("utf-8"),
                        "text/csv",
                    )
                else:
                    from openpyxl import Workbook
                    from openpyxl.cell import WriteOnlyCell

                    workbook = Workbook(write_only=True)
                    sheet = workbook.create_sheet()
                    for values_row in [names, *values]:
                        cells = []
                        for value in values_row:
                            if isinstance(value, (dict, list)):
                                value = json.dumps(value, ensure_ascii=False)
                            cell = WriteOnlyCell(sheet, value=value)
                            if isinstance(value, str):
                                cell.data_type = "s"
                            cells.append(cell)
                        sheet.append(cells)
                    buffer = io.BytesIO()
                    workbook.save(buffer)
                    content = buffer.getvalue()
                    content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                return Response(
                    content,
                    media_type=content_type,
                    headers={
                        "Content-Disposition": f'attachment; filename="query.{format}"'
                    },
                )
            secret = db.get(PersonalDtbToken, user.id)
            if secret is None:
                raise HTTPException(400, "请先在个人设置中保存 DTB / AI Gov Dev Key")
            key, token = row.query_key, decrypt(secret.encrypted_token)
    if denial is not None:
        _audit_download(
            user.id,
            query_id,
            format,
            "download",
            f"rejected_{denial.status_code}",
        )
        raise denial
    plugin, config = _call_config(project_id)
    try:
        async with asyncio.timeout(config.get("timeout_seconds", 300)):
            content, content_type = await plugin.bind(config, token).download(
                key, format
            )
    except ExecutorAuthenticationError as exc:
        raise HTTPException(401, str(exc)) from exc
    except (ExecutorError, TimeoutError) as exc:
        raise HTTPException(502, "下载失败") from exc
    return Response(
        content,
        media_type=content_type or "application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="query.{format}"'},
    )


class ProvenanceQuery(BaseModel):
    id: str
    project_id: str
    status: str
    created_at: UtcDatetime


class ProvenanceMarkdownSection(BaseModel):
    doc_path: str
    chunk_ref: str
    section: str
    chunk_sha256: str
    content_version: str
    upload_commit: str


class ProvenanceGitCommit(BaseModel):
    sha: str
    paths: list[str]
    source_change_sha: str | None
    md_section: ProvenanceMarkdownSection | None


class ProvenanceBuild(BaseModel):
    id: int
    generation: str
    git_commit: ProvenanceGitCommit | None


class ProvenanceApproval(BaseModel):
    origin: str | None
    tier: str
    reviewed_at: UtcDatetime | None
    commit_sha: str
    revert_commit_sha: str | None
    reverted_at: UtcDatetime | None
    build: ProvenanceBuild


class ProvenanceProposal(BaseModel):
    id: str
    source: str
    status: str
    approval: ProvenanceApproval


class MetricVersionSnapshot(BaseModel):
    version: str
    expression: str | None = None
    filters: list[str] | None = None
    grain_json: str | None = None
    source_type: Literal["ossie", "override", "canonical", "unknown"]
    paths: list[str]
    origin_proposal: ProvenanceProposal | None
    origin_note: Literal["无提案来源", "提案来源无法核实"] | None
    build: ProvenanceBuild | None


class ProvenanceBinding(BaseModel):
    metric_ref: str
    binding_source: Literal["explicit", "inferred"]
    metric_version_snapshot: MetricVersionSnapshot


class QueryProvenance(BaseModel):
    query: ProvenanceQuery
    plan_bindings: list[ProvenanceBinding]


def _metric_sources(project_id, generation, bindings):
    """Read source metadata only for the exact generation and bound version."""
    if not isinstance(generation, str) or not bindings:
        return {}
    versions = {binding.metric_ref: binding.version for binding in bindings}
    try:
        values = project_context.with_generation(
            project_context.current_project(project_id).values, generation
        )
        rows = knowledge.execute(
            knowledge.read_graph(values),
            """
            MATCH (m:SDAMetricDefinition {generation:$generation})
            WHERE m.ref IN $refs
            RETURN m.ref AS ref, m.definition_version AS version,
                   m.expression AS expression, m.filters AS filters,
                   m.grain_json AS grain_json, m.source AS source,
                   m.source_file AS source_file, m.source_files AS source_files
            """,
            {"generation": generation, "refs": list(versions)},
        )
    except (knowledge.StorageUnavailable, RuntimeError, ValueError, OSError):
        logger.warning(
            "Metric provenance source snapshot unavailable for %s", project_id
        )
        return {}

    sources = {}
    for row in rows:
        if row["ref"] not in versions or versions[row["ref"]] != row["version"]:
            continue
        sources[row["ref"]] = {
            "expression": row.get("expression"),
            "filters": row.get("filters"),
            "grain_json": row.get("grain_json"),
            "source": row["source"],
            "paths": metric_source_paths(row["source_file"], row["source_files"]),
        }
    return sources


def _markdown_section(db, proposal):
    evidence = trigger_evidence(proposal.gate_report)
    run = evidence.get("discovery_run_id")
    if not isinstance(run, str) or not run.startswith("upload:"):
        return None
    try:
        job = db.get(DocumentExtractionJob, int(run.removeprefix("upload:")))
    except (ValueError, OverflowError):
        return None
    if job is None or job.project_id != proposal.project_id:
        return None
    generation = evidence.get("upload_generation")
    chunk_ref = evidence.get("chunk_ref")
    if not isinstance(generation, str) or not isinstance(chunk_ref, str):
        return None
    mark = db.get(
        DocumentExtractionWatermark,
        (proposal.project_id, generation, job.doc_path, chunk_ref),
    )
    if (
        mark is None
        or mark.content_version != evidence.get("upload_content_version")
        or mark.chunk_sha256 != evidence.get("chunk_sha256")
        or mark.section != evidence.get("section")
        or not any(
            entry.get("proposal_id") == proposal.id for entry in mark.disposition
        )
    ):
        return None
    return ProvenanceMarkdownSection(
        doc_path=mark.doc_path,
        chunk_ref=mark.chunk_ref,
        section=mark.section,
        chunk_sha256=mark.chunk_sha256,
        content_version=mark.content_version,
        upload_commit=job.source_commit,
    )


def _provenance_bindings(db, project_id, saved_plan, bindings):
    revision = saved_plan.get("project_revision")
    if not isinstance(revision, list) or len(revision) != 4:
        revision = [None] * 4
    generation, build_id, _, _ = revision
    build = (
        db.scalar(
            select(Build).filter_by(
                id=build_id,
                project_id=project_id,
                generation=generation,
                status="succeeded",
            )
        )
        if type(build_id) is int and isinstance(generation, str)
        else None
    )
    snapshots = {}
    legacy_bindings = []
    for binding in bindings:
        if binding.metric_snapshot is not None:
            try:
                snapshots[binding.metric_ref] = BoundMetricSnapshot.model_validate(
                    binding.metric_snapshot
                )
                continue
            except ValidationError:
                logger.warning("Invalid metric snapshot for query %s", binding.query_id)
        legacy_bindings.append(binding)
    sources = _metric_sources(project_id, generation, legacy_bindings) if build else {}

    directory = project_context.source_directory_value(project_id) if build else None
    root = Path(directory).expanduser() if directory else None

    @cache
    def path_history(path):
        return (
            git(
                root,
                "log",
                "--first-parent",
                "--full-history",
                "-101",
                "--format=%H",
                build.source_commit,
                "--",
                path,
            )
            .decode()
            .splitlines()
        )

    try:
        source_hashes = json.loads(build.source_hashes or "{}") if build else {}
    except ValueError:
        source_hashes = {}
    if not isinstance(source_hashes, dict):
        source_hashes = {}

    @cache
    def committed_source(path, *, revision=False):
        data = git(root, "show", f"{build.source_commit}:{path}")
        if revision:
            return path in source_hashes
        return hashlib.sha256(data).hexdigest() == source_hashes.get(path)

    @cache
    def override_metrics(commit):
        return read_model_overrides_at(root, commit)["metrics"]

    def override_head_path(binding):
        from .revisions import head_path

        slug = binding.metric_ref.removeprefix("metric:")
        return head_path(override_entry_path("metrics", slug)).as_posix()

    def source_change(binding, source_type, paths):
        if not (build and build.source_commit and root and (root / ".git").is_dir()):
            return None
        try:
            if source_type == "override":
                slug = binding.metric_ref.removeprefix("metric:")
                path = override_head_path(binding)
                if not committed_source(path, revision=True):
                    return None
                entry = override_metrics(build.source_commit).get(slug)
                if entry is None:
                    return None
                history = path_history(path)
                for newer, older in pairwise(history):
                    if override_metrics(older).get(slug) != entry:
                        return newer
                if history and len(history) < 101:
                    return history[-1]
            elif len(paths) == 1 and committed_source(paths[0]):
                history = path_history(paths[0])
                return history[0] if history else None
        except (OSError, ValueError, yaml.YAMLError):
            return None
        return None

    result = []
    for binding in bindings:
        snapshot = snapshots.get(binding.metric_ref)
        source = (
            snapshot.model_dump(include={"source", "paths"})
            if snapshot
            else sources.get(binding.metric_ref, {})
        )
        source_type = {
            "ossie": "ossie",
            "overrides": "override",
            "canonical": "canonical",
        }.get(
            source.get("source"),
            "canonical" if source.get("source") or source.get("paths") else "unknown",
        )
        paths = source.get("paths", [])
        if source_type == "override":
            paths = sorted({*paths, override_head_path(binding)})
        change_sha = source_change(binding, source_type, paths)
        proposal = _origin_proposal(
            db, project_id, binding, source_type, paths, change_sha
        )
        build_view = None
        if build is not None:
            commit = None
            if build.source_commit:
                commit = ProvenanceGitCommit(
                    sha=build.source_commit,
                    paths=paths,
                    source_change_sha=change_sha,
                    md_section=_markdown_section(db, proposal) if proposal else None,
                )
            build_view = ProvenanceBuild(
                id=build.id, generation=generation, git_commit=commit
            )
        origin = None
        if proposal and build_view:
            origin = ProvenanceProposal(
                id=proposal.id,
                source=proposal.source,
                status=proposal.status,
                approval=ProvenanceApproval(
                    origin=proposal.approval_origin,
                    tier=proposal.approval_tier,
                    reviewed_at=proposal.reviewed_at,
                    commit_sha=proposal.commit_sha,
                    revert_commit_sha=proposal.revert_commit_sha,
                    reverted_at=proposal.reverted_at,
                    build=build_view,
                ),
            )
        result.append(
            ProvenanceBinding(
                metric_ref=binding.metric_ref,
                binding_source=binding.binding_source,
                metric_version_snapshot=MetricVersionSnapshot(
                    version=binding.version,
                    expression=(
                        snapshot.expression if snapshot else source.get("expression")
                    ),
                    filters=snapshot.filters if snapshot else source.get("filters"),
                    grain_json=(
                        snapshot.grain_json if snapshot else source.get("grain_json")
                    ),
                    source_type=source_type,
                    paths=paths,
                    origin_proposal=origin,
                    origin_note=(
                        None
                        if origin
                        else "无提案来源"
                        if change_sha
                        else "提案来源无法核实"
                    ),
                    build=build_view if origin is None else None,
                ),
            )
        )
    return result


def _origin_proposal(db, project_id, binding, source_type, paths, change_sha):
    if not change_sha:
        return None
    candidates = db.scalars(
        select(CorrectionProposal).where(
            CorrectionProposal.project_id == project_id,
            CorrectionProposal.commit_sha == change_sha,
            CorrectionProposal.status.in_(("approved", "auto_applied", "reverted")),
        )
    )
    matches = []
    for row in candidates:
        if source_type == "override" and row.source_path == OVERRIDE_RELATIVE_PATH:
            try:
                metrics = normalize_override_document(
                    json.loads(row.structured_patch or "{}")
                )["metrics"]
            except ValueError:
                continue
            if binding.metric_ref.removeprefix("metric:") in metrics:
                matches.append(row)
        elif (
            source_type == "ossie"
            and row.target_kind == "ossie"
            and row.source_path in paths
        ):
            matches.append(row)
    return matches[0] if len(matches) == 1 else None


@router.get("/api/v1/queries/{query_id}/provenance", response_model=QueryProvenance)
def get_provenance(
    query_id: str, user: Annotated[Requester, Depends(current_requester)]
):
    with sessions()() as db:
        db.connection().exec_driver_sql("BEGIN")
        row, saved_plan, project_id = _owned_query_history(
            db, query_id, user, permission=QUERY_PROVENANCE_PERMISSION
        )
        bindings = db.scalars(
            select(QueryPlanBinding)
            .filter_by(query_id=query_id)
            .order_by(QueryPlanBinding.metric_ref)
        ).all()
        return QueryProvenance(
            query=ProvenanceQuery(
                id=row.id,
                project_id=project_id,
                status=row.status,
                created_at=row.created_at,
            ),
            plan_bindings=_provenance_bindings(db, project_id, saved_plan, bindings),
        )
