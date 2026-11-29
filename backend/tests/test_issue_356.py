"""Regression tests for #356 explicit uncomputable report states."""

from __future__ import annotations

import json

import pytest
from test_eval_exec_upgrade import (
    BAD,
    BROKEN,
    GOOD,
    FakeQuestionService,
    _args,
    _question,
    _write_questions,
)

from semantica_dataagent.eval_exec import run_cli


@pytest.fixture
def fake_service():
    service = FakeQuestionService()
    try:
        yield service
    finally:
        service.close()


def test_zero_comparable_reports_uncomputable_consistency_and_e2e_denominator(
    fake_service, tmp_path, monkeypatch
):
    fake_service.reset({"q1": [GOOD], "q2": [BAD]})
    path = _write_questions(
        tmp_path,
        [_question("q1", "q1"), _question("q2", "q2")],
    )
    monkeypatch.setenv("EVAL_EXEC_TOKEN", "secret")
    args = _args(tmp_path, path)
    args.base_url = fake_service.base_url
    args.skip_reference = True

    assert run_cli(args) == 0

    report = json.loads((tmp_path / "report.json").read_text())
    metrics = report["metrics"]
    assert metrics["comparable"] == 0
    assert metrics["consistency_rate"] is None
    assert metrics["confirmed_questions"] == 2
    assert metrics["end_to_end_pass_rate"] == 0.0

    markdown = (tmp_path / "report.md").read_text()
    assert "可比较题数为 0，一致率不可计算" in markdown
    assert "end_to_end_pass_rate" in markdown
    assert "分母：已确认题总数 2" in markdown
    overall = markdown.split("## 未确认答案", 1)[0]
    assert "None" not in overall


def test_all_unconfirmed_reports_zero_denominators_until_answers_are_confirmed(
    fake_service, tmp_path, monkeypatch
):
    fake_service.reset({"u1": [GOOD], "u2": [BAD]})
    path = _write_questions(
        tmp_path,
        [
            _question("u1", "u1", confirmed=False),
            _question("u2", "u2", confirmed=False),
        ],
    )
    monkeypatch.setenv("EVAL_EXEC_TOKEN", "secret")

    args = _args(tmp_path, path)
    args.base_url = fake_service.base_url
    assert run_cli(args) == 0

    report = json.loads((tmp_path / "report.json").read_text())
    metrics = report["metrics"]
    assert metrics["questions"] == 0
    assert metrics["confirmed_questions"] == 0
    assert metrics["comparable"] == 0
    assert metrics["end_to_end_pass_rate"] is None
    markdown = (tmp_path / "report.md").read_text()
    assert "可比较题数为 0，一致率不可计算" in markdown
    assert "已确认题总数为 0" in markdown
    assert "分母为 0" in markdown
    overall = markdown.split("## 未确认答案", 1)[0]
    assert "None" not in overall

    collect_args = _args(tmp_path, path, name="collect-report")
    collect_args.base_url = fake_service.base_url
    collect_args.collect_unconfirmed = True
    collect_args.skip_reference = True
    assert run_cli(collect_args) == 0

    collected = json.loads((tmp_path / "collect-report.json").read_text())
    assert collected["metrics"]["questions"] == 2
    assert collected["metrics"]["confirmed_questions"] == 0
    assert collected["metrics"]["comparable"] == 0
    assert collected["metrics"]["end_to_end_pass_rate"] is None
    collected_markdown = (tmp_path / "collect-report.md").read_text()
    assert "可比较题数为 0，一致率不可计算" in collected_markdown
    assert "已确认题总数为 0" in collected_markdown
    assert "分母为 0" in collected_markdown
    collected_overall = collected_markdown.split("## 未确认答案", 1)[0]
    assert "None" not in collected_overall

    fake_service.reset({"u1": [GOOD], "u2": [BAD]})
    confirmed_path = _write_questions(
        tmp_path,
        [
            _question("u1", "u1", confirmed=True),
            _question("u2", "u2", confirmed=False),
        ],
        name="confirmed-questions.yaml",
    )
    confirmed_args = _args(tmp_path, confirmed_path, name="confirmed-report")
    confirmed_args.base_url = fake_service.base_url
    assert run_cli(confirmed_args) == 0

    confirmed = json.loads((tmp_path / "confirmed-report.json").read_text())
    assert confirmed["metrics"]["confirmed_questions"] == 1
    assert confirmed["metrics"]["comparable"] == 1
    assert confirmed["metrics"]["consistency_rate"] == 1.0
    assert confirmed["metrics"]["end_to_end_pass_rate"] == 1.0
    confirmed_markdown = (tmp_path / "confirmed-report.md").read_text()
    assert "可比较题数为 0，一致率不可计算" not in confirmed_markdown
    assert "分母：已确认题总数 1" in confirmed_markdown


def test_mixed_report_uses_confirmed_total_for_end_to_end_rate(
    fake_service, tmp_path, monkeypatch
):
    fake_service.reset(
        {"q1": [GOOD], "q2": [BAD], "q3": [GOOD], "u1": [GOOD]},
        fail_sqls={BROKEN},
    )
    path = _write_questions(
        tmp_path,
        [
            _question("q1", "q1"),
            _question("q2", "q2"),
            _question("q3", "q3", reference_sql=BROKEN),
            _question("u1", "u1", confirmed=False),
        ],
    )
    monkeypatch.setenv("EVAL_EXEC_TOKEN", "secret")
    args = _args(tmp_path, path)
    args.base_url = fake_service.base_url

    assert run_cli(args) == 0

    report = json.loads((tmp_path / "report.json").read_text())
    metrics = report["metrics"]
    assert report["excluded_unconfirmed"] == ["u1"]
    assert metrics["questions"] == 3
    assert metrics["correct"] == 1
    assert metrics["comparable"] == 2
    assert metrics["consistency_rate"] == 0.5
    assert metrics["uncomparable"] == 1
    assert metrics["confirmed_questions"] == 3
    assert metrics["end_to_end_pass_rate"] == pytest.approx(1 / 3)

    markdown = (tmp_path / "report.md").read_text()
    assert "可比较题数为 0，一致率不可计算" not in markdown
    assert "end_to_end_pass_rate" in markdown
    assert "1/3" in markdown
    assert "分母：已确认题总数 3" in markdown
