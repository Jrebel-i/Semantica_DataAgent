"""Deterministic extraction from DTB metadata snapshots to Apache Ossie models."""

from __future__ import annotations

import copy
import json
import re
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

import httpx
import sqlglot
from jsonschema import Draft202012Validator, ValidationError
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope

from .canonical import Record
from .dtb_snapshot import DtbSnapshotReader, dimension_row_id
from .dtb_tasks import DtbTaskParser, extract_task_sql_statements
from .ossie_export import (
    ExportFormat,
    _assign_dataset_names,
    _build_field,
    serialize_ossie,
    validate_ossie_document,
    write_ossie_file,
)
from .ossie_source import OSSIE_TARGET_VERSION, SEMANTICA_VENDOR_NAME
from .plugins import PullArtifact, PullContext, PullItemFailure
from .source_directory import relative, safe, safe_name

MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")
_CATALOG_PREFIX_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_TASK_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
_VALID_TASK_DIALECTS = frozenset({"hive", "spark", "doris"})
_TEMPORAL_COL_RE = re.compile(
    r"^(?:dt|pt|ds|day_num|bizdate|stat_date|etl_date)$"
    r"|_(?:date|day|dt|time|month)$",
    re.IGNORECASE,
)
_TEMPORAL_FUNC_NAMES = frozenset(
    {"date_sub", "date_add", "datediff", "current_date", "current_timestamp", "to_date"}
)
_MAX_UPSTREAMS_IN_DOC = 10
_MAX_DISPLAY_VALUE_CHARS = 120


@cache
def _schema_validator(filename: str) -> Draft202012Validator:
    packaged = Path(__file__).resolve().parent / "schemas" / "v2" / filename
    schema_path = (
        packaged
        if packaged.is_file()
        else Path(__file__).resolve().parents[3] / "schemas" / "v2" / filename
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    return Draft202012Validator(schema)


def _task_validator() -> Draft202012Validator:
    return _schema_validator("task.schema.json")


def _format_dim_literal(value: str) -> str:
    single_line = value.replace("\r", " ").replace("\n", " ")
    if len(single_line) > _MAX_DISPLAY_VALUE_CHARS:
        single_line = single_line[: _MAX_DISPLAY_VALUE_CHARS - 1] + "…"
    escaped = single_line.replace("'", "''")
    return f"'{escaped}'"


_DIMENSION_EXPORT_LIMIT = 1000
_SMALL_DIM_TABLE_ROW_THRESHOLD = 2000
_ALIAS_CODE_SUFFIXES = ("_type", "_code", "_id")


def _validate_dimension_entry(item: dict[str, Any]) -> None:
    """Fast structural validation matching schemas/v2/dimension_value.schema.json."""
    for req in ("database", "table", "field", "value"):
        val = item.get(req)
        if not isinstance(val, str) or not val:
            raise ValueError(f"Invalid dimension_value.{req}")
    if "row_id" in item:
        rid = item["row_id"]
        if not isinstance(rid, str) or not rid:
            raise ValueError("Invalid dimension_value.row_id")


def _append_instructions(entity: dict[str, Any], note: str) -> None:
    existing = entity.get("ai_context")
    if not isinstance(existing, dict):
        existing = {"instructions": existing} if isinstance(existing, str) else {}
        entity["ai_context"] = existing
    previous = str(existing.get("instructions") or "").strip()
    existing["instructions"] = f"{previous}\n{note}" if previous else note


def _dimension_extension(entity: dict[str, Any], data: dict[str, Any]) -> None:
    extensions = entity.setdefault("nonportable_extensions", [])
    for extension in extensions:
        if extension["vendor_name"] == SEMANTICA_VENDOR_NAME:
            extension["data"].setdefault("dtb_snapshot", {}).update(data)
            return
    extensions.append(
        {"vendor_name": SEMANTICA_VENDOR_NAME, "data": {"dtb_snapshot": data}}
    )


def _apply_hybrid_dimensions(
    datasets: list[dict[str, Any]],
    source_dir: Path,
    adapter_params: dict[str, Any],
    *,
    db_filter: str | None,
    low_cardinality_limit: int,
    sample_limit: int,
    stats: Counter[str],
    catalog_prefix: str | None = None,
) -> list[dict[str, Any]]:
    datasets_by_key: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for ds in datasets:
        parts = _parse_qualified_table(ds["source"])
        if parts is not None:
            datasets_by_key[parts].append(ds)

    high_card_tables: set[tuple[str, str]] = set()
    exported: list[dict[str, Any]] = []
    seen_entries: set[tuple[str, str, str, str, str]] = set()
    reader = DtbSnapshotReader()
    observations: dict[tuple[str, str], dict[str, Any]] = {}

    for db, tbl, _rows_src, _meta_src, row_stream in reader.iter_dimension_tables(
        source_dir, adapter_params, observations=observations
    ):
        db_clean = db.strip()
        tbl_clean = tbl.strip()
        if not db_clean or not tbl_clean:
            continue
        if db_filter is not None and db_clean.lower() != db_filter:
            continue

        tkey = (db_clean.lower(), tbl_clean.lower())
        counts_by_col: dict[str, Counter[str]] = defaultdict(Counter)
        table_rows: list[tuple[str, list[tuple[str, str, str]]]] = []
        for digest, cells in row_stream:
            row_id = dimension_row_id(db_clean, tbl_clean, digest, catalog_prefix)
            row_cells: list[tuple[str, str, str]] = []
            for col, val in cells:
                col_clean = col.strip()
                if not col_clean or not val.strip():
                    continue
                col_lower = col_clean.lower()
                counts_by_col[col_lower][val] += 1
                row_cells.append((col_clean, col_lower, val))
            if row_cells:
                table_rows.append((row_id, row_cells))

        observation = observations[tkey]
        limits = [
            label
            for key, label in (
                ("remote_truncated", "远端维值已截断"),
                ("remote_limit_uncertain", "达到远端行数上限，可能还有未取到的值"),
                ("partition_count_differs", "返回行数与分区统计不一致"),
                ("snapshot_count_differs", "读取行数与快照记录数不一致"),
                ("reader_row_limit_reached", "达到快照读取行数上限"),
                ("unreadable_rows", "部分维值行无法读取"),
            )
            if observation[key]
        ]
        if observation["partition"] is not None:
            limits.append(
                f"仅查询分区 {observation['partition_field']}={observation['partition']}"
            )
        observation["missing_values"] = "not_observed" if limits else "absent_in_scope"
        is_high_card = any(
            len(val_counts) > low_cardinality_limit
            for val_counts in counts_by_col.values()
        )

        if is_high_card:
            high_card_tables.add(tkey)

        table_entries: list[dict[str, Any]] = []
        if is_high_card and len(table_rows) <= _SMALL_DIM_TABLE_ROW_THRESHOLD:
            for row_id, row_cells in table_rows:
                for col_clean, _col_lower, val in row_cells:
                    table_entries.append(
                        {
                            "database": db_clean,
                            "table": tbl_clean,
                            "field": col_clean,
                            "value": val,
                            "row_id": row_id,
                        }
                    )
        elif is_high_card:
            # The cap and alias representatives must be independent of input order.
            table_rows.sort(key=lambda row: row[0])
            # Large dimension tables: keep 1 representative row per distinct value
            # (up to _DIMENSION_EXPORT_LIMIT + 1 for >limit columns so dimension_stage
            # marks dimension_too_many=True without exploding memory or disk).
            seen_col_vals: dict[str, set[str]] = defaultdict(set)
            for row_id, row_cells in table_rows:
                row_map = {
                    col_lower: (col_clean, val)
                    for col_clean, col_lower, val in row_cells
                }
                emitted_cols_in_row: set[str] = set()
                for col_clean, col_lower, val in row_cells:
                    col_seen = seen_col_vals[col_lower]
                    total_distinct = len(counts_by_col[col_lower])
                    cap = (
                        _DIMENSION_EXPORT_LIMIT + 1
                        if total_distinct > _DIMENSION_EXPORT_LIMIT
                        else total_distinct
                    )
                    if val in col_seen or len(col_seen) >= cap:
                        continue
                    col_seen.add(val)
                    emitted_cols_in_row.add(col_lower)
                    table_entries.append(
                        {
                            "database": db_clean,
                            "table": tbl_clean,
                            "field": col_clean,
                            "value": val,
                            "row_id": row_id,
                        }
                    )
                    # Preserve paired *_name cell on the same row_id for alias extraction
                    if total_distinct <= _DIMENSION_EXPORT_LIMIT:
                        for suffix in _ALIAS_CODE_SUFFIXES:
                            if col_lower.endswith(suffix):
                                name_key = col_lower[: -len(suffix)] + "_name"
                                if (
                                    name_key in row_map
                                    and name_key not in emitted_cols_in_row
                                ):
                                    name_col, name_val = row_map[name_key]
                                    emitted_cols_in_row.add(name_key)
                                    table_entries.append(
                                        {
                                            "database": db_clean,
                                            "table": tbl_clean,
                                            "field": name_col,
                                            "value": name_val,
                                            "row_id": row_id,
                                        }
                                    )

        exported_values = None
        if is_high_card and len(table_rows) > _SMALL_DIM_TABLE_ROW_THRESHOLD:
            exported_values = defaultdict(set)
            for item in table_entries:
                exported_values[item["field"].lower()].add(item["value"])

        for ds in datasets_by_key.get(tkey, ()):
            _dimension_extension(ds, {"dimensions": observation})
            if limits:
                _append_instructions(
                    ds,
                    "维值观测范围：" + "；".join(limits) + "。未取到的值可能仍存在。",
                )
            for ossie_field in ds.get("fields") or []:
                fname = str(ossie_field["name"]).lower()
                val_counts = counts_by_col.get(fname)
                if not val_counts:
                    continue
                distinct = sorted(val_counts, key=lambda v: (-val_counts[v], v))
                total = len(distinct)
                sampled = total > low_cardinality_limit
                displayed = distinct[:sample_limit] if sampled else distinct
                literals = ", ".join(_format_dim_literal(v) for v in displayed)
                display_truncated = any(
                    len(value) > _MAX_DISPLAY_VALUE_CHARS for value in displayed
                )
                exported_distinct = (
                    len(exported_values[fname])
                    if exported_values is not None
                    else total
                )
                export_truncated = exported_distinct < total
                _dimension_extension(
                    ossie_field,
                    {
                        "dimension_values": {
                            "distinct_observed": total,
                            "displayed": len(displayed),
                            "display_sampled": len(displayed) < total,
                            "display_value_truncated": display_truncated,
                            "exported_distinct": exported_distinct
                            if is_high_card
                            else None,
                            "export_truncated": export_truncated,
                            "missing_values": "not_observed"
                            if limits or export_truncated
                            else "absent_in_scope",
                        }
                    },
                )
                if sampled:
                    stats["high_cardinality_fields"] += 1
                    note = f"示例取值（共 {total} 个去重值，抽样前 {len(displayed)} 个）：{literals}"
                else:
                    stats["low_cardinality_fields"] += 1
                    label = "本次观测取值" if limits else "全部取值"
                    note = f"{label}（共 {total} 个）：{literals}"
                if display_truncated:
                    note += "（部分字段值的展示文本已截断）"
                if export_truncated:
                    note += f"（维值导出保留 {exported_distinct} 个去重值）"
                _append_instructions(ossie_field, note)

        table_entries.sort(
            key=lambda r: (
                r["database"],
                r["table"],
                r.get("row_id") or "",
                r["field"],
                r["value"],
            )
        )
        for item in table_entries:
            if catalog_prefix:
                item["catalog"] = catalog_prefix
            dedup = (
                item["database"],
                item["table"],
                item.get("row_id") or "",
                item["field"],
                item["value"],
            )
            if dedup in seen_entries:
                continue
            seen_entries.add(dedup)
            _validate_dimension_entry(item)
            exported.append(item)

    for key, matching_datasets in datasets_by_key.items():
        if not _is_dimension_table(key) or key in observations:
            continue
        for ds in matching_datasets:
            _dimension_extension(ds, {"dimensions": {"missing_values": "not_observed"}})
            _append_instructions(ds, "本次没有可读的维值快照，缺失维值未观测。")

    stats["high_cardinality_tables"] = len(high_card_tables)
    stats["dimension_values"] = len(exported)
    return exported


@dataclass(frozen=True)
class DtbOssieResult:
    """Converted Apache Ossie document, serialized text, tasks, and high-cardinality dims."""

    document: dict[str, Any]
    ossie_content: str
    dimension_values: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)
    tasks: list[dict[str, Any]] = field(default_factory=list)


DtbToOssieResult = DtbOssieResult


def _normalize_ident(name: str) -> str:
    return name.strip().strip('`"').lower()


def _parse_qualified_table(raw: str) -> tuple[str, str] | None:
    parts = [_normalize_ident(p) for p in raw.split(".") if _normalize_ident(p)]
    if len(parts) < 2:
        return None
    db, tbl = parts[-2], parts[-1]
    if not db or not tbl or db in {"default", "<default>"}:
        return None
    return (db, tbl)


@dataclass
class _SchemaIndex:
    """Lookup tables, columns, and partition columns for deterministic resolution."""

    tables_by_key: dict[tuple[str, str], dict[str, Any]]
    by_short_name: dict[str, list[tuple[str, str]]]
    ordered_cols: dict[tuple[str, str], list[str]]
    col_map: dict[tuple[str, str], dict[str, str]]
    partition_cols: dict[tuple[str, str], set[str]]

    @classmethod
    def from_records(
        cls,
        table_records: list[Record],
        field_records: list[Record],
    ) -> _SchemaIndex:
        tables_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        by_short_name: dict[str, list[tuple[str, str]]] = defaultdict(list)
        ordered_cols: dict[tuple[str, str], list[str]] = defaultdict(list)
        col_map: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
        partition_cols: dict[tuple[str, str], set[str]] = defaultdict(set)

        for rec in table_records:
            db = str(rec.data["database"]).strip()
            name = str(rec.data["name"]).strip()
            key = (db.lower(), name.lower())
            if key not in tables_by_key:
                tables_by_key[key] = {
                    "database": db,
                    "name": name,
                    "comment": str(rec.data.get("comment") or "").strip(),
                }
                by_short_name[name.lower()].append(key)

        for rec in field_records:
            db = str(rec.data["database"]).strip()
            tbl = str(rec.data["table"]).strip()
            cname = str(rec.data["name"]).strip()
            key = (db.lower(), tbl.lower())
            if key not in tables_by_key:
                continue
            clower = cname.lower()
            if clower not in col_map[key]:
                ordered_cols[key].append(cname)
                col_map[key][clower] = cname
            if rec.data.get("partition"):
                partition_cols[key].add(clower)

        return cls(
            tables_by_key=tables_by_key,
            by_short_name=dict(by_short_name),
            ordered_cols=dict(ordered_cols),
            col_map=dict(col_map),
            partition_cols=dict(partition_cols),
        )

    def resolve_table_expr(self, node: exp.Table) -> tuple[str, str] | None:
        tbl = _normalize_ident(node.name)
        if not tbl:
            return None
        db = _normalize_ident(node.db) if node.db else ""
        if db:
            key = (db, tbl)
            return key if key in self.tables_by_key else None
        candidates = self.by_short_name.get(tbl, [])
        return candidates[0] if len(candidates) == 1 else None

    def resolve_table_name(self, qualified_or_short: str) -> tuple[str, str] | None:
        pair = _parse_qualified_table(qualified_or_short)
        if pair is not None:
            return pair if pair in self.tables_by_key else None
        short = _normalize_ident(qualified_or_short)
        candidates = self.by_short_name.get(short, [])
        return candidates[0] if len(candidates) == 1 else None

    def resolve_column(self, key: tuple[str, str], col_name: str) -> str | None:
        return self.col_map.get(key, {}).get(_normalize_ident(col_name))

    def is_partition(self, key: tuple[str, str], col_name: str) -> bool:
        return _normalize_ident(col_name) in self.partition_cols.get(key, set())

    def canonical_name(self, key: tuple[str, str]) -> str:
        t = self.tables_by_key[key]
        return f"{t['database']}.{t['name']}"


def _is_dimension_table(key: tuple[str, str]) -> bool:
    db, tbl = key
    return db == "dimensions" or tbl.startswith("dim_") or tbl == "dim"


def _flatten_and(node: exp.Expression | None) -> list[exp.Expression]:
    if node is None:
        return []
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return _flatten_and(node.this) + _flatten_and(node.expression)
    return [node]


def _unwrap_parens(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _build_scope_aliases(
    scope: Scope, schema: _SchemaIndex
) -> tuple[dict[str, tuple[str, str] | None], set[str]]:
    cte_names = {
        cte.alias_or_name.lower()
        for cte in (scope.ctes or [])
        if getattr(cte, "alias_or_name", None)
    }
    aliases: dict[str, tuple[str, str] | None] = {}
    for alias, src in scope.sources.items():
        key = alias.lower()
        if isinstance(src, exp.Table) and _normalize_ident(src.name) not in cte_names:
            aliases[key] = schema.resolve_table_expr(src)
        else:
            aliases[key] = None
    return aliases, cte_names


def _resolve_bare_column(
    expr: exp.Expression,
    aliases: dict[str, tuple[str, str] | None],
    schema: _SchemaIndex,
) -> tuple[tuple[str, str], str] | None:
    expr = _unwrap_parens(expr)
    if not isinstance(expr, exp.Column):
        return None
    alias = _normalize_ident(expr.table) if expr.table else ""
    if not alias or alias not in aliases:
        return None
    tkey = aliases[alias]
    if tkey is None:
        return None
    if expr.db and _normalize_ident(expr.db) != tkey[0]:
        return None
    col_name = schema.resolve_column(tkey, expr.name)
    if col_name is None:
        return None
    return (tkey, col_name)


def _extract_joins_from_query(
    query: exp.Expression,
    schema: _SchemaIndex,
    join_candidates: set[
        tuple[tuple[str, str], tuple[str, str], tuple[tuple[str, str], ...]]
    ],
) -> None:
    for scope in traverse_scope(query):
        select_expr = scope.expression
        if not isinstance(select_expr, exp.Select):
            continue
        joins = select_expr.args.get("joins") or []
        if not joins:
            continue
        aliases, _ = _build_scope_aliases(scope, schema)

        for join in joins:
            kind = str(join.kind or "").upper()
            if kind in {"CROSS", "NATURAL"}:
                continue
            on_expr = join.args.get("on")
            if on_expr is None:
                continue
            if on_expr.find(exp.Or) is not None:
                continue

            clauses = [_unwrap_parens(c) for c in _flatten_and(on_expr)]
            unsafe = False
            pairs_by_tables: dict[
                frozenset[tuple[str, str]],
                list[tuple[tuple[str, str], str, tuple[str, str], str]],
            ] = defaultdict(list)

            for clause in clauses:
                if clause.find(exp.Or) is not None:
                    unsafe = True
                    break
                referenced_aliases = {
                    _normalize_ident(col.table)
                    for col in clause.find_all(exp.Column)
                    if col.table
                }
                unqualified_cols = [
                    col for col in clause.find_all(exp.Column) if not col.table
                ]
                resolved_tables = {
                    aliases.get(a)
                    for a in referenced_aliases
                    if aliases.get(a) is not None
                }
                if len(resolved_tables) >= 2 or (
                    referenced_aliases & set(aliases)
                    and any(aliases.get(a) is None for a in referenced_aliases)
                ):
                    if not isinstance(clause, exp.EQ) or unqualified_cols:
                        unsafe = True
                        break
                    left = _resolve_bare_column(clause.this, aliases, schema)
                    right = _resolve_bare_column(clause.expression, aliases, schema)
                    if left is None or right is None or left[0] == right[0]:
                        unsafe = True
                        break
                    t_a, c_a = left
                    t_b, c_b = right
                    pairs_by_tables[frozenset((t_a, t_b))].append((t_a, c_a, t_b, c_b))
                else:
                    # Clause does not join two resolved tables (e.g. dim.flag = 'Y' filter
                    # or non-equijoin filter referencing one table). Verify no hidden subquery join.
                    if clause.find(exp.Select) is not None:
                        unsafe = True
                        break

            if unsafe:
                continue

            for tset, raw_pairs in pairs_by_tables.items():
                if len(tset) != 2:
                    continue
                t1, t2 = sorted(tset)
                aligned: list[tuple[str, str]] = []
                for ta, ca, tb, cb in raw_pairs:
                    c1, c2 = (ca, cb) if ta == t1 else (cb, ca)
                    if schema.is_partition(t1, c1) and schema.is_partition(t2, c2):
                        continue
                    aligned.append((c1, c2))
                if not aligned:
                    continue
                dedup_cols = tuple(sorted(set(aligned)))
                join_candidates.add((t1, t2, dedup_cols))


def _resolve_insert_target(
    stmt: exp.Expression,
    schema: _SchemaIndex,
) -> tuple[tuple[str, str], list[str], exp.Expression | None, exp.Expression] | None:
    if not isinstance(stmt, (exp.Insert, exp.Create)):
        return None
    target = stmt.this
    explicit_cols: list[str] = []
    if isinstance(target, exp.Schema):
        explicit_cols = [
            c.name for c in (target.expressions or []) if getattr(c, "name", None)
        ]
        target = target.this
    if not isinstance(target, exp.Table) or stmt.expression is None:
        return None
    tkey = schema.resolve_table_expr(target)
    if tkey is None:
        return None

    partition_node = stmt.args.get("partition") or target.args.get("partition")
    static_part_cols: set[str] = set()
    if isinstance(partition_node, exp.Partition):
        for expr in partition_node.expressions or []:
            if isinstance(expr, exp.EQ) and isinstance(expr.this, exp.Column):
                static_part_cols.add(_normalize_ident(expr.this.name))

    all_cols = schema.ordered_cols.get(tkey, [])
    if explicit_cols:
        target_cols = explicit_cols
    else:
        non_static = [c for c in all_cols if c.lower() not in static_part_cols]
        target_cols = non_static
    return tkey, target_cols, partition_node, stmt.expression


def _match_projection_columns(
    select_expr: exp.Select,
    tkey: tuple[str, str],
    target_cols: list[str],
    schema: _SchemaIndex,
    is_ctas: bool,
) -> dict[tuple[str, str], str]:
    """Map `(source_alias_lower_or_empty, source_col_lower)` -> target physical column."""
    projections = select_expr.selects
    all_cols = schema.ordered_cols.get(tkey, [])
    mapped_targets: list[str] | None = None
    if not is_ctas and len(projections) == len(target_cols):
        mapped_targets = target_cols
    elif not is_ctas and len(projections) == len(all_cols):
        mapped_targets = all_cols
    elif is_ctas:
        resolved: list[str] = []
        for proj in projections:
            alias = proj.alias_or_name
            col = schema.resolve_column(tkey, alias) if alias else None
            if col is None:
                return {}
            resolved.append(col)
        mapped_targets = resolved
    else:
        return {}

    result: dict[tuple[str, str], str] = {}
    for proj, dst_col in zip(projections, mapped_targets, strict=True):
        verified_dst = schema.resolve_column(tkey, dst_col)
        if verified_dst is None:
            continue
        inner = proj.this if isinstance(proj, exp.Alias) else proj
        inner = _unwrap_parens(inner)
        if isinstance(inner, exp.Column):
            src_alias = _normalize_ident(inner.table) if inner.table else ""
            src_name = _normalize_ident(inner.name)
            result[(src_alias, src_name)] = verified_dst
            if ("", src_name) not in result:
                result[("", src_name)] = verified_dst
    return result


def _lookup_projected_target(
    col_expr: exp.Expression,
    proj_map: dict[tuple[str, str], str],
) -> str | None:
    col_expr = _unwrap_parens(col_expr)
    if not isinstance(col_expr, exp.Column):
        return None
    alias = _normalize_ident(col_expr.table) if col_expr.table else ""
    cname = _normalize_ident(col_expr.name)
    if alias and (alias, cname) in proj_map:
        return proj_map[(alias, cname)]
    if not alias:
        return proj_map.get(("", cname))
    return None


def _is_row_number_eq_one(expr: exp.Expression) -> exp.Window | str | None:
    """Return Window if `ROW_NUMBER() OVER (...) = 1`, or column name if `rn = 1`."""
    expr = _unwrap_parens(expr)
    if not isinstance(expr, exp.EQ):
        return None
    left, right = _unwrap_parens(expr.this), _unwrap_parens(expr.expression)
    if isinstance(left, exp.Literal) and not left.is_string and left.name == "1":
        target = right
    elif isinstance(right, exp.Literal) and not right.is_string and right.name == "1":
        target = left
    else:
        return None
    if isinstance(target, exp.Window) and isinstance(target.this, exp.RowNumber):
        return target
    if isinstance(target, exp.Column):
        return _normalize_ident(target.name)
    return None


def _infer_primary_key_from_insert(
    stmt: exp.Insert | exp.Create,
    tkey: tuple[str, str],
    target_cols: list[str],
    query: exp.Expression,
    schema: _SchemaIndex,
) -> tuple[str, ...] | None:
    query = _unwrap_parens(query)
    if not isinstance(query, exp.Select):
        return None

    is_ctas = isinstance(stmt, exp.Create)
    proj_map = _match_projection_columns(
        query, tkey, target_cols, schema, is_ctas=is_ctas
    )
    if not proj_map:
        return None

    part_cols = [
        c for c in schema.ordered_cols.get(tkey, []) if schema.is_partition(tkey, c)
    ]

    def finalize(unique_cols: list[str]) -> tuple[str, ...] | None:
        if not unique_cols or len(set(unique_cols)) != len(unique_cols):
            return None
        combined = list(part_cols)
        for col in unique_cols:
            if col not in combined:
                combined.append(col)
        return tuple(combined)

    # Case 1: Top-level GROUP BY without ROLLUP / CUBE / GROUPING SETS
    group = query.args.get("group")
    if group is not None:
        if (
            group.args.get("grouping_sets")
            or group.args.get("cube")
            or group.args.get("rollup")
            or not group.expressions
        ):
            return None
        mapped_group: list[str] = []
        for gexpr in group.expressions:
            dst = _lookup_projected_target(gexpr, proj_map)
            if dst is None:
                return None
            mapped_group.append(dst)
        return finalize(mapped_group)

    # Case 2a: Top-level QUALIFY ROW_NUMBER() OVER (PARTITION BY ...) = 1
    qualify = query.args.get("qualify")
    if qualify is not None:
        for clause in _flatten_and(qualify.this):
            matched = _is_row_number_eq_one(clause)
            if isinstance(matched, exp.Window):
                pcols = matched.args.get("partition_by") or []
                if not pcols:
                    return None
                mapped_p: list[str] = []
                for pexpr in pcols:
                    dst = _lookup_projected_target(pexpr, proj_map)
                    if dst is None:
                        return None
                    mapped_p.append(dst)
                return finalize(mapped_p)

    # Case 2b: Subquery with ROW_NUMBER() OVER (...) AS rn filtered in outer WHERE rn = 1
    from_node = query.args.get("from_") or query.args.get("from")
    joins = query.args.get("joins") or []
    where_node = query.args.get("where")
    if (
        from_node is not None
        and not joins
        and where_node is not None
        and isinstance(from_node.this, exp.Subquery)
        and isinstance(_unwrap_parens(from_node.this.this), exp.Select)
    ):
        sub_select = _unwrap_parens(from_node.this.this)
        rn_names: set[str] = set()
        for clause in _flatten_and(where_node.this):
            matched = _is_row_number_eq_one(clause)
            if isinstance(matched, str):
                rn_names.add(matched)
        if not rn_names:
            return None

        sub_windows: dict[str, exp.Window] = {}
        sub_proj_by_alias: dict[str, exp.Expression] = {}
        for proj in sub_select.selects:
            alias = _normalize_ident(proj.alias_or_name) if proj.alias_or_name else ""
            inner = _unwrap_parens(proj.this if isinstance(proj, exp.Alias) else proj)
            if (
                isinstance(inner, exp.Window)
                and isinstance(inner.this, exp.RowNumber)
                and alias
            ):
                sub_windows[alias] = inner
            elif alias:
                sub_proj_by_alias[alias] = inner

        for rn_name in rn_names:
            win = sub_windows.get(rn_name)
            if win is None:
                continue
            pcols = win.args.get("partition_by") or []
            if not pcols:
                continue
            mapped_sub_p: list[str] = []
            valid = True
            for pexpr in pcols:
                pexpr = _unwrap_parens(pexpr)
                if not isinstance(pexpr, exp.Column):
                    valid = False
                    break
                p_name = _normalize_ident(pexpr.name)
                p_alias = _normalize_ident(pexpr.table) if pexpr.table else ""
                matched_outer: str | None = None
                for (outer_alias, outer_col), dst in proj_map.items():
                    # Match either direct subquery pass-through `uid` or alias matching source col
                    sub_inner = sub_proj_by_alias.get(outer_col)
                    if sub_inner is not None and isinstance(sub_inner, exp.Column):
                        si_name = _normalize_ident(sub_inner.name)
                        si_alias = (
                            _normalize_ident(sub_inner.table) if sub_inner.table else ""
                        )
                        if si_name == p_name and (
                            not p_alias or not si_alias or p_alias == si_alias
                        ):
                            matched_outer = dst
                            break
                    elif outer_col == p_name and (
                        not outer_alias or not p_alias or outer_alias == p_alias
                    ):
                        matched_outer = dst
                        break
                if matched_outer is None:
                    valid = False
                    break
                mapped_sub_p.append(matched_outer)
            if valid and mapped_sub_p:
                return finalize(mapped_sub_p)

    return None


def _query_has_temporal_or_partition_filter(
    query: exp.Expression, partition_cols: set[str]
) -> bool:
    for where in query.find_all(exp.Where):
        for col in where.find_all(exp.Column):
            cname = _normalize_ident(col.name)
            if cname in partition_cols or _TEMPORAL_COL_RE.search(cname):
                return True
        for func in where.find_all(
            exp.Anonymous, exp.DateAdd, exp.DateSub, exp.DateDiff
        ):
            name = (
                func.name.lower()
                if isinstance(func, exp.Anonymous)
                else type(func).__name__.lower()
            )
            if name in _TEMPORAL_FUNC_NAMES:
                return True
    return False


def _merge_onself_target(task: Record, schema: _SchemaIndex) -> tuple[str, str] | None:
    params = task.data.get("parameters")
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except json.JSONDecodeError:
            params = None
    if isinstance(params, dict):
        nested = params.get("params")
        raw_table = nested.get("table") if isinstance(nested, dict) else None
        if not raw_table:
            raw_table = params.get("table")
        if isinstance(raw_table, str):
            return schema.resolve_table_name(raw_table)
    return None


def _strategy_text(code: str) -> str:
    return {
        "merge_onself": "分区策略：merge_onself 合并更新",
        "incremental": "分区策略：增量追加分区（INSERT INTO，查询请按分区范围过滤）",
        "snapshot": "分区策略：全量快照分区（INSERT OVERWRITE，查询最新状态请限定 MAX(分区列)）",
        "overwrite_partition": "分区策略：INSERT OVERWRITE 分区覆盖（请结合业务时间列确认快照或增量口径）",
    }[code]


def _pick_relationship_direction(
    t1: tuple[str, str],
    t2: tuple[str, str],
    cols: tuple[tuple[str, str], ...],
    primary_keys: dict[tuple[str, str], tuple[str, ...]],
    schema: _SchemaIndex,
) -> tuple[tuple[str, str], tuple[str, str], list[str], list[str]]:
    c1_set = {c1 for c1, _ in cols}
    c2_set = {c2 for _, c2 in cols}
    pk1 = set(primary_keys.get(t1, ()))
    pk2 = set(primary_keys.get(t2, ()))

    def is_pk_match(col_set: set[str], pk_set: set[str], tkey: tuple[str, str]) -> bool:
        non_part_pk = {c for c in pk_set if not schema.is_partition(tkey, c)}
        return bool(col_set) and (
            col_set == pk_set or (non_part_pk and col_set == non_part_pk)
        )

    pk1_hit = is_pk_match(c1_set, pk1, t1)
    pk2_hit = is_pk_match(c2_set, pk2, t2)

    swap = False
    if pk2_hit and not pk1_hit:
        swap = False
    elif pk1_hit and not pk2_hit:
        swap = True
    elif _is_dimension_table(t2) and not _is_dimension_table(t1):
        swap = False
    elif _is_dimension_table(t1) and not _is_dimension_table(t2):
        swap = True
    # Join extraction supplies canonical table order for an ambiguous direction.

    if swap:
        return t2, t1, [c2 for _, c2 in cols], [c1 for c1, _ in cols]
    return t1, t2, [c1 for c1, _ in cols], [c2 for _, c2 in cols]


def _normalize_optional_prefix(
    value: str | None, pattern: re.Pattern[str], label: str
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Invalid {label}: must be a string")  # noqa: TRY004
    cleaned = value.strip()
    if not cleaned:
        return None
    if not pattern.fullmatch(cleaned):
        raise ValueError(f"Invalid {label}: {cleaned!r}")
    return cleaned


def _qualify_table_ref(name: str, catalog_prefix: str | None) -> str:
    if not catalog_prefix or name.count(".") != 1:
        return name
    return f"{catalog_prefix}.{name}"


def _build_canonical_task(
    record: Record,
    *,
    task_namespace: str | None,
    validator: Draft202012Validator,
) -> dict[str, Any]:
    raw_name = str(record.data.get("name") or "").strip()
    if not raw_name:
        raise ValueError("DTB task is missing name")
    task_name = f"{task_namespace}:{raw_name}" if task_namespace else raw_name
    task_dict: dict[str, Any] = {
        "name": task_name,
        "sql": str(record.data.get("sql") or ""),
    }
    task_type = record.data.get("type")
    if isinstance(task_type, str):
        task_dict["type"] = task_type
    description = record.data.get("description")
    if isinstance(description, str) and description.strip():
        task_dict["description"] = description.strip()
    parameters = record.data.get("parameters")
    if isinstance(parameters, dict):
        task_dict["parameters"] = copy.deepcopy(parameters)
    dialect = record.data.get("dialect")
    if isinstance(dialect, str) and dialect in _VALID_TASK_DIALECTS:
        task_dict["dialect"] = dialect
    validator.validate(task_dict)
    return task_dict


def convert_dtb_to_ossie(
    source_dir: Path,
    *,
    snapshot_path: str = "dtb",
    snapshot: str | None = None,
    latest: bool = True,
    dimensions_path: str = "dimensions",
    dimension_tables: list[str] | None = None,
    dimension_row_limit: int = 50000,
    model_name: str = "dtb_semantic_model",
    format: ExportFormat = "yaml",
    low_cardinality_limit: int = 20,
    sample_limit: int = 5,
    database: str | None = None,
    catalog_prefix: str | None = None,
    task_namespace: str | None = None,
) -> DtbOssieResult:
    """Convert a DTB snapshot directory into a validated Apache Ossie model, tasks, and dim values."""
    if not isinstance(model_name, str) or not MODEL_NAME_RE.fullmatch(model_name):
        raise ValueError(
            "Invalid model_name: must match ^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$"
        )
    if low_cardinality_limit < 1:
        raise ValueError("low_cardinality_limit must be >= 1")
    if sample_limit < 1:
        raise ValueError("sample_limit must be >= 1")
    if dimension_row_limit < 1:
        raise ValueError("dimension_row_limit must be >= 1")
    if format not in ("yaml", "json"):
        raise ValueError(f"Unsupported Ossie format: {format!r}")
    normalized_catalog = _normalize_optional_prefix(
        catalog_prefix, _CATALOG_PREFIX_RE, "catalog_prefix"
    )
    normalized_namespace = _normalize_optional_prefix(
        task_namespace, _TASK_NAMESPACE_RE, "task_namespace"
    )

    adapter_params: dict[str, Any] = {
        "snapshot_path": snapshot_path,
        "latest": latest,
        "dimensions_path": dimensions_path,
        "dimension_row_limit": dimension_row_limit,
    }
    if snapshot is not None:
        adapter_params["snapshot"] = snapshot
    if dimension_tables is not None:
        adapter_params["dimension_tables"] = dimension_tables

    read_result = DtbSnapshotReader().read(
        Path(source_dir), adapter_params, include_dimensions=False
    )
    if (
        read_result.stats.get("table_rows_skipped", 0) > 0
        or read_result.stats.get("task_rows_unreadable", 0) > 0
    ):
        raise ValueError("Invalid DTB metadata rows")

    db_filter = (
        database.strip().lower()
        if isinstance(database, str) and database.strip()
        else None
    )
    table_records = [
        r
        for r in read_result.records
        if r.kind == "table"
        and (db_filter is None or r.data["database"].lower() == db_filter)
    ]
    field_records = [
        r
        for r in read_result.records
        if r.kind == "field"
        and (db_filter is None or r.data["database"].lower() == db_filter)
    ]
    if not table_records:
        if db_filter is not None:
            raise ValueError(
                f"No physical tables found in DTB snapshot for database {database!r}"
            )
        raise ValueError("No physical tables found in DTB snapshot")

    schema = _SchemaIndex.from_records(table_records, field_records)

    stats: Counter[str] = Counter()
    upstreams_by_target: dict[tuple[str, str], set[str]] = defaultdict(set)
    for rec in read_result.records:
        if rec.kind != "lineage":
            continue
        dst = schema.resolve_table_name(str(rec.data.get("downstream") or ""))
        src = str(rec.data.get("upstream") or "").strip()
        if (
            dst is not None
            and src
            and src.lower() != schema.canonical_name(dst).lower()
        ):
            upstreams_by_target[dst].add(src)

    join_candidates: set[
        tuple[tuple[str, str], tuple[str, str], tuple[tuple[str, str], ...]]
    ] = set()
    pk_candidates_by_target: dict[tuple[str, str], list[tuple[str, ...] | None]] = (
        defaultdict(list)
    )
    strategies_by_target: dict[tuple[str, str], set[str]] = defaultdict(set)
    sql_parser = DtbTaskParser()

    tasks_list: list[dict[str, Any]] = []
    seen_task_names: set[str] = set()
    task_validator = _task_validator()

    for task in read_result.records:
        if task.kind != "task":
            continue
        canonical_task = _build_canonical_task(
            task,
            task_namespace=normalized_namespace,
            validator=task_validator,
        )
        if canonical_task["name"] not in seen_task_names:
            seen_task_names.add(canonical_task["name"])
            tasks_list.append(canonical_task)
        ttype = str(task.data.get("type") or "").strip().lower()
        if ttype == "merge_onself":
            m_target = _merge_onself_target(task, schema)
            if m_target is not None:
                strategies_by_target[m_target].add("merge_onself")
            continue

        # Also harvest shell basic/temp view upstreams via DtbTaskParser when SQL parsing misses them
        if ttype == "shell":
            parsed_shell = sql_parser.parse(task, {})
            for src_name, dst_name in parsed_shell.edges or []:
                dst = schema.resolve_table_name(dst_name)
                if (
                    dst is not None
                    and src_name.lower() != schema.canonical_name(dst).lower()
                ):
                    upstreams_by_target[dst].add(src_name)

        statements = extract_task_sql_statements(task)
        for sql_text, dialect in statements:
            try:
                parsed_stmts = sqlglot.parse(
                    sql_text, read=dialect, error_level=ErrorLevel.RAISE
                )
            except (SqlglotError, ValueError, IndexError, TypeError, KeyError):
                stats["tasks_sql_unparseable"] += 1
                continue
            stats["tasks_sql_parsed"] += 1

            for stmt in parsed_stmts:
                if stmt is None or isinstance(stmt, exp.Command):
                    continue
                _extract_joins_from_query(stmt, schema, join_candidates)

                insert_info = _resolve_insert_target(stmt, schema)
                if insert_info is not None:
                    tkey, target_cols, partition_node, query = insert_info
                    # Direct SQL upstream tables
                    dst_name_lower = schema.canonical_name(tkey).lower()
                    for scope in traverse_scope(query):
                        cte_names = {
                            c.alias_or_name.lower()
                            for c in (scope.ctes or [])
                            if getattr(c, "alias_or_name", None)
                        }
                        for src_node in scope.sources.values():
                            if (
                                isinstance(src_node, exp.Table)
                                and _normalize_ident(src_node.name) not in cte_names
                            ):
                                resolved = schema.resolve_table_expr(src_node)
                                if resolved is not None:
                                    cand = schema.canonical_name(resolved)
                                else:
                                    parts = [
                                        _normalize_ident(p)
                                        for p in (src_node.db, src_node.name)
                                        if p
                                    ]
                                    cand = ".".join(parts) if len(parts) == 2 else ""
                                if cand and cand.lower() != dst_name_lower:
                                    upstreams_by_target[tkey].add(cand)

                    # Partition strategy for partitioned target tables
                    if schema.partition_cols.get(tkey):
                        if isinstance(stmt, exp.Create):
                            strategies_by_target[tkey].add("snapshot")
                        elif isinstance(stmt, exp.Insert):
                            if not stmt.args.get("overwrite"):
                                strategies_by_target[tkey].add("incremental")
                            elif (
                                partition_node is None
                                or not _query_has_temporal_or_partition_filter(
                                    query, schema.partition_cols[tkey]
                                )
                            ):
                                strategies_by_target[tkey].add("snapshot")
                            else:
                                strategies_by_target[tkey].add("overwrite_partition")

                    # Candidate primary key inference
                    inferred_pk = _infer_primary_key_from_insert(
                        stmt, tkey, target_cols, query, schema
                    )
                    pk_candidates_by_target[tkey].append(inferred_pk)

    resolved_pks: dict[tuple[str, str], tuple[str, ...]] = {}
    for tkey, cands in pk_candidates_by_target.items():
        if cands and all(c is not None for c in cands) and len(set(cands)) == 1:
            resolved_pks[tkey] = cands[0]  # type: ignore[assignment]
            stats["primary_keys"] += 1

    # Map datasets via ossie_export shared naming rules
    sorted_keys_3 = [
        (
            normalized_catalog or "",
            schema.tables_by_key[k]["database"],
            schema.tables_by_key[k]["name"],
        )
        for k in sorted(schema.tables_by_key)
    ]
    dataset_names_3 = _assign_dataset_names(sorted_keys_3)
    dataset_names = {
        (k[1].lower(), k[2].lower()): name for k, name in dataset_names_3.items()
    }

    fields_by_table: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    seen_fields: set[tuple[tuple[str, str], str]] = set()
    for rec in field_records:
        d = rec.data
        tkey = (str(d["database"]).lower(), str(d["table"]).lower())
        cname = str(d["name"])
        if tkey not in schema.tables_by_key or (tkey, cname.lower()) in seen_fields:
            continue
        seen_fields.add((tkey, cname.lower()))
        fields_by_table[tkey].append(d)

    datasets: list[dict[str, Any]] = []
    for tkey in sorted(schema.tables_by_key):
        tmeta = schema.tables_by_key[tkey]
        ds_name = dataset_names[tkey]
        parts = (
            (normalized_catalog, tmeta["database"], tmeta["name"])
            if normalized_catalog
            else (tmeta["database"], tmeta["name"])
        )
        raw_fields = sorted(fields_by_table.get(tkey, []), key=lambda x: str(x["name"]))
        ossie_fields = [_build_field(f, ds_name, parts) for f in raw_fields]

        ds: dict[str, Any] = {
            "name": ds_name,
            "source": (
                f"{normalized_catalog}.{tmeta['database']}.{tmeta['name']}"
                if normalized_catalog
                else f"{tmeta['database']}.{tmeta['name']}"
            ),
        }
        if tmeta["comment"]:
            ds["description"] = tmeta["comment"]
        if tkey in resolved_pks:
            field_name_set = {f["name"] for f in ossie_fields}
            pk = list(resolved_pks[tkey])
            if pk and all(col in field_name_set for col in pk):
                ds["primary_key"] = pk

        inst_lines: list[str] = []
        if tkey in strategies_by_target and schema.partition_cols.get(tkey):
            strat_list = [_strategy_text(c) for c in sorted(strategies_by_target[tkey])]
            inst_lines.extend(strat_list)
        upstreams = sorted(
            _qualify_table_ref(u, normalized_catalog)
            for u in upstreams_by_target.get(tkey, ())
        )
        if upstreams:
            shown = ", ".join(upstreams[:_MAX_UPSTREAMS_IN_DOC])
            suffix = (
                f"（共 {len(upstreams)} 张，展示前 {_MAX_UPSTREAMS_IN_DOC} 张）"
                if len(upstreams) > _MAX_UPSTREAMS_IN_DOC
                else ""
            )
            inst_lines.append(f"直接上游表{suffix}：{shown}")
        if inst_lines:
            ds["ai_context"] = {"instructions": "\n".join(inst_lines)}

        if ossie_fields:
            ds["fields"] = ossie_fields
        datasets.append(ds)

    # Deduplicate and build relationships
    oriented_rels: dict[
        tuple[tuple[str, str], tuple[str, str], tuple[tuple[str, str], ...]],
        dict[str, Any],
    ] = {}
    for t1, t2, aligned_cols in sorted(join_candidates):
        from_key, to_key, from_cols, to_cols = _pick_relationship_direction(
            t1, t2, aligned_cols, resolved_pks, schema
        )
        col_sig = tuple(zip(from_cols, to_cols, strict=True))
        dedup_key = (from_key, to_key, col_sig)
        if dedup_key in oriented_rels:
            continue
        from_ds = dataset_names[from_key]
        to_ds = dataset_names[to_key]
        col_part = "__".join(from_cols)
        oriented_rels[dedup_key] = {
            "name": f"{from_ds}__{to_ds}__{col_part}",
            "from": from_ds,
            "to": to_ds,
            "from_columns": from_cols,
            "to_columns": to_cols,
        }

    # Resolve any relationship name collisions deterministically
    rels_list: list[dict[str, Any]] = []
    used_rel_names: set[str] = set()
    rel_name_counts = Counter(item["name"] for item in oriented_rels.values())
    for key in sorted(oriented_rels):
        rel = dict(oriented_rels[key])
        base_name = rel["name"]
        if rel_name_counts[base_name] > 1 or base_name in used_rel_names:
            suffix = 2
            while f"{base_name}__{suffix}" in used_rel_names:
                suffix += 1
            rel["name"] = f"{base_name}__{suffix}"
        used_rel_names.add(rel["name"])
        rels_list.append(rel)

    dimension_values = _apply_hybrid_dimensions(
        datasets,
        Path(source_dir),
        adapter_params,
        db_filter=db_filter,
        low_cardinality_limit=low_cardinality_limit,
        sample_limit=sample_limit,
        stats=stats,
        catalog_prefix=normalized_catalog,
    )

    document: dict[str, Any] = {
        "version": OSSIE_TARGET_VERSION,
        "name": model_name,
        "datasets": datasets,
    }
    if rels_list:
        document["relationships"] = rels_list
    if short_rows := read_result.stats.get("task_rows_truncated", 0):
        _dimension_extension(document, {"task_rows_with_missing_fields": short_rows})
        _append_instructions(
            document, f"任务元数据有 {short_rows} 行缺少字段，缺失字段未观测。"
        )

    validate_ossie_document(document)
    ossie_content = serialize_ossie(document, format)
    stats["datasets"] = len(datasets)
    stats["relationships"] = len(rels_list)
    stats["tasks"] = len(tasks_list)
    return DtbOssieResult(
        document=document,
        ossie_content=ossie_content,
        dimension_values=dimension_values,
        stats=dict(stats),
        tasks=tasks_list,
    )


def write_dtb_ossie_output(
    result: DtbOssieResult,
    output_dir: Path,
    *,
    ossie_path: str = "ossie",
    model_name: str = "dtb_semantic_model",
    format: ExportFormat = "yaml",
    dimension_filename: str = "dimension_values.json",
    tasks_filename: str = "tasks.json",
) -> dict[str, Path]:
    """Atomically write converted Ossie model and optional dimension_values.json / tasks.json."""
    if not isinstance(model_name, str) or not MODEL_NAME_RE.fullmatch(model_name):
        raise ValueError(
            "Invalid model_name: must match ^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$"
        )
    if format not in ("yaml", "json"):
        raise ValueError(f"Unsupported Ossie format: {format!r}")

    out_root = Path(output_dir)
    if out_root.is_symlink():
        raise ValueError("output_dir cannot be a symlink")
    out_root.mkdir(parents=True, exist_ok=True)
    out_resolved = out_root.resolve()

    rel_ossie = safe_name(ossie_path)
    rel_dim = relative(dimension_filename)
    if any(part.startswith(".") for part in rel_dim.parts):
        raise ValueError("dimension_filename must not use hidden segments")
    rel_tasks = relative(tasks_filename)
    if any(part.startswith(".") for part in rel_tasks.parts):
        raise ValueError("tasks_filename must not use hidden segments")
    ext = "json" if format == "json" else "yaml"
    ossie_target = safe(out_root, rel_ossie / f"{model_name}.{ext}")
    if not ossie_target.parent.resolve().is_relative_to(out_resolved):
        raise ValueError("Ossie output path escapes output directory")
    dim_target = safe(out_root, rel_dim)
    if not dim_target.parent.resolve().is_relative_to(out_resolved):
        raise ValueError("Dimension output path escapes output directory")
    tasks_target = safe(out_root, rel_tasks)
    if not tasks_target.parent.resolve().is_relative_to(out_resolved):
        raise ValueError("Tasks output path escapes output directory")
    from .source_freeze import guard_source_paths

    guard_root = out_resolved
    for candidate in (out_resolved, *out_resolved.parents):
        if (candidate / ".git").is_dir():
            guard_root = candidate
            break
    guard_targets = [ossie_target]
    if result.dimension_values:
        guard_targets.append(dim_target)
    if result.tasks:
        guard_targets.append(tasks_target)
    guard_paths = [
        Path(target).resolve().relative_to(guard_root) for target in guard_targets
    ]
    guard_source_paths(guard_root, guard_paths, operation="convert_dtb_ossie")
    write_ossie_file(ossie_target, result.ossie_content)

    written: dict[str, Path] = {"ossie": ossie_target}
    if result.dimension_values:
        write_ossie_file(
            dim_target,
            json.dumps(result.dimension_values, ensure_ascii=False, indent=2) + "\n",
        )
        written["dimension_values"] = dim_target
    if result.tasks:
        write_ossie_file(
            tasks_target,
            json.dumps(result.tasks, ensure_ascii=False, indent=2) + "\n",
        )
        written["tasks"] = tasks_target
    return written


write_ossie_outputs = write_dtb_ossie_output


DTB_PULLER_PARAMETERS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "url": {"type": "string", "format": "uri", "title": "DTB 服务地址"},
        "token": {"type": "string", "format": "password", "title": "DTB 访问凭据"},
        "layer": {
            "type": "string",
            "enum": ["dimensions"],
            "default": "dimensions",
            "title": "拉取层级",
        },
        "max_tables": {
            "type": "integer",
            "minimum": 1,
            "maximum": 100,
            "title": "最大拉取表数",
        },
        "model_name": {
            "type": "string",
            "pattern": r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$",
            "default": "dtb_semantic_model",
            "title": "语义模型名称",
        },
        "low_cardinality_limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": 500,
            "default": 20,
            "title": "低基数内联阈值",
        },
        "sample_limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": 50,
            "default": 5,
            "title": "高基数抽样数量",
        },
        "dimension_row_limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": 500000,
            "default": 50000,
            "title": "单维表最大行数",
        },
    },
    "additionalProperties": False,
}


def _validate_dtb_url(raw_url: Any) -> str:
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError("Invalid DTB URL")
    url = raw_url.strip()
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Invalid DTB URL")
    return url


class DtbPluginPuller:
    """Unified PullerPlugin converting DTB metadata, tasks, and dimensions to PullArtifact."""

    id = "dtb"
    version = "1"
    display_name = "DTB"
    parameters_schema: ClassVar[dict] = DTB_PULLER_PARAMETERS_SCHEMA

    def __init__(self, fetcher: Any | None = None) -> None:
        self._fetcher = fetcher

    def pull(self, context: PullContext) -> PullArtifact:
        """Pull DTB metadata/tasks/dimensions and return a validated PullArtifact."""
        params = dict(context.parameters or {})
        try:
            Draft202012Validator(self.parameters_schema).validate(params)
        except ValidationError as exc:
            raise ValueError(exc.message) from exc

        url = _validate_dtb_url(params.get("url"))
        token = context.secret
        if not isinstance(token, str) or not token.strip():
            raise ValueError("DTB token is required")

        layer = str(params.get("layer") or "dimensions")
        max_tables = params.get("max_tables")
        model_name = str(params.get("model_name") or "dtb_semantic_model")
        low_limit = int(params.get("low_cardinality_limit", 20))
        sample_limit = int(params.get("sample_limit", 5))
        dimension_row_limit = int(params.get("dimension_row_limit", 50000))

        dtb_scope: dict[str, Any] = {
            "layer": layer,
            "dimension_row_limit": dimension_row_limit,
        }
        if max_tables is not None:
            dtb_scope["max_tables"] = max_tables

        fetcher = self._fetcher
        if fetcher is None:
            raise ValueError("DTB fetcher is required")

        with httpx.Client(timeout=30, follow_redirects=False) as client:
            raw_files, dtb_counts = fetcher.fetch(client, url, token, dtb_scope)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, content in raw_files.items():
                dest = root / "dtb" / "snapshot" / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
            raw_files.clear()
            converted = convert_dtb_to_ossie(
                root,
                snapshot_path="dtb",
                dimensions_path="dtb/snapshot/dimensions",
                dimension_row_limit=dimension_row_limit,
                model_name=model_name,
                format="yaml",
                low_cardinality_limit=low_limit,
                sample_limit=sample_limit,
                catalog_prefix=context.catalog_prefix,
                task_namespace=context.task_namespace,
            )

        item_failures = [
            PullItemFailure(
                kind="dimension_table",
                target=str(item.get("table") or ""),
                reason=str(item.get("reason") or "dimension_fetch_failed"),
            )
            for item in (dtb_counts.get("failures") or [])
            if isinstance(item, dict)
        ]
        table_count = int(converted.stats.get("datasets", 0))
        task_count = len(converted.tasks)
        stats: dict[str, int] = {
            **{k: int(v) for k, v in converted.stats.items()},
            "tables": int(dtb_counts.get("tables", table_count)),
            "tasks": task_count,
            "failures": len(item_failures),
        }
        pull_metadata: dict[str, Any] = {}
        if max_tables is not None:
            pull_metadata["dimension_table_limit"] = max_tables
            for key in ("dimension_tables_available", "dimension_tables_selected"):
                if key in dtb_counts:
                    pull_metadata[key] = dtb_counts[key]
            _append_instructions(
                converted.document,
                f"本次最多查询 {max_tables} 张维表，范围外维值未观测。",
            )
        if metadata_limit := dtb_counts.get("metadata_query_row_limit"):
            pull_metadata["metadata_query_row_limit"] = metadata_limit
            _append_instructions(
                converted.document,
                f"网关元数据查询每项最多返回 {metadata_limit} 行，超出范围的表、列或任务可能未观测。",
            )
        if item_failures:
            pull_metadata["unobserved_dimension_tables"] = [
                {"table": failure.target, "reason": failure.reason}
                for failure in item_failures
            ]
            targets = "、".join(failure.target for failure in item_failures)
            _append_instructions(
                converted.document,
                f"本次未取得维值的表：{targets}。如沿用上次快照，详见拉取记录。",
            )
        ossie_content = converted.ossie_content
        if pull_metadata:
            _dimension_extension(converted.document, pull_metadata)
            ossie_content = serialize_ossie(converted.document, "yaml")
        return PullArtifact(
            ossie_models={f"{model_name}.yaml": ossie_content.encode("utf-8")},
            tasks=converted.tasks,
            dimension_values=converted.dimension_values,
            table_count=table_count,
            task_count=task_count,
            stats=stats,
            failures=item_failures,
        )
