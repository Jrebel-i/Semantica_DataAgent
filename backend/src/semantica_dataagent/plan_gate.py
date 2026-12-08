"""Resolve published metric bindings and enforce query planning and claim gates."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, NoReturn, Protocol
from urllib.parse import unquote

import sqlglot
from fastapi import HTTPException
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, find_all_in_scope, traverse_scope

from . import knowledge, project_context
from .db import (
    Build,
    ChangeImpactRun,
    EntityHealthStatus,
    KnowledgeGeneration,
    generation_pointer,
)
from .relationship_identity import relationship_ref
from .relationships import is_effective_relationship
from .source_directory import relative
from .table_catalog import match_table, table_lookup

PlanSource = Literal["rest", "conversation_mcp", "mcp"]

_METRICS = """
MATCH (m:SDAMetricDefinition {generation:$generation})
RETURN m {.ref, .definition_version, .expression, .dialect, .dependencies_json, .table_refs, .grain_json, .filters,
          .source, .source_file, .source_files, .concept_ref, .deprecated, .replaced_by} AS metric
"""
_TABLES = """
MATCH (t:SDATable {generation:$generation})
WHERE toLower(t.name) IN $names
OPTIONAL MATCH (t)-[:HAS_FIELD]->(f:SDAField {generation:$generation})
WITH t, collect(f.name) AS columns
RETURN t {.ref, .catalog, .database, .name, columns:columns} AS physical_table
"""
_RELATIONSHIPS = """
MATCH (a:SDATable {generation:$generation})-[r:RELATES_TO]->(b:SDATable {generation:$generation})
WHERE a.ref IN $table_refs AND b.ref IN $table_refs
RETURN a.ref AS left_ref, b.ref AS right_ref, properties(r) AS relationship
"""

_BINDING_UNRESOLVED_GUIDANCE = (
    "binding_unresolved 表示当前 SQL 未命中已发布指标：SQL 引用的表或计算没有对应的"
    "已发布指标，或 metric_refs 与当前项目已发布代中的指标不匹配。请先检索并确认"
    "目标已发布指标；metric_refs 只能传检索结果中的已发布指标 ref（metric:...），"
    "不要传 document:* 或 field:* ref。若用户需要明细行、探索性查询，或找不到匹配的"
    "已发布指标，应向用户说明无法通过 MCP 语义规划执行，并建议有 SQL 权限的用户改用"
    ' REST POST /api/v1/queries/plan（semantic_mode: "manual"）；不要原样重复提交。'
)

_BINDING_MISMATCH_GUIDANCE = (
    "SQL 聚合表达式与已发布指标的计算口径不匹配。请按 expected_dependencies 核对表、"
    "字段、过滤条件、聚合公式和粒度，修改 SQL 或改选正确的已发布 metric ref；若用户"
    "口径仍不明确，先 request_clarification，不要原样重试。"
)

_CARDINALITY_DECLARED_GUIDANCE = (
    "指标声明的关系未出现在已发布 JOIN 路径中。请按 relationship_refs 核对 JOIN 键、"
    "从/到表方向，并确认使用了指标依赖声明的 relationship ref；若关系尚未发布，请向"
    "知识管理员补充，或改用 REST POST /api/v1/queries/plan"
    '（semantic_mode: "manual"）做明细查询；不要原样重复提交。'
)

_CARDINALITY_CONFIRM_GUIDANCE = (
    "JOIN 缺少已确认的关系基数。请将 confirmable_relationships 中的关系 ref、from/to"
    " 方向和 JOIN 键交给知识管理员，通过 GET/POST /api/v1/relationships/cardinality "
    "确认基数后重试；若列表为空，请核对 JOIN 键与已发布关系，或改用 REST POST "
    '/api/v1/queries/plan（semantic_mode: "manual"）做明细查询；不要原样重复提交。'
)


class BoundMetricSnapshot(BaseModel):
    expression: str
    filters: list[str]
    grain_json: str | None
    source: str | None
    paths: list[str]


def metric_source_paths(source_file, source_files):
    paths = set()
    for path in [source_file, *(source_files or [])]:
        if isinstance(path, str):
            try:
                paths.add(str(relative(path)))
            except ValueError:
                continue
    return sorted(paths)


@dataclass(frozen=True)
class Binding:
    metric_ref: str
    version: str
    binding_source: Literal["explicit", "inferred"]
    snapshot: BoundMetricSnapshot


@dataclass(frozen=True)
class ProjectRevision:
    generation: str | None
    build_id: int | None
    impact_run_id: int | None
    unpublished_build_id: int | None

    def token(self) -> list:
        return [
            self.generation,
            self.build_id,
            self.impact_run_id,
            self.unpublished_build_id,
        ]


def project_revision(db: Session, project_id: str) -> ProjectRevision:
    """Use SQLite's publication pointer and pull barrier journal as the revision."""
    pointer = generation_pointer(db, project_id)
    generation = pointer.generation if pointer else None
    published = db.get(KnowledgeGeneration, generation) if generation else None
    build_id = published.build_id if published else None
    return ProjectRevision(
        generation,
        build_id,
        db.scalar(
            select(func.max(ChangeImpactRun.id)).where(
                ChangeImpactRun.project_id == project_id
            )
        ),
        db.scalar(
            select(func.max(Build.id)).where(
                Build.project_id == project_id,
                Build.generation == generation,
                Build.status.in_(("running", "failed")),
                Build.id > (build_id or 0),
            )
        ),
    )


def _reject(code: str, message: str, http_status: int = 422, **details) -> NoReturn:
    raise HTTPException(http_status, {"code": code, "message": message, **details})


def _binding_unresolved(reason: str, **details) -> NoReturn:
    _reject(
        "binding_unresolved",
        f"{reason}。{_BINDING_UNRESOLVED_GUIDANCE}",
        **details,
    )


def _ambiguous(refs: set[str]) -> None:
    _reject(
        "binding_ambiguous",
        "存在多个或未声明的指标候选，请明确提供 metric_refs",
        candidates=sorted(refs),
    )


def _load_published(project_id, generation, tables):
    values = project_context.with_generation(
        project_context.current_project(project_id).values, generation
    )
    store = knowledge.read_graph(values)
    params = {"generation": generation}
    physical_tables = [
        row["physical_table"]
        for row in knowledge.execute(
            store,
            _TABLES,
            {**params, "names": sorted({t.name.lower() for t in tables})},
        )
    ]
    metrics = [row["metric"] for row in knowledge.execute(store, _METRICS, params)]
    relationships = (
        knowledge.execute(
            store,
            _RELATIONSHIPS,
            {**params, "table_refs": [table["ref"] for table in physical_tables]},
        )
        if len(tables) > 1
        else []
    )
    return physical_tables, metrics, relationships


def _json_property(metric, key):
    return json.loads(value) if (value := metric.get(key)) is not None else {}


def _signature(expression):
    return expression.transform(
        lambda node: (
            exp.column(node.name.lower()) if isinstance(node, exp.Column) else node
        )
    ).sql(dialect="doris", normalize=True)


def _metric_formula(metric):
    expression = metric.get("expression")
    if not isinstance(expression, str):
        return None
    try:
        tree = sqlglot.parse_one(expression, read=metric.get("dialect") or "doris")
    except sqlglot.errors.SqlglotError:
        return None
    formula = tree.unalias().unnest()
    return _signature(formula) if any(find_all_in_scope(formula, exp.AggFunc)) else None


def _source_refs(source, physical_refs):
    pending = [source]
    visited = set()
    refs = set()
    while pending:
        current = pending.pop()
        if isinstance(current, exp.Table):
            if ref := physical_refs.get(id(current)):
                refs.add(ref)
        elif current not in visited:
            visited.add(current)
            pending.extend(source for _, source in current.selected_sources.values())
            pending.extend(current.union_scopes)
    return refs


def _active_scopes(tree):
    scopes = traverse_scope(tree)
    if not scopes:
        return []
    active = set()
    pending = [scopes[-1]]
    while pending:
        scope = pending.pop()
        if scope in active:
            continue
        active.add(scope)
        pending.extend(scope.union_scopes)
        pending.extend(scope.subquery_scopes)
        pending.extend(
            source
            for _, source in scope.selected_sources.values()
            if isinstance(source, Scope)
        )
    return [scope for scope in scopes if scope in active]


def _scope_refs(scope, physical_refs):
    return set().union(
        *(
            _source_refs(source, physical_refs)
            for _, source in scope.selected_sources.values()
        )
    )


def _expands_groups(query):
    group = query.args.get("group")
    return group is not None and any(
        group.args.get(option)
        for option in ("grouping_sets", "cube", "rollup", "totals")
    )


def _group_expressions(select_query):
    group = select_query.args.get("group")
    if group is None:
        return []
    aliases = {
        item.alias.lower(): item.unalias()
        for item in select_query.selects
        if item.alias
    }
    expressions = []
    for expr in group.expressions:
        if isinstance(expr, exp.Literal) and expr.is_int:
            index = int(expr.this) - 1
            if 0 <= index < len(select_query.selects):
                expr = select_query.selects[index].unalias()
        if isinstance(expr, exp.Column) and not expr.table:
            expr = aliases.get(expr.name.lower(), expr)
        expressions.append(expr)
    return expressions


_TIME_UNITS = ("second", "minute", "hour", "day", "week", "month", "quarter", "year")


def _source_column(source, name, physical_refs, columns, visited=frozenset()):
    if isinstance(source, exp.Table):
        ref = physical_refs.get(id(source))
        return (ref, name) if ref is not None and name in columns[ref] else None
    if (
        source in visited
        or not isinstance(source.expression, exp.Select)
        or source.outer_columns
    ):
        return None
    visited = visited | {source}
    projections = [
        item.unalias()
        for item in source.expression.selects
        if item.alias_or_name.lower() == name
    ]
    if not projections and any(
        isinstance(item, exp.Star) for item in source.expression.selects
    ):
        return _column_origin(exp.column(name), source, physical_refs, columns, visited)
    if len(projections) == 1:
        return _column_origin(projections[0], source, physical_refs, columns, visited)
    return None


def _column_origin(expression, scope, physical_refs, columns, visited=frozenset()):
    if not isinstance(expression, exp.Column) or expression.is_star:
        return None
    candidates = [
        origin
        for alias, (_, source) in scope.selected_sources.items()
        if not expression.table or alias.lower() == expression.table.lower()
        if (
            origin := _source_column(
                source, expression.name.lower(), physical_refs, columns
            )
        )
    ]
    return candidates[0] if len(candidates) == 1 else None


def _scope_formulas(scope, physical_refs, columns, scope_tables):
    if not isinstance(scope.expression, exp.Select):
        return []
    signatures = []
    formulas = set()
    for item in scope.expression.selects:
        formula = item.unalias().unnest()
        for aggregate in find_all_in_scope(formula, exp.AggFunc):
            node = aggregate
            while node is not formula:
                formulas.add(node)
                node = node.parent
            formulas.add(formula)
    for formula in formulas:
        origins = {
            column: _column_origin(column, scope, physical_refs, columns)
            for column in find_all_in_scope(formula, exp.Column)
        }
        if any(origin is None for origin in origins.values()):
            continue
        normalized = formula.transform(
            lambda node, origins=origins: (
                exp.column(origins[node][1]) if node in origins else node
            )
        )
        tables = {origin[0] for origin in origins.values()} if origins else scope_tables
        signatures.append((_signature(normalized), tables))
    return signatures


def _field_matches(expression, field_ref, scope, physical_refs, columns):
    table_ref, _, field = field_ref.removeprefix("field:").rpartition(".")
    return _column_origin(expression, scope, physical_refs, columns) == (
        f"table:{table_ref}",
        unquote(field).lower(),
    )


def _grain_scopes(scopes, matching_scopes):
    """Follow metric-bearing sources into their downstream aggregation scopes."""
    carriers = set(matching_scopes)
    checks = []
    for scope in scopes:
        if scope in matching_scopes:
            checks.append(scope)
        elif any(
            source in carriers for _, source in scope.selected_sources.values()
        ) or any(source in carriers for source in scope.union_scopes):
            carriers.add(scope)
            if scope.expression.args.get("group") or any(scope.find_all(exp.AggFunc)):
                checks.append(scope)
    return checks


def _grain_warnings(metric, scopes, physical_refs, columns):
    grain = _json_property(metric, "grain_json")
    if not grain or grain.get("legacy_unstructured"):
        return []
    warnings = []
    for scope in scopes:
        query = scope.expression
        if not isinstance(query, exp.Select):
            continue
        groups = _group_expressions(query)
        projected = query.selects
        dimensions = (
            groups if groups or list(scope.find_all(exp.AggFunc)) else projected
        )
        keys = grain.get("entity_keys", [])
        time = grain.get("time")
        matched = set()
        if (keys or time) and _expands_groups(query):
            _reject(
                "grain_mismatch",
                "SQL 包含低于指标声明粒度的汇总",
                metric_ref=metric["ref"],
            )
        for field_ref in keys:
            for dimension in dimensions:
                if _field_matches(
                    dimension.unalias(), field_ref, scope, physical_refs, columns
                ):
                    matched.add(_signature(dimension.unalias()))
                    break
            else:
                _reject(
                    "grain_mismatch",
                    "SQL 未达到指标声明的粒度",
                    metric_ref=metric["ref"],
                    field_ref=field_ref,
                )
        if time:
            for dimension in dimensions:
                value = dimension.unalias()
                unit = "second"
                column = value
                if isinstance(value, (exp.DateTrunc, exp.TimestampTrunc)):
                    unit = value.args["unit"].name.lower()
                    column = value.this
                if not _field_matches(
                    column, time["field_ref"], scope, physical_refs, columns
                ):
                    continue
                if unit in _TIME_UNITS and _TIME_UNITS.index(unit) <= _TIME_UNITS.index(
                    time["unit"]
                ):
                    matched.add(_signature(value))
                    if unit != time["unit"]:
                        warnings.append(
                            f"指标 {metric['ref']} 的 SQL 时间粒度细于声明粒度"
                        )
                    break
            else:
                _reject(
                    "grain_mismatch",
                    "SQL 未达到指标声明的时间粒度",
                    metric_ref=metric["ref"],
                    field_ref=time["field_ref"],
                )
        if {_signature(expr) for expr in groups} - matched:
            warnings.append(f"指标 {metric['ref']} 的 SQL 分组粒度细于声明粒度")
    return warnings


def _unique_on(source, columns):
    if not isinstance(source, Scope) or not isinstance(source.expression, exp.Select):
        return False
    query = source.expression
    projections = {item.alias_or_name.lower(): item.unalias() for item in query.selects}
    if source.outer_columns or not columns <= projections.keys() or query.is_star:
        return False
    if query.args.get("distinct"):
        return len(projections) == len(query.selects) and projections.keys() <= columns
    groups = _group_expressions(query)
    if _expands_groups(query):
        return False
    return bool(groups) and set(groups) <= {projections[column] for column in columns}


def _preserves_physical_keys(source, seen=frozenset()):
    if isinstance(source, exp.Table):
        return True
    if source in seen or not isinstance(source.expression, exp.Select):
        return False
    sources = source.selected_sources
    if (
        len(sources) != 1
        or _expands_groups(source.expression)
        or any(source.find_all(exp.Explode, exp.Unnest))
    ):
        return False
    _, parent = next(iter(sources.values()))
    return _preserves_physical_keys(parent, seen | {source})


def _join_keys(join, left_alias, right_alias):
    condition = join.args.get("on")
    predicates = [condition] if condition is not None else []
    keys = {
        (column.name.lower(), column.name.lower())
        for column in join.args.get("using", ())
    }
    while predicates:
        predicate = predicates.pop()
        if isinstance(predicate, exp.Paren):
            predicates.append(predicate.this)
        elif isinstance(predicate, exp.And):
            predicates.extend((predicate.left, predicate.right))
        elif isinstance(predicate, exp.EQ) and all(
            isinstance(side, exp.Column) for side in (predicate.left, predicate.right)
        ):
            left, right = predicate.left, predicate.right
            if right.table.lower() == left_alias.lower():
                left, right = right, left
            if (
                left.table.lower() == left_alias.lower()
                and right.table.lower() == right_alias.lower()
            ):
                keys.add((left.name.lower(), right.name.lower()))
    return keys


def _join_cardinalities(join, left, right, refs, columns, relationships, declared_refs):
    left_alias, left_source = left
    right_alias, right_source = right
    keys = _join_keys(join, left_alias, right_alias)
    origins = {}
    for left_name, right_name in keys:
        left_origin = _source_column(left_source, left_name, refs, columns)
        right_origin = _source_column(right_source, right_name, refs, columns)
        if left_origin and right_origin:
            origins[left_origin, right_origin] = left_name, right_name
    joined_endpoints = {(left[0], right[0]) for left, right in origins}
    declared_pairs = {
        (edge["left_ref"], edge["right_ref"])
        for edge in relationships
        if edge["identity_ref"] in declared_refs
    }
    declared_pairs |= {(right, left) for left, right in declared_pairs}
    matched_declared = set()
    matches = []
    for edge in relationships:
        relation = edge["relationship"]
        for reverse in (False, True):
            first, second = ("to", "from") if reverse else ("from", "to")
            endpoints = (
                (edge["right_ref"], edge["left_ref"])
                if reverse
                else (edge["left_ref"], edge["right_ref"])
            )
            if endpoints not in joined_endpoints:
                continue
            if (
                endpoints in declared_pairs
                and edge["identity_ref"] not in declared_refs
            ):
                continue
            required = set(
                zip(
                    (
                        (endpoints[0], name.lower())
                        for name in relation[f"{first}_columns"]
                    ),
                    (
                        (endpoints[1], name.lower())
                        for name in relation[f"{second}_columns"]
                    ),
                    strict=True,
                )
            )
            if not required or not required <= origins.keys():
                continue
            cardinality = relation.get("cardinality", "unknown")
            if relation.get("cardinality_source") == "probed":
                cardinality = "unknown"
            if reverse:
                cardinality = knowledge.reverse_cardinality(cardinality)
            matches.append((cardinality, {origins[key] for key in required}, edge))
            if edge["identity_ref"] in declared_refs:
                matched_declared.add(endpoints)
    if (joined_endpoints & declared_pairs) - matched_declared:
        return [*matches, ("unknown", set(), None)]
    return matches


def _check_joins(scopes, refs, columns, relationships, metric_tables, declared_refs):
    for scope in scopes:
        query = scope.expression
        if not isinstance(query, exp.Select):
            continue
        from_clause = query.args.get("from_")
        if from_clause is None:
            continue
        left_aliases = [from_clause.this.alias_or_name]
        for join in query.args.get("joins", ()):
            alias = join.this.alias_or_name
            right = scope.sources[alias]
            prefix_refs = set().union(
                *(_source_refs(scope.sources[name], refs) for name in left_aliases)
            )
            candidates = [
                (scope.sources[left_alias], cardinality, keys, edge)
                for left_alias in left_aliases
                for cardinality, keys, edge in _join_cardinalities(
                    join,
                    (left_alias, scope.sources[left_alias]),
                    (alias, right),
                    refs,
                    columns,
                    relationships,
                    declared_refs,
                )
            ]
            if not candidates or any(
                cardinality not in knowledge.KNOWN_CARDINALITIES
                for _, cardinality, _, _ in candidates
            ):
                confirmable = {
                    edge["identity_ref"]: knowledge.cardinality_review_item(edge)
                    for _, cardinality, _, edge in candidates
                    if edge is not None
                    and cardinality not in knowledge.KNOWN_CARDINALITIES
                }
                _reject(
                    "cardinality_unknown",
                    _CARDINALITY_CONFIRM_GUIDANCE,
                    relationship_refs=sorted(declared_refs),
                    confirmable_relationships=[
                        confirmable[ref] for ref in sorted(confirmable)
                    ],
                )
            for left_source, cardinality, keys, _ in candidates:
                right_refs = _source_refs(right, refs)
                left_keys = {a for a, _ in keys}
                right_keys = {b for _, b in keys}
                left_unique = len(left_aliases) == 1 and _unique_on(
                    left_source, left_keys
                )
                right_unique = _unique_on(right, right_keys)
                # The final SELECT can project a pre-aggregated metric through
                # a fanout, but further aggregation could count it more than once.
                projection_only = (
                    scope.is_root
                    and not query.args.get("group")
                    and not any(scope.find_all(exp.AggFunc))
                )
                left_preaggregated = (
                    projection_only
                    and left_unique
                    and any(left_source.find_all(exp.AggFunc))
                )
                right_preaggregated = (
                    projection_only
                    and right_unique
                    and any(right.find_all(exp.AggFunc))
                )
                left_preserved = len(left_aliases) == 1 and (
                    cardinality in {"one_to_one", "one_to_many"}
                    and _preserves_physical_keys(left_source)
                )
                right_preserved = cardinality in {
                    "one_to_one",
                    "many_to_one",
                } and _preserves_physical_keys(right)
                if (
                    prefix_refs & metric_tables
                    and not (right_unique or right_preserved or left_preaggregated)
                ) or (
                    right_refs & metric_tables
                    and not (left_unique or left_preserved or right_preaggregated)
                ):
                    _reject("fanout_risk", "JOIN 会放大指标聚合，请先按连接键去重")
            left_aliases.append(alias)


def _query_sources(tree):
    scopes = _active_scopes(tree)
    tables = [
        table
        for scope in scopes
        for _, table in scope.selected_sources.values()
        if isinstance(table, exp.Table)
    ]
    return scopes, tables


def resolve_plan_bindings(
    tree: exp.Query,
    project_id: str,
    revision: ProjectRevision,
    *,
    source: PlanSource,
    allow_manual: bool,
    requested_mode: str,
    metric_refs: list[str] | None,
    generation: str | None = None,
) -> tuple[list[Binding], list[str]]:
    """Resolve declared or inferred metrics from the requested generation.

    ``generation`` lets a generation-bound evaluation plan against a candidate
    while normal queries keep using the published generation from ``revision``.
    """
    if requested_mode == "manual":
        if source != "rest" or not allow_manual or metric_refs is not None:
            _reject("manual_not_allowed", "手工模式仅适用于有取数权限的 REST 手工查询")
        return [], []
    scopes, tables = _query_sources(tree)
    target_generation = generation or revision.generation
    if not tables or not target_generation:
        _binding_unresolved("当前 SQL 没有可绑定的已发布指标")
    if revision.unpublished_build_id is not None:
        _reject("project_revision_changed", "知识库正在更新，请重新规划", 409)
    try:
        physical, metrics, relationships = _load_published(
            project_id, target_generation, tables
        )
    except Exception as exc:
        raise HTTPException(503, "无法读取已发布指标") from exc
    for metric in metrics:
        if metric.get("deprecated") and metric_refs and metric["ref"] in metric_refs:
            _reject(
                "metric_deprecated",
                "指标已弃用，请重新选用指标",
                metric_ref=metric["ref"],
                replaced_by=replacement_metric_ref(metric.get("replaced_by")),
            )
    return _resolve_loaded_bindings(
        scopes,
        tables,
        physical,
        [m for m in metrics if not m.get("deprecated")],
        relationships,
        metric_refs,
    )


def replacement_metric_ref(value: str | None) -> str | None:
    return f"metric:{value.removeprefix('metric:')}" if value else None


def _resolve_loaded_bindings(
    scopes, tables, physical, metrics, relationships, metric_refs
):
    lookup = table_lookup(physical)
    refs = {}
    for table in tables:
        metadata, _ = match_table(table, lookup)
        if metadata is None:
            _binding_unresolved("SQL 中存在无法绑定的物理表")
        refs[id(table)] = metadata["ref"]
    all_refs = set(refs.values())
    scope_tables = {scope: _scope_refs(scope, refs) for scope in scopes}
    columns = {
        table["ref"]: {
            name.lower()
            for name in table.get(
                "columns", [field["name"] for field in table.get("fields", ())]
            )
        }
        for table in physical
    }
    scope_formulas = {
        scope: _scope_formulas(scope, refs, columns, scope_tables[scope])
        for scope in scopes
    }
    by_ref = {}
    eligible = {}
    for metric in metrics:
        dependencies = _json_property(metric, "dependencies_json")
        dependencies_tables = set(
            dependencies.get("table_refs", metric.get("table_refs") or [])
        )
        if not dependencies_tables or not dependencies_tables <= all_refs:
            continue
        ref = metric["ref"]
        by_ref[ref] = (metric, dependencies_tables, dependencies)
        formula = _metric_formula(metric)
        matching_scopes = [
            scope
            for scope in scopes
            if formula
            and dependencies_tables <= scope_tables[scope]
            and formula
            in {
                signature
                for signature, measure_tables in scope_formulas[scope]
                if measure_tables <= dependencies_tables
            }
        ]
        if matching_scopes:
            eligible[ref] = matching_scopes
    chosen = (
        list(dict.fromkeys(metric_refs))
        if metric_refs is not None
        else sorted(eligible)
    )
    if metric_refs is not None:
        invalid = sorted(set(chosen) - by_ref.keys())
        if invalid:
            _binding_unresolved(
                "指标不存在于当前项目已发布代，或其依赖表未被 SQL 引用",
                metric_refs=invalid,
            )
        for ref in chosen:
            if ref not in eligible:
                _, dependency_tables, dependencies = by_ref[ref]
                _reject(
                    "binding_mismatch",
                    _BINDING_MISMATCH_GUIDANCE,
                    metric_ref=ref,
                    expected_dependencies={
                        **dependencies,
                        "table_refs": sorted(dependency_tables),
                    },
                )
        covered = set().union(*(by_ref[ref][1] for ref in chosen))
        omitted = {ref for ref in eligible if by_ref[ref][1] - covered}
        if omitted:
            _ambiguous(omitted)
    elif len(chosen) > 1:
        _ambiguous(set(chosen))
    if not chosen:
        _binding_unresolved("未匹配到已发布指标，请提供 metric_refs")
    bindings = []
    warnings = []
    metric_tables = set()
    declared_refs = set()
    for ref in chosen:
        metric, dependencies_tables, dependencies = by_ref[ref]
        version = metric.get("definition_version")
        if not version:
            _binding_unresolved("指标缺少已发布定义版本", metric_ref=ref)
        bindings.append(
            Binding(
                ref,
                version,
                "explicit" if metric_refs is not None else "inferred",
                BoundMetricSnapshot(
                    expression=metric["expression"],
                    filters=metric.get("filters") or [],
                    grain_json=metric.get("grain_json"),
                    source=metric.get("source"),
                    paths=metric_source_paths(
                        metric.get("source_file"), metric.get("source_files")
                    ),
                ),
            )
        )
        metric_tables.update(dependencies_tables)
        declared_refs.update(dependencies.get("relationship_refs", []))
        warnings.extend(
            _grain_warnings(
                metric,
                _grain_scopes(scopes, eligible[ref]),
                refs,
                columns,
            )
        )
    endpoints = {
        table["ref"]: (table.get("catalog"), table["database"], table["name"])
        for table in physical
    }
    relationships = [
        {
            **edge,
            "identity_ref": relationship_ref(
                endpoints[edge["left_ref"]],
                endpoints[edge["right_ref"]],
                list(
                    zip(
                        edge["relationship"]["from_columns"],
                        edge["relationship"]["to_columns"],
                        strict=True,
                    )
                ),
            ),
        }
        for edge in relationships
        if is_effective_relationship(edge["relationship"])
    ]
    relationship_refs = {edge["identity_ref"] for edge in relationships}
    if declared_refs - relationship_refs and any(
        scope.expression.args.get("joins") for scope in scopes
    ):
        _reject(
            "cardinality_unknown",
            _CARDINALITY_DECLARED_GUIDANCE,
            relationship_refs=sorted(declared_refs - relationship_refs),
            confirmable_relationships=[],
        )
    _check_joins(scopes, refs, columns, relationships, metric_tables, declared_refs)
    return bindings, list(dict.fromkeys(warnings))


def replay_metric_bindings(tree, project_id, generation, historical, patches):
    """Replay binding against the published and proposed definitions."""
    scopes, tables = _query_sources(tree)
    physical, metrics, relationships = _load_published(project_id, generation, tables)
    published = {
        metric["ref"]: metric
        for metric in metrics
        if not metric.get("deprecated") or metric["ref"] in historical
    }
    differences = {}
    proposed = dict(published)
    for ref, (version, snapshot) in historical.items():
        metric = published.get(ref, {})
        current = metric.get("definition_version")
        if current != version:
            differences[ref] = {
                "version": {"historical": version, "published": current}
            }
        if metric and snapshot is not None:
            try:
                old = BoundMetricSnapshot.model_validate(snapshot)
                historical_fields = {
                    "expression": old.expression,
                    "filters": sorted(set(old.filters)),
                    "grain": json.loads(old.grain_json or "null"),
                }
                published_fields = {
                    "expression": metric["expression"],
                    "filters": sorted(set(metric.get("filters") or ())),
                    "grain": json.loads(metric.get("grain_json") or "null"),
                }
            except (ValidationError, ValueError):
                differences.setdefault(ref, {})["historical_snapshot"] = "invalid"
            else:
                changed = [
                    key
                    for key in historical_fields
                    if historical_fields[key] != published_fields[key]
                ]
                if changed:
                    differences.setdefault(ref, {})["published_fields"] = changed
        if metric and ref in patches:
            patch, removed = patches[ref]
            proposed[ref], changed = _replay_metric_patch(
                metric, patch, removed, physical
            )
            if changed:
                differences.setdefault(ref, {})["proposed_fields"] = changed

    checks = {}
    for name, definitions in (("published", published), ("proposed", proposed)):
        try:
            _resolve_loaded_bindings(
                scopes,
                tables,
                physical,
                definitions.values(),
                relationships,
                list(historical),
            )
        except HTTPException as exc:
            checks[name] = (
                exc.detail.get("code", "binding_unresolved")
                if isinstance(exc.detail, dict)
                else "binding_unresolved"
            )
        else:
            checks[name] = "matched"
    return {
        "status": (
            "consistent"
            if not differences and all(check == "matched" for check in checks.values())
            else "different"
        ),
        "checks": checks,
        "differences": differences,
    }


def _replay_metric_patch(metric, patch, removed, physical):
    candidate = metric.copy()
    changed = set(removed)
    for field in (
        "expression",
        "dialect",
        "filters",
        "grain",
        "dependencies",
        "concept_ref",
    ):
        if field not in patch:
            continue
        value = patch[field]
        key = field
        if field == "concept_ref":
            value = f"concept:{value}"
        if field == "grain" and isinstance(value, str):
            value = {"description": value, "legacy_unstructured": True}
        if field in {"grain", "dependencies"}:
            key = f"{field}_json"
            current = _json_property(metric, key)
            stored = json.dumps(value)
        elif field == "filters":
            current = sorted(set(metric.get(key) or ()))
            value = stored = sorted(set(value))
        else:
            current = metric.get(key)
            stored = value
        if value != current:
            changed.add(field)
        candidate[key] = stored

    if "table" in patch or "tables" in patch:
        declared = ([patch["table"]] if "table" in patch else []) + patch.get(
            "tables", []
        )
        lookup = table_lookup(physical)
        resolved = set()
        for name in declared:
            match, _ = match_table(sqlglot.to_table(name, dialect="doris"), lookup)
            if match is not None:
                resolved.add(match["ref"])
            else:
                changed.add("table_refs")
        dependencies = _json_property(candidate, "dependencies_json")
        old_scope = _json_property(metric, "dependencies_json").get(
            "table_refs", metric.get("table_refs") or []
        )
        if resolved != set(old_scope):
            changed.add("table_refs")
        if dependencies:
            candidate["dependencies_json"] = json.dumps(
                {**dependencies, "table_refs": sorted(resolved)}
            )
        else:
            candidate["table_refs"] = sorted(resolved)
    return candidate, sorted(changed)


class MetricBinding(Protocol):
    @property
    def metric_ref(self) -> str: ...

    @property
    def version(self) -> str: ...


def _published_metric_versions(project_id, generation, refs):
    if generation is None:
        return {}
    values = project_context.with_generation(
        project_context.current_project(project_id).values, generation
    )
    try:
        rows = knowledge.execute(
            knowledge.read_graph(values),
            """
            MATCH (m:SDAMetricDefinition {generation:$generation})
            WHERE m.ref IN $refs
            RETURN m.ref AS ref, m.definition_version AS version
            """,
            {"generation": generation, "refs": refs},
        )
    except (knowledge.StorageUnavailable, RuntimeError, ValueError, OSError) as exc:
        raise HTTPException(503, "无法读取已发布指标版本") from exc
    return {row["ref"]: row["version"] for row in rows}


def evaluate_plan_gate(
    db: Session,
    project_id: str,
    bindings: Sequence[MetricBinding],
    expected_revision: list | None,
    *,
    claim: bool = False,
    generation: str | None = None,
) -> None:
    """Check health and publication in the transaction that writes or claims a plan.

    ``generation`` selects the metric version source for the claim check.  It is
    separate from the publication revision token: evaluation runs must keep
    rejecting a publication-pointer change while validating the candidate's own
    metric versions.
    """
    for binding in bindings:
        health = db.get(EntityHealthStatus, (project_id, binding.metric_ref))
        if health is not None and health.status in {"stale", "pending_analysis"}:
            _reject(
                "metric_stale",
                "指标受变更影响，暂不可取数",
                409,
                metric_ref=binding.metric_ref,
                status=health.status,
                repair_proposal_id=health.repair_proposal_id,
            )
    revision = project_revision(db, project_id)
    if claim and bindings:
        versions = _published_metric_versions(
            project_id,
            generation or revision.generation,
            [binding.metric_ref for binding in bindings],
        )
        for binding in bindings:
            if versions.get(binding.metric_ref) != binding.version:
                _reject(
                    "replan_required",
                    "已发布指标版本已变更，请重新规划",
                    409,
                    metric_ref=binding.metric_ref,
                )
    if expected_revision != revision.token():
        _reject("project_revision_changed", "项目知识已更新，请重新规划", 409)
