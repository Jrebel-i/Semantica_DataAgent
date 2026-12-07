"""Evaluate agent SQL through the application's query interfaces."""

import json
import os
import time
from collections import Counter
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
import sqlglot
import yaml
from sqlglot import exp

from .eval import (
    DEFAULT_CATEGORY,
    FAILURE_CATEGORIES,
    _atomic_write,
    _columns,
    _report_paths,
    _table_aliases,
    compare_results,
    load_questions,
)
from .mcp_context import EVAL_MODE_HEADER

DETAIL_LIMIT = 200
CLARIFY_MESSAGE = "请按以下口径回答并给出 SQL：{caliber}"
DEFAULT_EXPECTED_CATEGORIES = (
    "维度值筛选",
    "时间语义",
    "口径歧义",
    "合法空结果",
    "多表 Join",
)


def where_columns(sql, dialect="hive"):
    """Column names used by WHERE filters; None when the SQL cannot be parsed."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except (sqlglot.errors.SqlglotError, ValueError):
        return None
    if tree is None:
        return None
    return {
        column.name.lower()
        for where in tree.find_all(exp.Where)
        for column in where.find_all(exp.Column)
        if column.name
    }


def missing_condition_columns(reference_sql, agent_sql, dialect="hive"):
    """Reference WHERE columns the agent SQL does not mention.

    This is a diagnostic only. It deliberately does not compare values or
    change result consistency.
    """
    if not agent_sql:
        return None
    reference = where_columns(reference_sql, dialect)
    agent = where_columns(agent_sql, dialect)
    if reference is None or agent is None:
        return None
    return sorted(reference - agent)


def compare_sql_results(
    agent,
    reference,
    reference_sql,
    agent_sql,
    dialect="hive",
    *,
    compare_column_names=False,
):
    """Compare results with reference ordering and evidence for empty results."""
    try:
        ref_tree = sqlglot.parse_one(reference_sql, read=dialect)
        agent_tree = sqlglot.parse_one(agent_sql, read=dialect)
    except (sqlglot.errors.SqlglotError, ValueError, TypeError):
        return "uncomparable"
    if ref_tree is None or agent_tree is None:
        return "uncomparable"
    if not agent["rows"] and not reference["rows"]:
        if agent.get("truncated") or reference.get("truncated"):
            return "uncomparable"
        if len(agent["columns"]) != len(reference["columns"]):
            return "different"
        if not compare_column_names and agent["columns"] != reference["columns"]:
            return "uncomparable"

        def filter_columns(tree):
            clauses = list(tree.find_all(exp.Where))
            clauses += [
                join.args["on"]
                for join in tree.find_all(exp.Join)
                if join.args.get("on")
            ]
            _, aliases = _table_aliases(tree)
            return set().union(*(_columns(clause, aliases) for clause in clauses))

        return (
            "equal"
            if filter_columns(ref_tree) == filter_columns(agent_tree)
            else "uncomparable"
        )
    return compare_results(
        agent,
        reference,
        ordered=bool(ref_tree.args.get("order")),
        compare_column_names=compare_column_names,
    )


def _failure(status):
    if status in (401, 403):
        return "鉴权失败"
    if status in (408, 504):
        return "超时"
    if status in (400, 422):
        return "校验被拒"
    return "DTB 或服务错误"


def _detail(response):
    try:
        payload = response.json()
    except (ValueError, TypeError):
        return None
    value = payload.get("detail") if isinstance(payload, dict) else None
    if value is None:
        return None
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text[:DETAIL_LIMIT]


def _check_evaluation_revision(client, response):
    if EVAL_MODE_HEADER not in client.headers:
        return
    if response.status_code in (401, 403):
        response.raise_for_status()
    if response.status_code != 409:
        return
    try:
        payload = response.json()
    except ValueError:
        return
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, dict) and detail.get("code") in (
        "evaluation_generation_changed",
        "project_revision_changed",
    ):
        response.raise_for_status()


def _is_collect_only(entry):
    """True for an answer_confirmed=false question collected without a reference."""
    return bool(entry.get("collect_only"))


def _observed_failure_summary(entries):
    """Human observations for collect-only questions; never a verified verdict."""
    counts = Counter(
        entry["observed_failure_category"]
        for entry in entries
        if _is_collect_only(entry) and entry.get("observed_failure_category")
    )
    return dict(sorted(counts.items()))


def _volatility_state(entry):
    """Return (state, reason) from repeated comparison evidence.

    Stability needs comparable evidence. A proven disagreement is volatile even
    when other runs are uncomparable; a single comparable value cannot establish
    stability while comparable evidence is missing from the other runs.
    """
    runs = entry.get("runs")
    if isinstance(runs, list) and runs:
        comparisons = [
            run.get("comparison") if isinstance(run, dict) else None for run in runs
        ]
    else:
        counts = entry.get("comparison_counts")
        if isinstance(counts, dict) and counts:
            comparisons = [
                key
                for key, value in counts.items()
                for _ in range(value if isinstance(value, int) and value > 0 else 0)
            ]
        else:
            comparisons = None
    if comparisons is not None:
        comparable = [item for item in comparisons if item in ("equal", "different")]
        if not comparable:
            return "unknown", "no_comparable_runs"
        if len(set(comparable)) > 1:
            return "volatile", "comparable_runs_disagree"
        if len(comparable) == len(comparisons):
            return "stable", "comparable_runs_agree"
        return "unknown", "incomplete_comparisons"
    if (
        entry.get("result") == "uncomparable"
        or entry.get("comparison") == "uncomparable"
    ):
        return "unknown", "no_comparable_runs"
    state = entry.get("volatility")
    if state == "volatile":
        return state, "legacy_volatile"
    if state == "stable":
        return state, "legacy_stable"
    if state == "unknown":
        return state, "legacy_unknown"
    volatile = entry.get("volatile")
    if volatile is None:
        return "unknown", "no_comparison_evidence"
    if volatile:
        return "volatile", "legacy_volatile"
    return "stable", "legacy_stable"


def _apply_volatility(entry):
    """Store tri-state volatility while retaining comparison evidence in runs."""
    state, reason = _volatility_state(entry)
    entry["volatility"] = state
    entry["volatile"] = None if state == "unknown" else state == "volatile"
    entry["volatility_reason"] = reason


def _normalize_attribution(entry):
    """Keep verified and collect-only human observations in separate fields."""
    if _is_collect_only(entry):
        previous = entry.get("failure_category")
        if previous and not entry.get("observed_failure_category"):
            entry["observed_failure_category"] = previous
        entry["failure_category"] = None
        entry["observed_failure_category"] = (
            entry.get("observed_failure_category") or None
        )
        entry["observed_failure_evidence"] = (
            entry.get("observed_failure_evidence") or None
        )
    else:
        entry["observed_failure_category"] = None
        entry["observed_failure_evidence"] = None


def _volatility_label(entry):
    state = entry.get("volatility")
    if state == "volatile":
        return "是"
    if state == "stable":
        return "否"
    if state == "unknown":
        if entry.get("volatility_reason") == "no_comparable_runs":
            return "未知（无可比较结果）"
        return "未知（比较结果不完整）"
    return "未知（缺少比较证据）"


def _sql(value):
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, dict):
        return _sql(value.get("sql"))
    if isinstance(value, list):
        for item in value:
            found = _sql(item)
            if found:
                return found
    return None


def _cell(value):
    return str(value or "").replace("|", "\\|").replace("\n", " ")


def _ask(client, payload, project=None):
    result = {
        "sql": None,
        "sql_source": None,
        "final_query": False,
        "stream_error": False,
        "conversation_id": None,
        "clarification": False,
        "via_plan": False,
        "tool_calls": [],
        "citations": [],
        "answer_text": None,
    }
    done_sql = None
    planned_sql = None
    planned_after_clarification = None
    last_clarification_index = -1
    event_index = 0
    if project is not None:
        payload = {**payload, "project": project}
    try:
        with client.stream(
            "POST", "/api/v1/conversations/ask", json=payload
        ) as response:
            if not response.is_success:
                if EVAL_MODE_HEADER in client.headers:
                    response.raise_for_status()
                result["stream_error"] = True
                return result
            event = None
            for line in response.iter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    try:
                        data = json.loads(line[5:].strip())
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(data, dict):
                        continue
                    event_index += 1
                    if event == "conversation":
                        conversation_id = data.get("conversation_id")
                        if isinstance(conversation_id, str):
                            result["conversation_id"] = conversation_id
                    elif event == "clarification":
                        result["clarification"] = True
                        last_clarification_index = event_index
                        planned_after_clarification = None
                    elif event == "tool_start":
                        name = data.get("name")
                        if isinstance(name, str) and name:
                            item = {"name": name}
                            if data.get("summary"):
                                item["summary"] = data["summary"]
                            result["tool_calls"].append(item)
                    elif event == "query_plan":
                        planned = _sql(data.get("sql"))
                        if planned:
                            planned_sql = planned
                            result["via_plan"] = True
                            if event_index > last_clarification_index:
                                planned_after_clarification = planned
                    elif event == "done":
                        result["citations"] = (
                            [
                                citation
                                for citation in (data.get("citations") or [])
                                if isinstance(citation, dict)
                                and isinstance(citation.get("ref"), str)
                                and isinstance(citation.get("type"), str)
                            ]
                            if isinstance(data.get("citations"), list)
                            else []
                        )
                        if isinstance(data.get("text"), str):
                            result["answer_text"] = data["text"]
                        answered = _sql(data.get("sql"))
                        if answered:
                            done_sql = answered
                    elif event == "error":
                        result["stream_error"] = True
    except httpx.HTTPStatusError:
        raise
    except (httpx.HTTPError, ValueError, TypeError):
        result["stream_error"] = True
        return result
    if result["stream_error"]:
        return result
    if result["clarification"]:
        if planned_after_clarification:
            result["sql"] = planned_after_clarification
            result["sql_source"] = "query_plan"
        result["final_query"] = result["sql"] is not None
        return result
    if done_sql:
        result["sql"] = done_sql
        result["sql_source"] = "done"
    elif planned_sql:
        result["sql"] = planned_sql
        result["sql_source"] = "query_plan"
    result["final_query"] = result["sql"] is not None
    return result


def _execute(client, sql, project=None):
    started = time.monotonic()

    def failure(reason, detail=None):
        return {
            "status": "failed",
            "reason": reason,
            "detail": detail,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        }

    try:
        plan = client.post(
            "/api/v1/queries/plan",
            json={"sql": sql},
            params={"project": project} if project is not None else None,
        )
        if not plan.is_success:
            _check_evaluation_revision(client, plan)
            return failure(_failure(plan.status_code), _detail(plan))
        data = plan.json()
        response = client.post(f"/api/v1/queries/{data['id']}/execute", json={})
        if not response.is_success:
            _check_evaluation_revision(client, response)
            return failure(_failure(response.status_code), _detail(response))
        result = response.json()
        rows = result["rows"]
        return {
            "status": "succeeded",
            "detail": None,
            "row_count": result["row_count"],
            "column_count": len(result["columns"]),
            "elapsed_ms": round((time.monotonic() - started) * 1000),
            "result": {
                "columns": result["columns"],
                "rows": rows,
                "truncated": result["row_count"] > len(rows)
                or result["row_count"] >= data["execution_limit"],
            },
        }
    except httpx.HTTPStatusError:
        raise
    except httpx.TimeoutException:
        return failure("超时")
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return failure("DTB 或服务错误")


def _answer(client, question, args, *, collect_only=False):
    first = _ask(
        client,
        {
            "question": question.question,
            "agent": args.agent,
            "provider_id": args.provider_id,
            "model": args.model,
        },
        project=getattr(args, "project", None),
    )
    tool_calls = list(first["tool_calls"])
    citations = first["citations"]
    clarification_received = bool(first["clarification"])
    if first["sql"]:
        return {
            "sql": first["sql"],
            "sql_source": first["sql_source"],
            "final_query": first["final_query"],
            "clarified": clarification_received,
            "clarification_received": clarification_received,
            "clarification_followed_up": False,
            "via_plan": first["via_plan"],
            "conversation_id": first["conversation_id"],
            "tool_calls": tool_calls,
            "citations": citations,
            "answer_text": first["answer_text"],
        }
    conversation_id = first["conversation_id"]
    if not clarification_received or not conversation_id:
        return {
            "sql": None,
            "sql_source": None,
            "final_query": False,
            "clarified": clarification_received,
            "clarification_received": clarification_received,
            "clarification_followed_up": False,
            "via_plan": first["via_plan"],
            "conversation_id": conversation_id,
            "tool_calls": tool_calls,
            "citations": citations,
            "answer_text": first["answer_text"],
        }
    if collect_only:
        return {
            "sql": None,
            "sql_source": None,
            "final_query": False,
            "clarified": True,
            "clarification_received": True,
            "clarification_followed_up": False,
            "via_plan": first["via_plan"],
            "conversation_id": conversation_id,
            "tool_calls": tool_calls,
            "citations": citations,
            "answer_text": first["answer_text"],
        }
    second = _ask(
        client,
        {
            "question": CLARIFY_MESSAGE.format(caliber=question.caliber),
            "conversation_id": conversation_id,
        },
        project=getattr(args, "project", None),
    )
    tool_calls.extend(second["tool_calls"])
    return {
        "sql": second["sql"],
        "sql_source": second["sql_source"],
        "final_query": second["final_query"],
        "clarified": True,
        "clarification_received": True,
        "clarification_followed_up": True,
        "via_plan": first["via_plan"] or second["via_plan"],
        "conversation_id": conversation_id,
        "tool_calls": tool_calls,
        "citations": citations + second["citations"],
        "answer_text": second["answer_text"],
    }


def _summary(comparison):
    if comparison == "equal":
        return "行数、列数及结果一致"
    if comparison == "different":
        return "行数、列数或结果不同"
    return None


def _normalize_web_url(value):
    """Return a validated external UI origin, or None when it was not supplied."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    parsed = urlsplit(text)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.query
        or parsed.fragment
        or "@" in parsed.netloc
    ):
        raise SystemExit(
            "--web-url 必须是浏览器可访问的 http(s) 站点根地址，且不能包含凭据、查询参数或片段"
        )
    if parsed.path not in ("", "/"):
        raise SystemExit(
            f"--web-url 不支持路径前缀（收到 {parsed.path!r}）：当前前端只支持根路径 "
            "/chat/<id>，不能部署在反向代理子路径下；请使用 http(s)://host[:port]"
        )
    return f"{parsed.scheme}://{parsed.netloc}"


def _conversation_url(web_url, conversation_id):
    if not web_url or not conversation_id:
        return None
    return f"{web_url}/chat/{quote(str(conversation_id), safe='')}"


def _new_question_set_coverage():
    return {
        "source": "question_set",
        "includes_unconfirmed": True,
        "total": 0,
        "confirmed": 0,
        "unconfirmed": 0,
        "splits": {},
        "categories": {},
    }


def _add_question_set_item(summary, *, category, split, confirmed):
    category = category or DEFAULT_CATEGORY
    split = split or "dev"
    item = summary["categories"].setdefault(
        category,
        {
            "total": 0,
            "confirmed": 0,
            "unconfirmed": 0,
            "dev": 0,
            "holdout": 0,
        },
    )
    item["total"] += 1
    item["confirmed" if confirmed else "unconfirmed"] += 1
    item[split] = item.get(split, 0) + 1
    summary["total"] += 1
    summary["confirmed" if confirmed else "unconfirmed"] += 1
    summary["splits"][split] = summary["splits"].get(split, 0) + 1


def _question_set_coverage(questions):
    summary = _new_question_set_coverage()
    for question in questions:
        _add_question_set_item(
            summary,
            category=getattr(question, "category", None),
            split=getattr(question, "split", None),
            confirmed=bool(getattr(question, "answer_confirmed", True)),
        )
    summary["splits"] = dict(sorted(summary["splits"].items()))
    summary["categories"] = dict(sorted(summary["categories"].items()))
    return summary


def _question_set_from_entries(entries):
    """Best-effort metadata for reports written before question-set coverage existed."""
    summary = _new_question_set_coverage()
    summary["source"] = "report_questions"
    summary["includes_unconfirmed"] = False
    summary["note"] = "旧报告没有题集元数据；覆盖范围只包含报告中的已评测题目"
    for entry in entries:
        _add_question_set_item(
            summary,
            category=entry.get("category"),
            split=entry.get("split"),
            confirmed=bool(entry.get("answer_confirmed", True)),
        )
    summary["splits"] = dict(sorted(summary["splits"].items()))
    summary["categories"] = dict(sorted(summary["categories"].items()))
    return summary


def _question_set_for_report(report):
    value = report.get("question_set")
    if (
        isinstance(value, dict)
        and isinstance(value.get("categories"), dict)
        and isinstance(value.get("total"), int)
    ):
        return value
    return _question_set_from_entries(report.get("questions") or [])


def _coverage_gaps(expected, categories, key="total"):
    return [
        category
        for category in expected
        if categories.get(category, {}).get(key, 0) == 0
    ]


def _expected_categories(value):
    if value is None:
        return list(DEFAULT_EXPECTED_CATEGORIES)
    items = value.split(",") if isinstance(value, str) else list(value)
    categories = []
    for item in items:
        category = str(item).strip()
        if category and category not in categories:
            categories.append(category)
    return categories


def _verdict(runs):
    comparable_runs = sum(run["comparison"] in ("equal", "different") for run in runs)
    if comparable_runs * 2 <= len(runs):
        return "uncomparable", comparable_runs
    equal_runs = sum(run["comparison"] == "equal" for run in runs)
    if equal_runs * 2 > comparable_runs:
        return "correct", comparable_runs
    if equal_runs * 2 == comparable_runs:
        return "tie", comparable_runs
    return "wrong", comparable_runs


def _majority_comparison(result):
    if result == "correct":
        return "equal"
    if result == "uncomparable":
        return "uncomparable"
    return "different"


def _display_run(runs, comparison):
    return next((run for run in runs if run["comparison"] == comparison), runs[0])


def _uncomparable_reason(result, reference):
    if result != "uncomparable":
        return None
    if reference.get("status") == "failed":
        return "reference_failed"
    if reference.get("status") == "skipped":
        return "reference_skipped"
    return "majority_uncomparable"


def _coverage(entries):
    coverage = {}
    for entry in entries:
        category = entry.get("category") or DEFAULT_CATEGORY
        item = coverage.setdefault(
            category,
            {
                "total": 0,
                "correct": 0,
                "wrong": 0,
                "tie": 0,
                "uncomparable": 0,
                "volatile": 0,
                "volatility_unknown": 0,
                "failure_categories": {},
                "observed_failure_categories": {},
            },
        )
        item["total"] += 1
        item[entry["result"]] += 1
        if entry.get("volatile") is True:
            item["volatile"] += 1
        if entry.get("volatility") == "unknown":
            item["volatility_unknown"] += 1
        failure_category = entry.get("failure_category")
        if failure_category and not _is_collect_only(entry):
            item["failure_categories"][failure_category] = (
                item["failure_categories"].get(failure_category, 0) + 1
            )
        observed = entry.get("observed_failure_category")
        if observed and _is_collect_only(entry):
            observed_categories = item["observed_failure_categories"]
            observed_categories[observed] = observed_categories.get(observed, 0) + 1
        if _is_collect_only(entry):
            item["collect_only"] = item.get("collect_only", 0) + 1
    return dict(sorted(coverage.items()))


def _failure_summary(entries):
    counts = Counter(
        entry["failure_category"]
        for entry in entries
        if entry.get("failure_category") and not _is_collect_only(entry)
    )
    return dict(sorted(counts.items()))


def _recompute_summaries(report):
    entries = report.get("questions") or []
    for entry in entries:
        _normalize_attribution(entry)
        _apply_volatility(entry)
    report["failure_categories"] = _failure_summary(entries)
    report["observed_failure_categories"] = _observed_failure_summary(entries)
    coverage = _coverage(entries)
    report["coverage"] = coverage
    report["evaluation_coverage"] = _coverage(entries)
    expected = _expected_categories(report.get("expected_categories"))
    report["expected_categories"] = expected
    question_set = _question_set_for_report(report)
    report["question_set_coverage"] = question_set
    question_set_categories = question_set.get("categories") or {}
    report["coverage_gaps"] = _coverage_gaps(expected, question_set_categories)
    report["confirmed_coverage_gaps"] = _coverage_gaps(
        expected, question_set_categories, "confirmed"
    )
    report["scope_coverage_gaps"] = _coverage_gaps(expected, coverage)
    report["unconfirmed_only_categories"] = sorted(
        category
        for category, item in question_set_categories.items()
        if item.get("total", 0) > 0 and item.get("confirmed", 0) == 0
    )
    try:
        web_url = _normalize_web_url(report.get("web_url"))
    except SystemExit as exc:
        raise SystemExit(f"报告中的 web_url 不可用：{exc}") from None
    report["web_url"] = web_url
    for entry in entries:
        entry["conversation_url"] = (
            _conversation_url(web_url, entry.get("conversation_id"))
            or entry.get("conversation_url")
            or None
        )
        for run in entry.get("runs") or []:
            run["conversation_url"] = (
                _conversation_url(web_url, run.get("conversation_id"))
                or run.get("conversation_url")
                or None
            )
    metrics = report.setdefault("metrics", {})
    metrics["volatile"] = sum(entry.get("volatile") is True for entry in entries)
    metrics["volatility_unknown"] = sum(
        entry.get("volatility") == "unknown" for entry in entries
    )
    scorable = [entry for entry in entries if not _is_collect_only(entry)]
    classified = sum(bool(entry.get("failure_category")) for entry in scorable)
    metrics["classified"] = classified
    metrics["unclassified"] = len(scorable) - classified
    metrics["confirmed_questions"] = len(scorable)
    metrics["end_to_end_pass_rate"] = (
        sum(entry.get("result") == "correct" for entry in scorable) / len(scorable)
        if scorable
        else None
    )
    collect_only = [entry for entry in entries if _is_collect_only(entry)]
    if collect_only or report.get("collect_unconfirmed"):
        metrics["collected_only_questions"] = len(collect_only)
        metrics["collected_only_runs"] = sum(
            entry.get("run_count", 0) for entry in collect_only
        )
    return report


def render_report(report):
    metrics = report.get("metrics") or {}
    entries = report.get("questions") or []
    lines = [
        "# 取数正确率评测",
        "",
        f"- split: {report.get('split', 'dev')}",
        f"- repeat: {report.get('repeat', 1)}",
        "",
        "## 总体指标",
        "",
    ]
    confirmed_total = metrics.get("confirmed_questions")
    if confirmed_total is None:
        confirmed_total = sum(1 for entry in entries if not _is_collect_only(entry))
    correct = metrics.get("correct") or 0
    for key, value in metrics.items():
        if key == "consistency_rate":
            if value is None:
                lines.append(f"- {key}: 可比较题数为 0，一致率不可计算")
            else:
                lines.append(
                    f"- {key}: {value:.2%}"
                    f"（{metrics.get('equal', 0)}/{metrics.get('comparable', 0)}）"
                )
        elif key == "end_to_end_pass_rate":
            if value is None:
                lines.append(
                    f"- {key}: 不可计算（已确认题总数为 {confirmed_total}，分母为 0）"
                )
            else:
                lines.append(
                    f"- {key}: {value:.2%}"
                    f"（{correct}/{confirmed_total}；"
                    f"分母：已确认题总数 {confirmed_total}）"
                )
        elif value is None:
            lines.append(f"- {key}: 不可计算")
        else:
            lines.append(f"- {key}: {value}")
    lines += ["", "## 未确认答案（不参与评测）", ""]
    collected = report.get("collected_unconfirmed") or []
    excluded = report.get("excluded_unconfirmed") or []
    if collected:
        lines += [
            (
                "仅采集，不计入正确率、结果一致率或可比较分母；参考 SQL 未执行，"
                "缺少参考依据的条件列比较与失败归因不作为已验证结论："
            )
        ]
        lines += [f"- {question_id}" for question_id in collected]
    if excluded:
        lines += ["按默认规则排除："] if collected else []
        lines += [f"- {question_id}" for question_id in excluded]
    if not collected and not excluded:
        lines.append("无。")
    lines += ["", "## 不可比题目（不计入一致率分母）", ""]
    uncomparable = report.get("excluded_uncomparable") or []
    if uncomparable:
        lines += [
            "| 题号 | 原因 | 参考 SQL 状态 | 可比较遍数 |",
            "| --- | --- | --- | --- |",
        ]
        lines += [
            f"| {item['id']} | {item['reason']} | {item.get('reference_status') or '—'} | "
            f"{item.get('comparable_runs', 0)}/{item.get('run_count', 0)} |"
            for item in uncomparable
        ]
    else:
        lines.append("无。")
    lines += ["", "## 失败原因", ""]
    failures = report.get("failure_reasons") or {}
    lines += [f"- {key}: {value}" for key, value in failures.items()]
    if not failures:
        lines.append("无。")
    lines += ["", "## 已确认题失败分类汇总", ""]
    categories = report.get("failure_categories") or {}
    if categories:
        lines += ["| 分类 | 题数 |", "| --- | --- |"]
        lines += [f"| {key} | {value} |" for key, value in categories.items()]
    else:
        lines.append(
            "尚未填写。用 `eval-report --report <报告前缀> --categories <分类文件>` 合并。"
        )
    lines.append("仅统计 `answer_confirmed=true` 且进入评测的题。")

    observed_entries = [
        entry for entry in entries if entry.get("observed_failure_category")
    ]
    lines += ["", "## 仅采集题人工观察（答案未验证）", ""]
    lines.append(
        "以下分类是对执行轨迹的人工分析，不是参考 SQL 验证出的结果判定；"
        "不可据此宣称答案正确或错误，不进入正确率、结果一致率、可比较题或"
        "已确认题分母。"
    )
    if observed_entries:
        lines += [
            "",
            "| 题号 | 人工观察分类 | 依据 |",
            "| --- | --- | --- |",
        ]
        lines += [
            f"| {entry['id']} | {_cell(entry['observed_failure_category'])} | "
            f"{_cell(entry.get('observed_failure_evidence')) or '未提供（仅依据人工复核）'} |"
            for entry in observed_entries
        ]
    else:
        lines.append("无。")
    question_set = report.get("question_set_coverage") or {}
    legacy_report = question_set.get("source") == "report_questions"
    lines += [
        "",
        (
            "## 题集覆盖（旧报告：仅已评测题目）"
            if legacy_report
            else "## 题集覆盖（全部题集，含留出集与未确认答案）"
        ),
        "",
    ]
    if question_set:
        lines += [
            (
                f"- 题集题数：{question_set.get('total', 0)}"
                f"（已确认 {question_set.get('confirmed', 0)}，"
                f"未确认 {question_set.get('unconfirmed', 0)}；"
                f"留出集 {question_set.get('splits', {}).get('holdout', 0)}）"
            ),
            (
                "- 是否计入未确认题："
                + (
                    "是；未确认题只用于判断题型是否存在，不参与指标，"
                    "也不代表已有可用参考答案。"
                    if question_set.get("includes_unconfirmed")
                    else "否；这里的覆盖只来自报告中的已评测题目。"
                )
            ),
        ]
        categories = question_set.get("categories") or {}
        if categories:
            lines += [
                "| category | 题数 | 已确认 | 未确认 | dev | holdout |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
            for category, item in categories.items():
                lines.append(
                    f"| {_cell(category)} | {item.get('total', 0)} | "
                    f"{item.get('confirmed', 0)} | {item.get('unconfirmed', 0)} | "
                    f"{item.get('dev', 0)} | {item.get('holdout', 0)} |"
                )
        if question_set.get("source") == "report_questions":
            lines.append(f"- 来源：{question_set.get('note')}")
    else:
        lines.append("无题集覆盖信息。")
    expected = report.get("expected_categories") or []
    if expected:
        lines += [f"- 期望题型：{', '.join(expected)}"]
    gaps = report.get("coverage_gaps") or []
    confirmed_gaps = report.get("confirmed_coverage_gaps") or []
    unconfirmed_only = report.get("unconfirmed_only_categories") or []
    lines += [
        (
            "- 题集覆盖缺口（"
            + ("旧报告题目" if legacy_report else "全部题集")
            + f"中题数为 0）：{', '.join(gaps) if gaps else '无'}"
        ),
        (
            "- 可用题集覆盖缺口（已确认题中题数为 0）："
            f"{', '.join(confirmed_gaps) if confirmed_gaps else '无'}"
        ),
    ]
    if unconfirmed_only:
        lines.append(f"- 仅由未确认题提供的题型：{', '.join(unconfirmed_only)}")

    lines += ["", "## 本次评测覆盖", ""]
    coverage = report.get("coverage") or {}
    lines.append(
        f"- 范围：split={report.get('split', 'dev')}，"
        f"only={','.join(report.get('only') or []) or '全部'}"
    )
    if coverage:
        lines += [
            (
                "| category | 题数 | 答对 | 答错 | 平局 | 不可比 | 波动 | 波动未知 | "
                "已验证失败分类 | 仅采集人工观察 |"
            ),
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for category, item in coverage.items():
            detail = ", ".join(
                f"{key}: {value}"
                for key, value in item.get("failure_categories", {}).items()
            )
            observed_detail = ", ".join(
                f"{key}: {value}"
                for key, value in item.get("observed_failure_categories", {}).items()
            )
            lines.append(
                f"| {_cell(category)} | {item['total']} | {item['correct']} | "
                f"{item['wrong']} | {item['tie']} | {item.get('uncomparable', 0)} | "
                f"{item['volatile']} | {item.get('volatility_unknown', 0)} | "
                f"{_cell(detail) or '—'} | {_cell(observed_detail) or '—'} |"
            )
    else:
        lines.append("无已评测题目。")
    collected_in_scope = sum(item.get("collect_only", 0) for item in coverage.values())
    if collected_in_scope:
        lines.append(
            f"- 其中仅采集题：{collected_in_scope}"
            "（计入运行范围，不参与答对、结果一致率或可比较分母）"
        )
    scope_gaps = report.get("scope_coverage_gaps") or []
    lines += [
        (
            "- 本次评测范围未覆盖的期望题型："
            f"{', '.join(scope_gaps) if scope_gaps else '无'}"
        ),
        "- 本次评测范围未覆盖不等于题集缺少该题型。",
    ]
    lines += [
        "",
        (
            "| 题号 | 有 SQL | 收到澄清 | 自动追问 | 查询计划 | agent 执行 | 参考执行 | 一致性 | "
            "缺失条件列 | agent 列数 | 参考列数 | agent detail | 参考 detail |"
        ),
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for entry in entries:
        missing = entry["missing_condition_columns"]
        missing_text = "—" if missing is None else ", ".join(missing) or "—"
        clarification_received = entry.get(
            "clarification_received", entry.get("clarified", False)
        )
        clarification_followed_up = entry.get(
            "clarification_followed_up", entry.get("clarified", False)
        )
        lines.append(
            f"| {entry['id']} | {entry['agent_sql']} | "
            f"{clarification_received} | {clarification_followed_up} | "
            f"{entry['via_plan']} | {entry['agent']} | {entry['reference']} | "
            f"{entry['comparison']} | {_cell(missing_text)} | "
            f"{entry['agent_column_count'] if entry['agent_column_count'] is not None else '—'} | "
            f"{entry['reference_column_count'] if entry['reference_column_count'] is not None else '—'} | "
            f"{_cell(entry['detail'])} | "
            f"{_cell(entry['reference_detail'])} |"
        )
    lines += ["", "## 逐题明细", ""]
    for entry in entries:
        clarification_received = entry.get(
            "clarification_received", entry.get("clarified", False)
        )
        clarification_followed_up = entry.get(
            "clarification_followed_up", entry.get("clarified", False)
        )
        lines += [
            f"### {entry['id']}（{entry.get('category') or DEFAULT_CATEGORY} · {entry.get('split', 'dev')}）",
            "",
            f"- 问题：{_cell(entry.get('question'))}",
            f"- 参考 SQL：`{_cell(entry.get('reference_sql'))}`",
            (
                f"- 判定：{entry['result']}（{entry['equal_runs']}/{entry['run_count']} 遍一致，"
                f"{entry.get('comparable_runs', 0)} 遍可比较）"
            ),
            (
                "- 收到澄清："
                f"{'是' if clarification_received else '否'}（"
                f"{entry.get('clarification_received_runs', entry.get('clarified_runs', 0))}"
                f"/{entry['run_count']} 遍）"
            ),
            (
                "- 自动追问："
                f"{'是' if clarification_followed_up else '否'}（"
                f"{entry.get('clarification_followed_up_runs', 0)}"
                f"/{entry['run_count']} 遍）"
            ),
            f"- 波动题：{_volatility_label(entry)}",
            (
                "- failure_category：不适用（仅采集题不使用已验证分类）"
                if entry.get("collect_only")
                else f"- failure_category：{entry.get('failure_category') or '未填写'}"
            ),
        ]
        if entry.get("collect_only"):
            lines += [
                (
                    "- 人工观察分类："
                    f"{entry.get('observed_failure_category') or '未填写'}"
                ),
                (
                    "- 人工观察证据："
                    f"{entry.get('observed_failure_evidence') or '未提供（仅依据人工复核）'}"
                ),
                (
                    "- 仅采集：是（answer_confirmed=false；人工观察是对执行轨迹的分析，"
                    "答案仍未验证，不可据此宣称结果正确或错误，不进入正确率、结果一致率、"
                    "可比较题或已确认题分母；参考 SQL 未执行；收到澄清后不自动发送题集"
                    "口径，保留会话与已有轨迹）"
                ),
            ]
        if entry.get("uncomparable_reason"):
            lines.append(f"- 不可比原因：{entry['uncomparable_reason']}")
        for run in entry["runs"]:
            calls = " → ".join(
                f"{call.get('name')}({call.get('summary')})"
                if call.get("summary")
                else str(call.get("name"))
                for call in run["tool_calls"]
            )
            final_query = run.get("final_query")
            if final_query is True:
                final_query_label = "是"
            elif final_query is False:
                final_query_label = "否"
            elif run.get("sql"):
                final_query_label = "未知（旧报告缺少标识；SQL 仅保留用于诊断）"
            else:
                final_query_label = "未知（旧报告缺少标识）"
            lines += [
                "",
                f"#### {entry['id']} 第 {run['run']} 遍",
                "",
                (
                    f"- 对话：`{run.get('conversation_id') or '—'}`"
                    + (
                        f" · [打开对话]({run['conversation_url']})"
                        if run.get("conversation_url")
                        else "（未配置外部 --web-url，无法生成链接）"
                    )
                ),
                f"- 实际 SQL：`{_cell(run.get('sql')) or '—'}`",
                (
                    "- 最终业务查询："
                    f"{final_query_label}"
                    f"（SQL 来源：{run.get('sql_source') or '—'}）"
                ),
                f"- 参考 SQL：`{_cell(run.get('reference_sql'))}`",
                f"- 工具调用：{calls or '无'}",
                f"- 一致性：{run['comparison']}",
                (
                    "- 收到澄清："
                    f"{run.get('clarification_received', run.get('clarified', False))}；"
                    "自动追问："
                    f"{run.get('clarification_followed_up', run.get('clarified', False))}"
                ),
            ]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_report(prefix, report):
    markdown, payload = _report_paths(prefix)
    _atomic_write(
        payload, json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )
    _atomic_write(markdown, render_report(report))
    return markdown, payload


def _load_categories(path):
    try:
        payload = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SystemExit(f"无法读取分类文件：{exc}") from None
    mapping = {}
    if isinstance(payload, dict):
        items = payload.items()
    elif isinstance(payload, list):
        items = []
        for row in payload:
            if not isinstance(row, dict) or not row.get("id"):
                raise SystemExit("分类文件里的每一项都必须包含 id")
            items.append(
                (
                    row["id"],
                    {
                        "failure_category": row.get("failure_category"),
                        "evidence": row.get("evidence"),
                    },
                )
            )
    else:
        raise SystemExit("分类文件必须是 id 到分类的映射或对象列表")
    for question_id, value in items:
        if isinstance(value, dict):
            category = value.get("failure_category")
            evidence = value.get("evidence")
        else:
            category = value
            evidence = None
        if category in (None, ""):
            category = None
        elif not isinstance(category, str) or category not in FAILURE_CATEGORIES:
            raise SystemExit(f"未知失败分类：{category}")
        if evidence in (None, ""):
            evidence = None
        elif not isinstance(evidence, str):
            raise SystemExit(f"{question_id} 的 evidence 必须是非空字符串")
        else:
            evidence = evidence.strip() or None
        if evidence and not category:
            raise SystemExit(
                f"{question_id} 的 evidence 必须与 failure_category 一起提供"
            )
        mapping[str(question_id)] = {
            "failure_category": category,
            "evidence": evidence,
        }
    return mapping


def run_report(args):
    _, payload_path = _report_paths(args.report)
    try:
        report = json.loads(payload_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"无法读取评测报告：{exc}") from None
    if not isinstance(report, dict) or not isinstance(report.get("questions"), list):
        raise SystemExit("评测报告缺少 questions")
    web_url = getattr(args, "web_url", None)
    if web_url is not None:
        report["web_url"] = _normalize_web_url(web_url)
    mapping = _load_categories(args.categories)
    known = {str(entry.get("id")) for entry in report["questions"]}
    unknown = sorted(set(mapping) - known)
    if unknown:
        raise SystemExit(f"分类文件包含未知题号：{', '.join(unknown)}")
    for entry in report["questions"]:
        question_id = str(entry.get("id"))
        if question_id not in mapping:
            continue
        item = mapping[question_id]
        category = item["failure_category"]
        evidence = item["evidence"]
        if _is_collect_only(entry):
            entry["failure_category"] = None
            entry["observed_failure_category"] = category
            entry["observed_failure_evidence"] = evidence if category else None
        else:
            if evidence:
                raise SystemExit(
                    f"{question_id} 是已确认题，evidence 只用于仅采集题的人工观察归因"
                )
            entry["failure_category"] = category
    _recompute_summaries(report)
    write_report(args.report, report)
    return 0


@contextmanager
def _evaluation_session(client, project_id, generation=None):
    payload = {"project_id": project_id or "default"}
    if generation is not None:
        payload["generation"] = generation
    response = client.post("/api/v1/eval-tokens", json=payload)
    response.raise_for_status()
    token = response.json()["token"]
    try:
        client.headers["X-Dataagent-Eval-Token"] = token
        yield
    finally:
        client.headers.pop("X-Dataagent-Eval-Token", None)
        response = client.post("/api/v1/eval-tokens/revoke", json={"token": token})
        response.raise_for_status()


def run_cli(args):
    if getattr(args, "retrieval_mode", None):
        from .eval_paired import run_paired

        return run_paired(args)
    if getattr(args, "generation", None) or getattr(args, "docs_questions", None):
        raise SystemExit("--generation 和 --docs-questions 需要指定 --retrieval-mode")
    write_report(args.report, evaluate(args))
    return 0


def evaluate(args, *, client=None, questions=None):
    token = os.environ.get(args.token)
    if not token:
        raise SystemExit("指定的 token 环境变量为空或不存在")
    web_url = _normalize_web_url(getattr(args, "web_url", None))
    collect_unconfirmed = bool(getattr(args, "collect_unconfirmed", False))
    skip_reference = bool(getattr(args, "skip_reference", False))
    if collect_unconfirmed and not skip_reference:
        raise SystemExit(
            "--collect-unconfirmed 必须与 --skip-reference 一起使用："
            "未确认参考答案只采集，不能发送执行接口"
        )
    if questions is None:
        questions = load_questions(args.questions)
    question_set = _question_set_coverage(questions)
    repeat = getattr(args, "repeat", None)
    if repeat is None:
        repeat = 1
    if not isinstance(repeat, int) or repeat < 1:
        raise SystemExit("--repeat 必须是大于等于 1 的整数")
    split = getattr(args, "split", "dev") or "dev"
    if split not in ("dev", "holdout", "all"):
        raise SystemExit("--split 只能是 dev、holdout 或 all")
    only_ids = []
    if args.only:
        only_ids = [item.strip() for item in args.only.split(",") if item.strip()]
    expected_categories = _expected_categories(
        getattr(args, "expected_categories", None)
    )
    unconfirmed = [question for question in questions if not question.answer_confirmed]
    confirmed = [question for question in questions if question.answer_confirmed]
    candidates = questions if collect_unconfirmed else confirmed
    selected = (
        candidates if split == "all" else [q for q in candidates if q.split == split]
    )
    if args.only:
        only = set(only_ids)
        available = {question.id for question in selected}
        missing = only - available
        if missing:
            if missing <= {question.id for question in questions}:
                raise SystemExit("--only 的题号不在所选 split 或已被排除")
            raise SystemExit("--only 包含未知题号")
        selected = [question for question in selected if question.id in only]
    needed = len(selected) * (repeat + (0 if skip_reference else 1))
    if args.max_queries < 0 or needed > args.max_queries:
        raise SystemExit("题目可能超过 --max-queries 上限")
    entries = []
    with ExitStack() as stack:
        if client is None:
            client = stack.enter_context(
                httpx.Client(
                    base_url=args.base_url,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=600,
                )
            )
            stack.enter_context(
                _evaluation_session(client, getattr(args, "project", None))
            )
        for question in selected:
            collect_only = not question.answer_confirmed
            reference = (
                {"status": "skipped"}
                if skip_reference or collect_only
                else _execute(
                    client,
                    question.reference_sql,
                    getattr(args, "project", None),
                )
            )
            reference_truncated = bool(
                reference.get("result", {}).get("truncated", False)
            )
            runs = []
            for run_number in range(1, repeat + 1):
                answer = _answer(client, question, args, collect_only=collect_only)
                sql = answer["sql"]
                agent = (
                    _execute(client, sql, getattr(args, "project", None))
                    if sql
                    else {"status": "no_sql", "detail": None}
                )
                comparison = "uncomparable"
                if (
                    not collect_only
                    and agent["status"] == reference["status"] == "succeeded"
                ):
                    comparison = compare_sql_results(
                        agent["result"],
                        reference["result"],
                        question.reference_sql,
                        sql,
                        question.dialect,
                        compare_column_names=getattr(
                            args, "compare_column_names", False
                        ),
                    )
                truncated = (
                    bool(agent.get("result", {}).get("truncated", False))
                    or reference_truncated
                )
                missing = (
                    None
                    if collect_only
                    else missing_condition_columns(
                        question.reference_sql, sql, question.dialect
                    )
                )
                record = {
                    "run": run_number,
                    "collect_only": collect_only,
                    "conversation_id": answer["conversation_id"],
                    "tool_calls": answer["tool_calls"],
                    "citations": answer["citations"],
                    **(
                        {"answer_text": answer["answer_text"]}
                        if getattr(args, "retrieval_mode", None)
                        else {}
                    ),
                    "tool_call_sequence": [
                        call["name"] for call in answer["tool_calls"]
                    ],
                    "sql": sql,
                    "actual_sql": sql,
                    "agent_sql": bool(sql),
                    "sql_source": answer["sql_source"],
                    "final_query": answer["final_query"],
                    "clarified": answer["clarified"],
                    "clarification_received": answer["clarification_received"],
                    "clarification_followed_up": answer["clarification_followed_up"],
                    "via_plan": answer["via_plan"],
                    "agent": agent,
                    "reference_status": reference["status"],
                    "reference_sql": question.reference_sql,
                    "detail": agent.get("detail"),
                    "comparison": comparison,
                    "consistency": comparison,
                    "truncated": truncated,
                    "summary": _summary(comparison),
                    "missing_condition_columns": missing,
                    "agent_column_count": agent.get("column_count"),
                    "reference_column_count": reference.get("column_count"),
                }
                agent.pop("result", None)
                runs.append(record)
            reference.pop("result", None)
            if collect_only:
                equal_runs = 0
                result = "uncomparable"
                comparable_runs = 0
                comparison = "uncomparable"
                uncomparable_reason = "answer_confirmed=false"
            else:
                equal_runs = sum(run["comparison"] == "equal" for run in runs)
                result, comparable_runs = _verdict(runs)
                comparison = _majority_comparison(result)
                uncomparable_reason = _uncomparable_reason(result, reference)
            display = _display_run(runs, comparison)
            comparisons = dict(Counter(run["comparison"] for run in runs))
            clarified_runs = sum(run["clarification_received"] for run in runs)
            clarification_followed_up_runs = sum(
                run["clarification_followed_up"] for run in runs
            )
            via_plan_runs = sum(run["via_plan"] for run in runs)
            no_sql_runs = sum(not run["agent_sql"] for run in runs)
            condition_incomplete_runs = sum(
                bool(run["missing_condition_columns"]) for run in runs
            )
            entries.append(
                {
                    "id": question.id,
                    "question": question.question,
                    "category": question.category,
                    "split": question.split,
                    "answer_confirmed": question.answer_confirmed,
                    "collect_only": collect_only,
                    "reference_sql": question.reference_sql,
                    "sql": display["sql"],
                    "actual_sql": display["sql"],
                    "agent_sql": display["agent_sql"],
                    "sql_source": display["sql_source"],
                    "final_query": display["final_query"],
                    "conversation_id": display["conversation_id"],
                    "tool_calls": display["tool_calls"],
                    "citations": display["citations"],
                    "tool_call_sequence": display["tool_call_sequence"],
                    "clarified": clarified_runs > 0,
                    "clarified_runs": clarified_runs,
                    "clarification_received": clarified_runs > 0,
                    "clarification_received_runs": clarified_runs,
                    "clarification_followed_up": clarification_followed_up_runs > 0,
                    "clarification_followed_up_runs": clarification_followed_up_runs,
                    "via_plan": via_plan_runs > 0,
                    "via_plan_runs": via_plan_runs,
                    "no_sql": no_sql_runs > 0,
                    "no_sql_runs": no_sql_runs,
                    "condition_incomplete": condition_incomplete_runs > 0,
                    "condition_incomplete_runs": condition_incomplete_runs,
                    "detail": display["detail"],
                    "reference_detail": reference.get("detail"),
                    "agent": display["agent"],
                    "reference": reference,
                    "comparison": comparison,
                    "consistency": comparison,
                    "truncated": any(run["truncated"] for run in runs),
                    "summary": _summary(comparison),
                    "missing_condition_columns": display["missing_condition_columns"],
                    "agent_column_count": display["agent_column_count"],
                    "reference_column_count": display["reference_column_count"],
                    "runs": runs,
                    "run_count": repeat,
                    "equal_runs": equal_runs,
                    "comparable_runs": comparable_runs,
                    "comparison_counts": comparisons,
                    "result": result,
                    "majority_result": result,
                    "correct": result == "correct",
                    "volatile": len(comparisons) > 1,
                    "volatility": None,
                    "volatility_reason": None,
                    "uncomparable_reason": uncomparable_reason,
                    "failure_category": None,
                    "observed_failure_category": None,
                    "observed_failure_evidence": None,
                }
            )
    scored_entries = [entry for entry in entries if not _is_collect_only(entry)]
    collect_only_entries = [entry for entry in entries if _is_collect_only(entry)]
    comparable = sum(entry["result"] != "uncomparable" for entry in scored_entries)
    equal = sum(entry["result"] == "correct" for entry in scored_entries)
    execution_total = sum(
        run["agent_sql"] for entry in entries for run in entry["runs"]
    )
    execution_success = sum(
        run["agent"]["status"] == "succeeded"
        for entry in entries
        for run in entry["runs"]
    )
    metrics = {
        "questions": len(entries),
        "runs": sum(entry["run_count"] for entry in entries),
        "no_sql": sum(entry["no_sql"] for entry in entries),
        "no_sql_runs": sum(entry["no_sql_runs"] for entry in entries),
        "clarified": sum(entry["clarification_received"] for entry in entries),
        "clarified_runs": sum(
            entry["clarification_received_runs"] for entry in entries
        ),
        "clarification_received": sum(
            entry["clarification_received"] for entry in entries
        ),
        "clarification_received_runs": sum(
            entry["clarification_received_runs"] for entry in entries
        ),
        "clarification_followed_up": sum(
            entry["clarification_followed_up"] for entry in entries
        ),
        "clarification_followed_up_runs": sum(
            entry["clarification_followed_up_runs"] for entry in entries
        ),
        "via_plan": sum(entry["via_plan"] for entry in entries),
        "via_plan_runs": sum(entry["via_plan_runs"] for entry in entries),
        "execution_success": execution_success,
        "execution_total": execution_total,
        "execution_success_rate": (
            execution_success / execution_total if execution_total else None
        ),
        "equal": equal,
        "comparable": comparable,
        "consistency_rate": equal / comparable if comparable else None,
        "uncomparable": len(entries) - comparable,
        "truncated": sum(entry["truncated"] for entry in entries),
        "reference_failures": sum(
            entry["reference"]["status"] == "failed" for entry in entries
        ),
        "condition_incomplete": sum(entry["condition_incomplete"] for entry in entries),
        "condition_incomplete_runs": sum(
            entry["condition_incomplete_runs"] for entry in entries
        ),
        "correct": equal,
        "wrong": sum(entry["result"] == "wrong" for entry in entries),
        "tie": sum(entry["result"] == "tie" for entry in entries),
        "volatile": sum(entry["volatile"] is True for entry in entries),
        "volatility_unknown": 0,
    }
    if collect_unconfirmed:
        metrics["collected_only_questions"] = len(collect_only_entries)
        metrics["collected_only_runs"] = sum(
            entry["run_count"] for entry in collect_only_entries
        )
    failures = dict(
        Counter(
            entry["agent"]["reason"]
            for entry in entries
            if entry["agent"]["status"] == "failed"
        )
    )
    run_failures = dict(
        Counter(
            run["agent"]["reason"]
            for entry in entries
            for run in entry["runs"]
            if run["agent"]["status"] == "failed"
        )
    )
    collected_unconfirmed = [
        question.id for question in selected if not question.answer_confirmed
    ]
    collected_unconfirmed_ids = set(collected_unconfirmed)
    excluded_unconfirmed_questions = [
        question
        for question in unconfirmed
        if question.id not in collected_unconfirmed_ids
    ]
    excluded = [
        {
            "id": question.id,
            "category": question.category,
            "split": question.split,
            "reason": "answer_confirmed=false",
        }
        for question in excluded_unconfirmed_questions
    ]
    excluded_uncomparable = [
        {
            "id": entry["id"],
            "category": entry["category"],
            "split": entry["split"],
            "reason": entry["uncomparable_reason"],
            "reference_status": entry["reference"]["status"],
            "comparable_runs": entry["comparable_runs"],
            "run_count": entry["run_count"],
        }
        for entry in entries
        if entry["result"] == "uncomparable"
    ]
    report = {
        "project": getattr(args, "project", None),
        "split": split,
        "only": only_ids,
        "repeat": repeat,
        "collect_unconfirmed": collect_unconfirmed,
        "web_url": web_url,
        "question_set": question_set,
        "expected_categories": expected_categories,
        "metrics": metrics,
        "failure_reasons": failures,
        "run_failure_reasons": run_failures,
        "excluded_unconfirmed": [
            question.id for question in excluded_unconfirmed_questions
        ],
        "collected_unconfirmed": collected_unconfirmed,
        "excluded": excluded,
        "excluded_uncomparable": excluded_uncomparable,
        "questions": entries,
    }
    _recompute_summaries(report)
    return report
