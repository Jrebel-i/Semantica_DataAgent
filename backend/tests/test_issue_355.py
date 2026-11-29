"""Regression tests for the evaluation command project parameter (#355)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from test_conversation_project import _headers, _project
from test_conversation_project import client as client  # noqa: PLC0414

from semantica_dataagent import cli, sql_validation, table_api
from semantica_dataagent import eval as eval_module
from semantica_dataagent.auth import Requester
from semantica_dataagent.db import ProjectMember, sessions
from semantica_dataagent.eval import (
    _mcp_url_with_project,
    remove_token,
    temporary_token,
)
from semantica_dataagent.mcp_project import MCPProjectRejection, resolve_mcp_project


def _eval_args(tmp_path: Path, **overrides):
    values = {
        "questions": tmp_path / "questions.yaml",
        "report": tmp_path / "report",
        "top_k": 5,
        "agent": None,
        "model": None,
        "provider_id": None,
        "provider_url": None,
        "provider_type": None,
        "mcp_url": None,
        "workspace": tmp_path / "workspace",
        "agent_timeout": 30.0,
        "project": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def run_eval(monkeypatch, tmp_path):
    """Run ``_run_eval`` with recording retrieval/validation fakes."""
    retrieved: list[tuple] = []
    validated: list[tuple] = []

    monkeypatch.setattr(
        eval_module,
        "load_questions",
        lambda path: [SimpleNamespace(id="q1", question="订单", dialect="hive")],
    )

    def fake_run_evaluation(questions, *, retrieve, validate, top_k, mode, **kwargs):
        retrieve("订单")
        validate("SELECT id FROM shop.orders", "hive")
        return {
            "mode": mode,
            "questions": [],
            "metrics": {
                "questions": 1,
                "table_recall_at_5": 1.0,
                "validate_sql_pass_rate": 1.0,
            },
        }

    monkeypatch.setattr(eval_module, "run_evaluation", fake_run_evaluation)
    monkeypatch.setattr(
        eval_module,
        "write_reports",
        lambda report, prefix: (Path("report.md"), Path("report.json")),
    )

    def fake_search(query, scope, top_k, category=None, project_id=None):
        retrieved.append((query, scope, top_k, category, project_id))
        return []

    def fake_validate(sql, dialect="hive", project_id=None):
        validated.append((sql, dialect, project_id))
        return {"status": "pass"}

    monkeypatch.setattr(table_api, "search_knowledge", fake_search)
    monkeypatch.setattr(sql_validation, "validate_sql", fake_validate)

    def invoke(args):
        assert cli._run_eval(args) == 0
        return retrieved, validated

    return invoke


def test_eval_parser_exposes_project_and_keeps_none_default():
    base = ["eval", "--questions", "questions.yaml", "--report", "report"]
    assert cli._parser().parse_args(base).project is None

    parsed = cli._parser().parse_args([*base, "--project", "warehouse-b"])
    assert parsed.project == "warehouse-b"


def test_retrieval_mode_passes_project_to_search_and_validation(run_eval, tmp_path):
    retrieved, validated = run_eval(_eval_args(tmp_path, project="warehouse-b"))
    assert retrieved == [("订单", "tables", 5, None, "warehouse-b")]
    assert validated == [("SELECT id FROM shop.orders", "hive", "warehouse-b")]


def test_retrieval_mode_without_project_keeps_default_behaviour(run_eval, tmp_path):
    retrieved, validated = run_eval(_eval_args(tmp_path))
    assert retrieved == [("订单", "tables", 5, None, None)]
    assert validated == [("SELECT id FROM shop.orders", "hive", None)]


def test_agent_mode_grants_project_and_passes_it_to_mcp(
    run_eval, monkeypatch, tmp_path
):
    monkeypatch.delenv("DATAAGENT_EVAL_MCP_TOKEN", raising=False)
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    temp_calls: list[str | None] = []
    collected: dict = {}

    monkeypatch.setattr(
        cli,
        "_provider",
        lambda args, model: (object(), "http://mcp.local/mcp/?mode=stream"),
    )

    def fake_temporary_token(project_id=None):
        temp_calls.append(project_id)
        return "eval-token", None

    async def fake_collect(questions, **kwargs):
        collected.update(kwargs)
        return {}, {}, {}, {}

    monkeypatch.setattr(eval_module, "temporary_token", fake_temporary_token)
    monkeypatch.setattr(eval_module, "collect_agent_answers", fake_collect)

    args = _eval_args(
        tmp_path,
        agent="pi",
        model="model",
        project="warehouse-b",
    )
    retrieved, validated = run_eval(args)

    assert temp_calls == ["warehouse-b"]
    assert collected["mcp_token"] == "eval-token"
    query = parse_qs(urlsplit(collected["mcp_url"]).query)
    assert query == {"mode": ["stream"], "project": ["warehouse-b"]}
    assert retrieved == [("订单", "tables", 5, None, "warehouse-b")]
    assert validated == [("SELECT id FROM shop.orders", "hive", "warehouse-b")]


def test_agent_mode_without_project_keeps_mcp_url(run_eval, monkeypatch, tmp_path):
    monkeypatch.delenv("DATAAGENT_EVAL_MCP_TOKEN", raising=False)
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    collected: dict = {}

    monkeypatch.setattr(
        cli, "_provider", lambda args, model: (object(), "http://mcp.local/mcp/")
    )
    monkeypatch.setattr(
        eval_module, "temporary_token", lambda project_id=None: ("eval-token", None)
    )

    async def fake_collect(questions, **kwargs):
        collected.update(kwargs)
        return {}, {}, {}, {}

    monkeypatch.setattr(eval_module, "collect_agent_answers", fake_collect)

    retrieved, validated = run_eval(_eval_args(tmp_path, agent="pi", model="model"))

    assert collected["mcp_url"] == "http://mcp.local/mcp/"
    assert retrieved == [("订单", "tables", 5, None, None)]
    assert validated == [("SELECT id FROM shop.orders", "hive", None)]


def test_mcp_url_with_project_replaces_existing_project_and_keeps_fragment():
    assert (
        _mcp_url_with_project(
            "https://example.test/mcp/?project=old&mode=stream#frag", "new"
        )
        == "https://example.test/mcp/?mode=stream&project=new#frag"
    )
    assert _mcp_url_with_project("https://example.test/mcp/", None) == (
        "https://example.test/mcp/"
    )


def test_temporary_token_grants_only_the_target_project(client):
    c, admin = client
    project = _project(c, admin, f"i355 {uuid4().hex[:8]}", "warehouse")["id"]
    disabled = c.put(
        f"/api/v1/projects/{project}/auto-build",
        headers=_headers(admin),
        json={"enabled": False},
    )
    assert disabled.status_code == 200, disabled.text

    token, token_id = temporary_token(project)
    try:
        with sessions()() as db:
            member = db.get(ProjectMember, (project, token_id))
            assert member is not None and member.role == "member"
            assert db.get(ProjectMember, ("default", token_id)) is None

        requester = Requester(id=token_id, role="user", token=token)
        assert resolve_mcp_project(requester, None, project) == project
        assert resolve_mcp_project(requester, None, None) == project
        with pytest.raises(MCPProjectRejection):
            resolve_mcp_project(requester, None, "default")
    finally:
        remove_token(token_id)

    with sessions()() as db:
        assert db.get(ProjectMember, (project, token_id)) is None
        assert db.get(ProjectMember, ("default", token_id)) is None


def test_temporary_token_without_project_keeps_default_membership(client):
    token, token_id = temporary_token()
    try:
        with sessions()() as db:
            member = db.get(ProjectMember, ("default", token_id))
            assert member is not None and member.role == "member"
        assert (
            resolve_mcp_project(
                Requester(id=token_id, role="user", token=token), None, None
            )
            == "default"
        )
    finally:
        remove_token(token_id)


def test_unknown_project_is_rejected_before_creating_a_token(client):
    with pytest.raises(ValueError, match="project not found"):
        temporary_token(f"missing-{uuid4().hex}")
