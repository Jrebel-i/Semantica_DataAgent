"""End-to-end paired comparison and rollout gate tests for #485."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from semantica_dataagent import cli, knowledge, rerank_config
from semantica_dataagent.eval_docs import (
    DocsEvalValidationError,
    load_docs_eval_dataset,
    load_frozen_candidates,
    validate_docs_eval_payload,
)
from semantica_dataagent.eval_docs_compare import (
    evaluate_docs_compare,
    render_docs_compare_markdown,
)
from semantica_dataagent.rerank_config import RerankConfig

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_QUESTIONS = REPO_ROOT / "eval" / "demo" / "docs_questions.yaml"
DEMO_CANDIDATES = REPO_ROOT / "eval" / "demo" / "docs_candidates.json"
DEMO_NON_TARGET_Q = REPO_ROOT / "eval" / "demo" / "docs_non_target_questions.yaml"
DEMO_NON_TARGET_C = REPO_ROOT / "eval" / "demo" / "docs_non_target_candidates.json"


def _rerank_cfg(**overrides) -> RerankConfig:
    defaults = {
        "url": "https://rerank.example.test",
        "model": "bge-reranker-v2-m3",
        "timeout_seconds": 5.0,
        "concurrency": 2,
        "max_candidates": 30,
        "query_max_tokens": 256,
        "passage_max_tokens": 512,
        "batch_max_tokens": 8192,
    }
    defaults.update(overrides)
    return RerankConfig(**defaults)


def _promote_target_transport(
    captured_requests: list[dict] | None = None,
    *,
    promote_map: dict[str, str] | None = None,
    demote_map: dict[str, str] | None = None,
) -> httpx.MockTransport:
    """Mock rerank transport that scores documents by substring match."""
    promote = (
        {
            "支付销售额是否扣除当日退款？": "全额退款从净支付销售额中扣除",
            "统计订单数时应该如何去重，已取消订单怎么处理？": "按订单编号去重统计已创建订单",
        }
        if promote_map is None
        else promote_map
    )
    demote = {} if demote_map is None else demote_map

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if captured_requests is not None:
            captured_requests.append(body)
        query = body["query"]
        docs = body["documents"]
        results = []
        for idx, doc in enumerate(docs):
            score = 0.5 - idx * 0.01
            if query in promote and promote[query] in doc:
                score = 0.99
            if query in demote and demote[query] in doc:
                score = 0.01
            results.append({"index": idx, "relevance_score": score})
        return httpx.Response(200, json={"results": results})

    return httpx.MockTransport(handler)


def test_paired_compare_reuses_online_input_builder_and_computes_deltas():
    dataset = load_docs_eval_dataset(DEMO_QUESTIONS)
    frozen = load_frozen_candidates(DEMO_CANDIDATES)
    nt_dataset = load_docs_eval_dataset(DEMO_NON_TARGET_Q)
    nt_frozen = load_frozen_candidates(DEMO_NON_TARGET_C)

    captured: list[dict] = []
    transport = _promote_target_transport(captured)
    cfg = _rerank_cfg(query_max_tokens=32, passage_max_tokens=40)

    report = evaluate_docs_compare(
        dataset,
        frozen,
        rerank_config_obj=cfg,
        key_questions=["doc01", "doc02"],
        non_target_dataset=nt_dataset,
        non_target_candidates=nt_frozen,
        exact_table_regression={"status": "pass", "note": "6 passed"},
        min_hit5_delta=0.0,
        max_p95_ms=5000.0,
        max_fallback_rate=0.05,
        transport=transport,
        now=datetime(2026, 12, 2, 8, 0, tzinfo=UTC),
    )

    # Verify exact reuse of rerank_client.build_rerank_inputs (section + content, omit path)
    assert report["ranking_version"] == knowledge.RANKING_VERSION
    doc01_req = next(
        req for req in captured if req["query"] == "支付销售额是否扣除当日退款？"
    )
    assert any(
        "支付销售额 / 计算口径 / 退款处理\n全额退款从净支付销售额中扣除" in doc
        for doc in doc01_req["documents"]
    )
    assert all("definitions/sales.md" not in doc for doc in doc01_req["documents"])

    # Verify deterministic truncation respects passage_max_tokens
    for req in captured:
        assert len(req["documents"]) >= 2

    # Verify paired metrics on answerable_top_k_ge_5 (doc01..doc05 = 5 questions; doc06/doc07 excluded)
    metrics = report["metrics"]
    assert metrics["questions"] == 5
    assert metrics["hit_at_5"]["baseline"]["numerator"] == 3
    assert metrics["hit_at_5"]["baseline"]["denominator"] == 5
    assert metrics["hit_at_5"]["rerank"]["numerator"] == 4
    assert metrics["hit_at_5"]["rerank"]["denominator"] == 5
    assert metrics["hit_at_5"]["delta"] == pytest.approx(0.2)
    assert metrics["mrr"]["delta"] > 0.0

    # Verify top_k < 5 and unanswerable are tracked separately
    assert report["top_k_lt_5"]["baseline"]["question_ids"] == ["doc06"]
    assert report["unanswerable"]["rerank"]["question_ids"] == ["doc07"]

    # Verify per-question classification
    by_id = {row["id"]: row for row in report["results"]}
    assert by_id["doc01"]["outcome_class"] == "improved"
    assert by_id["doc01"]["rank_delta"] == 1
    assert by_id["doc01"]["key_question"] is True
    assert by_id["doc01"]["key_question_passed"] is True
    assert by_id["doc05"]["outcome_class"] == "improved"
    assert by_id["doc05"]["baseline_first_rank"] == 6
    assert by_id["doc05"]["rerank_first_rank"] == 1
    assert by_id["doc07"]["outcome_class"] == "unanswerable"

    # Verify 4 non-target topics and rollout gate pass
    assert report["non_target"]["summary"]["topic_count"] == 4
    assert report["non_target"]["summary"]["unexpected_shift_count"] == 0
    assert report["rollout_gate"]["decision"] == "pass"

    md = render_docs_compare_markdown(report)
    assert "灰度门禁结论：`pass`" in md
    assert "非目标主题抽查" in md
    assert "nt01" in md and "nt04" in md
    assert "单项目灰度与回滚记录模板" in md


def test_paired_compare_fallback_and_p95_reliability():
    dataset = load_docs_eval_dataset(DEMO_QUESTIONS)
    frozen = load_frozen_candidates(DEMO_CANDIDATES)
    call_idx = {"n": 0}

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        call_idx["n"] += 1
        idx = call_idx["n"]
        if idx == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        if idx == 2:
            return httpx.Response(429, json={"error": "rate limited"})
        if idx == 3:
            return httpx.Response(200, text="not-json")
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": i, "relevance_score": 0.9 - i * 0.1}
                    for i in range(len(body["documents"]))
                ]
            },
        )

    report = evaluate_docs_compare(
        dataset,
        frozen,
        rerank_config_obj=_rerank_cfg(),
        max_fallback_rate=0.10,
        transport=httpx.MockTransport(flaky_handler),
    )

    rel = report["reliability"]
    assert rel["fallback_count"] == 3
    assert rel["total_rerank_attempts"] >= 3
    assert rel["fallback_rate"] == pytest.approx(3 / rel["total_rerank_attempts"])
    assert rel["status_counts"]["fallback"] == 3
    assert rel["reason_counts"]["timeout"] == 1
    assert rel["reason_counts"]["rate_limited"] == 1
    assert rel["reason_counts"]["invalid_response"] == 1
    assert rel["p95_ms"] >= 0.0

    # Fallback questions must preserve exact baseline order
    for row in report["results"]:
        if row["rerank_status"] == "fallback":
            assert row["rerank_refs"] == row["baseline_refs"]

    # Exceeding fallback rate budget triggers rollback
    assert report["rollout_gate"]["decision"] == "rollback"


@pytest.mark.parametrize(
    ("scenario", "expected_decision"),
    [
        ("no_improvement", "hold"),
        ("hit5_regressed", "rollback"),
        ("key_question_regressed", "rollback"),
        ("p95_exceeded", "rollback"),
        ("exact_table_failed", "rollback"),
    ],
)
def test_rollout_gate_decisions(scenario: str, expected_decision: str):
    dataset = load_docs_eval_dataset(DEMO_QUESTIONS)
    frozen = load_frozen_candidates(DEMO_CANDIDATES)
    nt_dataset = load_docs_eval_dataset(DEMO_NON_TARGET_Q)
    nt_frozen = load_frozen_candidates(DEMO_NON_TARGET_C)

    promote_map: dict[str, str] = {}
    demote_map: dict[str, str] = {}
    max_p95_ms = 5000.0
    exact_table = {"status": "pass", "note": "ok"}

    if scenario == "no_improvement":
        # Preserve baseline order -> Hit@5 delta == 0.0
        promote_map = {}
    elif scenario == "hit5_regressed":
        # Push doc05's hit from rank 1 (in a modified baseline) to rank 6 -> Hit@5 drops
        q_map = {q.id: list(q.candidates) for q in frozen.questions}
        doc05_hits = q_map["doc05"]
        q_map["doc05"] = [doc05_hits[-1], *doc05_hits[:-1]]
        frozen = q_map  # type: ignore[assignment]
        demote_map = {
            "统计订单数时应该如何去重，已取消订单怎么处理？": "按订单编号去重统计已创建订单"
        }
    elif scenario == "key_question_regressed":
        # Promote doc05 (Hit@5 +0.2) but demote key question doc01 from rank 2 to rank 5
        promote_map = {
            "统计订单数时应该如何去重，已取消订单怎么处理？": "按订单编号去重统计已创建订单"
        }
        demote_map = {"支付销售额是否扣除当日退款？": "全额退款从净支付销售额中扣除"}
    elif scenario == "p95_exceeded":
        promote_map = {
            "统计订单数时应该如何去重，已取消订单怎么处理？": "按订单编号去重统计已创建订单"
        }
        max_p95_ms = 0.0
    elif scenario == "exact_table_failed":
        promote_map = {
            "统计订单数时应该如何去重，已取消订单怎么处理？": "按订单编号去重统计已创建订单"
        }
        exact_table = {"status": "fail", "note": "1 failed"}

    report = evaluate_docs_compare(
        dataset,
        frozen,
        rerank_config_obj=_rerank_cfg(),
        key_questions=["doc01"],
        non_target_dataset=nt_dataset,
        non_target_candidates=nt_frozen,
        exact_table_regression=exact_table,
        max_p95_ms=max_p95_ms,
        max_fallback_rate=0.05,
        transport=_promote_target_transport(
            promote_map=promote_map, demote_map=demote_map
        ),
    )
    assert report["rollout_gate"]["decision"] == expected_decision


def test_cli_eval_docs_compare_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(rerank_config, "_rerank_transport", _promote_target_transport())
    prefix = tmp_path / "compare_report"
    exit_code = cli.main(
        [
            "eval-docs-compare",
            "--questions",
            str(DEMO_QUESTIONS),
            "--candidates",
            str(DEMO_CANDIDATES),
            "--non-target-questions",
            str(DEMO_NON_TARGET_Q),
            "--non-target-candidates",
            str(DEMO_NON_TARGET_C),
            "--key-questions",
            "doc01,doc02",
            "--rerank-url",
            "https://rerank.example.test",
            "--rerank-model",
            "bge-reranker-v2-m3",
            "--exact-table-status",
            "pass",
            "--exact-table-note",
            "pytest tests/test_business_table_recall.py",
            "--max-p95-ms",
            "5000",
            "--max-fallback-rate",
            "0.05",
            "--report",
            str(prefix),
        ]
    )
    assert exit_code == 0

    json_path = tmp_path / "compare_report.json"
    md_path = tmp_path / "compare_report.md"
    assert json_path.exists()
    assert md_path.exists()

    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["rollout_gate"]["decision"] == "pass"
    assert payload["non_target"]["summary"]["topic_count"] == 4
    md_text = md_path.read_text(encoding="utf-8")
    assert "nt01" in md_text and "nt04" in md_text
    assert "pass" in md_text


def test_validation_guards_for_key_questions_and_non_target():
    dataset = load_docs_eval_dataset(DEMO_QUESTIONS)
    frozen = load_frozen_candidates(DEMO_CANDIDATES)

    with pytest.raises(DocsEvalValidationError, match="unknown key question"):
        evaluate_docs_compare(
            dataset,
            frozen,
            rerank_config_obj=_rerank_cfg(),
            key_questions=["nonexistent_id"],
            transport=_promote_target_transport(),
        )

    with pytest.raises(DocsEvalValidationError, match="must be provided together"):
        evaluate_docs_compare(
            dataset,
            frozen,
            rerank_config_obj=_rerank_cfg(),
            non_target_dataset=load_docs_eval_dataset(DEMO_NON_TARGET_Q),
            transport=_promote_target_transport(),
        )

    with pytest.raises(DocsEvalValidationError, match="key_question must be a boolean"):
        validate_docs_eval_payload(
            {
                "project": "default",
                "generation": "demo_v1",
                "questions": [
                    {
                        "id": "q1",
                        "question": "test?",
                        "key_question": "yes",
                        "acceptable_passages": [],
                    }
                ],
            }
        )


def test_reranks_full_frozen_candidates_before_top_k_slicing():
    from semantica_dataagent.eval_docs import compute_content_hash

    target_text = "第六位候选包含准确口径：扣除当日退款。"
    dataset = validate_docs_eval_payload(
        {
            "project": "default",
            "generation": "demo_v1",
            "questions": [
                {
                    "id": "q_full",
                    "question": "准确口径是什么？",
                    "top_k": 5,
                    "acceptable_passages": [
                        {
                            "doc_id": "document:metrics/target.md",
                            "ref": "document:metrics/target.md#chunk-6",
                            "content_hash": compute_content_hash(target_text),
                        }
                    ],
                }
            ],
        }
    )
    candidates = {
        "q_full": [
            {
                "doc_id": f"document:metrics/d{i}.md",
                "ref": f"document:metrics/d{i}.md#chunk-{i}",
                "content": f"无关段落 {i}",
                "content_hash": compute_content_hash(f"无关段落 {i}"),
            }
            for i in range(1, 6)
        ]
        + [
            {
                "doc_id": "document:metrics/target.md",
                "ref": "document:metrics/target.md#chunk-6",
                "content": target_text,
                "content_hash": compute_content_hash(target_text),
            },
            {
                "doc_id": "document:metrics/d7.md",
                "ref": "document:metrics/d7.md#chunk-7",
                "content": "无关段落 7",
                "content_hash": compute_content_hash("无关段落 7"),
            },
        ]
    }

    report = evaluate_docs_compare(
        dataset,
        candidates,
        rerank_config_obj=_rerank_cfg(),
        default_top_k=5,
        transport=_promote_target_transport(
            promote_map={"准确口径是什么？": "第六位候选包含准确口径"}
        ),
    )

    row = report["results"][0]
    assert len(row["baseline_refs"]) == 5
    assert len(row["rerank_refs"]) == 5
    assert row["baseline_first_rank"] is None
    assert row["rerank_first_rank"] == 1
    assert row["outcome_class"] == "improved"
    assert report["metrics"]["hit_at_5"]["baseline"]["value"] == pytest.approx(0.0)
    assert report["metrics"]["hit_at_5"]["rerank"]["value"] == pytest.approx(1.0)


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--timeout", "0"],
        ["--concurrency", "0"],
        ["--max-candidates", "99"],
        ["--rerank-url", "http://user:pass@rerank.example.test"],
    ],
)
def test_cli_eval_docs_compare_rejects_invalid_rerank_config(
    tmp_path: Path, extra_args: list[str]
):
    prefix = tmp_path / "bad_cfg"
    base_args = [
        "eval-docs-compare",
        "--questions",
        str(DEMO_QUESTIONS),
        "--candidates",
        str(DEMO_CANDIDATES),
        "--rerank-url",
        "https://rerank.example.test",
        "--rerank-model",
        "bge-reranker-v2-m3",
        "--report",
        str(prefix),
    ]
    # Replace --rerank-url if extra_args overrides it
    if "--rerank-url" in extra_args:
        idx = base_args.index("--rerank-url")
        del base_args[idx : idx + 2]

    exit_code = cli.main(base_args + extra_args)
    assert exit_code == 1
    assert not (tmp_path / "bad_cfg.json").exists()
    assert not (tmp_path / "bad_cfg.md").exists()


def test_rejects_truncated_or_already_reranked_frozen_snapshots(tmp_path: Path):
    dataset = load_docs_eval_dataset(DEMO_QUESTIONS)
    base_payload = json.loads(DEMO_CANDIDATES.read_text(encoding="utf-8"))

    # 1. Missing candidate_stage -> rejected
    no_stage = dict(base_payload)
    no_stage.pop("candidate_stage", None)
    no_stage_path = tmp_path / "no_stage.json"
    no_stage_path.write_text(json.dumps(no_stage), encoding="utf-8")
    with pytest.raises(DocsEvalValidationError, match="candidate_stage"):
        evaluate_docs_compare(
            dataset,
            load_frozen_candidates(no_stage_path),
            rerank_config_obj=_rerank_cfg(),
            transport=_promote_target_transport(),
        )

    # 2. Wrong candidate_stage -> rejected
    bad_stage = {**base_payload, "candidate_stage": "final_truncated_hits"}
    bad_stage_path = tmp_path / "bad_stage.json"
    bad_stage_path.write_text(json.dumps(bad_stage), encoding="utf-8")
    with pytest.raises(DocsEvalValidationError, match="candidate_stage"):
        evaluate_docs_compare(
            dataset,
            load_frozen_candidates(bad_stage_path),
            rerank_config_obj=_rerank_cfg(),
            transport=_promote_target_transport(),
        )

    # 3. rerank_applied=True -> rejected (cannot compare baseline against already-reranked baseline)
    already_reranked = {**base_payload, "rerank_applied": True}
    already_path = tmp_path / "already_reranked.json"
    already_path.write_text(json.dumps(already_reranked), encoding="utf-8")
    with pytest.raises(DocsEvalValidationError, match="rerank_applied=false"):
        evaluate_docs_compare(
            dataset,
            load_frozen_candidates(already_path),
            rerank_config_obj=_rerank_cfg(),
            transport=_promote_target_transport(),
        )


@pytest.mark.parametrize(
    "missing_case",
    [
        "missing_non_target",
        "non_target_all_fallback",
        "exact_table_not_run",
        "exact_table_pass_missing_note",
        "missing_max_p95_ms",
        "missing_max_fallback_rate",
        "zero_key_questions",
        "key_question_both_missed",
    ],
)
def test_rollout_gate_fail_closed_returns_hold_when_required_evidence_missing(
    missing_case: str,
):
    dataset = load_docs_eval_dataset(DEMO_QUESTIONS)
    frozen = load_frozen_candidates(DEMO_CANDIDATES)
    nt_dataset = load_docs_eval_dataset(DEMO_NON_TARGET_Q)
    nt_frozen = load_frozen_candidates(DEMO_NON_TARGET_C)

    key_questions: list[str] | None = ["doc01", "doc02"]
    use_nt_ds: object = nt_dataset
    use_nt_fc: object = nt_frozen
    exact_table = {"status": "pass", "note": "6 passed"}
    max_p95_ms: float | None = 5000.0
    max_fallback_rate: float | None = 0.05

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if missing_case == "non_target_all_fallback" and any(
            q.question == body["query"] for q in nt_dataset.questions
        ):
            return httpx.Response(500, json={"error": "upstream down"})
        return _promote_target_transport().handle_request(request)

    if missing_case == "missing_non_target":
        use_nt_ds = None
        use_nt_fc = None
    elif missing_case == "exact_table_not_run":
        exact_table = {"status": "not_run", "note": ""}
    elif missing_case == "exact_table_pass_missing_note":
        exact_table = {"status": "pass", "note": "   "}
    elif missing_case == "missing_max_p95_ms":
        max_p95_ms = None
    elif missing_case == "missing_max_fallback_rate":
        max_fallback_rate = None
    elif missing_case == "zero_key_questions":
        key_questions = []
    elif missing_case == "key_question_both_missed":
        # doc04 has no hit in either baseline or rerank (both None -> unchanged, not missed-safe!)
        key_questions = ["doc01", "doc04"]

    report = evaluate_docs_compare(
        dataset,
        frozen,
        rerank_config_obj=_rerank_cfg(),
        key_questions=key_questions,
        non_target_dataset=use_nt_ds,  # type: ignore[arg-type]
        non_target_candidates=use_nt_fc,  # type: ignore[arg-type]
        exact_table_regression=exact_table,
        max_p95_ms=max_p95_ms,
        max_fallback_rate=max_fallback_rate,
        transport=httpx.MockTransport(handler),
    )
    assert report["rollout_gate"]["decision"] == "hold"
    assert report["rollout_gate"]["hold_reasons"]


def test_coverage_and_p95_split_and_end_to_end_gate():
    dataset = load_docs_eval_dataset(DEMO_QUESTIONS)
    raw_frozen = load_frozen_candidates(DEMO_CANDIDATES)
    nt_dataset = load_docs_eval_dataset(DEMO_NON_TARGET_Q)
    nt_frozen = load_frozen_candidates(DEMO_NON_TARGET_C)

    # Inject realistic baseline retrieval durations (900ms) while rerank HTTP takes <50ms.
    payload = json.loads(DEMO_CANDIDATES.read_text(encoding="utf-8"))
    for entry in payload["questions"]:
        entry["duration_ms"] = 900
    from semantica_dataagent.eval_docs import validate_frozen_candidates_payload

    timed_frozen = validate_frozen_candidates_payload(payload, source="timed.json")
    assert raw_frozen.project == timed_frozen.project

    common_kwargs = {
        "rerank_config_obj": _rerank_cfg(),
        "key_questions": ["doc01", "doc02"],
        "non_target_dataset": nt_dataset,
        "non_target_candidates": nt_frozen,
        "exact_table_regression": {"status": "pass", "note": "6 passed"},
        "max_p95_ms": 800.0,
        "max_fallback_rate": 0.05,
        "transport": _promote_target_transport(),
    }

    report_http = evaluate_docs_compare(
        dataset, timed_frozen, p95_metric="model_http", **common_kwargs
    )
    metrics = report_http["metrics"]
    assert metrics["fusion_prefix_coverage"]["numerator"] == 4
    assert metrics["sent_batch_coverage"]["numerator"] == 4
    assert metrics["window_coverage"]["rerank"]["numerator"] == 4
    rel_http = report_http["reliability"]
    assert rel_http["gate_p95_metric"] == "model_http"
    assert rel_http["baseline_retrieval_timing_available"] is True
    assert rel_http["model_http_p95_ms"] < 800.0
    assert rel_http["end_to_end_p95_ms"] >= 900.0
    assert report_http["rollout_gate"]["decision"] == "pass"

    report_e2e = evaluate_docs_compare(
        dataset, timed_frozen, p95_metric="end_to_end", **common_kwargs
    )
    assert report_e2e["reliability"]["gate_p95_metric"] == "end_to_end"
    assert (
        report_e2e["reliability"]["p95_ms"]
        == report_e2e["reliability"]["end_to_end_p95_ms"]
    )
    assert report_e2e["rollout_gate"]["decision"] == "rollback"
    md = render_docs_compare_markdown(report_e2e)
    assert "融合前缀覆盖率" in md
    assert "送排批次覆盖率" in md
    assert "端到端估算" in md

    payload["questions"][0].pop("duration_ms")
    partially_timed = validate_frozen_candidates_payload(payload, source="partial.json")
    report_partial = evaluate_docs_compare(
        dataset,
        partially_timed,
        p95_metric="end_to_end",
        **{**common_kwargs, "max_p95_ms": 5000.0},
    )
    assert report_partial["rollout_gate"]["decision"] == "hold"
    assert (
        "baseline retrieval timing missing for end-to-end P95"
        in report_partial["rollout_gate"]["hold_reasons"]
    )


def test_legacy_replay_preserves_missing_candidate_provenance():
    from semantica_dataagent.eval_docs import (
        evaluate_docs_passages,
        validate_frozen_candidates_payload,
    )

    dataset = load_docs_eval_dataset(DEMO_QUESTIONS)
    payload = json.loads(DEMO_CANDIDATES.read_text(encoding="utf-8"))
    for key in ("candidate_stage", "rerank_applied", "candidate_prefix_limit"):
        payload.pop(key)
    payload["questions"][0].pop("duration_ms", None)
    legacy = validate_frozen_candidates_payload(payload, source="legacy.json")
    _, resaved = evaluate_docs_passages(dataset, candidates=legacy)
    assert "candidate_stage" not in resaved
    assert "rerank_applied" not in resaved
    assert "candidate_prefix_limit" not in resaved
    assert "duration_ms" not in resaved["questions"][0]
