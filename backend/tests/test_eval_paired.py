"""Exercise the paired CLI contract with captured-shaped REST and SSE replies."""

import json
from pathlib import Path

import httpx
import pytest

from semantica_dataagent import eval_paired
from semantica_dataagent.cli import main
from semantica_dataagent.mcp_context import EVAL_HEADER, EVAL_MODE_HEADER

SUITE = Path(__file__).resolve().parents[2] / "eval/demo"
PASSAGE = "document:operations/products.md#chunk-2"
SQL = "SELECT COUNT(DISTINCT id) AS order_count FROM shop.orders"


@pytest.mark.parametrize(
    ("comparison", "reason"),
    [
        (
            {
                "thresholds_met": {"pass_rate": None, "clarification_rate": True},
                "zero_regression": {"met": True},
            },
            "必需分母为空",
        ),
        (
            {
                "thresholds_met": {"pass_rate": False, "clarification_rate": True},
                "zero_regression": {"met": True},
            },
            "指标回退",
        ),
        (
            {
                "thresholds_met": {"pass_rate": True, "clarification_rate": True},
                "zero_regression": {"met": True},
            },
            None,
        ),
    ],
)
def test_threshold_decision_requires_nonempty_passing_metrics(comparison, reason):
    assert eval_paired._threshold_blockers(comparison) == (
        [] if reason is None else [reason]
    )


@pytest.mark.parametrize(
    ("status", "body", "expected", "classification"),
    [
        (200, {"state": {"lifecycle": "active"}}, "correct", None),
        (200, {"state": {"lifecycle": "retired"}}, "wrong", "retired"),
        (404, {}, "wrong", "unresolved"),
        (403, {}, "wrong", "forbidden"),
    ],
)
def test_structured_passage_citation_is_resolved_before_scoring(
    monkeypatch, status, body, expected, classification
):
    from types import SimpleNamespace

    ref = "knowledge:orders/policy@" + "a" * 32
    question = SimpleNamespace(
        id="q1",
        question="订单规则",
        category="orders",
        acceptable_passages=[SimpleNamespace(ref=ref, to_dict=lambda: {"ref": ref})],
    )
    answer = {
        "citations": [{"type": "knowledge", "ref": ref}],
        "stream_error": False,
        "answer_text": "规则",
        "sql": None,
        "clarification": False,
        "tool_calls": [],
    }
    monkeypatch.setattr(eval_paired, "_ask", lambda *args, **kwargs: answer)

    def handler(request):
        assert request.url.path == "/api/v1/document"
        assert request.url.params["doc_id"] == ref
        return httpx.Response(status, json={"ref": ref, **body})

    with httpx.Client(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        rows = eval_paired._passage_entries(
            client,
            [question],
            SimpleNamespace(
                repeat=1, agent="pi", provider_id="p", model="m", project="default"
            ),
        )
    assert rows[0]["result"] == expected
    assert rows[0]["runs"][0]["citation_resolution"] == {
        "unresolved": int(classification == "unresolved"),
        "retired": int(classification == "retired"),
        "forbidden": int(classification == "forbidden"),
    }


@pytest.mark.parametrize(
    ("repeat", "moves", "candidate"),
    [
        (1, False, "test_snapshot"),
        (3, False, "candidate"),
        (1, True, "test_snapshot"),
        (1, False, "missing"),
    ],
)
def test_paired_cli_outputs_question_deltas_and_never_writes_settings(
    monkeypatch, tmp_path, repeat, moves, candidate
):
    seen_modes = []
    token_bodies = []
    methods = []
    settings = {
        "knowledge_retrieval_mode": "docs",
        "structured_categories": '["operations"]',
    }

    def handler(request):
        methods.append(request.method)
        path = request.url.path
        if path == "/api/v1/generations":
            return httpx.Response(
                200,
                json={
                    "generations": [
                        {"name": "test_snapshot", "source_commit": "base-sha"},
                        {"name": "candidate", "source_commit": "candidate-sha"},
                    ]
                },
            )
        if path.endswith("/retrieval"):
            return httpx.Response(
                200,
                json={
                    "assessment": {"generation": "test_snapshot"},
                    "settings": settings,
                },
            )
        if path.endswith("/retrieval/history"):
            return httpx.Response(
                200,
                json=[
                    {
                        "fingerprint": "changed"
                        if moves and seen_modes
                        else "setting-version"
                    }
                ],
            )
        body = json.loads(request.content)
        if path == "/api/v1/eval-tokens":
            token_bodies.append(body)
            return httpx.Response(201, json={"token": "test-eval"})
        if path == "/api/v1/eval-tokens/revoke":
            assert body == {"token": "test-eval"}
            return httpx.Response(204)
        assert request.headers[EVAL_HEADER] == "test-eval"
        if path == "/api/v1/conversations/ask":
            mode = request.headers[EVAL_MODE_HEADER]
            seen_modes.append(mode)
            is_sql = body["question"] == "我们现在一共有多少笔交易订单？"
            citations = (
                [
                    {"type": "document", "ref": PASSAGE},
                    {"type": "concept", "ref": "concept:product"},
                    {"type": "metric", "ref": "metric:product-count"},
                    {"type": "table", "ref": "table:shop.products"},
                ]
                if mode != "structured"
                else []
            )
            stream = (
                "event: clarification\ndata: {}\n\n" if mode == "structured" else ""
            )
            if is_sql and mode == "structured":
                stream += f"event: query_plan\ndata: {json.dumps({'sql': SQL})}\n\n"
            stream += (
                "event: done\ndata: "
                + json.dumps(
                    {
                        "sql": [{"sql": SQL}] if is_sql else [],
                        "citations": citations,
                    }
                )
                + "\n\n"
            )
            return httpx.Response(200, text=stream)
        if path == "/api/v1/queries/plan":
            return httpx.Response(200, json={"id": "plan", "execution_limit": 100})
        assert path == "/api/v1/queries/plan/execute"
        return httpx.Response(
            200, json={"columns": ["order_count"], "rows": [[5]], "row_count": 1}
        )

    client = httpx.Client(
        base_url="http://test", transport=httpx.MockTransport(handler)
    )
    monkeypatch.setattr(eval_paired.httpx, "Client", lambda **_: client)
    monkeypatch.setenv("TEST_PAIRED_TOKEN", "test-admin")
    output = tmp_path / "report"
    arguments = [
        "eval-exec",
        "--questions",
        str(SUITE / "questions.yaml"),
        "--docs-questions",
        str(SUITE / "docs_non_target_questions.yaml"),
        "--only",
        "d01,nt03",
        "--split",
        "all",
        "--base-url",
        "http://test",
        "--token",
        "TEST_PAIRED_TOKEN",
        "--agent",
        "pi",
        "--provider-id",
        "provider",
        "--model",
        "model",
        "--generation",
        candidate,
        "--report",
        str(output),
        "--retrieval-mode",
        "paired",
        "--repeat",
        str(repeat),
    ]
    if candidate == "missing":
        with pytest.raises(SystemExit, match="待发布候选代不存在"):
            main(arguments)
        assert not output.with_suffix(".json").exists()
        return
    if moves:
        with pytest.raises(SystemExit, match="发布代或检索配置在评测期间变化"):
            main(arguments)
        assert not output.with_suffix(".json").exists()
        assert not output.with_suffix(".md").exists()
        assert methods[-1] == "POST"
        return
    assert main(arguments) == 1
    assert seen_modes == ["docs"] * (2 * repeat) + ["hybrid"] * (2 * repeat) + [
        "structured"
    ] * (2 * repeat)
    assert token_bodies == [{"project_id": "default", "generation": "test_snapshot"}]
    assert set(methods) == {"GET", "POST"}
    report = json.loads(output.with_suffix(".json").read_text())
    metadata = report["metadata"]
    assert metadata["generation"] == "test_snapshot"
    assert metadata["baseline_generation"] == "test_snapshot"
    assert metadata["candidate_generation"] == candidate
    assert metadata["candidate_source_commit"] == (
        "candidate-sha" if candidate == "candidate" else "base-sha"
    )
    assert metadata["settings_version_fingerprint"] == "setting-version"
    assert metadata["model"] == "model"
    assert metadata["repeat"] == repeat
    assert len(metadata["question_set_sha256"]) == 64
    assert report["sample_coverage"] == {
        "文档独有": ["nt03"],
        "多来源冲突": [],
        "指标版本": [],
        "JOIN 例外": [],
    }
    assert report["modes"]["hybrid"]["paired_metrics"] == {
        "pass_rate": {"numerator": 2, "denominator": 2, "rate": 1},
        "clarification_rate": {"numerator": 0, "denominator": repeat * 2, "rate": 0},
        "citation_sources": {
            kind: {"numerator": repeat * 2, "denominator": repeat * 8, "rate": 0.25}
            for kind in ("concept", "metric", "document", "other")
        },
        "citation_resolution": {"unresolved": 0, "retired": 0, "forbidden": 0},
        "stability": {
            "stable": 2 if repeat == 3 else 0,
            "volatile": 0,
            "unknown": 2 if repeat == 1 else 0,
        },
    }
    comparison = report["comparisons"]["hybrid_to_structured"]
    assert comparison["deltas_pp"] == {"pass_rate": -50, "clarification_rate": 100}
    assert comparison["thresholds_met"] == {
        "pass_rate": False,
        "clarification_rate": False,
    }
    assert comparison["zero_regression"]["baseline_pass_ids"] == ["d01", "nt03"]
    assert comparison["zero_regression"]["regression_ids"] == ["nt03"]
    assert comparison["questions"] == [
        {
            "id": "d01",
            "baseline_result": "correct",
            "candidate_result": "correct",
            "pass_delta_pp": 0,
            "clarification_delta_pp": 100,
        },
        {
            "id": "nt03",
            "baseline_result": "correct",
            "candidate_result": "wrong",
            "pass_delta_pp": -100,
            "clarification_delta_pp": 100,
        },
    ]
    assert (
        "| nt03 | correct | wrong | -100 | 100.0 |"
        in output.with_suffix(".md").read_text()
    )


@pytest.mark.parametrize(
    "path", ["/api/v1/queries/plan", "/api/v1/queries/test/execute"]
)
@pytest.mark.parametrize(
    "code",
    ["evaluation_generation_changed", "project_revision_changed", "metric_stale"],
)
def test_snapshot_errors_abort_and_metric_rejections_stay_per_question(path, code):
    from semantica_dataagent.eval_exec import _execute

    def reply(request):
        if request.url.path == path:
            return httpx.Response(409, json={"detail": {"code": code}})
        return httpx.Response(200, json={"id": "test", "execution_limit": 100})

    with httpx.Client(
        base_url="http://test",
        headers={EVAL_MODE_HEADER: "hybrid"},
        transport=httpx.MockTransport(reply),
    ) as client:
        if code == "metric_stale":
            result = _execute(client, SQL, "default")
            assert result["status"] == "failed"
            assert "metric_stale" in result["detail"]
        else:
            with pytest.raises(httpx.HTTPStatusError, match="409"):
                _execute(client, SQL, "default")
