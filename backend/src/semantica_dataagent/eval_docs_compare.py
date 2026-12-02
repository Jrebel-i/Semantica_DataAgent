"""Paired offline comparison harness and rollout gate for warehouse docs rerank (#485)."""

from __future__ import annotations

import json
import math
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from . import knowledge, rerank_client, rerank_config
from .eval import _atomic_write, _report_paths
from .eval_docs import (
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
    _resolve_frozen_entries,
    aggregate_docs_results,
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


def _evaluate_non_target_topics(
    dataset: DocsEvalDataset,
    candidates: FrozenDocsCandidates | Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    rerank_config_obj: RerankConfig | None,
    ranking_version: str,
    default_top_k: int,
    strict_content_hash: bool,
    api_key: str | None,
    transport: httpx.BaseTransport | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    frozen_by_id, source, sha256 = _resolve_frozen_entries(
        dataset,
        candidates,
        effective_project=dataset.project,
        effective_generation=dataset.generation,
        default_top_k=default_top_k,
    )

    topics: list[dict[str, Any]] = []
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
    p95_ms: float,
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

    # 2. Key questions
    key_rows = [row for row in per_question_results if row["key_question"]]
    regressed_keys = [row["id"] for row in key_rows if not row["key_question_passed"]]
    if not require_key_questions_pass:
        criteria.append(
            {
                "name": "key_questions",
                "label": "关键题无退步",
                "status": "skipped",
                "detail": f"未强制校验（关键题数 {len(key_rows)}）",
            }
        )
    elif regressed_keys:
        criteria.append(
            {
                "name": "key_questions",
                "label": "关键题无退步",
                "status": "fail",
                "detail": f"关键题退步：{', '.join(regressed_keys)}",
            }
        )
        rollback_reasons.append(
            f"key question(s) regressed: {', '.join(regressed_keys)}"
        )
    else:
        criteria.append(
            {
                "name": "key_questions",
                "label": "关键题无退步",
                "status": "pass",
                "detail": f"共 {len(key_rows)} 道关键题，0 退步",
            }
        )

    # 3. Non-target topics
    if non_target_summary is None:
        criteria.append(
            {
                "name": "non_target_topics",
                "label": "非目标主题抽查（3~5 个）",
                "status": "skipped",
                "detail": "未提供非目标主题集",
            }
        )
    else:
        count = int(non_target_summary["topic_count"])
        within = bool(non_target_summary["within_recommended_range"])
        unexpected = int(non_target_summary["unexpected_shift_count"])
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
        else:
            criteria.append(
                {
                    "name": "non_target_topics",
                    "label": "非目标主题抽查（3~5 个）",
                    "status": "pass",
                    "detail": f"已抽查 {count} 个主题，无异常排位下降",
                }
            )

    # 4. Exact table regression
    et_status = exact_table["status"]
    if et_status == "pass":
        criteria.append(
            {
                "name": "exact_table_regression",
                "label": "精确查表回归",
                "status": "pass",
                "detail": str(exact_table.get("note") or "passed"),
            }
        )
    elif et_status == "fail":
        criteria.append(
            {
                "name": "exact_table_regression",
                "label": "精确查表回归",
                "status": "fail",
                "detail": str(exact_table.get("note") or "failed"),
            }
        )
        rollback_reasons.append("exact table lookup regression failed")
    else:
        criteria.append(
            {
                "name": "exact_table_regression",
                "label": "精确查表回归",
                "status": "skipped",
                "detail": str(exact_table.get("note") or "未运行"),
            }
        )

    # 5. P95 latency budget
    if max_p95_ms is None:
        criteria.append(
            {
                "name": "p95_latency_budget",
                "label": "P95 延迟预算",
                "status": "skipped",
                "detail": f"实测 P95={p95_ms:.1f} ms（未设置上限）",
            }
        )
    elif p95_ms <= max_p95_ms:
        criteria.append(
            {
                "name": "p95_latency_budget",
                "label": "P95 延迟预算",
                "status": "pass",
                "detail": f"实测 P95={p95_ms:.1f} ms <= 上限 {max_p95_ms:.1f} ms",
            }
        )
    else:
        criteria.append(
            {
                "name": "p95_latency_budget",
                "label": "P95 延迟预算",
                "status": "fail",
                "detail": f"实测 P95={p95_ms:.1f} ms > 上限 {max_p95_ms:.1f} ms",
            }
        )
        rollback_reasons.append(
            f"P95 latency {p95_ms:.1f}ms exceeded budget {max_p95_ms:.1f}ms"
        )

    # 6. Fallback rate budget
    if max_fallback_rate is None:
        criteria.append(
            {
                "name": "fallback_rate_budget",
                "label": "回退率预算",
                "status": "skipped",
                "detail": f"实测回退率={fallback_rate:.2%}（未设置上限）",
            }
        )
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
    require_key_questions_pass: bool = True,
    ranking_version: str = DEFAULT_RANKING_VERSION,
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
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
    attempt_elapsed_ms: list[float] = []
    policy_fingerprint = rerank_client.compute_policy_fingerprint(
        ranking_version=ranking_version,
        rerank_enabled=True,
        config=rerank_config_obj,
    )

    for q in dataset.questions:
        actual_top_k = q.top_k if q.top_k is not None else default_top_k
        entry = frozen_by_id[q.id]
        baseline_hits = [dict(item) for item in entry.candidates]

        b_score = score_docs_question(
            q,
            baseline_hits,
            project=effective_project,
            generation=effective_generation,
            top_k=actual_top_k,
            retrieval_error=entry.retrieval_error,
            duration_ms=entry.duration_ms,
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
        if outcome.status in {"applied", "fallback"}:
            attempt_elapsed_ms.append(float(outcome.elapsed_ms))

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
        key_passed = (outcome_class != "regressed") if is_key else None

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
                "outcome_class": outcome_class,
                "baseline_eval_status": b_score["status"],
                "rerank_eval_status": r_score["status"],
                "baseline_first_rank": b_rank,
                "rerank_first_rank": r_rank,
                "rank_delta": rank_delta,
                "baseline_reciprocal_rank": b_score["reciprocal_rank"],
                "rerank_reciprocal_rank": r_score["reciprocal_rank"],
                "baseline_hit_at_5": b_score["hit_at_5"],
                "rerank_hit_at_5": r_score["hit_at_5"],
                "baseline_refs": list(b_score["retrieved_refs"]),
                "rerank_refs": list(r_score["retrieved_refs"]),
                "rerank_status": outcome.status,
                "rerank_reason": outcome.reason,
                "rerank_model": outcome.model,
                "rerank_candidate_count": outcome.candidate_count,
                "rerank_elapsed_ms": round(outcome.elapsed_ms, 2),
            }
        )

    baseline_agg = aggregate_docs_results(baseline_scores)
    rerank_agg = aggregate_docs_results(rerank_scores)

    b_metrics = baseline_agg["metrics"]
    r_metrics = rerank_agg["metrics"]
    paired_metrics = {
        "cohort": "answerable_top_k_ge_5",
        "questions": b_metrics["questions"],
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
    p95_ms = _p95_float(attempt_elapsed_ms)
    mean_ms = (
        sum(attempt_elapsed_ms) / len(attempt_elapsed_ms) if attempt_elapsed_ms else 0.0
    )

    reliability = {
        "total_questions": len(paired_results),
        "total_rerank_attempts": total_attempts,
        "fallback_count": fallback_count,
        "fallback_rate": fallback_rate,
        "p95_ms": p95_ms,
        "mean_ms": mean_ms,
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
        p95_ms=p95_ms,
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
    cov = metrics["candidate_coverage"]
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
            f"| 候选覆盖率（candidate_coverage） | {_fmt_ratio_rate(cov['baseline'])} | {_fmt_ratio_rate(cov['rerank'])} | {_fmt_delta_rate(cov['delta'])} |",
            f"| 前 5 命中率（Hit@5） | {_fmt_ratio_rate(hit5['baseline'])} | {_fmt_ratio_rate(hit5['rerank'])} | {_fmt_delta_rate(hit5['delta'])} |",
            f"| 平均倒数排名（MRR） | {_fmt_ratio_score(mrr['baseline'])} | {_fmt_ratio_score(mrr['rerank'])} | {_fmt_delta_score(mrr['delta'])} |",
            "",
            "## 重排耗时与可靠性",
            "",
            "| 指标 | 值 |",
            "| --- | --- |",
            f"| 总题数 / 发起重排次数 | {reliability['total_questions']} / {reliability['total_rerank_attempts']} |",
            f"| 回退次数 / 回退率 | {reliability['fallback_count']} / {reliability['fallback_rate']:.2%} |",
            f"| 均值耗时 / P95 耗时 | {reliability['mean_ms']:.1f} ms / {reliability['p95_ms']:.1f} ms |",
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
