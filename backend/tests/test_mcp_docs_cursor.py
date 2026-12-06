"""Comprehensive tests for warehouse docs MCP v2 cursor consistency (#484)."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_mcp_contract import call_registered

from semantica_dataagent import knowledge, mcp_contract
from semantica_dataagent.app import create_mcp, table_api
from semantica_dataagent.cli import initialize
from semantica_dataagent.db import User, sessions
from semantica_dataagent.mcp_context import bind_mcp_context


@pytest.fixture
def mcp_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    from semantica_dataagent.app import app

    token = initialize()
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        yield client, token


def _requester(token: str):
    from semantica_dataagent.auth import Requester

    token_digest = hashlib.sha256(token.encode()).hexdigest()
    with sessions()() as db:
        row = db.query(User).filter(User.credential_digest == token_digest).one()
    return Requester(id=row.id, role=row.role, token=token)


def _create_project(
    client: TestClient, admin: str, name: str, project_type: str
) -> str:
    resp = client.post(
        "/api/v1/projects",
        headers={"Authorization": f"Bearer {admin}"},
        json={"name": name, "type": project_type},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _decode_cursor(cursor: str) -> dict:
    return json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))


def _encode_cursor(payload: dict) -> str:
    return base64.urlsafe_b64encode(
        mcp_contract.canonical_json(payload).encode("utf-8")
    ).decode("ascii")


def _make_hits(count: int, *, body_len: int = 80) -> list[dict]:
    return [
        {
            "ref": f"chunk:doc{i}#c{i}",
            "type": "chunk",
            "doc_id": f"doc:{i}",
            "section": f"Section {i}",
            "content": f"口径说明 {i} " + ("x" * body_len),
            "score": round(1.0 - i * 0.01, 4),
            "sources": ["fulltext", "vector"],
            "confidence": "high",
        }
        for i in range(count)
    ]


def _make_search_result(
    hits: list[dict],
    *,
    project_id: str = "default",
    project_type: str = "warehouse",
    generation: str = "gen_1",
    policy_fingerprint: str = "v6:on:model-a",
    rerank_status: str = "applied",
) -> knowledge.SearchResult:
    return knowledge.SearchResult(
        hits=[dict(item) for item in hits],
        project_id=project_id,
        project_type=project_type,
        generation=generation,
        ranking_version=knowledge.RANKING_VERSION,
        rerank_enabled=(rerank_status != "off"),
        rerank_status=rerank_status,  # type: ignore[arg-type]
        rerank_reason="ok",
        rerank_model="model-a" if rerank_status == "applied" else None,
        rerank_candidate_count=len(hits),
        rerank_elapsed_ms=12.0,
        policy_fingerprint=policy_fingerprint,
    )


def _call_search(
    server,
    requester,
    *,
    project_id: str = "default",
    arguments: dict | None = None,
):
    args = dict(arguments or {"query": "支付销售额", "scope": "docs", "top_k": 30})
    with bind_mcp_context(requester, project_id=project_id):
        return call_registered(server, "search_knowledge", args)


@pytest.mark.parametrize("rerank_status", ["applied", "off"])
def test_warehouse_docs_item_pagination_reconstructs_exact_list(
    mcp_env, monkeypatch, rerank_status
):
    _, token = mcp_env
    requester = _requester(token)
    hits = _make_hits(30)
    calls = 0

    def fake_search_with_meta(
        query,
        scope,
        top_k=5,
        category=None,
        *,
        project_id=None,
        mode=None,
        subject=None,
    ):
        nonlocal calls
        calls += 1
        return _make_search_result(
            hits,
            project_id=project_id or "default",
            generation="default_g1",
            policy_fingerprint="pol_v1" if rerank_status == "applied" else "pol_off",
            rerank_status=rerank_status,
        )

    monkeypatch.setattr(knowledge, "_search_with_meta", fake_search_with_meta)
    server = create_mcp()

    collected: list[dict] = []
    cursor = None
    pages = 0
    while True:
        args = {"query": "支付销售额", "scope": "docs", "top_k": 30}
        if cursor is not None:
            args["cursor"] = cursor
        res = _call_search(server, requester, arguments=args)
        assert not res.isError, res.structuredContent
        payload = res.structuredContent
        collected.extend(payload["result"])
        pages += 1
        if not payload.get("truncated"):
            break
        cursor = payload["next_cursor"]
        decoded = _decode_cursor(cursor)
        assert decoded["v"] == 2
        assert decoded["mode"] == "items"
        assert decoded["rerank_status"] == rerank_status

    assert pages == 2
    assert calls == 2
    assert collected == hits


def test_warehouse_docs_oversized_item_char_fragment_pagination(mcp_env, monkeypatch):
    _, token = mcp_env
    requester = _requester(token)
    hits = _make_hits(1, body_len=mcp_contract.PAGE_CHARS + 500)

    monkeypatch.setattr(
        knowledge,
        "_search_with_meta",
        lambda query, scope, top_k=5, category=None, *, project_id=None, mode=None, subject=None: (
            _make_search_result(
                hits,
                project_id=project_id or "default",
                generation="default_g1",
                rerank_status="applied",
            )
        ),
    )
    server = create_mcp()

    fragments: list[str] = []
    cursor = None
    while True:
        args = {"query": "超长规则", "scope": "docs", "top_k": 5}
        if cursor is not None:
            args["cursor"] = cursor
        res = _call_search(server, requester, arguments=args)
        assert not res.isError, res.structuredContent
        payload = res.structuredContent
        assert "result_fragment" in payload
        fragments.append(payload["result_fragment"])
        if not payload.get("truncated"):
            break
        cursor = payload["next_cursor"]
        decoded = _decode_cursor(cursor)
        assert decoded["v"] == 2
        assert decoded["mode"] == "chars"

    assert len(fragments) >= 2
    reconstructed = json.loads("".join(fragments))
    assert reconstructed == hits
    assert "".join(fragments) == mcp_contract.canonical_json(hits)


def test_warehouse_docs_precheck_rejects_with_zero_search_calls(mcp_env, monkeypatch):
    client, token = mcp_env
    requester = _requester(token)
    other_project = _create_project(client, token, "Other Warehouse", "warehouse")

    hits = _make_hits(28)
    calls = 0

    def fake_search_with_meta(
        query,
        scope,
        top_k=5,
        category=None,
        *,
        project_id=None,
        mode=None,
        subject=None,
    ):
        nonlocal calls
        calls += 1
        return _make_search_result(hits, project_id=project_id or "default")

    monkeypatch.setattr(knowledge, "_search_with_meta", fake_search_with_meta)
    server = create_mcp()

    base_args = {"query": "支付销售额", "scope": "docs", "top_k": 30}
    first = _call_search(server, requester, arguments=base_args)
    assert not first.isError
    valid_cursor = first.structuredContent["next_cursor"]
    valid_data = _decode_cursor(valid_cursor)
    assert calls == 1

    calls_before_prechecks = calls
    # 1. Legacy v1 cursor
    v1_cursor = base64.urlsafe_b64encode(
        json.dumps({"fingerprint": valid_data["fingerprint"], "offset": 25}).encode()
    ).decode()
    # 2. Cross-project cursor (issued for default, used on other_project)
    # 3. Malformed / negative / bool offset / invalid sha256 / invalid mode / invalid status
    bad_cursors = [
        ("default", base_args, v1_cursor),
        (other_project, base_args, valid_cursor),
        ("default", {"query": "其他问题", "scope": "docs", "top_k": 30}, valid_cursor),
        (
            "default",
            {"query": "支付销售额", "scope": "docs", "top_k": 30, "category": "m"},
            valid_cursor,
        ),
        (
            "default",
            {"query": "支付销售额", "scope": "docs", "top_k": 29},
            valid_cursor,
        ),
        ("default", base_args, "not-valid-base64!!!"),
        ("default", base_args, base64.urlsafe_b64encode(b"{bad json").decode()),
        ("default", base_args, ""),
        ("default", base_args, _encode_cursor({**valid_data, "offset": -1})),
        ("default", base_args, _encode_cursor({**valid_data, "offset": True})),
        ("default", base_args, _encode_cursor({**valid_data, "offset": False})),
        ("default", base_args, _encode_cursor({**valid_data, "v": True})),
        ("default", base_args, _encode_cursor({**valid_data, "mode": "other"})),
        (
            "default",
            base_args,
            _encode_cursor({**valid_data, "rerank_status": "unknown"}),
        ),
        ("default", base_args, _encode_cursor({**valid_data, "payload_sha256": "abc"})),
    ]

    for proj, args, bad_cursor in bad_cursors:
        res = _call_search(
            server,
            requester,
            project_id=proj,
            arguments={**args, "cursor": bad_cursor},
        )
        assert res.isError
        assert res.structuredContent["code"] == "invalid_input"
        assert "移除 cursor" in res.structuredContent["message"]
        assert "Remove cursor" in res.structuredContent["next_action"]

    assert calls == calls_before_prechecks


@pytest.mark.parametrize(
    "scenario",
    [
        "generation_switch",
        "rank_drift",
        "body_mutation",
        "applied_to_fallback",
        "fallback_to_applied",
        "policy_change",
        "mode_items_to_chars",
        "mode_chars_to_items",
        "offset_out_of_bounds",
    ],
)
def test_warehouse_docs_postcheck_rejects_inconsistent_continuation(
    mcp_env, monkeypatch, scenario
):
    _, token = mcp_env
    requester = _requester(token)

    if scenario == "mode_chars_to_items":
        initial_hits = _make_hits(1, body_len=mcp_contract.PAGE_CHARS + 200)
    else:
        initial_hits = _make_hits(28)

    initial_status = "fallback" if scenario == "fallback_to_applied" else "applied"
    current_result = _make_search_result(
        initial_hits,
        generation="gen_1",
        policy_fingerprint="pol_1",
        rerank_status=initial_status,
    )

    monkeypatch.setattr(
        knowledge,
        "_search_with_meta",
        lambda query, scope, top_k=5, category=None, *, project_id=None, mode=None, subject=None: (
            current_result
        ),
    )
    server = create_mcp()

    args = {"query": "支付销售额", "scope": "docs", "top_k": 30}
    first = _call_search(server, requester, arguments=args)
    assert not first.isError
    cursor = first.structuredContent["next_cursor"]

    if scenario == "generation_switch":
        current_result = _make_search_result(
            initial_hits,
            generation="gen_2",
            policy_fingerprint="pol_1",
            rerank_status="applied",
        )
    elif scenario == "rank_drift":
        drifted = list(reversed(initial_hits))
        current_result = _make_search_result(
            drifted,
            generation="gen_1",
            policy_fingerprint="pol_1",
            rerank_status="applied",
        )
    elif scenario == "body_mutation":
        mutated = [dict(item) for item in initial_hits]
        mutated[0]["content"] = mutated[0]["content"] + " (已修改)"
        current_result = _make_search_result(
            mutated,
            generation="gen_1",
            policy_fingerprint="pol_1",
            rerank_status="applied",
        )
    elif scenario == "applied_to_fallback":
        current_result = _make_search_result(
            initial_hits,
            generation="gen_1",
            policy_fingerprint="pol_1",
            rerank_status="fallback",
        )
    elif scenario == "fallback_to_applied":
        current_result = _make_search_result(
            initial_hits,
            generation="gen_1",
            policy_fingerprint="pol_1",
            rerank_status="applied",
        )
    elif scenario == "policy_change":
        current_result = _make_search_result(
            initial_hits,
            generation="gen_1",
            policy_fingerprint="pol_2",
            rerank_status="applied",
        )
    elif scenario == "mode_items_to_chars":
        oversized = _make_hits(1, body_len=mcp_contract.PAGE_CHARS + 200)
        current_result = _make_search_result(
            oversized,
            generation="gen_1",
            policy_fingerprint="pol_1",
            rerank_status="applied",
        )
    elif scenario == "mode_chars_to_items":
        normal_hits = _make_hits(28)
        current_result = _make_search_result(
            normal_hits,
            generation="gen_1",
            policy_fingerprint="pol_1",
            rerank_status="applied",
        )
    elif scenario == "offset_out_of_bounds":
        shrunk = initial_hits[:10]
        current_result = _make_search_result(
            shrunk,
            generation="gen_1",
            policy_fingerprint="pol_1",
            rerank_status="applied",
        )

    second = _call_search(server, requester, arguments={**args, "cursor": cursor})
    assert second.isError
    assert second.structuredContent["code"] == "invalid_input"
    assert (
        "检索结果已变化，请移除 cursor，从第一页重新检索"
        in second.structuredContent["message"]
    )
    assert "Remove cursor" in second.structuredContent["next_action"]


def test_warehouse_docs_postcheck_rejects_when_meta_missing(mcp_env, monkeypatch):
    _, token = mcp_env
    requester = _requester(token)
    hits = _make_hits(28)

    monkeypatch.setattr(
        knowledge,
        "_search_with_meta",
        lambda query, scope, top_k=5, category=None, *, project_id=None, mode=None, subject=None: (
            _make_search_result(hits)
        ),
    )
    server = create_mcp()

    args = {"query": "支付销售额", "scope": "docs", "top_k": 30}
    first = _call_search(server, requester, arguments=args)
    assert not first.isError
    cursor = first.structuredContent["next_cursor"]

    # Simulate bypassed metadata handoff on continuation
    monkeypatch.setattr(
        table_api,
        "search_knowledge",
        lambda *a, **kw: hits,
    )
    second = _call_search(server, requester, arguments={**args, "cursor": cursor})
    assert second.isError
    assert second.structuredContent["code"] == "invalid_input"
    assert "移除 cursor" in second.structuredContent["message"]


def test_non_warehouse_and_non_docs_keep_v1_cursor_behavior(mcp_env, monkeypatch):
    client, token = mcp_env
    requester = _requester(token)
    doc_project = _create_project(client, token, "Doc Project", "document")
    hits = _make_hits(28)

    monkeypatch.setattr(
        knowledge,
        "_search_with_meta",
        lambda query, scope, top_k=5, category=None, *, project_id=None, mode=None, subject=None: (
            _make_search_result(
                hits,
                project_id=project_id or "default",
                project_type="document" if project_id == doc_project else "warehouse",
                rerank_status="off",
            )
        ),
    )
    server = create_mcp()

    for project_id, scope in [
        (doc_project, "docs"),
        ("default", "tables"),
        ("default", "all"),
    ]:
        args = {"query": "支付销售额", "scope": scope, "top_k": 30}
        first = _call_search(server, requester, project_id=project_id, arguments=args)
        assert not first.isError
        cursor = first.structuredContent["next_cursor"]
        decoded = _decode_cursor(cursor)
        assert set(decoded.keys()) == {"fingerprint", "offset"}

        second = _call_search(
            server,
            requester,
            project_id=project_id,
            arguments={**args, "cursor": cursor},
        )
        assert not second.isError
        assert len(first.structuredContent["result"]) + len(
            second.structuredContent["result"]
        ) == len(hits)


@pytest.mark.parametrize("pagination_mode", ["items", "chars"])
def test_warehouse_v2_cursor_rejected_before_search_in_document_project(
    mcp_env, monkeypatch, pagination_mode: str
):
    client, token = mcp_env
    requester = _requester(token)
    wh_project = _create_project(client, token, "WH Source", "warehouse")
    doc_project = _create_project(client, token, "Doc Target", "document")
    hits = _make_hits(
        2 if pagination_mode == "chars" else 28,
        body_len=13000 if pagination_mode == "chars" else 80,
    )

    search_calls: list[str | None] = []

    def fake_search(
        query,
        scope,
        top_k=5,
        category=None,
        *,
        project_id=None,
        mode=None,
        subject=None,
    ):
        search_calls.append(project_id)
        return _make_search_result(
            hits,
            project_id=project_id or "default",
            project_type="document" if project_id == doc_project else "warehouse",
            rerank_status="applied" if project_id == wh_project else "off",
        )

    monkeypatch.setattr(knowledge, "_search_with_meta", fake_search)
    server = create_mcp()

    args = {"query": "支付销售额", "scope": "docs", "top_k": 30}
    first = _call_search(server, requester, project_id=wh_project, arguments=args)
    assert not first.isError
    v2_cursor = first.structuredContent["next_cursor"]
    decoded = _decode_cursor(v2_cursor)
    assert decoded["v"] == 2
    assert decoded["project_id"] == wh_project
    assert decoded["mode"] == pagination_mode

    search_calls.clear()
    rejected = _call_search(
        server,
        requester,
        project_id=doc_project,
        arguments={**args, "cursor": v2_cursor},
    )
    assert rejected.isError
    assert rejected.structuredContent["code"] == "invalid_input"
    assert "移除 cursor" in rejected.structuredContent["message"]
    assert search_calls == []
