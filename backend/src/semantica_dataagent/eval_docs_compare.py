"""Paired offline comparison harness and rollout gate for warehouse docs rerank (#485)."""

from __future__ import annotations

import json
import math
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx

from . import knowledge, rerank_client, rerank_config
from .eval import _atomic_write, _report_paths
from .eval_docs import (
    CANDIDATE_STAGE_PRE_RERANK,
    DEFAULT_TOP_K,
    MAX_TOP_K,
    MIN_TOP_K,
    DocsEvalDataset,
    DocsEvalError,
    DocsEvalValidationError,
    FrozenDocsCandidates,
    _fmt_ratio_rate,
    _fmt_ratio_score,
    _md_cell,
    _ratio,
    _resolve_frozen_entries,
    aggregate_docs_results,
    evaluate_candidate_match,
    load_docs_eval_dataset,
    load_frozen_candidates,
    score_docs_question,
)
from .rerank_config import RerankConfig

DEFAULT_RANKING_VERSION = knowledge.RANKING_VERSION
NON_TARGET_MIN_TOPICS = 3
NON_TARGET_MAX_TOPICS = 5
NON_TARGET_TOP_K = 5


def _p95_float(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return float(ordered[index])


def _resolve_key_question_ids(
    dataset: DocsEvalDataset, key_questions: Sequence[str] | None
) -> set[str]:
    known_ids = {q.id for q in dataset.questions}
    selected = {q.id for q in dataset.questions if q.key_question}
    if key_questions:
        cleaned = [str(item).strip() for item in key_questions if str(item).strip()]
        unknown = [item for item in cleaned if item not in known_ids]
        if unknown:
            raise DocsEvalValidationError(
                f"unknown key question id(s): {', '.join(unknown)}"
            )
        selected.update(cleaned)
    return selected


def _metric_delta(
    baseline: Mapping[str, Any], rerank: Mapping[str, Any]
) -> dict[str, Any]:
    b_val = baseline.get("value")
    r_val = rerank.get("value")
    delta = (
        float(r_val) - float(b_val) if b_val is not None and r_val is not None else None
    )
    return {
        "baseline": dict(baseline),
        "rerank": dict(rerank),
        "delta": delta,
    }


def _classify_outcome(
    *,
    answerable: bool,
    baseline_first_rank: int | None,
    rerank_first_rank: int | None,
) -> str:
    if not answerable:
        return "unanswerable"
    if baseline_first_rank is None and rerank_first_rank is not None:
        return "improved"
    if baseline_first_rank is not None and rerank_first_rank is None:
        return "regressed"
    if baseline_first_rank is not None and rerank_first_rank is not None:
        if rerank_first_rank < baseline_first_rank:
            return "improved"
        if rerank_first_rank > baseline_first_rank:
            return "regressed"
    return "unchanged"


def _validate_compare_frozen_candidates(
    candidates: FrozenDocsCandidates | Mapping[str, Sequence[Mapping[str, Any]]],
    label: str,
) -> None:
    if not isinstance(candidates, FrozenDocsCandidates):
        return
    if candidates.candidate_stage != CANDIDATE_STAGE_PRE_RERANK:
        raise DocsEvalValidationError(
            f"{label} must declare candidate_stage={CANDIDATE_STAGE_PRE_RERANK!r} "
            "captured post-fusion and pre-rerank"
        )
    if candidates.rerank_applied is not False:
        raise DocsEvalValidationError(
            f"{label} must declare rerank_applied=false (un-reranked baseline)"
        )


def _sent_batch_contains_acceptable(
    question,
    candidates: Sequence[Mapping[str, Any]],
    rerank_config_obj: RerankConfig | None,
    *,
    strict_content_hash: bool,
) -> bool | None:
    if not question.answerable or rerank_config_obj is None:
        return None
    acceptable_by_ref = {item.ref: item for item in question.acceptable_passages}
    try:
        batch = rerank_client.build_rerank_inputs(
            question.question, candidates, rerank_config_obj
        )
    except Exception:  # noqa: BLE001
        return None
    for idx in batch.original_indices:
        checked = evaluate_candidate_match(
            candidates[idx],
            acceptable_by_ref,
            strict_content_hash=strict_content_hash,
        )
        if checked["matched"]:
            return True
    return False


def _evaluate_non_target_topics(
    dataset: DocsEvalDataset,
    candidates: FrozenDocsCandidates | Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    rerank_config_obj: RerankConfig | None,
    ranking_version: str,
    default_top_k: int,
    strict_content_hash: bool,
    api_key: str | None,
    transport: httpx.AsyncBaseTransport | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    _validate_compare_frozen_candidates(candidates, "non-target frozen candidates")
    frozen_by_id, source, sha256 = _resolve_frozen_entries(
        dataset,
        candidates,
        effective_project=dataset.project,
        effective_generation=dataset.generation,
        default_top_k=default_top_k,
    )

    topics: list[dict[str, Any]] = []
    status_counts: Counter[str] = Counter()
    for q in dataset.questions:
        actual_top_k = q.top_k if q.top_k is not None else default_top_k
        entry = frozen_by_id[q.id]
        baseline_hits = [dict(item) for item in entry.candidates]
        rerank_hits, outcome = rerank_client.rerank_docs_candidates(
            q.question,
            baseline_hits,
            config=rerank_config_obj,
            ranking_version=ranking_version,
            rerank_enabled=True,
            api_key=api_key,
            transport=transport,
        )

        baseline_top5 = [
            str(item.get("ref") or "") for item in baseline_hits[:NON_TARGET_TOP_K]
        ]
        rerank_top5 = [
            str(item.get("ref") or "") for item in rerank_hits[:NON_TARGET_TOP_K]
        ]
        order_changed = baseline_top5 != rerank_top5
        top1_changed = baseline_top5[:1] != rerank_top5[:1]
        top5_set_changed = set(baseline_top5) != set(rerank_top5)

        unexpected_shift = False
        baseline_rank: int | None = None
        rerank_rank: int | None = None
        if q.answerable:
            b_score = score_docs_question(
                q,
                baseline_hits,
                project=dataset.project,
                generation=dataset.generation,
                top_k=actual_top_k,
                strict_content_hash=strict_content_hash,
            )
            r_score = score_docs_question(
                q,
                rerank_hits,
                project=dataset.project,
                generation=dataset.generation,
                top_k=actual_top_k,
                strict_content_hash=strict_content_hash,
            )
            baseline_rank = b_score["first_hit_rank"]
            rerank_rank = r_score["first_hit_rank"]
            if baseline_rank is not None and (
                rerank_rank is None or rerank_rank > baseline_rank
            ):
                unexpected_shift = True
            if b_score["hit_at_5"] and not r_score["hit_at_5"]:
                unexpected_shift = True

        status_counts[outcome.status] += 1
        topics.append(
            {
                "id": q.id,
                "question": q.question,
                "category": q.category,
                "notes": q.notes,
                "top_k": actual_top_k,
                "answerable": q.answerable,
                "baseline_top5_refs": baseline_top5,
                "rerank_top5_refs": rerank_top5,
                "baseline_first_rank": baseline_rank,
                "rerank_first_rank": rerank_rank,
                "top5_order_changed": order_changed,
                "top1_changed": top1_changed,
                "top5_set_changed": top5_set_changed,
                "unexpected_shift": unexpected_shift,
                "rerank_status": outcome.status,
                "rerank_reason": outcome.reason,
                "rerank_elapsed_ms": round(outcome.elapsed_ms, 2),
            }
        )

    topic_count = len(topics)
    within_range = NON_TARGET_MIN_TOPICS <= topic_count <= NON_TARGET_MAX_TOPICS
    summary = {
        "source": dataset.source,
        "candidates_source": source,
        "candidates_sha256": sha256,
        "topic_count": topic_count,
        "recommended_range": [NON_TARGET_MIN_TOPICS, NON_TARGET_MAX_TOPICS],
        "within_recommended_range": within_range,
        "order_changed_count": sum(1 for t in topics if t["top5_order_changed"]),
        "unexpected_shift_count": sum(1 for t in topics if t["unexpected_shift"]),
        "applied_count": status_counts["applied"],
        "fallback_count": status_counts["fallback"],
        "skipped_count": status_counts["skipped"],
        "off_count": status_counts["off"],
    }
    return topics, summary


def _normalize_exact_table_regression(
    exact_table_regression: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if exact_table_regression is None:
        return {"status": "not_run", "note": "not provided"}
    status = str(exact_table_regression.get("status") or "not_run").strip().lower()
    if status not in {"pass", "fail", "not_run"}:
        raise DocsEvalValidationError(
            f"exact_table_regression.status must be pass, fail, or not_run (got {status!r})"
        )
    result = dict(exact_table_regression)
    result["status"] = status
    return result


def _evaluate_rollout_gate(
    *,
    hit5_delta: float | None,
    per_question_results: Sequence[Mapping[str, Any]],
    total_attempts: int,
    p95_ms: float,
    gate_p95_metric: str,
    baseline_timing_complete: bool,
    fallback_rate: float,
    non_target_summary: Mapping[str, Any] | None,
    exact_table: Mapping[str, Any],
    min_hit5_delta: float,
    max_p95_ms: float | None,
    max_fallback_rate: float | None,
    require_key_questions_pass: bool,
) -> dict[str, Any]:
    criteria: list[dict[str, Any]] = []
    rollback_reasons: list[str] = []
    hold_reasons: list[str] = []

    # 1. Hit@5 improvement
    if hit5_delta is None:
        criteria.append(
            {
                "name": "hit_at_5_improvement",
                "label": "前 5 命中率（Hit@5）提升",
                "status": "fail",
                "detail": "可回答题（top_k >= 5）分母为 0，无法判定 Hit@5 提升",
            }
        )
        hold_reasons.append("Hit@5 denominator is 0")
    else:
        required_op = (
            hit5_delta >= min_hit5_delta if min_hit5_delta > 0 else hit5_delta > 0.0
        )
        threshold_desc = (
            f">= {min_hit5_delta:+.4f}" if min_hit5_delta > 0 else "> +0.0000"
        )
        if required_op:
            criteria.append(
                {
                    "name": "hit_at_5_improvement",
                    "label": "前 5 命中率（Hit@5）提升",
                    "status": "pass",
                    "detail": f"delta={hit5_delta:+.4f}（要求 {threshold_desc}）",
                }
            )
        else:
            criteria.append(
                {
                    "name": "hit_at_5_improvement",
                    "label": "前 5 命中率（Hit@5）提升",
                    "status": "fail",
                    "detail": f"delta={hit5_delta:+.4f} 未达到要求 {threshold_desc}",
                }
            )
            if hit5_delta < 0:
                rollback_reasons.append(f"Hit@5 regressed ({hit5_delta:+.4f})")
            else:
                hold_reasons.append(
                    f"Hit@5 failed to improve ({hit5_delta:+.4f}, required {threshold_desc})"
                )

    # 2. Key questions (fail-closed: requires >=1 key question, zero regression, and hit met)
    key_rows = [row for row in per_question_results if row["key_question"]]
    regressed_keys = [
        row["id"] for row in key_rows if row.get("key_question_regressed")
    ]
    unmet_keys = [
        row["id"]
        for row in key_rows
        if not row.get("key_question_regressed") and not row["key_question_passed"]
    ]
    if not require_key_questions_pass:
        criteria.append(
            {
                "name": "key_questions",
                "label": "关键题无退步且命中达标",
                "status": "skipped",
                "detail": f"未开启关键题门禁（关键题数 {len(key_rows)}）",
            }
        )
        hold_reasons.append("key question check is disabled")
    elif not key_rows:
        criteria.append(
            {
                "name": "key_questions",
                "label": "关键题无退步且命中达标",
                "status": "fail",
                "detail": "未锁定任何关键题（缺少业务关键口径样本）",
            }
        )
        hold_reasons.append("no key questions provided")
    elif regressed_keys:
        criteria.append(
            {
                "name": "key_questions",
                "label": "关键题无退步且命中达标",
                "status": "fail",
                "detail": f"关键题退步：{', '.join(regressed_keys)}",
            }
        )
        rollback_reasons.append(
            f"key question(s) regressed: {', '.join(regressed_keys)}"
        )
    elif unmet_keys:
        criteria.append(
            {
                "name": "key_questions",
                "label": "关键题无退步且命中达标",
                "status": "fail",
                "detail": f"关键题未达到命中要求：{', '.join(unmet_keys)}",
            }
        )
        hold_reasons.append(
            f"key question(s) did not meet hit requirement: {', '.join(unmet_keys)}"
        )
    else:
        criteria.append(
            {
                "name": "key_questions",
                "label": "关键题无退步且命中达标",
                "status": "pass",
                "detail": f"共 {len(key_rows)} 道关键题，0 退步且全部命中",
            }
        )

    # 3. Non-target topics (fail-closed: must exist, be 3~5 topics, actually reranked, and zero unexpected shifts)
    if non_target_summary is None:
        criteria.append(
            {
                "name": "non_target_topics",
                "label": "非目标主题抽查（3~5 个）",
                "status": "skipped",
                "detail": "未提供非目标主题集",
            }
        )
        hold_reasons.append("non-target topic sample is missing")
    else:
        count = int(non_target_summary["topic_count"])
        within = bool(non_target_summary["within_recommended_range"])
        unexpected = int(non_target_summary["unexpected_shift_count"])
        applied_count = int(non_target_summary.get("applied_count", 0))
        fallback_count = int(non_target_summary.get("fallback_count", 0))
        if unexpected > 0:
            criteria.append(
                {
                    "name": "non_target_topics",
                    "label": "非目标主题抽查（3~5 个）",
                    "status": "fail",
                    "detail": f"{count} 个主题中有 {unexpected} 个出现异常排位下降",
                }
            )
            rollback_reasons.append(
                f"non-target topic(s) unexpectedly shifted ({unexpected})"
            )
        elif not within:
            criteria.append(
                {
                    "name": "non_target_topics",
                    "label": "非目标主题抽查（3~5 个）",
                    "status": "fail",
                    "detail": f"主题数 {count} 不在建议范围 3~5 内",
                }
            )
            hold_reasons.append(f"non-target topic count {count} outside 3~5")
        elif applied_count != count or fallback_count > 0:
            criteria.append(
                {
                    "name": "non_target_topics",
                    "label": "非目标主题抽查（3~5 个）",
                    "status": "fail",
                    "detail": f"非目标抽查未完整执行重排（applied={applied_count}, fallback={fallback_count}）",
                }
            )
            hold_reasons.append(
                f"non-target rerank incomplete (applied={applied_count}, fallback={fallback_count})"
            )
        else:
            criteria.append(
                {
                    "name": "non_target_topics",
                    "label": "非目标主题抽查（3~5 个）",
                    "status": "pass",
                    "detail": f"已抽查 {count} 个主题（applied={applied_count}），无异常排位下降",
                }
            )

    # 4. Exact table regression (fail-closed: must pass with evidence note)
    et_status = exact_table["status"]
    et_note = str(exact_table.get("note") or "").strip()
    if et_status == "pass" and et_note:
        criteria.append(
            {
                "name": "exact_table_regression",
                "label": "精确查表回归",
                "status": "pass",
                "detail": et_note,
            }
        )
    elif et_status == "pass":
        criteria.append(
            {
                "name": "exact_table_regression",
                "label": "精确查表回归",
                "status": "fail",
                "detail": "精确查表回归标记为 pass 但缺少本次验收证据说明（--exact-table-note）",
            }
        )
        hold_reasons.append("exact table regression pass is missing evidence note")
    elif et_status == "fail":
        criteria.append(
            {
                "name": "exact_table_regression",
                "label": "精确查表回归",
                "status": "fail",
                "detail": et_note or "failed",
            }
        )
        rollback_reasons.append("exact table lookup regression failed")
    else:
        criteria.append(
            {
                "name": "exact_table_regression",
                "label": "精确查表回归",
                "status": "skipped",
                "detail": et_note or "未运行",
            }
        )
        hold_reasons.append("exact table regression has not run")

    # 5. P95 latency budget (fail-closed: requires budget and executed attempts)
    if max_p95_ms is None:
        criteria.append(
            {
                "name": "p95_latency_budget",
                "label": "P95 延迟预算",
                "status": "skipped",
                "detail": f"实测 P95({gate_p95_metric})={p95_ms:.1f} ms（未设置上限）",
            }
        )
        hold_reasons.append("P95 latency budget is not set")
    elif total_attempts <= 0:
        criteria.append(
            {
                "name": "p95_latency_budget",
                "label": "P95 延迟预算",
                "status": "fail",
                "detail": "未发起任何重排调用（total_rerank_attempts=0），无法验证 P95 延迟预算",
            }
        )
        hold_reasons.append("no rerank attempts executed for P95 budget check")
    elif gate_p95_metric == "end_to_end" and not baseline_timing_complete:
        criteria.append(
            {
                "name": "p95_latency_budget",
                "label": "P95 延迟预算",
                "status": "fail",
                "detail": "部分重排样本缺少基线检索耗时，无法验证端到端 P95",
            }
        )
        hold_reasons.append("baseline retrieval timing missing for end-to-end P95")
    elif p95_ms <= max_p95_ms:
        criteria.append(
            {
                "name": "p95_latency_budget",
                "label": "P95 延迟预算",
                "status": "pass",
                "detail": f"实测 P95({gate_p95_metric})={p95_ms:.1f} ms <= 上限 {max_p95_ms:.1f} ms",
            }
        )
    else:
        criteria.append(
            {
                "name": "p95_latency_budget",
                "label": "P95 延迟预算",
                "status": "fail",
                "detail": f"实测 P95({gate_p95_metric})={p95_ms:.1f} ms > 上限 {max_p95_ms:.1f} ms",
            }
        )
        rollback_reasons.append(
            f"P95({gate_p95_metric}) latency {p95_ms:.1f}ms exceeded budget {max_p95_ms:.1f}ms"
        )

    # 6. Fallback rate budget (fail-closed: requires budget and executed attempts)
    if max_fallback_rate is None:
        criteria.append(
            {
                "name": "fallback_rate_budget",
                "label": "回退率预算",
                "status": "skipped",
                "detail": f"实测回退率={fallback_rate:.2%}（未设置上限）",
            }
        )
        hold_reasons.append("fallback rate budget is not set")
    elif total_attempts <= 0:
        criteria.append(
            {
                "name": "fallback_rate_budget",
                "label": "回退率预算",
                "status": "fail",
                "detail": "未发起任何重排调用（total_rerank_attempts=0），无法验证回退率预算",
            }
        )
        hold_reasons.append("no rerank attempts executed for fallback rate check")
    elif fallback_rate <= max_fallback_rate:
        criteria.append(
            {
                "name": "fallback_rate_budget",
                "label": "回退率预算",
                "status": "pass",
                "detail": f"实测回退率={fallback_rate:.2%} <= 上限 {max_fallback_rate:.2%}",
            }
        )
    else:
        criteria.append(
            {
                "name": "fallback_rate_budget",
                "label": "回退率预算",
                "status": "fail",
                "detail": f"实测回退率={fallback_rate:.2%} > 上限 {max_fallback_rate:.2%}",
            }
        )
        rollback_reasons.append(
            f"fallback rate {fallback_rate:.2%} exceeded budget {max_fallback_rate:.2%}"
        )

    if rollback_reasons:
        decision = "rollback"
    elif hold_reasons:
        decision = "hold"
    else:
        decision = "pass"

    return {
        "decision": decision,
        "thresholds": {
            "min_hit5_delta": min_hit5_delta,
            "max_p95_ms": max_p95_ms,
            "max_fallback_rate": max_fallback_rate,
            "p95_metric": gate_p95_metric,
            "require_key_questions_pass": require_key_questions_pass,
        },
        "criteria": criteria,
        "rollback_reasons": rollback_reasons,
        "hold_reasons": hold_reasons,
    }


def evaluate_docs_compare(
    dataset: DocsEvalDataset,
    candidates: FrozenDocsCandidates | Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    rerank_config_obj: RerankConfig | None,
    project: str | None = None,
    generation: str | None = None,
    default_top_k: int = DEFAULT_TOP_K,
    strict_content_hash: bool = False,
    key_questions: Sequence[str] | None = None,
    non_target_dataset: DocsEvalDataset | None = None,
    non_target_candidates: (
        FrozenDocsCandidates | Mapping[str, Sequence[Mapping[str, Any]]] | None
    ) = None,
    exact_table_regression: Mapping[str, Any] | None = None,
    min_hit5_delta: float = 0.0,
    max_p95_ms: float | None = None,
    max_fallback_rate: float | None = None,
    p95_metric: Literal["model_http", "end_to_end"] = "model_http",
    require_key_questions_pass: bool = True,
    ranking_version: str = DEFAULT_RANKING_VERSION,
    api_key: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run paired baseline-vs-rerank evaluation on identical frozen candidates."""
    if isinstance(default_top_k, bool) or not isinstance(default_top_k, int):
        raise DocsEvalValidationError("default_top_k must be an integer")
    if not MIN_TOP_K <= default_top_k <= MAX_TOP_K:
        raise DocsEvalValidationError(
            f"default_top_k must be between {MIN_TOP_K} and {MAX_TOP_K}"
        )
    if (non_target_dataset is None) != (non_target_candidates is None):
        raise DocsEvalValidationError(
            "non_target_dataset and non_target_candidates must be provided together"
        )
    if max_p95_ms is not None and max_p95_ms < 0:
        raise DocsEvalValidationError("max_p95_ms must be >= 0")
    if max_fallback_rate is not None and not 0.0 <= max_fallback_rate <= 1.0:
        raise DocsEvalValidationError("max_fallback_rate must be between 0.0 and 1.0")
    if p95_metric not in {"model_http", "end_to_end"}:
        raise DocsEvalValidationError("p95_metric must be 'model_http' or 'end_to_end'")

    _validate_compare_frozen_candidates(candidates, "frozen candidates")

    effective_project = project or dataset.project
    effective_generation = generation or dataset.generation
    key_question_ids = _resolve_key_question_ids(dataset, key_questions)
    exact_table = _normalize_exact_table_regression(exact_table_regression)

    frozen_by_id, candidates_source, candidates_sha256 = _resolve_frozen_entries(
        dataset,
        candidates,
        effective_project=effective_project,
        effective_generation=effective_generation,
        default_top_k=default_top_k,
    )

    baseline_scores: list[dict[str, Any]] = []
    rerank_scores: list[dict[str, Any]] = []
    paired_results: list[dict[str, Any]] = []
    status_counter: Counter[str] = Counter()
    reason_counter: Counter[str] = Counter()
    model_attempt_elapsed_ms: list[float] = []
    end_to_end_attempt_elapsed_ms: list[float] = []
    sent_batch_ge5_hits = 0
    policy_fingerprint = rerank_client.compute_policy_fingerprint(
        ranking_version=ranking_version,
        rerank_enabled=True,
        config=rerank_config_obj,
    )

    for q in dataset.questions:
        actual_top_k = q.top_k if q.top_k is not None else default_top_k
        entry = frozen_by_id[q.id]
        baseline_hits = [dict(item) for item in entry.candidates]

        sent_batch_covered = _sent_batch_contains_acceptable(
            q,
            baseline_hits,
            rerank_config_obj,
            strict_content_hash=strict_content_hash,
        )
        if q.answerable and actual_top_k >= 5 and sent_batch_covered:
            sent_batch_ge5_hits += 1

        b_score = score_docs_question(
            q,
            baseline_hits,
            project=effective_project,
            generation=effective_generation,
            top_k=actual_top_k,
            retrieval_error=entry.retrieval_error,
            duration_ms=entry.duration_ms or 0,
            strict_content_hash=strict_content_hash,
        )

        rerank_hits, outcome = rerank_client.rerank_docs_candidates(
            q.question,
            baseline_hits,
            config=rerank_config_obj,
            ranking_version=ranking_version,
            rerank_enabled=True,
            api_key=api_key,
            transport=transport,
        )
        r_score = score_docs_question(
            q,
            rerank_hits,
            project=effective_project,
            generation=effective_generation,
            top_k=actual_top_k,
            retrieval_error=entry.retrieval_error,
            duration_ms=round(outcome.elapsed_ms),
            strict_content_hash=strict_content_hash,
        )

        baseline_scores.append(b_score)
        rerank_scores.append(r_score)

        status_counter[outcome.status] += 1
        reason_counter[outcome.reason] += 1
        end_to_end_elapsed_ms = (
            entry.duration_ms + outcome.elapsed_ms
            if entry.duration_ms is not None
            else None
        )
        if outcome.status in {"applied", "fallback"}:
            model_attempt_elapsed_ms.append(float(outcome.elapsed_ms))
            if end_to_end_elapsed_ms is not None:
                end_to_end_attempt_elapsed_ms.append(end_to_end_elapsed_ms)

        b_rank = b_score["first_hit_rank"]
        r_rank = r_score["first_hit_rank"]
        rank_delta = (
            (b_rank - r_rank) if b_rank is not None and r_rank is not None else None
        )
        outcome_class = _classify_outcome(
            answerable=q.answerable,
            baseline_first_rank=b_rank,
            rerank_first_rank=r_rank,
        )
        is_key = q.id in key_question_ids
        if is_key:
            key_regressed = (outcome_class == "regressed") or bool(
                b_score["hit_at_5"] and not r_score["hit_at_5"]
            )
            key_hit_met = (
                (bool(r_score["hit_at_5"]) if actual_top_k >= 5 else r_rank is not None)
                if q.answerable
                else False
            )
            key_passed: bool | None = (not key_regressed) and key_hit_met
        else:
            key_regressed = None
            key_passed = None

        paired_results.append(
            {
                "id": q.id,
                "question": q.question,
                "category": q.category,
                "top_k": actual_top_k,
                "answerable": q.answerable,
                "top_k_lt_5": actual_top_k < 5,
                "key_question": is_key,
                "key_question_passed": key_passed,
                "key_question_regressed": key_regressed,
                "outcome_class": outcome_class,
                "baseline_eval_status": b_score["status"],
                "rerank_eval_status": r_score["status"],
                "baseline_first_rank": b_rank,
                "rerank_first_rank": r_rank,
                "prefix_first_hit_rank": b_score.get("prefix_first_hit_rank"),
                "prefix_covered": b_score.get("prefix_covered"),
                "sent_batch_covered": sent_batch_covered,
                "baseline_window_covered": b_score.get("window_covered"),
                "rerank_window_covered": r_score.get("window_covered"),
                "rank_delta": rank_delta,
                "baseline_reciprocal_rank": b_score["reciprocal_rank"],
                "rerank_reciprocal_rank": r_score["reciprocal_rank"],
                "baseline_hit_at_5": b_score["hit_at_5"],
                "rerank_hit_at_5": r_score["hit_at_5"],
                "baseline_refs": list(b_score["retrieved_refs"]),
                "rerank_refs": list(r_score["retrieved_refs"]),
                "baseline_duration_ms": entry.duration_ms,
                "rerank_status": outcome.status,
                "rerank_reason": outcome.reason,
                "rerank_model": outcome.model,
                "rerank_candidate_count": outcome.candidate_count,
                "rerank_elapsed_ms": round(outcome.elapsed_ms, 2),
                "end_to_end_elapsed_ms": (
                    round(end_to_end_elapsed_ms, 2)
                    if end_to_end_elapsed_ms is not None
                    else None
                ),
            }
        )

    baseline_agg = aggregate_docs_results(baseline_scores)
    rerank_agg = aggregate_docs_results(rerank_scores)

    b_metrics = baseline_agg["metrics"]
    r_metrics = rerank_agg["metrics"]
    ge5_questions = b_metrics["questions"]
    sent_batch_ratio = _ratio(sent_batch_ge5_hits, ge5_questions)
    paired_metrics = {
        "cohort": "answerable_top_k_ge_5",
        "questions": ge5_questions,
        "fusion_prefix_coverage": dict(b_metrics["fusion_prefix_coverage"]),
        "sent_batch_coverage": sent_batch_ratio,
        "window_coverage": _metric_delta(
            b_metrics["window_coverage"], r_metrics["window_coverage"]
        ),
        "candidate_coverage": _metric_delta(
            b_metrics["candidate_coverage"], r_metrics["candidate_coverage"]
        ),
        "hit_at_5": _metric_delta(b_metrics["hit_at_5"], r_metrics["hit_at_5"]),
        "mrr": _metric_delta(b_metrics["mrr"], r_metrics["mrr"]),
        "baseline": b_metrics,
        "rerank": r_metrics,
    }

    total_attempts = status_counter["applied"] + status_counter["fallback"]
    fallback_count = status_counter["fallback"]
    fallback_rate = (fallback_count / total_attempts) if total_attempts > 0 else 0.0
    model_http_p95_ms = _p95_float(model_attempt_elapsed_ms)
    model_http_mean_ms = (
        sum(model_attempt_elapsed_ms) / len(model_attempt_elapsed_ms)
        if model_attempt_elapsed_ms
        else 0.0
    )
    end_to_end_p95_ms = _p95_float(end_to_end_attempt_elapsed_ms)
    end_to_end_mean_ms = (
        sum(end_to_end_attempt_elapsed_ms) / len(end_to_end_attempt_elapsed_ms)
        if end_to_end_attempt_elapsed_ms
        else 0.0
    )
    gate_p95_ms = end_to_end_p95_ms if p95_metric == "end_to_end" else model_http_p95_ms
    gate_mean_ms = (
        end_to_end_mean_ms if p95_metric == "end_to_end" else model_http_mean_ms
    )

    reliability = {
        "total_questions": len(paired_results),
        "total_rerank_attempts": total_attempts,
        "fallback_count": fallback_count,
        "fallback_rate": fallback_rate,
        "gate_p95_metric": p95_metric,
        "p95_ms": gate_p95_ms,
        "mean_ms": gate_mean_ms,
        "model_http_p95_ms": model_http_p95_ms,
        "model_http_mean_ms": model_http_mean_ms,
        "end_to_end_p95_ms": end_to_end_p95_ms,
        "end_to_end_mean_ms": end_to_end_mean_ms,
        "baseline_retrieval_timing_available": bool(end_to_end_attempt_elapsed_ms),
        "baseline_retrieval_timing_samples": len(end_to_end_attempt_elapsed_ms),
        "status_counts": {
            "applied": status_counter["applied"],
            "fallback": status_counter["fallback"],
            "skipped": status_counter["skipped"],
            "off": status_counter["off"],
        },
        "reason_counts": dict(sorted(reason_counter.items())),
    }

    non_target_topics: list[dict[str, Any]] = []
    non_target_summary: dict[str, Any] | None = None
    if non_target_dataset is not None and non_target_candidates is not None:
        non_target_topics, non_target_summary = _evaluate_non_target_topics(
            non_target_dataset,
            non_target_candidates,
            rerank_config_obj=rerank_config_obj,
            ranking_version=ranking_version,
            default_top_k=default_top_k,
            strict_content_hash=strict_content_hash,
            api_key=api_key,
            transport=transport,
        )

    rollout_gate = _evaluate_rollout_gate(
        hit5_delta=paired_metrics["hit_at_5"]["delta"],
        per_question_results=paired_results,
        total_attempts=total_attempts,
        p95_ms=gate_p95_ms,
        gate_p95_metric=p95_metric,
        baseline_timing_complete=len(end_to_end_attempt_elapsed_ms) == total_attempts,
        fallback_rate=fallback_rate,
        non_target_summary=non_target_summary,
        exact_table=exact_table,
        min_hit5_delta=min_hit5_delta,
        max_p95_ms=max_p95_ms,
        max_fallback_rate=max_fallback_rate,
        require_key_questions_pass=require_key_questions_pass,
    )

    current_time = now or datetime.now(UTC)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=UTC)
    else:
        current_time = current_time.astimezone(UTC)

    outcome_counts = Counter(row["outcome_class"] for row in paired_results)

    return {
        "schema_version": 1,
        "generated_at": current_time.isoformat(),
        "mode": "docs_rerank_paired_comparison",
        "project": effective_project,
        "generation": effective_generation,
        "source": dataset.source,
        "dataset_sha256": dataset.sha256,
        "candidates_source": candidates_source,
        "candidates_sha256": candidates_sha256,
        "default_top_k": default_top_k,
        "strict_content_hash": strict_content_hash,
        "ranking_version": ranking_version,
        "policy_fingerprint": policy_fingerprint,
        "rerank_config": {
            "url": rerank_config_obj.url if rerank_config_obj else None,
            "model": rerank_config_obj.model if rerank_config_obj else None,
            "timeout_seconds": (
                rerank_config_obj.timeout_seconds if rerank_config_obj else None
            ),
            "concurrency": rerank_config_obj.concurrency if rerank_config_obj else None,
            "max_candidates": (
                rerank_config_obj.max_candidates if rerank_config_obj else None
            ),
            "query_max_tokens": (
                rerank_config_obj.query_max_tokens if rerank_config_obj else None
            ),
            "passage_max_tokens": (
                rerank_config_obj.passage_max_tokens if rerank_config_obj else None
            ),
            "batch_max_tokens": (
                rerank_config_obj.batch_max_tokens if rerank_config_obj else None
            ),
        },
        "counts": {
            **baseline_agg["counts"],
            "key_questions": len(key_question_ids),
            "improved": outcome_counts["improved"],
            "regressed": outcome_counts["regressed"],
            "unchanged": outcome_counts["unchanged"],
        },
        "metrics": paired_metrics,
        "top_k_lt_5": {
            "baseline": baseline_agg["top_k_lt_5"],
            "rerank": rerank_agg["top_k_lt_5"],
            "mrr_delta": _metric_delta(
                baseline_agg["top_k_lt_5"]["mrr"], rerank_agg["top_k_lt_5"]["mrr"]
            )["delta"],
        },
        "unanswerable": {
            "baseline": baseline_agg["unanswerable"],
            "rerank": rerank_agg["unanswerable"],
        },
        "reliability": reliability,
        "non_target": {
            "summary": non_target_summary,
            "topics": non_target_topics,
        },
        "exact_table_regression": exact_table,
        "rollout_gate": rollout_gate,
        "results": paired_results,
    }


def _fmt_delta_rate(delta: float | None) -> str:
    if delta is None:
        return "N/A"
    return f"{delta:+.2%}"


def _fmt_delta_score(delta: float | None) -> str:
    if delta is None:
        return "N/A"
    return f"{delta:+.4f}"


def _outcome_label(outcome_class: str) -> str:
    return {
        "improved": "提升",
        "regressed": "退步",
        "unchanged": "持平",
        "unanswerable": "无答案",
    }.get(outcome_class, outcome_class)


def render_docs_compare_markdown(report: Mapping[str, Any]) -> str:
    """Render structured Markdown report for paired docs rerank evaluation."""
    metrics = report["metrics"]
    prefix_cov = metrics.get("fusion_prefix_coverage")
    sent_cov = metrics.get("sent_batch_coverage")
    win_cov = metrics.get("window_coverage") or metrics["candidate_coverage"]
    hit5 = metrics["hit_at_5"]
    mrr = metrics["mrr"]
    reliability = report["reliability"]
    gate = report["rollout_gate"]
    counts = report["counts"]
    rerank_cfg = report.get("rerank_config") or {}

    lines = [
        "# 文档重排成对对照评测报告",
        "",
        f"- 生成时间：{report.get('generated_at', '')}",
        f"- 项目：{report.get('project', '')}",
        f"- 知识代：{report.get('generation', '')}",
        f"- 题集：{report.get('source') or ''}",
        f"- 候选快照：{report.get('candidates_source') or ''}",
        f"- 重排模型：{rerank_cfg.get('model') or '—'}",
        f"- 策略指纹：`{report.get('policy_fingerprint', '')}`",
        "",
        f"## 灰度门禁结论：`{gate['decision']}`",
        "",
        "| 检查项 | 状态 | 说明 |",
        "| --- | --- | --- |",
    ]
    for item in gate["criteria"]:
        lines.append(
            f"| {_md_cell(item['label'])} | `{item['status']}` | {_md_cell(item['detail'])} |"
        )

    lines.extend(
        [
            "",
            "## 可回答题成对指标对照（top_k >= 5）",
            "",
            f"- 分母（可回答且 top_k >= 5）：{metrics['questions']} 题；提升 {counts['improved']}、退步 {counts['regressed']}、持平 {counts['unchanged']}",
            "",
            "| 指标 | 基线（Baseline） | 重排（Rerank） | 差值（Delta） |",
            "| --- | --- | --- | --- |",
        ]
    )
    if prefix_cov is not None:
        lines.append(
            f"| 融合前缀覆盖率（fusion_prefix_coverage） | {_fmt_ratio_rate(prefix_cov)} | {_fmt_ratio_rate(prefix_cov)} | — |"
        )
    if sent_cov is not None:
        lines.append(
            f"| 送排批次覆盖率（sent_batch_coverage） | — | {_fmt_ratio_rate(sent_cov)} | — |"
        )
    lines.extend(
        [
            f"| 返回窗口覆盖率（window_coverage / [:top_k]） | {_fmt_ratio_rate(win_cov['baseline'])} | {_fmt_ratio_rate(win_cov['rerank'])} | {_fmt_delta_rate(win_cov['delta'])} |",
            f"| 前 5 命中率（Hit@5） | {_fmt_ratio_rate(hit5['baseline'])} | {_fmt_ratio_rate(hit5['rerank'])} | {_fmt_delta_rate(hit5['delta'])} |",
            f"| 平均倒数排名（MRR） | {_fmt_ratio_score(mrr['baseline'])} | {_fmt_ratio_score(mrr['rerank'])} | {_fmt_delta_score(mrr['delta'])} |",
            "",
            "## 重排耗时与可靠性",
            "",
            "| 指标 | 值 |",
            "| --- | --- |",
            f"| 总题数 / 发起重排次数 | {reliability['total_questions']} / {reliability['total_rerank_attempts']} |",
            f"| 回退次数 / 回退率 | {reliability['fallback_count']} / {reliability['fallback_rate']:.2%} |",
            f"| 门禁 P95 口径 / 均值 / P95 | `{reliability.get('gate_p95_metric', 'model_http')}` / {reliability['mean_ms']:.1f} ms / {reliability['p95_ms']:.1f} ms |",
            f"| 模型 HTTP+解析 均值 / P95 | {reliability.get('model_http_mean_ms', reliability['mean_ms']):.1f} ms / {reliability.get('model_http_p95_ms', reliability['p95_ms']):.1f} ms |",
            f"| 端到端估算（基线检索+重排）均值 / P95 | {reliability.get('end_to_end_mean_ms', reliability['mean_ms']):.1f} ms / {reliability.get('end_to_end_p95_ms', reliability['p95_ms']):.1f} ms |",
            f"| 状态计数（applied / fallback / skipped / off） | {reliability['status_counts']['applied']} / {reliability['status_counts']['fallback']} / {reliability['status_counts']['skipped']} / {reliability['status_counts']['off']} |",
            f"| 原因分布 | {', '.join(f'{k}={v}' for k, v in reliability['reason_counts'].items()) or '—'} |",
            "",
            "## top_k < 5 与无答案题单独统计",
            "",
        ]
    )

    lt5_b = report["top_k_lt_5"]["baseline"]
    lt5_r = report["top_k_lt_5"]["rerank"]
    unans = report["unanswerable"]["rerank"]
    lines.extend(
        [
            f"- `top_k < 5` 题数：{lt5_b['total_questions']}（可回答 {lt5_b['answerable_questions']}），基线 MRR={_fmt_ratio_score(lt5_b['mrr'])}，重排 MRR={_fmt_ratio_score(lt5_r['mrr'])}（不计入 Hit@5 与主 MRR 分母）",
            f"- 无答案题数：{unans['questions']}（零召回 {unans['zero_hit_questions']}，有命中 {unans['questions_with_hits']}，不计入可回答分母）",
            "",
            "## 逐题成对明细",
            "",
            "| 题号 | 关键题 | 变化 | 基线首命中 | 重排首命中 | 排名变化 | 重排状态 | 基线有序 ref | 重排有序 ref |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for row in report["results"]:
        key_text = (
            "是（通过）"
            if row["key_question"] and row["key_question_passed"]
            else ("是（退步）" if row["key_question"] else "否")
        )
        b_rank = (
            str(row["baseline_first_rank"])
            if row["baseline_first_rank"] is not None
            else "—"
        )
        r_rank = (
            str(row["rerank_first_rank"])
            if row["rerank_first_rank"] is not None
            else "—"
        )
        r_delta = f"{row['rank_delta']:+d}" if row["rank_delta"] is not None else "—"
        b_refs = "；".join(_md_cell(ref) for ref in row["baseline_refs"]) or "—"
        r_refs = "；".join(_md_cell(ref) for ref in row["rerank_refs"]) or "—"
        lines.append(
            f"| {_md_cell(row['id'])} | {key_text} | {_outcome_label(row['outcome_class'])} | "
            f"{b_rank} | {r_rank} | {r_delta} | `{row['rerank_status']}:{row['rerank_reason']}` | "
            f"{b_refs} | {r_refs} |"
        )

    lines.extend(["", "## 非目标主题抽查（前 5 条对照）", ""])
    non_target = report["non_target"]
    if not non_target["topics"]:
        lines.append("未提供非目标主题集。")
    else:
        summary = non_target["summary"]
        lines.extend(
            [
                f"- 抽查主题数：{summary['topic_count']}（建议 3~5 个），前 5 顺序变化：{summary['order_changed_count']}，异常排位下降：{summary['unexpected_shift_count']}",
                "",
                "| 题号 | 主题问题 | 顺序变化 | 异常下降 | 基线 Top-5 | 重排 Top-5 |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for topic in non_target["topics"]:
            b_top5 = (
                "；".join(_md_cell(ref) for ref in topic["baseline_top5_refs"]) or "—"
            )
            r_top5 = (
                "；".join(_md_cell(ref) for ref in topic["rerank_top5_refs"]) or "—"
            )
            lines.append(
                f"| {_md_cell(topic['id'])} | {_md_cell(topic['question'])} | "
                f"{'是' if topic['top5_order_changed'] else '否'} | "
                f"{'是' if topic['unexpected_shift'] else '否'} | {b_top5} | {r_top5} |"
            )

    et = report["exact_table_regression"]
    lines.extend(
        [
            "",
            "## 精确查表回归",
            "",
            f"- 状态：`{et['status']}`",
            f"- 说明：{_md_cell(et.get('note') or '—')}",
            "",
            "## 单项目灰度与回滚记录模板",
            "",
            "| 记录项 | 填写内容 |",
            "| --- | --- |",
            "| 获准灰度数仓项目（warehouse） | `<project_id>` |",
            "| 知识代（generation） | `<generation>` |",
            "| 离线留出集版本 / 哈希 | `<dataset_sha256>` |",
            "| 灰度开启时间 / 观察窗口 | `<YYYY-MM-DD HH:MM UTC ~ YYYY-MM-DD HH:MM UTC>` |",
            "| 线上 Hit@5 / 关键题 / 查表回归 | `<pass/fail + 实测值>` |",
            "| 线上 P95 延迟 / 回退率 | `<p95_ms / fallback_rate>` |",
            "| 最终结论（启用扩大 / 回滚关闭） | `<enable / rollback>` |",
            "| 签字人（业务 / 平台） | `<business_owner / ops_owner>` |",
        ]
    )

    return "\n".join(lines).rstrip() + "\n"


def write_docs_compare_reports(
    report: Mapping[str, Any], prefix: str | Path
) -> tuple[Path, Path]:
    """Atomically write Markdown and JSON reports for paired docs comparison."""
    markdown, payload = _report_paths(prefix)
    _atomic_write(
        payload, json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )
    _atomic_write(markdown, render_docs_compare_markdown(report))
    return markdown, payload


def _parse_key_questions_arg(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    return [item.strip() for item in raw.split(",") if item.strip()]


def _build_rerank_config_from_args(args: Any) -> RerankConfig:
    return rerank_config.rerank_config_from_values(
        {
            rerank_config.RERANK_URL_KEY: args.rerank_url,
            rerank_config.RERANK_MODEL_KEY: args.rerank_model,
            rerank_config.RERANK_TIMEOUT_SECONDS_KEY: args.timeout,
            rerank_config.RERANK_CONCURRENCY_KEY: args.concurrency,
            rerank_config.RERANK_MAX_CANDIDATES_KEY: args.max_candidates,
            rerank_config.RERANK_QUERY_MAX_TOKENS_KEY: args.query_max_tokens,
            rerank_config.RERANK_PASSAGE_MAX_TOKENS_KEY: args.passage_max_tokens,
            rerank_config.RERANK_BATCH_MAX_TOKENS_KEY: args.batch_max_tokens,
        },
        require_configured=True,
    )


def run_compare_cli(args: Any) -> int:
    """Execute the `semantica-dataagent eval-docs-compare` CLI command."""
    if not MIN_TOP_K <= args.top_k <= MAX_TOP_K:
        raise SystemExit(f"--top-k must be between {MIN_TOP_K} and {MAX_TOP_K}")

    non_target_q = getattr(args, "non_target_questions", None)
    non_target_c = getattr(args, "non_target_candidates", None)
    if (non_target_q is None) != (non_target_c is None):
        print(
            "eval-docs-compare failed: --non-target-questions and "
            "--non-target-candidates must be provided together",
            file=sys.stderr,
        )
        return 1

    try:
        dataset = load_docs_eval_dataset(args.questions)
        frozen = load_frozen_candidates(args.candidates)
        non_target_ds = (
            load_docs_eval_dataset(non_target_q) if non_target_q is not None else None
        )
        non_target_fc = (
            load_frozen_candidates(non_target_c) if non_target_c is not None else None
        )
        exact_table = {
            "status": getattr(args, "exact_table_status", "not_run"),
            "note": getattr(args, "exact_table_note", None) or "",
        }
        cfg = _build_rerank_config_from_args(args)
        report = evaluate_docs_compare(
            dataset,
            frozen,
            rerank_config_obj=cfg,
            project=getattr(args, "project", None) or dataset.project,
            generation=getattr(args, "generation", None) or dataset.generation,
            default_top_k=args.top_k,
            strict_content_hash=bool(getattr(args, "strict_content_hash", False)),
            key_questions=_parse_key_questions_arg(
                getattr(args, "key_questions", None)
            ),
            non_target_dataset=non_target_ds,
            non_target_candidates=non_target_fc,
            exact_table_regression=exact_table,
            min_hit5_delta=float(getattr(args, "min_hit5_delta", 0.0)),
            max_p95_ms=getattr(args, "max_p95_ms", None),
            max_fallback_rate=getattr(args, "max_fallback_rate", None),
            p95_metric=getattr(args, "p95_metric", "model_http"),
            require_key_questions_pass=bool(
                getattr(args, "require_key_questions_pass", True)
            ),
        )
        markdown, payload = write_docs_compare_reports(report, args.report)
    except (DocsEvalError, OSError, ValueError) as exc:
        print(f"eval-docs-compare failed: {exc}", file=sys.stderr)
        return 1

    hit5 = report["metrics"]["hit_at_5"]
    rel = report["reliability"]
    gate = report["rollout_gate"]
    print(
        f"eval-docs-compare project={report['project']} generation={report['generation']} "
        f"hit@5_baseline={_fmt_ratio_rate(hit5['baseline'])} "
        f"hit@5_rerank={_fmt_ratio_rate(hit5['rerank'])} "
        f"delta={_fmt_delta_rate(hit5['delta'])} "
        f"p95_ms={rel['p95_ms']:.1f} fallback_rate={rel['fallback_rate']:.2%} "
        f"gate={gate['decision']}"
    )
    print(f"report markdown: {markdown}")
    print(f"report json: {payload}")
    return 0
