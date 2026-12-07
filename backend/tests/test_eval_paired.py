"""Exercise the paired CLI contract with captured-shaped REST and SSE replies."""

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from semantica_dataagent import eval_paired
from semantica_dataagent.cli import main
from semantica_dataagent.mcp_context import EVAL_HEADER, EVAL_MODE_HEADER

SUITE = Path(__file__).resolve().parents[2] / "eval/demo"
PASSAGE = "document:operations/products.md#chunk-2"
SQL = "SELECT COUNT(DISTINCT id) AS order_count FROM shop.orders"


def _seed_rule_versions(tmp_path):
    from semantica_dataagent import revisions

    root = tmp_path / "source"
    root.mkdir()
    entry = Path("model/knowledge/business/orders.yaml")
    first = revisions.append(
        root,
        entry,
        {
            "id": "orders",
            "rules": [{"id": "policy", "kind": "rule", "content": "旧版"}],
        },
        expected_rev=None,
        owner="approval",
    )
    second = revisions.append(
        root,
        entry,
        {
            "id": "orders",
            "rules": [{"id": "policy", "kind": "rule", "content": "新版"}],
        },
        expected_rev=first.rev,
        owner="approval",
    )
    return root, first, second


def _source_chain_client(monkeypatch, root, *, structured=False):
    from semantica_dataagent import document_api, project_context

    values = {
        "knowledge_generation": "test",
        "source_directory": str(root),
    }
    if structured:
        values.update(
            {
                "knowledge_retrieval_mode": "structured",
                "structured_categories": '["model"]',
            }
        )
    monkeypatch.setattr(document_api.knowledge, "settings", lambda: values)
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(document_api.knowledge, "execute", lambda *_: [])

    def handler(request):
        assert request.url.path == "/api/v1/document"
        try:
            return httpx.Response(
                200, json=document_api.read_document(request.url.params["doc_id"])
            )
        except project_context.RetrievalForbidden:
            return httpx.Response(403)
        except ValueError:
            return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test")


def _admit_structured_category(monkeypatch, category):
    from semantica_dataagent import coverage, project_context

    monkeypatch.setattr(project_context, "generation_is_readable", lambda *_: True)
    monkeypatch.setattr(
        coverage,
        "read_report",
        lambda project, _: coverage.CoverageReport(
            project_id=project.project_id,
            generation=project.generation,
            categories={
                category: coverage.CategoryCoverage(
                    denominator=1, counts=coverage.Counts(expressed=1)
                )
            },
        ),
    )


def _passage_args():
    return SimpleNamespace(
        repeat=1, agent="pi", provider_id="p", model="m", project="default"
    )


def _passage_question(ref):
    return SimpleNamespace(
        id="q1",
        question="订单规则",
        category="orders",
        acceptable_passages=[SimpleNamespace(ref=ref, to_dict=lambda: {"ref": ref})],
    )


def _knowledge_answer(ref):
    return {
        "citations": [{"type": "knowledge", "ref": ref}],
        "stream_error": False,
        "answer_text": "规则",
        "sql": None,
        "clarification": False,
        "tool_calls": [],
    }


def _passage_report(result, *, scored=True):
    run = {
        "comparison": result,
        "clarification_received": False,
        "citations": [],
    }
    rows = [
        {
            "id": "q1",
            "scored": scored,
            "result": result,
            "runs": [run],
        }
    ]
    return {
        "questions": [],
        "passage_questions": rows,
        "paired_metrics": eval_paired._metrics(rows),
    }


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


def test_document_passage_citation_is_scored(monkeypatch):
    answer = {
        "citations": [{"type": "document", "ref": PASSAGE}],
        "stream_error": False,
        "answer_text": "规则",
        "sql": None,
        "clarification": False,
        "tool_calls": [],
    }
    monkeypatch.setattr(eval_paired, "_ask", lambda *args, **kwargs: answer)
    with httpx.Client(base_url="http://test") as client:
        rows = eval_paired._passage_entries(
            client,
            [_passage_question(PASSAGE)],
            _passage_args(),
        )
    assert rows[0]["result"] == "correct"


def test_document_passage_citation_must_match_gold(monkeypatch):
    answer = {
        "citations": [{"type": "document", "ref": "document:operations/other.md"}],
        "stream_error": False,
        "answer_text": "规则",
        "sql": None,
        "clarification": False,
        "tool_calls": [],
    }
    monkeypatch.setattr(eval_paired, "_ask", lambda *args, **kwargs: answer)
    with httpx.Client(base_url="http://test") as client:
        rows = eval_paired._passage_entries(
            client,
            [_passage_question(PASSAGE)],
            _passage_args(),
        )
    assert rows[0]["result"] == "wrong"


def test_structured_passage_citation_resolves_through_source_chain(
    tmp_path, monkeypatch
):
    root, _, second = _seed_rule_versions(tmp_path)
    ref = f"knowledge:orders/policy@{second.rev}"
    monkeypatch.setattr(
        eval_paired, "_ask", lambda *args, **kwargs: _knowledge_answer(ref)
    )
    with _source_chain_client(monkeypatch, root) as client:
        rows = eval_paired._passage_entries(
            client, [_passage_question(ref)], _passage_args()
        )
    assert rows[0]["result"] == "correct"
    assert rows[0]["runs"][0]["accepted_citations"] == [ref]
    assert rows[0]["runs"][0]["citation_resolution"] == {
        "unresolved": 0,
        "retired": 0,
        "forbidden": 0,
    }


def test_structured_citation_maps_generated_document_to_gold(tmp_path, monkeypatch):
    root, _, second = _seed_rule_versions(tmp_path)
    ref = f"knowledge:orders/policy@{second.rev}"
    document = "document:model/orders/policy.md"
    monkeypatch.setattr(
        eval_paired, "_ask", lambda *args, **kwargs: _knowledge_answer(ref)
    )
    with _source_chain_client(monkeypatch, root) as client:
        rows = eval_paired._passage_entries(
            client, [_passage_question(document)], _passage_args()
        )
    assert rows[0]["result"] == "correct"
    assert rows[0]["runs"][0]["accepted_citations"] == [document]


def test_retired_structured_passage_citation_does_not_pass(tmp_path, monkeypatch):
    root, first, _ = _seed_rule_versions(tmp_path)
    ref = f"knowledge:orders/policy@{first.rev}"
    document = "document:model/orders/policy.md"
    monkeypatch.setattr(
        eval_paired, "_ask", lambda *args, **kwargs: _knowledge_answer(ref)
    )
    with _source_chain_client(monkeypatch, root) as client:
        rows = eval_paired._passage_entries(
            client, [_passage_question(document)], _passage_args()
        )
    assert rows[0]["result"] == "wrong"
    assert rows[0]["runs"][0]["accepted_citations"] == []
    assert rows[0]["runs"][0]["citation_resolution"]["retired"] == 1


def test_missing_structured_passage_citation_is_unresolved(tmp_path, monkeypatch):
    root, _, _ = _seed_rule_versions(tmp_path)
    ref = "knowledge:orders/policy@" + "f" * 32
    monkeypatch.setattr(
        eval_paired, "_ask", lambda *args, **kwargs: _knowledge_answer(ref)
    )
    with _source_chain_client(monkeypatch, root) as client:
        rows = eval_paired._passage_entries(
            client, [_passage_question(ref)], _passage_args()
        )
    assert rows[0]["result"] == "wrong"
    assert rows[0]["runs"][0]["citation_resolution"]["unresolved"] == 1


def test_forbidden_structured_passage_citation_is_classified(tmp_path, monkeypatch):
    root, first, _ = _seed_rule_versions(tmp_path)
    ref = f"knowledge:orders/policy@{first.rev}"
    monkeypatch.setattr(
        eval_paired, "_ask", lambda *args, **kwargs: _knowledge_answer(ref)
    )
    _admit_structured_category(monkeypatch, "model")
    with _source_chain_client(monkeypatch, root, structured=True) as client:
        rows = eval_paired._passage_entries(
            client, [_passage_question(ref)], _passage_args()
        )
    assert rows[0]["result"] == "wrong"
    assert rows[0]["runs"][0]["citation_resolution"]["forbidden"] == 1


def test_malformed_structured_citation_is_counted_without_a_read(monkeypatch):
    ref = "knowledge:orders/policy@short"
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(500)

    monkeypatch.setattr(
        eval_paired, "_ask", lambda *args, **kwargs: _knowledge_answer(ref)
    )
    with httpx.Client(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        rows = eval_paired._passage_entries(
            client, [_passage_question(ref)], _passage_args()
        )
    assert requests == []
    assert rows[0]["result"] == "wrong"
    assert rows[0]["runs"][0]["citation_resolution"]["unresolved"] == 1


def test_empty_passage_denominator_cannot_pass():
    comparison = {
        "thresholds_met": {"pass_rate": None, "clarification_rate": True},
        "zero_regression": {"met": None},
        "comparability": {"met": None},
    }
    assert eval_paired._release_decision(comparison) == {
        "passed": False,
        "reason": "同代重跑未通过",
        "blockers": ["必需分母为空"],
    }


def test_uncomparable_pair_cannot_pass():
    comparison = eval_paired._comparison(
        _passage_report("uncomparable"),
        _passage_report("uncomparable"),
    )
    assert comparison["comparability"] == {
        "definition": "基线与候选都必须给出可比较的题级结果",
        "denominator": 1,
        "uncomparable_ids": ["q1"],
        "met": False,
    }
    assert "不可比" in eval_paired._threshold_blockers(comparison)


def test_metric_regression_cannot_pass():
    comparison = {
        "thresholds_met": {"pass_rate": False, "clarification_rate": True},
        "zero_regression": {"met": True},
        "comparability": {"met": True},
    }
    assert eval_paired._release_decision(comparison) == {
        "passed": False,
        "reason": "同代重跑未通过",
        "blockers": ["指标回退"],
    }


def test_zero_regression_failure_cannot_pass():
    comparison = {
        "thresholds_met": {"pass_rate": True, "clarification_rate": True},
        "zero_regression": {"met": False},
        "comparability": {"met": True},
    }
    assert eval_paired._release_decision(comparison) == {
        "passed": False,
        "reason": "同代重跑未通过",
        "blockers": ["零回归失败"],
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
                    "effective_mode": "docs",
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
    expected_exit = 0 if candidate == "test_snapshot" else 1
    assert main(arguments) == expected_exit
    expected_modes = (
        ["docs"] * (2 * repeat)
        + ["hybrid"] * (2 * repeat)
        + ["structured"] * (2 * repeat)
    )
    if candidate == "test_snapshot":
        expected_modes += ["docs"] * (2 * repeat)
    assert seen_modes == expected_modes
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
    assert metadata["candidate_read"] is (candidate == "test_snapshot")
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
    release = report["release_gate"]
    if candidate == "test_snapshot":
        assert release["passed"] is True
        assert release["source"] == "same_generation_rerun"
        assert release["blockers"] == []
        assert report["comparisons"]["published_to_candidate"]["thresholds_met"] == {
            "pass_rate": True,
            "clarification_rate": True,
        }
    else:
        assert release["passed"] is False
        assert release["source"] == "candidate_double_read_unavailable"
        assert release["blockers"] == ["不可比"]
        assert "published_to_candidate" not in report["comparisons"]


class _PairedCLIHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/api/v1/generations":
            return self._json(
                200,
                {
                    "generations": [
                        {"name": "test_snapshot", "source_commit": "base-sha"},
                        {"name": "candidate", "source_commit": "candidate-sha"},
                    ]
                },
            )
        if path.endswith("/retrieval"):
            return self._json(
                200,
                {
                    "assessment": {"generation": "test_snapshot"},
                    "settings": {
                        "knowledge_retrieval_mode": "docs",
                        "structured_categories": '["operations"]',
                    },
                    "effective_mode": "docs",
                },
            )
        if path.endswith("/retrieval/history"):
            return self._json(200, [{"fingerprint": "setting-version"}])
        self.send_error(404)

    def do_POST(self):
        path = urlsplit(self.path).path
        body = self._body()
        if path == "/api/v1/eval-tokens":
            return self._json(201, {"token": "test-eval"})
        if path == "/api/v1/eval-tokens/revoke":
            self.send_response(204)
            self.end_headers()
            return
        if path == "/api/v1/conversations/ask":
            mode = self.headers.get(EVAL_MODE_HEADER)
            if mode == "docs":
                self.server.docs_asks += 1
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
            if (
                mode == "docs"
                and self.server.regress_after_docs_asks is not None
                and self.server.docs_asks > self.server.regress_after_docs_asks
            ):
                citations = []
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
            payload = stream.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if path == "/api/v1/queries/plan":
            return self._json(200, {"id": "plan", "execution_limit": 100})
        if path == "/api/v1/queries/plan/execute":
            return self._json(
                200,
                {"columns": ["order_count"], "rows": [[5]], "row_count": 1},
            )
        self.send_error(404)


@contextmanager
def _paired_cli_server(*, regress_after_docs_asks=None):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _PairedCLIHandler)
    server.docs_asks = 0
    server.regress_after_docs_asks = regress_after_docs_asks
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _run_paired_cli(base_url, generation, report):
    executable = Path(sys.executable).with_name("semantica-dataagent")
    assert executable.exists(), executable
    return subprocess.run(
        [
            str(executable),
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
            base_url,
            "--token",
            "ISSUE695_CLI_TOKEN",
            "--agent",
            "pi",
            "--provider-id",
            "provider",
            "--model",
            "model",
            "--generation",
            generation,
            "--report",
            str(report),
            "--retrieval-mode",
            "paired",
            "--repeat",
            "1",
        ],
        env={**os.environ, "ISSUE695_CLI_TOKEN": "test-admin"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_paired_cli_process_returns_success_only_for_same_generation_pass(tmp_path):
    with _paired_cli_server() as base_url:
        passed = _run_paired_cli(base_url, "test_snapshot", tmp_path / "passed")
    with _paired_cli_server(regress_after_docs_asks=2) as base_url:
        regressed = _run_paired_cli(base_url, "test_snapshot", tmp_path / "regressed")
    with _paired_cli_server() as base_url:
        blocked = _run_paired_cli(base_url, "candidate", tmp_path / "blocked")
    assert passed.returncode == 0, passed.stderr
    assert regressed.returncode == 1, regressed.stderr
    assert blocked.returncode == 1, blocked.stderr
    passed_report = json.loads((tmp_path / "passed.json").read_text())
    regressed_report = json.loads((tmp_path / "regressed.json").read_text())
    blocked_report = json.loads((tmp_path / "blocked.json").read_text())
    assert passed_report["release_gate"]["passed"] is True
    assert passed_report["metadata"]["candidate_read"] is True
    assert "指标回退" in passed_report["release_gate"]["diagnostic_blockers"]
    assert "零回归失败" in passed_report["release_gate"]["diagnostic_blockers"]
    assert "指标回退" not in passed.stderr
    assert "零回归失败" not in passed.stderr
    assert regressed_report["release_gate"]["passed"] is False
    assert "指标回退" in regressed.stderr
    assert blocked_report["release_gate"]["passed"] is False
    assert blocked_report["metadata"]["candidate_read"] is False
    assert "不可比" in blocked.stderr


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
