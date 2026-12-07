#!/usr/bin/env python3
"""Inventory long-tail constructs in a desensitized real DTB sample.

The output is intentionally limited to counts, table/task/metric names, and
relative evidence paths. It never copies source SQL, filter values, credentials,
or row data into the baseline.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

from openpyxl import load_workbook

DEFAULT_SAMPLE = Path("data/dtb-sample")
DEFAULT_OUTPUT = Path("data/real-sample-baseline-685.json")
SCHEMA_VERSION = 1
RELATION_OPS = re.compile(r"<=|>=|<>|!=|<|>")
EQUALITY = re.compile(r"\b[\w.$`{}\"]+\s*=\s*[\w.$`{}\"]+")
JOIN = re.compile(r"\bjoin\b", re.IGNORECASE)
ON_CLAUSE = re.compile(
    r"\bon\b(.*?)(?=\b(?:left|right|full|inner|outer|cross)?\s*join\b|"
    r"\bwhere\b|\bgroup\s+by\b|\border\s+by\b|\bhaving\b|\bunion\b|"
    r";|\bcreate\b|\binsert\b|$)",
    re.IGNORECASE | re.DOTALL,
)
WHERE_CLAUSE = re.compile(
    r"\bwhere\b(.*?)(?=\bgroup\s+by\b|\border\s+by\b|\bhaving\b|"
    r"\bunion\b|;|\bcreate\b|\binsert\b|$)",
    re.IGNORECASE | re.DOTALL,
)
COLUMN_COMPARISON = re.compile(r"\b[\w.$`\"]+\s*(?:<=|>=|<>|!=|<|>)\s*[\w.$`\"]+")
IN_LIST = re.compile(r"\bin\s*\(([^()]*)\)", re.IGNORECASE)
HASH_KEY = re.compile(r"HASH\s*\(([^)]*)\)", re.IGNORECASE)


def dump(value, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def strip_sql_noise(sql):
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    sql = re.sub(r"--[^\n]*", " ", sql)
    sql = re.sub(r"#[^\n]*", " ", sql)
    sql = re.sub(r"'(?:''|\\.|[^'])*'", "''", sql)
    return sql


def read_tables(path):
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        values = book.active.values
        try:
            header = [str(item) for item in next(values)]
        except StopIteration:
            return [], []
        rows = [dict(zip(header, row)) for row in values]
    finally:
        book.close()
    return header, rows


def table_summary(rows):
    tables = set()
    fields = 0
    types = Counter()
    for row in rows:
        database = str(row.get("database_name") or "").strip()
        table = str(row.get("table_name") or "").strip()
        column = str(row.get("column_name") or "").strip()
        if database and table:
            tables.add(f"{database}.{table}".lower())
        if column:
            fields += 1
            types[str(row.get("column_type") or "unknown").lower()] += 1
    return {
        "fields": fields,
        "table_count": len(tables),
        "tables": sorted(tables),
        "column_type_counts": dict(sorted(types.items())),
    }


def task_summary(payload):
    columns = [str(column.get("name") or "") for column in payload["columns"]]
    index = {name: position for position, name in enumerate(columns)}
    tasks = []
    for row in payload["data"]:
        tasks.append(
            {
                "task_id": str(row[index["task_id"]]),
                "task_name": str(row[index["task_name"]] or ""),
                "task_type": str(row[index["task_type"]] or ""),
                "output_table": str(row[index["output_table_name"]] or ""),
                "source": str(row[index["task_src"]] or ""),
            }
        )
    return tasks


def analyze_joins(tasks):
    with_join = []
    composite = []
    non_equi = []
    where_comparison = []
    unions = []
    placeholders = []
    views = 0
    for task in tasks:
        sql = strip_sql_noise(task["source"])
        joins = len(JOIN.findall(sql))
        if "${" in sql:
            placeholders.append(task["task_id"])
        views += len(
            re.findall(
                r"create\s+(?:or\s+replace\s+)?temporary\s+view", sql, re.IGNORECASE
            )
        )
        union_count = len(re.findall(r"\bunion\b", sql, re.IGNORECASE))
        if union_count:
            unions.append(
                {
                    "task_id": task["task_id"],
                    "task_name": task["task_name"],
                    "count": union_count,
                }
            )
        if not joins:
            continue
        max_pairs = 0
        operations = set()
        for clause in ON_CLAUSE.findall(sql):
            max_pairs = max(max_pairs, len(EQUALITY.findall(clause)))
            operations.update(RELATION_OPS.findall(clause))
        if max_pairs >= 2:
            composite.append(
                {
                    "task_id": task["task_id"],
                    "task_name": task["task_name"],
                    "key_pairs": max_pairs,
                }
            )
        if operations:
            non_equi.append(
                {
                    "task_id": task["task_id"],
                    "task_name": task["task_name"],
                    "kinds": sorted(
                        {
                            "range" if op in {"<=", ">="} else "inequality"
                            for op in operations
                        }
                    ),
                    "operators": sorted(operations),
                }
            )
        if any(
            COLUMN_COMPARISON.search(clause) for clause in WHERE_CLAUSE.findall(sql)
        ):
            where_comparison.append(
                {"task_id": task["task_id"], "task_name": task["task_name"]}
            )
        with_join.append(
            {
                "task_id": task["task_id"],
                "task_name": task["task_name"],
                "join_count": joins,
            }
        )

    def ordered(items, key, limit=None):
        items = sorted(items, key=lambda item: (-item[key], item["task_id"]))
        return items[:limit] if limit else items

    return {
        "tasks_with_join": len(with_join),
        "join_keyword_count": sum(item["join_count"] for item in with_join),
        "max_join_task": ordered(with_join, "join_count", 1)[0] if with_join else None,
        "top_join_tasks": ordered(with_join, "join_count", 10),
        "temporary_view_count": views,
        "union_keyword_count": sum(item["count"] for item in unions),
        "top_union_tasks": ordered(unions, "count", 10),
        "parameterized_task_ids": sorted(placeholders),
        "composite_join_key_tasks": ordered(composite, "key_pairs", 30),
        "non_equi_join_tasks": sorted(non_equi, key=lambda item: item["task_id"]),
        "join_where_column_comparison_tasks": sorted(
            where_comparison, key=lambda item: item["task_id"]
        ),
    }


def markdown_files(root):
    return sorted(Path(root).rglob("*.md"))


def section_rows(text, heading):
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip() == heading:
            start = index + 1
            break
    if start is None:
        return 0
    count = 0
    for line in lines[start:]:
        if line.startswith("## "):
            break
        if line.startswith("|") and not re.match(r"^\|[\s|:-]+\|?$", line):
            count += 1
    return max(0, count - 2)


def max_in_list_size(text):
    sizes = []
    for match in IN_LIST.findall(text):
        items = [item.strip() for item in match.split(",") if item.strip()]
        sizes.append(len(items))
    return max(sizes, default=0)


def analyze_knowledge(root, sample_name):
    docs = markdown_files(root)
    snapshot_tables = []
    incremental_tables = []
    duplicate_tables = []
    non_unique_tables = []
    multi_column_buckets = []
    test_docs = []
    historical_cleanup_docs = []
    cross_system_docs = []
    currency_docs = []
    dialect_docs = []
    for path in docs:
        text = path.read_text(encoding="utf-8")
        rel = f"{sample_name}/knowledge/{path.relative_to(root).as_posix()}"
        if "全量快照" in text or "max(day_num)" in text:
            snapshot_tables.append(rel)
        if "增量分区表" in text:
            incremental_tables.append(rel)
        if "Duplicate" in text and "键模型" in text:
            duplicate_tables.append(rel)
        if "无严格唯一主键" in text or "无唯一主键约束" in text or "不保证唯一" in text:
            non_unique_tables.append(rel)
        for match in HASH_KEY.findall(text):
            columns = [item for item in re.split(r"[,`\s]+", match) if item]
            if len(columns) >= 2:
                multi_column_buckets.append({"path": rel, "columns": len(columns)})
        if any(word in text for word in ("测试数据", "脏数据", "异常样本", "[TEST]")):
            test_docs.append(rel)
        if "历史分区可能被清理" in text or "保留历史" in text or "365 天" in text:
            historical_cleanup_docs.append(rel)
        if "ADP" in text and any(
            word in text
            for word in ("不能直接按订单号拼接", "分别聚合", "不能稳定归属", "粒度不同")
        ):
            cross_system_docs.append(rel)
        if (
            "CNY" in text
            and "USD" in text
            and any(
                word in text
                for word in ("不能混加", "不能相加", "平行口径", "禁止直接混加")
            )
        ):
            currency_docs.append(rel)
        if any(
            word in text
            for word in ("STR_TO_TIME", "DATE_TRUNC", "lateral view", "explode(")
        ):
            dialect_docs.append(rel)
    return {
        "document_count": len(docs),
        "snapshot_semantics_docs": sorted(snapshot_tables),
        "incremental_semantics_docs": sorted(incremental_tables),
        "duplicate_key_docs": sorted(duplicate_tables),
        "non_unique_key_docs": sorted(non_unique_tables),
        "multi_column_bucket_docs": sorted(
            multi_column_buckets, key=lambda item: item["path"]
        ),
        "test_or_dirty_data_docs": sorted(test_docs),
        "historical_cleanup_or_retention_docs": sorted(historical_cleanup_docs),
        "cross_system_separation_docs": sorted(cross_system_docs),
        "currency_separation_docs": sorted(currency_docs),
        "dialect_function_docs": sorted(dialect_docs),
    }


def analyze_metrics(root, sample_name):
    metrics_root = Path(root) / "指标"
    metrics = []
    for directory in sorted(path for path in metrics_root.iterdir() if path.is_dir()):
        variants = []
        for path in sorted(directory.glob("variant_*.md")):
            text = path.read_text(encoding="utf-8")
            variants.append(
                {
                    "path": f"{sample_name}/knowledge/指标/{directory.name}/{path.name}",
                    "where_rows": section_rows(text, "## WHERE 过滤条件"),
                    "max_in_list": max_in_list_size(text),
                    "has_cny_usd": "CNY" in text and "USD" in text,
                    "has_date_trunc": "DATE_TRUNC" in text,
                    "has_str_to_time": "STR_TO_TIME" in text,
                }
            )
        metrics.append({"name": directory.name, "variants": variants})
    multi = [metric for metric in metrics if len(metric["variants"]) > 1]
    flat_variants = [metric["name"] for metric in metrics for _ in metric["variants"]]
    where_ranked = sorted(
        (
            {
                "metric": metric["name"],
                "path": variant["path"],
                "where_rows": variant["where_rows"],
            }
            for metric in metrics
            for variant in metric["variants"]
        ),
        key=lambda item: (-item["where_rows"], item["path"]),
    )[:10]
    in_ranked = sorted(
        (
            {
                "metric": metric["name"],
                "path": variant["path"],
                "max_in_list": variant["max_in_list"],
            }
            for metric in metrics
            for variant in metric["variants"]
        ),
        key=lambda item: (-item["max_in_list"], item["path"]),
    )[:10]
    currency_metrics = sorted(
        {
            metric["name"]
            for metric in metrics
            if any(variant["has_cny_usd"] for variant in metric["variants"])
        }
    )
    return {
        "metric_count": len(metrics),
        "variant_count": len(flat_variants),
        "multi_variant_metrics": [
            {
                "name": metric["name"],
                "variant_count": len(metric["variants"]),
                "variant_paths": [variant["path"] for variant in metric["variants"]],
            }
            for metric in sorted(
                multi, key=lambda item: (-len(item["variants"]), item["name"])
            )
        ],
        "variants_with_where_filters": sum(
            1
            for metric in metrics
            for variant in metric["variants"]
            if variant["where_rows"] > 0
        ),
        "metric_names_with_cny_usd": currency_metrics,
        "max_where_row_variants": where_ranked,
        "max_in_list_variants": in_ranked,
    }


def analyze_dimensions(root, sample_name):
    dimensions_root = Path(root) / "dimensions"
    tables = []
    total_rows = 0
    truncated = 0
    metadata_missing_rows = 0
    for directory in sorted(
        path for path in dimensions_root.iterdir() if path.is_dir()
    ):
        meta_path = directory / "meta.json"
        rows_path = directory / "current/rows.jsonl"
        if not meta_path.is_file():
            continue
        meta = read_json(meta_path)
        rows = 0
        if rows_path.is_file():
            rows = sum(
                1
                for line in rows_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            )
        total_rows += rows
        if meta.get("truncated"):
            truncated += 1
        if rows == 0:
            metadata_missing_rows += 1
        tables.append(
            {
                "path": f"{sample_name}/dimensions/{directory.name}",
                "rows": rows,
                "truncated": bool(meta.get("truncated")),
                "columns": len(meta.get("columns") or []),
            }
        )
    return {
        "dimension_table_count": len(tables),
        "dimension_row_count": total_rows,
        "truncated_dimension_table_count": truncated,
        "dimension_tables_without_rows": metadata_missing_rows,
        "tables": sorted(tables, key=lambda item: item["path"]),
    }


def tree_digest(root):
    root = Path(root)
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def file_digest(path):
    path = Path(path)
    return {
        "bytes": path.stat().st_size,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def build_baseline(sample_root, build_report):
    sample_root = Path(sample_root)
    manifest_path = sample_root / "dtb/manifest.json"
    tasks_path = sample_root / "dtb/任务信息.json"
    tables_path = sample_root / "dtb/表信息.xlsx"
    manifest = read_json(manifest_path)
    task_payload = read_json(tasks_path)
    table_header, table_rows = read_tables(tables_path)
    tasks = task_summary(task_payload)
    task_types = Counter(task["task_type"] for task in tasks)
    tables = table_summary(table_rows)
    tables.pop("tables")
    knowledge = analyze_knowledge(sample_root / "knowledge", sample_root.name)
    baseline = {
        "schema_version": SCHEMA_VERSION,
        "tool": "scripts/real_sample_baseline_685.py",
        "sample": {
            "name": sample_root.name,
            "manifest": manifest,
            "files": {
                "dtb/manifest.json": file_digest(manifest_path),
                "dtb/任务信息.json": file_digest(tasks_path),
                "dtb/表信息.xlsx": file_digest(tables_path),
            },
            "tree_digests": {
                "knowledge": tree_digest(sample_root / "knowledge"),
                "dimensions": tree_digest(sample_root / "dimensions"),
            },
            "build_report": (
                {
                    "path": Path(build_report).name,
                    "sha256": file_digest(build_report)["sha256"],
                    "counts": read_json(build_report).get("counts", {}),
                }
                if build_report and Path(build_report).is_file()
                else None
            ),
        },
        "tables": {
            "table_count": tables["table_count"],
            "field_count": tables["fields"],
            "column_type_counts": tables["column_type_counts"],
            "workbook_columns": len(table_header),
        },
        "tasks": {
            "task_count": len(tasks),
            "task_type_counts": dict(sorted(task_types.items())),
            "distinct_output_tables": len(
                {task["output_table"] for task in tasks if task["output_table"]}
            ),
            "join_analysis": analyze_joins(tasks),
        },
        "knowledge": knowledge,
        "metrics": analyze_metrics(sample_root / "knowledge", sample_root.name),
        "dimensions": analyze_dimensions(sample_root, sample_root.name),
        "limitations": [
            "sample covers 105 of 132 closure tables and 217 knowledge documents",
            "dimension row payloads are truncated to the generator row limit",
            "sample exposes one snapshot; no physical constraints or FK metadata are present",
            "metric variants are mined notes, not a canonical semantic model",
            "join extraction is a deterministic SQL-text heuristic and may include comments or shell fragments",
        ],
    }
    return baseline


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample-root", type=Path, default=DEFAULT_SAMPLE)
    parser.add_argument("--build-report", type=Path)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    build_report = args.build_report
    if build_report is None:
        candidate = args.sample_root.parent / (
            args.sample_root.name.replace("-sample", "-build") + ".json"
        )
        build_report = candidate if candidate.is_file() else None
    baseline = build_baseline(args.sample_root, build_report)
    dump(baseline, args.output)
    print(
        json.dumps(
            {"output": str(args.output), "sha256": file_digest(args.output)["sha256"]},
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
