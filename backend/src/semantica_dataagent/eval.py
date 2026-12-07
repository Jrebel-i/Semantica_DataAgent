"""Question-set evaluation for retrieval and online-agent modes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
import sqlglot
import yaml
from sqlglot import exp

from .agent_types import (
    CLARIFICATION,
    DONE,
    ERROR,
    TEXT_DELTA,
    AgentTurnRequest,
    ProviderConfig,
)

DIALECTS = ("hive", "spark", "doris")
SPLITS = ("dev", "holdout")
DEFAULT_CATEGORY = "未分类"
DEFAULT_SPLIT_SEED = 235
DEFAULT_HOLDOUT_RATIO = 0.3
FAILURE_CATEGORIES = (
    "选错表",
    "选错字段",
    "口径错",
    "取值错",
    "时间语义错",
    "Join / 粒度错",
    "该澄清没澄清",
    "不该澄清却澄清",
    "题目本身有问题",
)
CLARIFY_MARKERS = (
    "澄清",
    "请确认",
    "需要确认",
    "哪种口径",
    "哪个口径",
    "请选择",
    "请明确",
    "要看",
    "取决于",
)
_FILTER_TYPES = (
    exp.EQ,
    exp.NEQ,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    exp.Like,
    exp.In,
    exp.Between,
    exp.Is,
)


def compare_results(
    left: dict,
    right: dict,
    *,
    ordered: bool = False,
    compare_column_names: bool = False,
) -> str:
    """Compare rows; compare_column_names opts into positional comparison."""
    if left.get("truncated") or right.get("truncated"):
        return "uncomparable"
    if len(left["columns"]) != len(right["columns"]):
        return "different"
    if not compare_column_names and left["columns"] != right["columns"]:
        return "uncomparable"
    left_rows, right_rows = left["rows"], right["rows"]
    if len(left_rows) != len(right_rows):
        return "different"

    if not left_rows:
        return "uncomparable"

    def equal_value(first, second):
        if first is None or second is None:
            return first is None and second is None
        if isinstance(first, bool) or isinstance(second, bool):
            return type(first) is type(second) and first == second
        if isinstance(first, str) != isinstance(second, str):
            string = first if isinstance(first, str) else second
            if re.match(r"^[+-]?0\d", string):
                return False
        try:
            number_a, number_b = Decimal(str(first)), Decimal(str(second))
            if number_a.is_finite() and number_b.is_finite():
                return abs(number_a - number_b) <= Decimal("1e-6") * max(
                    abs(number_a), abs(number_b)
                )
        except InvalidOperation:
            pass
        return first == second

    candidates = [
        [
            index
            for index, row in enumerate(right_rows)
            if len(row) == len(left["columns"])
            and len(other) == len(left["columns"])
            and all(equal_value(a, b) for a, b in zip(other, row, strict=True))
        ]
        for other in left_rows
    ]
    if ordered:
        return (
            "equal"
            if all(i in matches for i, matches in enumerate(candidates))
            else "different"
        )
    assigned: dict[int, int] = {}
    for source in range(len(left_rows)):
        queue = [source]
        parents: dict[int, tuple[int, int] | None] = {source: None}
        visited_targets: set[int] = set()
        found = False
        for current in queue:
            # Prefer unused targets to keep repeated rows inexpensive.
            free = next((t for t in candidates[current] if t not in assigned), None)
            if free is not None:
                target = free
                while True:
                    assigned[target] = current
                    parent = parents[current]
                    if parent is None:
                        break
                    current, target = parent
                found = True
                break
            for target in candidates[current]:
                if target in visited_targets:
                    continue
                visited_targets.add(target)
                other = assigned[target]
                if other not in parents:
                    parents[other] = (current, target)
                    queue.append(other)
        if not found:
            return "different"
    return "equal"


@dataclass(slots=True)
class Question:
    id: str
    question: str
    expected_tables: list[str]
    expected_fields: list[str]
    caliber: str
    reference_sql: str
    notes: str = ""
    dialect: str = "hive"
    clarify: bool = False
    category: str = DEFAULT_CATEGORY
    split: str = "dev"
    answer_confirmed: bool = True


def _required(mapping: dict[str, Any], key: str, where: str):
    value = mapping.get(key)
    if value is None or value == "" or value == []:
        raise ValueError(f"{where}.{key} is required")
    return value


def _question_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        payload = payload.get("questions")
    if not isinstance(payload, list):
        raise TypeError("question set must be a list or an object with 'questions'")
    return payload


def load_questions(path: str | Path, *, text: str | None = None) -> list[Question]:
    source = Path(path)
    raw = text if text is not None else source.read_text(encoding="utf-8")
    try:
        payload = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid question YAML: {exc}") from None
    rows = _question_rows(payload)
    if not rows:
        raise ValueError("question set is empty")
    questions: list[Question] = []
    seen: set[str] = set()
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise TypeError(f"question #{index} must be an object")
        where = f"question #{index} ({row.get('id', 'no-id')})"
        question_id = str(_required(row, "id", where)).strip()
        if question_id in seen:
            raise ValueError(f"duplicate question id: {question_id}")
        seen.add(question_id)
        tables = _required(row, "expected_tables", where)
        fields = _required(row, "expected_fields", where)
        if not isinstance(tables, list) or not all(
            isinstance(item, str) and item.strip() for item in tables
        ):
            raise ValueError(f"{where}.expected_tables must be a list of names")
        if not isinstance(fields, list) or not all(
            isinstance(item, str) and item.strip() for item in fields
        ):
            raise ValueError(f"{where}.expected_fields must be a list of names")
        dialect = str(row.get("dialect") or "hive").lower()
        if dialect not in DIALECTS:
            raise ValueError(f"{where}.dialect must be one of {', '.join(DIALECTS)}")
        split = str(row.get("split") or "dev").strip().lower()
        if split not in SPLITS:
            raise ValueError(f"{where}.split must be one of {', '.join(SPLITS)}")
        category = str(row.get("category") or DEFAULT_CATEGORY).strip()
        if not category:
            category = DEFAULT_CATEGORY
        confirmed = row.get("answer_confirmed", True)
        if not isinstance(confirmed, bool):
            raise TypeError(f"{where}.answer_confirmed must be a boolean")
        questions.append(
            Question(
                id=question_id,
                question=str(_required(row, "question", where)).strip(),
                expected_tables=[item.strip() for item in tables],
                expected_fields=[item.strip() for item in fields],
                caliber=str(_required(row, "caliber", where)).strip(),
                reference_sql=str(_required(row, "reference_sql", where)).strip(),
                notes=str(row.get("notes") or "").strip(),
                dialect=dialect,
                clarify=bool(row.get("clarify", False)),
                category=category,
                split=split,
                answer_confirmed=confirmed,
            )
        )
    return questions


def load_question_payload(path: str | Path) -> Any:
    """Load the raw YAML document so a split can be written back in place."""
    source = Path(path)
    try:
        return yaml.safe_load(source.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid question YAML: {exc}") from None


def save_question_payload(path: str | Path, payload: Any) -> None:
    target = Path(path)
    text = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
    _atomic_write(target, text)


def assign_splits(
    rows: list[dict[str, Any]],
    *,
    dev_size: int | None = None,
    holdout_size: int | None = None,
    holdout_ratio: float = DEFAULT_HOLDOUT_RATIO,
    seed: int = DEFAULT_SPLIT_SEED,
) -> list[dict[str, Any]]:
    """Assign a reproducible, category-stratified dev/holdout split in place."""
    total = len(rows)
    if total == 0:
        raise ValueError("question set is empty")
    if holdout_size is None and dev_size is None:
        if not 0 < holdout_ratio < 1:
            raise ValueError("holdout ratio must be between 0 and 1")
        holdout_size = min(total, max(0, round(total * holdout_ratio)))
    elif holdout_size is None:
        holdout_size = total - int(dev_size)
    elif dev_size is None:
        dev_size = total - int(holdout_size)
    else:
        dev_size = int(dev_size)
        holdout_size = int(holdout_size)
    if dev_size is None:
        dev_size = total - holdout_size
    if holdout_size is None:
        holdout_size = total - dev_size
    if dev_size < 0 or holdout_size < 0 or dev_size + holdout_size != total:
        raise ValueError("dev and holdout sizes must add up to the number of questions")

    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        category = str(row.get("category") or DEFAULT_CATEGORY).strip()
        buckets.setdefault(category or DEFAULT_CATEGORY, []).append(row)

    exact: list[tuple[float, str]] = []
    quotas: dict[str, int] = {}
    for category, items in buckets.items():
        value = len(items) * holdout_size / total
        quota = int(value)
        quotas[category] = quota
        exact.append((value - quota, category))
    missing = holdout_size - sum(quotas.values())
    for _, category in sorted(exact, key=lambda item: (-item[0], item[1]))[:missing]:
        quotas[category] += 1

    for category in sorted(buckets):
        items = buckets[category]
        digest = hashlib.sha256(f"{seed}:{category}".encode()).digest()
        rng = random.Random(int.from_bytes(digest[:8], "big"))
        shuffled = list(items)
        rng.shuffle(shuffled)
        for index, row in enumerate(shuffled):
            row["split"] = "holdout" if index < quotas[category] else "dev"
    return rows


def run_split(args: Any) -> int:
    source = Path(args.questions)
    payload = load_question_payload(source)
    rows = _question_rows(payload)
    if not all(isinstance(row, dict) for row in rows):
        raise SystemExit("question set rows must be objects")
    load_questions(source)
    try:
        assign_splits(
            rows,
            dev_size=getattr(args, "dev_size", None),
            holdout_size=getattr(args, "holdout_size", None),
            holdout_ratio=getattr(args, "holdout_ratio", DEFAULT_HOLDOUT_RATIO),
            seed=getattr(args, "seed", DEFAULT_SPLIT_SEED),
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    save_question_payload(source, payload)
    return 0


def _full_name(value: str) -> str:
    return value.strip().strip('`"').lower()


def hit_table(hit: dict[str, Any]) -> str | None:
    ref = str(hit.get("ref") or "")
    if ref.startswith("table:"):
        return _full_name(ref.split(":", 1)[1])
    if hit.get("type") == "table" or (
        hit.get("database") and hit.get("name") and not ref.startswith("field:")
    ):
        database = hit.get("database")
        name = hit.get("name")
        if database and name:
            return _full_name(
                ".".join(
                    str(part) for part in (hit.get("catalog"), database, name) if part
                )
            )
    return None


def table_recall(
    expected: list[str], hits: list[dict[str, Any]], top_k: int = 5
) -> tuple[float, list[str], list[str]]:
    expected_names = [_full_name(item) for item in expected]
    retrieved: list[str] = []
    for hit in hits[:top_k]:
        name = hit_table(hit) if isinstance(hit, dict) else None
        if name and name not in retrieved:
            retrieved.append(name)
    found = [name for name in expected_names if name in retrieved]
    missing = [item for item in expected if _full_name(item) not in retrieved]
    recall = len(found) / len(expected_names) if expected_names else 1.0
    return recall, retrieved, missing


def _table_aliases(tree) -> tuple[set[str], dict[str, str]]:
    tables: set[str] = set()
    aliases: dict[str, str] = {}
    short_names: dict[str, set[str]] = {}
    for table in tree.find_all(exp.Table):
        name = ".".join(part for part in (table.catalog, table.db, table.name) if part)
        if not name:
            continue
        name = _full_name(name)
        tables.add(name)
        aliases[name] = name
        if table.catalog and table.db:
            short = _full_name(f"{table.db}.{table.name}")
            short_names.setdefault(short, set()).add(name)
        alias = table.alias_or_name
        if alias:
            short_names.setdefault(alias.lower(), set()).add(name)
    for short, names in short_names.items():
        if len(names) == 1:
            aliases.setdefault(short, next(iter(names)))
    return tables, aliases


def _columns(tree, aliases: dict[str, str]) -> set[tuple[str | None, str]]:
    found: set[tuple[str | None, str]] = set()
    for column in tree.find_all(exp.Column):
        name = column.name.lower()
        if not name:
            continue
        owner = (
            ".".join(
                part.lower()
                for part in (column.catalog, column.db, column.table)
                if part
            )
            or None
        )
        found.add((aliases.get(owner, owner) if owner else None, name))
    return found


def extract_tables_and_fields(
    sql: str, dialect: str = "hive"
) -> tuple[list[str], list[str]]:
    """Extract referenced tables and columns (or table.*) from a SQL query via sqlglot."""
    dialect_name = dialect.lower() if dialect else "hive"
    if dialect_name not in DIALECTS:
        dialect_name = "hive"
    try:
        tree = sqlglot.parse_one(sql, read=dialect_name)
    except (sqlglot.errors.SqlglotError, ValueError) as exc:
        raise ValueError(f"Invalid reference_sql: {exc}") from None
    if tree is None:
        raise ValueError("reference_sql cannot be empty")
    cte_names = {
        cte.alias_or_name.lower()
        for cte in tree.find_all(exp.CTE)
        if getattr(cte, "alias_or_name", None)
    }
    _, aliases = _table_aliases(tree)
    ordered_tables: list[str] = []
    for table in tree.find_all(exp.Table):
        if not table.name:
            continue
        full = ".".join(
            part for part in (table.catalog, table.db, table.name) if part
        ).lower()
        if full in cte_names and not table.db:
            continue
        if full not in ordered_tables:
            ordered_tables.append(full)
    # Remove CTE aliases from alias map so fields qualify cleanly against real tables.
    real_aliases = {k: v for k, v in aliases.items() if v not in cte_names}
    ordered_fields: list[str] = []
    for owner, name in sorted(
        _columns(tree, real_aliases), key=lambda item: (item[0] or "", item[1])
    ):
        if owner in cte_names:
            continue
        resolved_owner = owner or (
            ordered_tables[0] if len(ordered_tables) == 1 else None
        )
        qualified = f"{resolved_owner}.{name}" if resolved_owner else name
        if qualified not in ordered_fields:
            ordered_fields.append(qualified)
    if not ordered_fields and ordered_tables:
        ordered_fields = [f"{table}.*" for table in ordered_tables]
    return ordered_tables, ordered_fields


def _filter_requirements(tree) -> list[tuple]:
    _, aliases = _table_aliases(tree)
    clauses = list(tree.find_all(exp.Where)) + list(tree.find_all(exp.Having))
    clauses += [
        join.args["on"] for join in tree.find_all(exp.Join) if join.args.get("on")
    ]
    requirements = []
    for clause in clauses:
        for node in clause.find_all(*_FILTER_TYPES):
            columns = []
            for col in node.find_all(exp.Column):
                owner = ".".join(
                    part.lower() for part in (col.catalog, col.db, col.table) if part
                )
                columns.append(
                    (aliases.get(owner, owner) if owner else None, col.name.lower())
                )
            if not columns:
                continue
            normalized = node.copy().transform(
                lambda item: (
                    exp.column(item.name.lower())
                    if isinstance(item, exp.Column)
                    else item
                )
            )
            for item in normalized.walk():
                item.comments = None
            parent = node.parent
            negated = False
            while parent is not None:
                if isinstance(parent, exp.Not):
                    negated = not negated
                if parent is clause:
                    break
                parent = parent.parent
            requirements.append((normalized.sql().casefold(), negated, tuple(columns)))
    return requirements


def _filter_matches(required, actual):
    expression, negated, columns = required
    other_expression, other_negated, other_columns = actual
    return (
        expression == other_expression
        and negated == other_negated
        and len(columns) == len(other_columns)
        and all(
            name == other_name
            and (not owner or not other_owner or owner == other_owner)
            for (owner, name), (other_owner, other_name) in zip(
                columns, other_columns, strict=True
            )
        )
    )


def sql_satisfies_caliber(question: Question, sql: str) -> bool:
    try:
        reference = sqlglot.parse_one(question.reference_sql, read=question.dialect)
        tree = sqlglot.parse_one(sql, read=question.dialect)
    except (sqlglot.errors.SqlglotError, ValueError):
        return False
    if tree is None or reference is None:
        return False
    filters = _filter_requirements(reference)
    tables, aliases = _table_aliases(tree)
    columns = _columns(tree, aliases)
    column_names = {name for _, name in columns}

    for expected in question.expected_tables:
        if _full_name(expected) not in tables:
            return False
    for expected in question.expected_fields:
        text = expected.strip().strip('`"')
        if "." in text:
            table, name = text.rsplit(".", 1)
            table = _full_name(table)
            name = name.lower()
            if table not in tables:
                return False
            if name == "*":
                continue
            if not any(
                field_name == name and (owner is None or owner == table)
                for owner, field_name in columns
            ):
                return False
        elif text.lower() not in column_names:
            return False

    actual_filters = _filter_requirements(tree)
    for requirement in filters:
        if not any(_filter_matches(requirement, actual) for actual in actual_filters):
            return False
    return True


def caliber_hit(
    question: Question, sqls: list[str] | None, answer_text: str = ""
) -> bool:
    if question.clarify and any(
        marker in (answer_text or "") for marker in CLARIFY_MARKERS
    ):
        return True
    return any(sql_satisfies_caliber(question, sql) for sql in (sqls or []) if sql)


def _validation_entry(result: Any, *, label: str) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {
            "status": "error",
            "valid": False,
            "error": f"invalid {label} result: {type(result).__name__}",
        }
    status = str(result.get("status") or "unknown")
    entry = {"status": status, "valid": status == "pass"}
    error = result.get("error")
    if error:
        entry["error"] = str(error)
    return entry


def score_question(
    question: Question,
    *,
    hits: list[dict[str, Any]] | None,
    validation: dict[str, Any] | None,
    answer_sqls: list[str] | None = None,
    answer_text: str = "",
    mode: Literal["retrieval", "agent"] = "retrieval",
    top_k: int = 5,
    retrieval_error: str | None = None,
    answer_error: str | None = None,
) -> dict[str, Any]:
    hits = hits or []
    recall, retrieved, missing = table_recall(question.expected_tables, hits, top_k)
    validation_entry = _validation_entry(validation, label="validate_sql")
    if validation is None and not answer_error and not retrieval_error:
        validation_entry = {
            "status": "missing",
            "valid": False,
            "error": "validate_sql was not run",
        }
    sqls = answer_sqls if answer_sqls is not None else [question.reference_sql]
    hit = caliber_hit(question, sqls, answer_text)
    reasons: list[str] = []
    categories: list[str] = []
    if retrieval_error:
        reasons.append(f"retrieval error: {retrieval_error}")
        categories.append("检索失败")
    if recall < 1.0:
        reasons.append(
            f"table recall@{top_k} {recall:.2f} < 1.00: missing {', '.join(missing)}"
        )
        categories.append("检索没召回")
    if answer_error:
        reasons.append(f"agent error: {answer_error}")
        categories.append("agent 失败")
    elif not validation_entry.get("valid"):
        if mode == "agent" and not sqls:
            reasons.append("validate_sql missing: agent produced no SQL")
            categories.append("agent 未给出 SQL")
        else:
            reasons.append(f"validate_sql status={validation_entry['status']}")
            categories.append("题目本身有问题（参考 SQL 未通过校验）")
    if mode == "agent" and not hit:
        reasons.append(
            "caliber miss: expected tables/fields/filters are not all present"
        )
        categories.append("口径未命中")
    return {
        "id": question.id,
        "question": question.question,
        "expected_tables": question.expected_tables,
        "expected_fields": question.expected_fields,
        "caliber": question.caliber,
        "reference_sql": question.reference_sql,
        "dialect": question.dialect,
        "clarify": question.clarify,
        "retrieved_tables": retrieved,
        "missing_tables": missing,
        "table_recall_at_5": recall,
        "validate_sql": validation_entry,
        "answer_sql": sqls if mode == "agent" else [],
        "answer_text": answer_text if mode == "agent" else "",
        "caliber_hit": hit,
        "failure_reasons": reasons,
        "failure_categories": categories,
        "notes": question.notes,
    }


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _source_name(source: str | Path | None) -> str | None:
    return Path(source).name if source else None


def run_evaluation(
    questions: list[Question],
    *,
    retrieve: Callable[[str], list[dict[str, Any]]],
    validate: Callable[[str, str], dict[str, Any]],
    top_k: int = 5,
    mode: Literal["retrieval", "agent"] = "retrieval",
    answers: Callable[[Question], list[str]] | None = None,
    answer_texts: Callable[[Question], str] | None = None,
    answer_errors: Callable[[Question], str | None] | None = None,
    source: str | Path | None = None,
    include_holdout_details: bool = False,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    for question in questions:
        started = time.monotonic()
        hits: list[dict[str, Any]] = []
        validation: dict[str, Any] | None = None
        retrieval_error = None
        try:
            hits = retrieve(question.question) or []
        except Exception as exc:  # noqa: BLE001 - evaluation reports, it does not crash
            retrieval_error = f"{type(exc).__name__}: {exc}"
        answer_sqls: list[str] | None = None
        answer_text = ""
        answer_error = None
        if mode == "agent":
            try:
                answer_sqls = (answers(question) if answers else []) or []
            except Exception as exc:  # noqa: BLE001
                answer_sqls = []
                answer_error = f"{type(exc).__name__}: {exc}"
            answer_text = answer_texts(question) if answer_texts else ""
            if answer_errors:
                answer_error = answer_errors(question) or answer_error
        target_sql = (
            question.reference_sql
            if mode == "retrieval"
            else (answer_sqls[0] if answer_sqls else None)
        )
        if target_sql and not answer_error:
            try:
                validation = validate(target_sql, question.dialect)
            except Exception as exc:  # noqa: BLE001
                validation = {
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                }
        result = score_question(
            question,
            hits=hits,
            validation=validation,
            answer_sqls=answer_sqls,
            answer_text=answer_text,
            mode=mode,
            top_k=top_k,
            retrieval_error=retrieval_error,
            answer_error=answer_error,
        )
        result["duration_ms"] = round((time.monotonic() - started) * 1000)
        results.append(result)

    recalls = [row["table_recall_at_5"] for row in results]
    validations = [1.0 if row["validate_sql"].get("valid") else 0.0 for row in results]
    caliber = [1.0 if row["caliber_hit"] else 0.0 for row in results]
    metrics: dict[str, Any] = {
        "questions": len(results),
        "table_recall_at_5": _mean(recalls),
        "table_hit_rate_at_5": _mean(
            [1.0 if value == 1.0 else 0.0 for value in recalls]
        ),
        "validate_sql_pass_rate": _mean(validations),
        "caliber_hit_rate": _mean(caliber) if mode == "agent" else None,
        "reference_sql_caliber_hit_rate": _mean(caliber)
        if mode == "retrieval"
        else None,
        "retrieval_errors": sum(
            1 for row in results if "检索失败" in row["failure_categories"]
        ),
        "agent_errors": sum(
            1 for row in results if "agent 失败" in row["failure_categories"]
        ),
        "below_threshold": _mean(recalls) < 0.8,
    }
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "mode": mode,
        "source": _source_name(source),
        "top_k": top_k,
        "scoring": {
            "table_recall_at_5": (
                "Mean over questions of |expected tables intersected with the first "
                f"{top_k} table hits| / |expected tables|; duplicate hits count once."
            ),
            "validate_sql_pass_rate": (
                "Fraction of questions whose checked SQL returns validate_sql status=pass. "
                "Retrieval mode checks reference_sql; agent mode checks the agent answer SQL."
            ),
            "caliber_hit_rate": (
                "Agent mode only. A hit requires the answer SQL to reference every expected "
                "table and field and every column/literal filter present in reference_sql. "
                "Questions marked clarify can instead hit by asking for clarification."
                if mode == "agent"
                else None
            ),
            "reference_sql_caliber_hit_rate": (
                "Retrieval mode self-check: the same caliber rule applied to reference_sql. "
                "It is reported separately and is not used as the agent caliber metric."
                if mode == "retrieval"
                else None
            ),
        },
        "metrics": metrics,
        "results": [
            row
            for question, row in zip(questions, results, strict=True)
            if include_holdout_details or question.split != "holdout"
        ],
    }


def _fmt_rate(value: float | None) -> str:
    return "N/A" if value is None else f"{value:.2%}"


def _status(value: bool) -> str:
    return "通过" if value else "失败"


def render_markdown(report: dict[str, Any]) -> str:
    metrics = report["metrics"]
    lines = [
        "# 评测报告",
        "",
        f"- 生成时间：{report.get('generated_at', '')}",
        f"- 模式：{report.get('mode')}",
        f"- 题集：{report.get('source') or ''}",
        f"- 前 N 条：{report.get('top_k')}",
        "",
        "## 总体指标",
        "",
        "| 指标 | 值 |",
        "| --- | --- |",
        f"| 题数 | {metrics['questions']} |",
        f"| 表召回率@5 | {_fmt_rate(metrics['table_recall_at_5'])} |",
        f"| 表全命中题占比@5 | {_fmt_rate(metrics['table_hit_rate_at_5'])} |",
        f"| validate_sql 通过率 | {_fmt_rate(metrics['validate_sql_pass_rate'])} |",
        f"| 口径命中率 | {_fmt_rate(metrics.get('caliber_hit_rate'))} |",
    ]
    if metrics.get("reference_sql_caliber_hit_rate") is not None:
        lines.append(
            f"| 参考 SQL 口径自检率 | {_fmt_rate(metrics['reference_sql_caliber_hit_rate'])} |"
        )
    lines += [
        f"| 检索错误题数 | {metrics.get('retrieval_errors', 0)} |",
        f"| Agent 错误题数 | {metrics.get('agent_errors', 0)} |",
        "",
        "## 判定方法",
        "",
    ]
    for key, description in report["scoring"].items():
        if description:
            lines.append(f"- `{key}`：{description}")
    lines += [
        "",
        "## 逐题结果",
        "",
        "| 题号 | 表召回率@5 | validate_sql | 口径命中 | 失败原因 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in report["results"]:
        reasons = "；".join(row["failure_reasons"]) or "—"
        lines.append(
            f"| {row['id']} | {row['table_recall_at_5']:.2f} | "
            f"{_status(row['validate_sql'].get('valid', False))} | "
            f"{'—' if report['mode'] != 'agent' else _status(row['caliber_hit'])} | "
            f"{reasons} |"
        )
    lines += [
        "",
        "## 失败原因",
        "",
    ]
    failed = [row for row in report["results"] if row["failure_reasons"]]
    if not failed:
        lines.append("无。")
    else:
        for row in failed:
            lines.append(f"### {row['id']}：{row['question']}")
            lines.append("")
            lines.append(f"- 期望表：{', '.join(row['expected_tables'])}")
            lines.append(f"- 实际召回：{', '.join(row['retrieved_tables']) or '无'}")
            lines.append(f"- 期望字段：{', '.join(row['expected_fields'])}")
            lines.append(f"- 口径：{row['caliber']}")
            if row["notes"]:
                lines.append(f"- 出处：{row['notes']}")
            for reason in row["failure_reasons"]:
                lines.append(f"- {reason}")
            categories = row.get("failure_categories") or []
            if categories:
                lines.append(f"- 归类：{'；'.join(categories)}")
            lines.append("")
    if metrics.get("below_threshold"):
        lines += [
            "## 表召回率未达标",
            "",
            "表召回率@5 低于 80%，以下逐题列出原因，未修改题目或检索逻辑：",
            "",
        ]
        for row in report["results"]:
            if row["table_recall_at_5"] >= 1.0:
                continue
            lines.append(
                f"- {row['id']}：{'；'.join(row['failure_reasons']) or '未知'}"
            )
    if campaign := report.get("campaign"):
        lines += [
            "",
            "## 冻结评测",
            "",
            f"- 项目：{campaign['project_id']}",
            f"- 提案：**{', '.join(campaign['proposal_ids'])}**",
            f"- Generation：`{campaign['generation']}`",
            f"- Build：{campaign['build_id']}",
            (
                f"- 总体指标和逐题结果取第 {campaign['displayed_trial']} 遍"
                f"（共 {campaign['trials']} 遍）。"
            ),
        ]
    if paired := report.get("paired"):
        lines.extend(["", "## 配对比较", "", f"**{report['attribution']}**", ""])
        if report["other_build_ids"]:
            lines.append(f"时间窗内其他构建：{report['other_build_ids']}")
        for metric, result in paired.items():
            count = result["comparable"]
            label = "（低样本参考）" if count < 5 else ""
            if count:
                lines.append(
                    f"- {metric}{label}：{count} 题，"
                    f"{result['before_mean']:.2%} → {result['after_mean']:.2%}，"
                    f"改善 {result['improved']}，退步 {result['regressed']}，"
                    f"持平 {result['unchanged']}，波动 {result['unstable']}"
                )
            else:
                lines.append(f"- {metric}{label}：{result.get('status', '无可比较题')}")
        if report["regressions"]:
            lines.extend(["", "### 退步题目", ""])
            for question, metrics in report["regressions"].items():
                lines.append(f"- {question}：{', '.join(metrics)}")
    return "\n".join(lines).rstrip() + "\n"


def _report_paths(prefix: str | Path) -> tuple[Path, Path]:
    path = Path(prefix)
    if path.suffix == ".md":
        return path, path.with_suffix(".json")
    if path.suffix == ".json":
        return path.with_suffix(".md"), path
    return Path(str(path) + ".md"), Path(str(path) + ".json")


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def write_reports(report: dict[str, Any], prefix: str | Path) -> tuple[Path, Path]:
    markdown, payload = _report_paths(prefix)
    _atomic_write(
        payload, json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )
    _atomic_write(markdown, render_markdown(report))
    return markdown, payload


async def collect_agent_answers(
    questions: list[Question],
    *,
    agent: str,
    model: str,
    provider: ProviderConfig,
    mcp_url: str,
    mcp_token: str,
    workspace: str | Path,
    timeout: float = 600.0,
    mcp_eval_token: str | None = None,
    project_type: str = "warehouse",
) -> tuple[
    dict[str, list[str]], dict[str, str], dict[str, str | None], dict[str, bool]
]:
    from .agent_runner import get_runner

    runner = get_runner(agent)
    if runner is None:
        raise ValueError(f"unknown agent: {agent}")
    if not runner.available():
        raise RuntimeError(f"agent runtime is not installed: {agent}")
    root = Path(workspace)
    root.mkdir(parents=True, exist_ok=True)
    answers: dict[str, list[str]] = {}
    texts: dict[str, str] = {}
    errors: dict[str, str | None] = {}
    clarifications: dict[str, bool] = {}
    for question in questions:
        conversation_id = "eval-" + uuid.uuid4().hex
        request = AgentTurnRequest(
            conversation_id=conversation_id,
            prompt=question.question,
            session_id=conversation_id,
            workspace=root / conversation_id,
            provider=provider,
            model=model,
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            mcp_eval_token=mcp_eval_token,
            project_type=project_type,
        )
        sql: list[str] = []
        text_parts: list[str] = []
        final_text = ""
        error: str | None = None
        clarified = False
        try:
            async with asyncio.timeout(timeout):
                async for event in runner.run(request):
                    if event.type == TEXT_DELTA:
                        text_parts.append(str(event.data.get("text") or ""))
                    elif event.type == DONE:
                        final_text = str(event.data.get("text") or "")
                        for item in event.data.get("sql") or []:
                            if isinstance(item, dict) and item.get("sql"):
                                sql.append(str(item["sql"]))
                    elif event.type == CLARIFICATION:
                        clarified = True
                    elif event.type == ERROR:
                        error = str(event.data.get("message") or "agent error")
        except TimeoutError:
            error = f"agent timed out after {timeout:.0f}s"
        except Exception as exc:  # noqa: BLE001 - one answer must not stop the set
            error = f"{type(exc).__name__}: {exc}"
        answers[question.id] = sql
        texts[question.id] = final_text or "".join(text_parts)
        errors[question.id] = error
        clarifications[question.id] = clarified
    return answers, texts, errors, clarifications


def default_mcp_url() -> str:
    value = os.environ.get("DATAAGENT_EVAL_MCP_URL") or os.environ.get(
        "DATAAGENT_PUBLIC_URL"
    )
    if value:
        return value.rstrip("/") + (
            "" if value.rstrip("/").endswith("/mcp") else "/mcp/"
        )
    return "http://127.0.0.1:8000/mcp/"


def default_provider_url() -> str:
    return (
        os.environ.get("DATAAGENT_EVAL_PROVIDER_URL")
        or os.environ.get("TEST_PI_BASE_URL")
        or "http://127.0.0.1:3425"
    )


def provider_from_environment(model: str) -> ProviderConfig:
    return ProviderConfig(
        id="eval",
        name="eval",
        type=os.environ.get("DATAAGENT_EVAL_PROVIDER_TYPE", "anthropic-messages"),
        base_url=default_provider_url(),
        models=[model],
        api_key=os.environ.get("DATAAGENT_EVAL_PROVIDER_API_KEY"),
    )


def _mcp_url_with_project(mcp_url: str, project: str | None) -> str:
    """Attach the target project to an MCP URL."""
    if project is None:
        return mcp_url
    parts = urlsplit(mcp_url)
    query = [(key, value) for key, value in parse_qsl(parts.query) if key != "project"]
    query.append(("project", project))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )


@contextmanager
def generation_eval_token(mcp_url: str, project_id: str, generation: str):
    """Mint and revoke the server marker consumed by generation-pinned MCP."""
    from .eval_freeze import FreezeError

    admin_token = os.environ.get("DATAAGENT_EVAL_ADMIN_TOKEN")
    if not admin_token:
        raise FreezeError(
            "DATAAGENT_EVAL_ADMIN_TOKEN is required for generation-pinned agent eval"
        )
    parts = urlsplit(mcp_url)
    path = parts.path.rstrip("/")
    if not path.endswith("/mcp"):
        raise FreezeError("generation-pinned eval requires an MCP URL ending in /mcp")
    base_url = urlunsplit((parts.scheme, parts.netloc, path[:-4] + "/", "", ""))
    with httpx.Client(
        base_url=base_url, headers={"Authorization": f"Bearer {admin_token}"}
    ) as client:
        try:
            response = client.post(
                "api/v1/eval-tokens",
                json={"project_id": project_id, "generation": generation},
            )
            response.raise_for_status()
            marker = response.json()["token"]
        except (httpx.HTTPError, KeyError, ValueError):
            raise FreezeError("无法签发代绑定评测标记") from None
        failure = None
        try:
            yield marker
        except BaseException as exc:
            failure = exc
            raise
        finally:
            try:
                response = client.post(
                    "api/v1/eval-tokens/revoke", json={"token": marker}
                )
                response.raise_for_status()
            except (httpx.HTTPError, ValueError):
                logging.getLogger(__name__).warning("无法撤销代绑定评测标记")
                if failure is None:
                    raise FreezeError("无法撤销代绑定评测标记") from None


@contextmanager
def remote_eval_credential(
    mcp_url: str,
    project_id: str,
    *,
    generation: str | None = None,
    allowed_tools: Sequence[str] | None = None,
    ttl_seconds: int = 3600,
):
    """Mint and revoke a scoped evaluation credential via the server REST API."""
    from .eval_freeze import FreezeError

    admin_token = os.environ.get("DATAAGENT_EVAL_ADMIN_TOKEN")
    if not admin_token:
        raise FreezeError(
            "DATAAGENT_EVAL_ADMIN_TOKEN is required to issue a remote eval credential"
        )
    parts = urlsplit(mcp_url)
    path = parts.path.rstrip("/")
    if not path.endswith("/mcp"):
        raise FreezeError("remote eval credential requires an MCP URL ending in /mcp")
    base_url = urlunsplit((parts.scheme, parts.netloc, path[:-4] + "/", "", ""))
    payload: dict[str, Any] = {
        "project_id": project_id,
        "ttl_seconds": ttl_seconds,
    }
    if generation is not None:
        payload["generation"] = generation
    if allowed_tools is not None:
        payload["allowed_tools"] = list(allowed_tools)
    with httpx.Client(
        base_url=base_url, headers={"Authorization": f"Bearer {admin_token}"}
    ) as client:
        try:
            response = client.post("api/v1/eval-tokens", json=payload)
            response.raise_for_status()
            token = response.json()["token"]
        except (httpx.HTTPError, KeyError, ValueError):
            raise FreezeError("无法签发专用评测凭据") from None
        failure = None
        try:
            yield token
        except BaseException as exc:
            failure = exc
            raise
        finally:
            try:
                response = client.post(
                    "api/v1/eval-tokens/revoke", json={"token": token}
                )
                response.raise_for_status()
            except (httpx.HTTPError, ValueError):
                logging.getLogger(__name__).warning("无法撤销专用评测凭据")
                if failure is None:
                    raise FreezeError("无法撤销专用评测凭据") from None


def issue_eval_credential(
    project_id: str | None = None,
    *,
    generation: str | None = None,
    allowed_tools: Sequence[str] | None = None,
    ttl_seconds: int = 3600,
) -> tuple[str, str]:
    """Issue a TTL-limited, project- and tool-bound evaluation MCP credential.

    Never writes to ``users``, ``tokens``, or ``project_members``; the issued
    credential is stored exclusively in ``eval_credentials`` and is rejected
    with 401 on workbench and ordinary REST login endpoints.
    """
    from . import project_context
    from .mcp_context import issue_eval_credential as _issue_eval_credential
    from .project_context import DEFAULT_PROJECT_ID

    target_project = project_id or DEFAULT_PROJECT_ID
    if generation is not None and not project_context.generation_is_built(
        target_project, generation
    ):
        raise ValueError(f"generation not found: {generation}")
    plaintext, binding = _issue_eval_credential(
        target_project,
        generation=generation,
        allowed_tools=allowed_tools,
        ttl_seconds=ttl_seconds,
        created_by="cli-eval",
        require_project_exists=True,
    )
    return plaintext, binding.id


def revoke_eval_credential(credential_id_or_token: str) -> None:
    """Revoke a dedicated evaluation credential by its id or plaintext secret."""
    from .mcp_context import unregister_eval_token

    unregister_eval_token(credential_id_or_token)


def cleanup_workspace(path: str | Path) -> None:
    import shutil

    with suppress(FileNotFoundError):
        shutil.rmtree(path)
