"""Run generation-bound retrieval sampling and compare the same approved questions."""

import hashlib
import json
import os
import sys
from collections import Counter
from urllib.parse import quote

import httpx

from .eval import _atomic_write, _report_paths, load_questions
from .eval_docs import load_docs_eval_dataset
from .eval_exec import (
    _ask,
    _cell,
    _evaluation_session,
    _verdict,
    evaluate,
)
from .knowledge_refs import parse_ref
from .mcp_context import EVAL_BASELINE_HEADER, EVAL_MODE_HEADER
from .project_context import RETRIEVAL_MODES

CITATION_TYPES = ("concept", "metric", "document", "other")
# The approved non-target document annotations from eval/demo (including the
# question texts and passage evidence). A different file with reused IDs is
# not coverage evidence for these scenarios.
DOC_ONLY_DATASET_SHA256 = (
    "2bc24d626f95af081ab936c645cca8a13d9f394db8472e52f7e109c0e378a5f5"
)


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def _snapshot(client, project):
    path = f"/api/v1/projects/{quote(project, safe='')}/retrieval"
    current = client.get(path)
    current.raise_for_status()
    history = client.get(path + "/history", params={"limit": 1})
    history.raise_for_status()
    settings = current.json()
    versions = history.json()
    return {
        "generation": settings["assessment"]["generation"],
        "effective_mode": settings.get("effective_mode")
        or settings["settings"].get("knowledge_retrieval_mode")
        or "rag",
        "settings": settings["settings"],
        "settings_sha256": _digest(settings["settings"]),
        "settings_version_fingerprint": versions[0]["fingerprint"]
        if versions
        else None,
    }


def _passage_entries(client, docs, args):
    entries = []
    for question in docs:
        gold = {passage.ref for passage in question.acceptable_passages}
        runs = []
        for number in range(1, args.repeat + 1):
            answer = _ask(
                client,
                {
                    "question": question.question,
                    "agent": args.agent,
                    "provider_id": args.provider_id,
                    "model": args.model,
                },
                project=args.project,
            )
            matching = {
                citation["ref"]
                for citation in answer["citations"]
                if citation["type"] == "document" and citation["ref"] in gold
            }
            resolution = Counter({"unresolved": 0, "retired": 0, "forbidden": 0})
            for ref in {
                citation["ref"]
                for citation in answer["citations"]
                if citation["ref"].startswith("knowledge:")
            }:
                try:
                    parsed = parse_ref(ref)
                    if (
                        parsed.rev is None
                        or len(parsed.rev) != 32
                        or any(char not in "0123456789abcdef" for char in parsed.rev)
                    ):
                        raise ValueError("invalid revision")
                except ValueError:
                    resolution["unresolved"] += 1
                    continue
                response = client.get(
                    "/api/v1/document", params={"project": args.project, "doc_id": ref}
                )
                if response.status_code in (401, 403):
                    resolution["forbidden"] += 1
                    continue
                if response.status_code in (400, 404, 422):
                    resolution["unresolved"] += 1
                    continue
                response.raise_for_status()
                try:
                    data = response.json()
                    if data["ref"] != ref:
                        raise ValueError("reference mismatch")
                    lifecycle = data["state"]["lifecycle"]
                except (ValueError, KeyError, TypeError):
                    resolution["unresolved"] += 1
                    continue
                if lifecycle == "retired":
                    resolution["retired"] += 1
                elif lifecycle == "active":
                    if ref in gold:
                        matching.add(ref)
                    document_ref = data.get("doc_ref")
                    if document_ref in gold:
                        matching.add(document_ref)
                else:
                    resolution["unresolved"] += 1
            scored = bool(gold) and not answer["stream_error"]
            runs.append(
                {
                    "run": number,
                    "comparison": ("equal" if matching else "different")
                    if scored
                    else "uncomparable",
                    "accepted_citations": sorted(matching),
                    "citation_resolution": dict(resolution),
                    "citations": answer["citations"],
                    "answer_text": answer["answer_text"],
                    "sql": answer["sql"],
                    "clarification_received": answer["clarification"],
                    "tool_calls": answer["tool_calls"],
                }
            )
        result, comparable_runs = _verdict(runs)
        entries.append(
            {
                "id": question.id,
                "question": question.question,
                "category": question.category,
                "acceptable_passages": [
                    passage.to_dict() for passage in question.acceptable_passages
                ],
                "scored": bool(gold),
                "scoring": "citation_ref_match",
                "result": result,
                "comparable_runs": comparable_runs,
                "runs": runs,
            }
        )
    return entries


def _ratio(numerator, denominator):
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": numerator / denominator if denominator else None,
    }


def _metrics(rows):
    all_runs = [run for row in rows for run in row["runs"]]
    counts = Counter(
        citation["type"] if citation["type"] in CITATION_TYPES else "other"
        for run in all_runs
        for citation in run["citations"]
    )
    stability = Counter()
    for row in rows:
        outcomes = {run["comparison"] for run in row["runs"]}
        comparable = outcomes & {"equal", "different"}
        if len(comparable) > 1:
            stability["volatile"] += 1
        elif len(row["runs"]) < 2 or "uncomparable" in outcomes:
            stability["unknown"] += 1
        else:
            stability["stable"] += 1
    return {
        "pass_rate": _ratio(
            sum(row["result"] == "correct" for row in rows),
            sum(row.get("scored", True) for row in rows),
        ),
        "clarification_rate": _ratio(
            sum(run["clarification_received"] for run in all_runs), len(all_runs)
        ),
        "citation_sources": {
            kind: _ratio(counts[kind], counts.total()) for kind in CITATION_TYPES
        },
        "citation_resolution": {
            kind: sum(
                run.get("citation_resolution", {}).get(kind, 0) for run in all_runs
            )
            for kind in ("unresolved", "retired", "forbidden")
        },
        "stability": {
            state: stability[state] for state in ("stable", "volatile", "unknown")
        },
    }


def _delta(before, after):
    if before is None or after is None:
        return None
    return round((after - before) * 100, 10)


def _comparison(before, after):
    baseline_rows = before["questions"] + before["passage_questions"]
    candidate_rows = after["questions"] + after["passage_questions"]
    matrix = []
    baseline_ids = []
    regressions = []
    uncomparable_ids = []
    scored_rows = 0
    for baseline, candidate in zip(baseline_rows, candidate_rows, strict=True):
        assert baseline["id"] == candidate["id"]
        was_pass = baseline["result"] == "correct"
        is_pass = candidate["result"] == "correct"
        question_id = baseline["id"]
        scored = baseline.get("scored", True)
        if scored:
            scored_rows += 1
            if (
                baseline["result"] == "uncomparable"
                or candidate["result"] == "uncomparable"
            ):
                uncomparable_ids.append(question_id)
        if was_pass:
            baseline_ids.append(question_id)
            if not is_pass:
                regressions.append(question_id)
        matrix.append(
            {
                "id": question_id,
                "baseline_result": baseline["result"],
                "candidate_result": candidate["result"],
                "pass_delta_pp": (int(is_pass) - int(was_pass)) * 100
                if scored
                else None,
                "clarification_delta_pp": _delta(
                    sum(run["clarification_received"] for run in baseline["runs"])
                    / len(baseline["runs"]),
                    sum(run["clarification_received"] for run in candidate["runs"])
                    / len(candidate["runs"]),
                ),
            }
        )
    deltas = {
        key: _delta(
            before["paired_metrics"][key]["rate"], after["paired_metrics"][key]["rate"]
        )
        for key in ("pass_rate", "clarification_rate")
    }
    thresholds = {"pass_rate_min": -1.0, "clarification_rate_max": 2.0}
    pass_delta = deltas["pass_rate"]
    clarification_delta = deltas["clarification_rate"]
    return {
        "deltas_pp": deltas,
        "thresholds_pp": thresholds,
        "thresholds_met": {
            "pass_rate": None
            if pass_delta is None
            else pass_delta >= thresholds["pass_rate_min"],
            "clarification_rate": None
            if clarification_delta is None
            else clarification_delta <= thresholds["clarification_rate_max"],
        },
        "zero_regression": {
            "definition": "基线组通过的所有题，候选组须继续通过",
            "baseline_pass_ids": baseline_ids,
            "denominator": len(baseline_ids),
            "regression_ids": regressions,
            "met": not regressions if baseline_ids else None,
        },
        "comparability": {
            "definition": "基线与候选都必须给出可比较的题级结果",
            "denominator": scored_rows,
            "uncomparable_ids": uncomparable_ids,
            "met": not uncomparable_ids if scored_rows else None,
        },
        "questions": matrix,
    }


def _threshold_blockers(comparison):
    thresholds = comparison["thresholds_met"]
    zero_regression = comparison["zero_regression"]["met"]
    comparability = comparison.get("comparability", {"met": True})["met"]
    blockers = []
    if (
        any(value is None for value in (*thresholds.values(), zero_regression))
        or comparability is None
    ):
        blockers.append("必需分母为空")
    if comparability is False:
        blockers.append("不可比")
    if any(value is False for value in thresholds.values()):
        blockers.append("指标回退")
    if zero_regression is False:
        blockers.append("零回归失败")
    return blockers


def _evidence_blockers(evidence):
    checks = (
        ("baseline_generation", "缺少基线代"),
        ("candidate_generation", "缺少候选代"),
        ("source_commit", "缺少源提交"),
        ("actual_mode", "缺少实际模式"),
        ("execution_environment", "缺少执行环境"),
    )
    blockers = []
    for key, label in checks:
        if not evidence.get(key):
            blockers.append(label)
    return blockers


def _execution_environment(args):
    return {
        "base_url": args.base_url,
        "project": args.project,
        "agent": args.agent,
        "provider_id": args.provider_id,
        "model": args.model,
    }


def _generation_records(client, project):
    response = client.get("/api/v1/generations", params={"project": project})
    response.raise_for_status()
    return {item["name"]: item for item in response.json()["generations"]}


def _append_arm(lines, title, arm):
    lines.extend(["", f"## {title}", ""])
    metrics = arm["paired_metrics"]
    for label, item in (
        ("通过率", metrics["pass_rate"]),
        ("澄清率", metrics["clarification_rate"]),
        *metrics["citation_sources"].items(),
    ):
        rate = "—" if item["rate"] is None else f"{item['rate']:.2%}"
        lines.append(f"- {label}：{item['numerator']}/{item['denominator']}（{rate}）")
    lines.append(f"- 重复稳定性：{metrics['stability']}")
    lines.extend(
        [
            "",
            "### 逐题、逐次结果",
            "",
            "| 题号 | 题级结果 | 重复 | 判定 | 澄清 | SQL | 引用 |",
            "|---|---|---|---|---|---|---|",
        ]
    )
    for row in arm["questions"] + arm["passage_questions"]:
        for run in row["runs"]:
            refs = ", ".join(citation["ref"] for citation in run["citations"])
            lines.append(
                f"| {_cell(row['id'])} | {row['result']} | {run['run']} | "
                f"{run['comparison']} | {run['clarification_received']} | "
                f"{_cell(run['sql'])} | {_cell(refs)} |"
            )


def _render(report):
    evidence = report["evidence"]
    lines = [
        "# 三档配对评测",
        "",
        "未经业务审定",
        "",
        f"发布判定：{report['release_gate']['reason']}",
        f"- 判定来源：{report['release_gate']['source']}",
        f"- 阻断原因：{', '.join(report['release_gate']['blockers']) or '无'}",
        f"- 基线代：{evidence.get('baseline_generation') or '缺失'}",
        f"- 候选代：{evidence.get('candidate_generation') or '缺失'}",
        f"- 源提交：{evidence.get('source_commit') or '缺失'}",
        f"- 实际模式：{evidence.get('actual_mode') or '缺失'}",
        f"- 执行环境：{json.dumps(evidence.get('execution_environment') or {}, ensure_ascii=False)}",
        "",
        "## 运行条件",
        "",
        "```json",
        json.dumps(report["metadata"], indent=2, ensure_ascii=False),
        "```",
        "",
        "## 四类样本覆盖",
        "",
    ]
    for category, ids in report["sample_coverage"].items():
        lines.append(f"- {category}：{', '.join(ids) or '缺口（无已确认的样本）'}")
    for mode, arm in report["modes"].items():
        _append_arm(lines, mode, arm)
    for mode, arm in report.get("candidate_modes", {}).items():
        _append_arm(lines, f"候选代 · {mode}", arm)
    for pair, item in report["comparisons"].items():
        zero = item["zero_regression"]
        lines.extend(
            [
                "",
                f"## {pair}",
                "",
                f"- 实测变化（百分点）：{item['deltas_pp']}",
                "- 阈值：通过率至少 −1.0 个百分点，澄清率至多 +2.0 个百分点",
                f"- 零回归集合（{zero['denominator']} 题）：{', '.join(zero['baseline_pass_ids']) or '空集'}",
                f"- 退化题号：{', '.join(zero['regression_ids']) or '无'}",
                "",
                "| 题号 | 基线 | 候选 | 通过变化（百分点） | 澄清变化（百分点） |",
                "|---|---|---|---|---|",
            ]
        )
        for row in item["questions"]:
            lines.append(
                f"| {_cell(row['id'])} | {row['baseline_result']} | {row['candidate_result']} | "
                f"{row['pass_delta_pp']} | {row['clarification_delta_pp']} |"
            )
    return "\n".join(lines) + "\n"


def _sample_arm(client, args, questions, docs, sql_enabled):
    arm = (
        evaluate(args, client=client, questions=questions)
        if sql_enabled
        else {"questions": []}
    )
    arm["passage_questions"] = _passage_entries(client, docs, args)
    arm["paired_metrics"] = _metrics(arm["questions"] + arm["passage_questions"])
    return arm


def run_paired(args):
    if not args.generation:
        raise SystemExit("检索模式采样需要 --generation")
    if args.skip_reference or args.collect_unconfirmed:
        raise SystemExit("检索模式采样需要确认题和参考 SQL")
    args.split = args.split or "holdout"
    if args.repeat is None:
        args.repeat = 3
    if args.repeat < 1:
        raise SystemExit("--repeat 必须大于等于 1")
    args.project = args.project or "default"
    token = os.environ.get(args.token)
    if not token:
        raise SystemExit("指定的 token 环境变量为空或不存在")

    sql_raw = args.questions.read_bytes()
    questions = load_questions(args.questions, text=sql_raw.decode("utf-8"))
    question_sets = [
        {
            "file": args.questions.name,
            "sha256": hashlib.sha256(sql_raw).hexdigest(),
        }
    ]
    docs = []
    ids = {question.id for question in questions}
    coverage_docs = set()
    for path in args.docs_questions:
        dataset = load_docs_eval_dataset(path, text=path.read_bytes().decode("utf-8"))
        if dataset.project != args.project:
            raise SystemExit(f"段落题集 {path.name} 与 --project 不一致")
        question_sets.append(
            {
                "file": path.name,
                "sha256": dataset.sha256,
                "annotation_generation": dataset.generation,
            }
        )
        for question in dataset.questions:
            if question.id in ids:
                raise SystemExit(f"重复题号：{question.id}")
            ids.add(question.id)
            docs.append(question)
            if dataset.sha256 == DOC_ONLY_DATASET_SHA256 and question.answerable:
                coverage_docs.add(question.id)
    selected = {item.strip() for item in (args.only or "").split(",") if item.strip()}
    docs = [question for question in docs if not selected or question.id in selected]
    sql_selected = selected - {question.id for question in docs}
    if selected - ids:
        raise SystemExit("--only 包含未知题号")
    sql_enabled = not selected or bool(sql_selected)
    args.only = ",".join(sorted(sql_selected)) if selected else None
    modes = (
        RETRIEVAL_MODES if args.retrieval_mode == "paired" else (args.retrieval_mode,)
    )
    sql_count = sum(
        question.answer_confirmed
        and (args.split == "all" or question.split == args.split)
        and (not selected or question.id in sql_selected)
        for question in questions
    )
    per_mode_queries = sql_count * (args.repeat + 1) + len(docs) * args.repeat
    budget = len(modes) * per_mode_queries
    if budget > args.max_queries:
        raise SystemExit("题目可能超过 --max-queries 上限（三档合计）")
    if budget == 0:
        raise SystemExit("所选题集没有可运行的确认题")

    arms = {}
    candidate_arms = {}
    with httpx.Client(
        base_url=args.base_url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=600,
    ) as client:
        snapshot = _snapshot(client, args.project)
        generations = _generation_records(client, args.project)
        if args.generation not in generations:
            raise SystemExit(f"待发布候选代不存在：{args.generation}")
        candidate_record = generations[args.generation]
        same_generation = args.generation == snapshot["generation"]
        release_mode = snapshot["effective_mode"]
        run_modes = list(modes)
        if release_mode not in run_modes:
            run_modes.append(release_mode)
        budget = 2 * len(run_modes) * per_mode_queries
        if budget > args.max_queries:
            raise SystemExit("题目可能超过 --max-queries 上限（含候选代双读）")
        try:
            client.headers[EVAL_BASELINE_HEADER] = snapshot["generation"]
            with _evaluation_session(client, args.project, snapshot["generation"]):
                for mode in run_modes:
                    client.headers[EVAL_MODE_HEADER] = mode
                    arms[mode] = _sample_arm(client, args, questions, docs, sql_enabled)
                    if _snapshot(client, args.project) != snapshot:
                        raise SystemExit("发布代或检索配置在评测期间变化，评测已作废")
            with _evaluation_session(client, args.project, args.generation):
                for mode in run_modes:
                    client.headers[EVAL_MODE_HEADER] = mode
                    candidate_arms[mode] = _sample_arm(
                        client, args, questions, docs, sql_enabled
                    )
                    if (
                        _generation_records(client, args.project).get(args.generation)
                        != candidate_record
                    ):
                        raise SystemExit("候选代在评测期间变化，评测已作废")
                    if _snapshot(client, args.project) != snapshot:
                        raise SystemExit("发布代或检索配置在评测期间变化，评测已作废")
        finally:
            client.headers.pop(EVAL_BASELINE_HEADER, None)

        candidate_record_after = _generation_records(client, args.project).get(
            args.generation
        )
        if candidate_record_after != candidate_record:
            raise SystemExit("候选代在评测期间变化，评测已作废")
        if _snapshot(client, args.project) != snapshot:
            raise SystemExit("发布代或检索配置在评测期间变化，评测已作废")

    diagnostic_comparisons = {
        f"{before}_to_{after}": _comparison(arms[before], arms[after])
        for before, after in (
            ("rag", "hybrid"),
            ("hybrid", "structured"),
            ("rag", "structured"),
        )
        if before in arms and after in arms
    }
    diagnostic_blockers = sorted(
        {
            reason
            for comparison in diagnostic_comparisons.values()
            for reason in _threshold_blockers(comparison)
        }
    )
    comparisons = dict(diagnostic_comparisons)
    for mode in run_modes:
        key = (
            "published_to_candidate"
            if mode == release_mode
            else f"published_{mode}_to_candidate"
        )
        comparisons[key] = _comparison(arms[mode], candidate_arms[mode])
    release_comparison = comparisons["published_to_candidate"]
    execution_environment = _execution_environment(args)
    evidence = {
        "baseline_generation": snapshot["generation"],
        "candidate_generation": args.generation,
        "source_commit": candidate_record.get("source_commit"),
        "actual_mode": release_mode,
        "execution_environment": execution_environment,
    }
    evidence_blockers = _evidence_blockers(evidence)
    blockers = _threshold_blockers(release_comparison)
    for reason in evidence_blockers:
        if reason not in blockers:
            blockers.append(reason)
    passed = not blockers
    if evidence_blockers:
        reason = "发布证据不完整"
    elif passed:
        reason = "同代重跑达标" if same_generation else "候选代双读达标"
    else:
        reason = "同代重跑未通过" if same_generation else "候选代双读未通过"
    release_gate = {
        "passed": passed,
        "reason": reason,
        "blockers": blockers,
        "source": "same_generation_rerun"
        if same_generation
        else "candidate_double_read",
        "mode": release_mode,
    }
    release_gate["diagnostic_blockers"] = diagnostic_blockers
    first = arms[modes[0]]
    report = {
        "schema_version": 1,
        "release_gate": release_gate,
        "evidence": evidence,
        "metadata": {
            **snapshot,
            "baseline_generation": snapshot["generation"],
            "candidate_generation": args.generation,
            "baseline_source_commit": generations.get(snapshot["generation"], {}).get(
                "source_commit"
            ),
            "candidate_source_commit": candidate_record.get("source_commit"),
            "actual_mode": release_mode,
            "execution_environment": execution_environment,
            "candidate_read": True,
            "run_modes": run_modes,
            "project": args.project,
            "agent": args.agent,
            "provider_id": args.provider_id,
            "model": args.model,
            "repeat": args.repeat,
            "split": args.split,
            "question_sets": question_sets,
            "question_set_sha256": _digest(question_sets),
            "question_ids": [
                row["id"] for row in first["questions"] + first["passage_questions"]
            ],
            "sampling_policy_sha256": _digest(
                {
                    "modes": run_modes,
                    "release_mode": release_mode,
                    "candidate_read": True,
                    "settings": snapshot["settings"],
                }
            ),
        },
        "sample_coverage": {
            "文档独有": sorted(coverage_docs & {question.id for question in docs}),
            "多来源冲突": [],
            "指标版本": [],
            "JOIN 例外": [],
        },
        "modes": arms,
        "candidate_modes": candidate_arms,
        "comparisons": comparisons,
    }
    markdown, payload = _report_paths(args.report)
    _atomic_write(payload, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    _atomic_write(markdown, _render(report))
    print(report["release_gate"]["reason"], file=sys.stderr)
    for reason in report["release_gate"]["blockers"]:
        print(reason, file=sys.stderr)
    return 0 if report["release_gate"]["passed"] else 1
