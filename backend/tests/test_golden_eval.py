"""Golden annotation schema, matching and rate arithmetic."""

import json
import sqlite3
from pathlib import Path

import pytest
from semantica_dataagent import golden_eval
from semantica_dataagent.golden_eval import (
    GoldenAnnotationError,
    ObservationBatch,
    ObservedEntry,
    load_golden_annotations,
    observations_from_proposal_records,
    read_proposal_records,
    score,
    validate_golden_annotation,
)

FIXTURES = Path(__file__).parent / "fixtures" / "golden"


def _annotation(**overrides):
    base = {
        "version": 1,
        "doc_ref": "document:auto/example.md",
        "shape": "narrative",
    }
    base.update(overrides)
    return validate_golden_annotation(base)


def _entry(kind, slug, name, payload=None, doc_ref="document:auto/example.md"):
    return ObservedEntry(
        doc_ref=doc_ref,
        kind=kind,
        slug=slug,
        target=f"{kind}:{slug}",
        name=name,
        payload=payload or {},
    )


def test_fixture_annotations_are_valid_and_cover_all_shapes():
    annotations = load_golden_annotations(FIXTURES)
    assert {item["shape"] for item in annotations} == set(golden_eval.SUPPORTED_SHAPES)


@pytest.mark.parametrize(
    ("mutation", "path_fragment", "message_fragment"),
    [
        (lambda item: item.pop("shape"), "$", "'shape'"),
        (lambda item: item.__setitem__("shape", "other"), "[shape]", "'other'"),
        (lambda item: item.pop("doc_ref"), "$", "'doc_ref'"),
        (
            lambda item: item["must_not_extract"].append({"pattern": "*"}),
            "[must_not_extract][2]",
            "'reason'",
        ),
    ],
)
def test_schema_rejects_invalid_annotations(mutation, path_fragment, message_fragment):
    item = json.loads((FIXTURES / "golden_faq.golden.json").read_text())
    mutation(item)
    with pytest.raises(GoldenAnnotationError) as raised:
        validate_golden_annotation(item)
    assert any(
        path_fragment in error["path"] and message_fragment in error["message"]
        for error in raised.value.errors
    )


def test_perfect_match_has_zero_rates():
    annotation = _annotation(
        concepts=[{"name": "订单数", "slug": "order_count"}],
        metrics=[
            {
                "name": "成交额",
                "slug": "gmv",
                "expression_elements": ["SUM", "amount"],
                "dialect": "doris",
            }
        ],
    )
    entries = [
        _entry("concept", "order_count", "订单数", {"name": "订单数"}),
        _entry(
            "metric",
            "gmv",
            "成交额",
            {"name": "成交额", "expression": "SUM(amount)", "dialect": "doris"},
        ),
    ]
    report = score([annotation], entries, generated_at="2026-12-12T00:00:00+00:00")
    totals = report["totals"]
    assert (totals["expected"], totals["produced"], totals["matched"]) == (2, 2, 2)
    assert totals["false_negative_rate"] == 0.0
    assert totals["false_positive_rate"] == 0.0


def test_one_missing_expected_entry_raises_false_negative_rate():
    annotation = _annotation(
        concepts=[
            {"name": "订单数", "slug": "order_count"},
            {"name": "退款率", "slug": "refund_rate"},
        ]
    )
    entries = [_entry("concept", "order_count", "订单数")]
    report = score([annotation], entries, generated_at="2026-12-12T00:00:00+00:00")
    totals = report["totals"]
    assert totals["missing"] == 1
    assert totals["false_negative_rate"] == 0.5
    assert totals["false_positive_rate"] == 0.0
    assert report["documents"][0]["differences"]["missing"][0]["expected"] == (
        "concept:refund_rate"
    )


def test_one_extra_produced_entry_raises_false_positive_rate():
    annotation = _annotation(concepts=[{"name": "订单数", "slug": "order_count"}])
    entries = [
        _entry("concept", "order_count", "订单数"),
        _entry("concept", "refund_rate", "退款率"),
    ]
    report = score([annotation], entries, generated_at="2026-12-12T00:00:00+00:00")
    totals = report["totals"]
    assert totals["extra"] == 1
    assert totals["false_positive_rate"] == 0.5
    assert totals["false_negative_rate"] == 0.0
    assert report["documents"][0]["differences"]["extra"][0]["target"] == (
        "concept:refund_rate"
    )


def test_shape_grouping_aggregates_rates_per_shape():
    narrative = _annotation(
        doc_ref="document:auto/a.md",
        shape="narrative",
        concepts=[{"name": "需求趋势", "slug": "demand_trend"}],
    )
    policy = _annotation(
        doc_ref="document:auto/b.md",
        shape="policy",
        concepts=[
            {"name": "审批阈值", "slug": "threshold"},
            {"name": "审批流程", "slug": "process"},
        ],
    )
    entries = [
        _entry("concept", "demand_trend", "需求趋势", doc_ref="document:auto/a.md"),
        _entry("concept", "threshold", "审批阈值", doc_ref="document:auto/b.md"),
    ]
    report = score(
        [narrative, policy], entries, generated_at="2026-12-12T00:00:00+00:00"
    )
    assert set(report["by_shape"]) == {"narrative", "policy"}
    assert report["by_shape"]["narrative"]["false_negative_rate"] == 0.0
    assert report["by_shape"]["policy"]["false_negative_rate"] == 0.5
    assert report["by_shape"]["policy"]["missing"] == 1


def test_suspected_fuzzy_match_is_listed_but_not_in_numerator():
    annotation = _annotation(concepts=[{"name": "订单数量", "slug": "order_count"}])
    entries = [_entry("concept", "order_cnt", "订单数")]
    report = score([annotation], entries, generated_at="2026-12-12T00:00:00+00:00")
    totals = report["totals"]
    assert totals["matched"] == 0
    assert totals["missing"] == 0
    assert totals["extra"] == 0
    assert totals["suspected"] == 1
    assert totals["false_negative_rate"] == 0.0
    assert totals["false_positive_rate"] == 0.0
    assert report["documents"][0]["differences"]["suspected"]


def test_must_not_extract_turns_produced_entry_into_false_positive():
    annotation = _annotation(
        shape="faq",
        must_not_extract=[{"pattern": "concept:*", "reason": "FAQ 不应结构化"}],
    )
    entries = [_entry("concept", "task_failure", "任务失败")]
    report = score([annotation], entries, generated_at="2026-12-12T00:00:00+00:00")
    assert report["totals"]["extra"] == 1
    assert report["totals"]["false_positive_rate"] == 1.0
    detail = report["documents"][0]["differences"]["extra"][0]
    assert detail["reason"] == "must_not_extract"
    assert detail["must_not_reason"] == "FAQ 不应结构化"


def test_missing_required_field_is_a_false_negative_without_extra():
    annotation = _annotation(
        concepts=[
            {
                "name": "订单数",
                "slug": "order_count",
                "required_fields": ["description"],
            }
        ]
    )
    entries = [_entry("concept", "order_count", "订单数", {"name": "订单数"})]
    report = score([annotation], entries, generated_at="2026-12-12T00:00:00+00:00")
    totals = report["totals"]
    assert totals["missing"] == 1
    assert totals["extra"] == 0
    assert report["documents"][0]["differences"]["missing"][0]["reason"] == (
        "content_mismatch"
    )


def test_metric_expression_and_dialect_are_checked():
    annotation = _annotation(
        metrics=[
            {
                "name": "订单数",
                "slug": "order_count",
                "expression_elements": ["COUNT", "order_id"],
                "dialect": "doris",
            }
        ]
    )
    entries = [
        _entry(
            "metric",
            "order_count",
            "订单数",
            {"name": "订单数", "expression": "SUM(id)", "dialect": "hive"},
        )
    ]
    report = score([annotation], entries, generated_at="2026-12-12T00:00:00+00:00")
    assert report["totals"]["missing"] == 1
    problems = report["documents"][0]["differences"]["missing"][0]["details"]
    assert {problem["field"] for problem in problems} == {"expression", "dialect"}


def test_statement_pattern_matches_produced_target_key():
    annotation = _annotation(
        statements=[
            {"statement": "审批后入账", "target_key_pattern": "concept:approval_*"}
        ]
    )
    entries = [_entry("concept", "approval_process", "审批流程")]
    report = score([annotation], entries, generated_at="2026-12-12T00:00:00+00:00")
    assert report["totals"]["matched"] == 1
    assert report["totals"]["extra"] == 0


def test_proposal_records_filter_released_statuses_and_report_skip():
    rows = [
        {
            "target": "concept:order_count",
            "status": "auto_applied",
            "doc_ref": "document:auto/example.md",
            "structured_patch": {
                "version": 1,
                "concepts": {"order_count": {"name": "订单数"}},
            },
            "gate_report": {},
        },
        {
            "target": "concept:pending_one",
            "status": "pending",
            "doc_ref": "document:auto/example.md",
            "structured_patch": {
                "version": 1,
                "concepts": {"pending_one": {"name": "待审"}},
            },
            "gate_report": {},
        },
    ]
    batch = observations_from_proposal_records(
        rows, statuses=golden_eval.released_statuses()
    )
    assert [entry.target for entry in batch.entries] == ["concept:order_count"]
    assert batch.skipped == 1


def test_read_proposal_records_is_read_only_and_status_filtered(tmp_path):
    path = tmp_path / "app.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE correction_proposals (
                project_id TEXT, target TEXT, target_kind TEXT,
                structured_patch TEXT, gate_report TEXT, status TEXT,
                auto_applied INTEGER, doc_ref TEXT, source TEXT, created_at TEXT
            )
            """
        )
        connection.executemany(
            "INSERT INTO correction_proposals VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "default",
                    "concept:one",
                    "override",
                    '{"version":1,"concepts":{"one":{"name":"一"}}}',
                    "{}",
                    "auto_applied",
                    1,
                    "document:auto/a.md",
                    "discovery",
                    "2026-12-12T00:00:00+00:00",
                ),
                (
                    "default",
                    "concept:two",
                    "override",
                    '{"version":1,"concepts":{"two":{"name":"二"}}}',
                    "{}",
                    "pending",
                    0,
                    "document:auto/a.md",
                    "discovery",
                    "2026-12-12T00:00:01+00:00",
                ),
            ],
        )
    records = read_proposal_records(path)
    assert [record["target"] for record in records] == ["concept:one"]
    batch = observations_from_proposal_records(records)
    assert isinstance(batch, ObservationBatch)
    assert [entry.name for entry in batch.entries] == ["一"]


def test_markdown_report_states_both_rates_and_real_data_caveat():
    annotation = _annotation(concepts=[{"name": "订单数", "slug": "order_count"}])
    report = score(
        [annotation],
        [_entry("concept", "order_count", "订单数")],
        generated_at="2026-12-12T00:00:00+00:00",
    )
    text = golden_eval.render_markdown(report)
    assert "错放率" in text
    assert "错拒率" in text
    assert "仅合成集验证" in text
