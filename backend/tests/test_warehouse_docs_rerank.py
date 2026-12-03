"""Comprehensive tests for warehouse docs reranking and whole-batch fallback (#483)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_mcp_contract import call_registered

from semantica_dataagent import knowledge, project_context, rerank_client, rerank_config
from semantica_dataagent.app import create_mcp
from semantica_dataagent.cli import initialize
from semantica_dataagent.db import ProjectSetting, sessions
from semantica_dataagent.mcp_context import bind_mcp_context


class _FakeDocStores:
    """In-memory Neo4j + Milvus double supporting docs, tables, fields, tasks, concepts."""

    def __init__(self, *, chunks: list[dict], extra_entities: list[dict] | None = None):
        self.chunks = chunks
        self.extra_entities = extra_entities or []
        self.queries: list[tuple[str, dict]] = []
        self.vector_calls = 0

    def execute_query(self, query: str, params: dict):
        self.queries.append((query, params))
        if "db.index.fulltext.queryNodes" not in query:
            return {"success": True, "records": []}
        scopes = params["scopes"]
        category = params.get("category")
        rows = []
        all_items = [*self.chunks, *self.extra_entities]
        for item in all_items:
            kind = item["ref"].split(":", 1)[0]
            item_scope = "docs" if kind == "chunk" else kind + "s"
            if item_scope not in scopes:
                continue
            if category is not None and item.get("category") != category:
                continue
            rows.append({"source": "fulltext", "item": dict(item)})
        return {"success": True, "records": rows}

    def search(self, **kwargs):
        self.vector_calls += 1
        filt = kwargs.get("filter", "")
        hits = []
        for item in [*self.chunks, *self.extra_entities]:
            kind = item["ref"].split(":", 1)[0]
            item_scope = "docs" if kind == "chunk" else kind + "s"
            if f'"{item_scope}"' not in filt:
                continue
            if 'metadata["category"] ==' in filt:
                cat = item.get("category") or ""
                if json.dumps(cat, ensure_ascii=False) not in filt:
                    continue
            hits.append({"entity": {"metadata": dict(item)}})
        return [hits[: kwargs.get("limit", 15)]]


def _make_chunks(count: int, *, category: str = "metrics") -> list[dict]:
    chunks = []
    for idx in range(count):
        chunks.append(
            {
                "ref": f"chunk:doc{idx}#c{idx}",
                "doc_id": f"doc:{idx}",
                "path": f"docs/{category}/file_{idx}.md",
                "section": f"Section {idx}" if idx % 2 == 0 else "",
                "content": f"支付销售额口径说明第 {idx} 条：包含当日成交与退款规则。",
                "category": category,
            }
        )
    return chunks


@pytest.fixture
def rerank_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("DATAAGENT_RERANK_API_KEY", "sk-secret-rerank-token-999")
    monkeypatch.setattr(rerank_config, "_rerank_transport", None)
    monkeypatch.setattr(
        project_context, "generation_is_readable", lambda *_a, **_kw: True
    )
    admin_token = initialize()
    from semantica_dataagent.app import app

    with TestClient(app) as client:
        yield client, admin_token, tmp_path


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _configure_platform(
    client: TestClient,
    admin_token: str,
    *,
    extra: dict[str, str | None] | None = None,
) -> None:
    values: dict[str, str | None] = {
        "rerank_url": "https://rerank.example.test",
        "rerank_model": "BAAI/bge-reranker-v2-m3",
        **(extra or {}),
    }
    resp = client.put(
        "/api/v1/settings",
        headers=_headers(admin_token),
        json={"values": values},
    )
    assert resp.status_code == 200, resp.text


def _create_project(
    client: TestClient, admin_token: str, name: str, project_type: str = "warehouse"
) -> str:
    resp = client.post(
        "/api/v1/projects",
        headers=_headers(admin_token),
        json={"name": name, "type": project_type},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _enable_project_rerank(
    client: TestClient, admin_token: str, project_id: str, enabled: bool = True
) -> None:
    resp = client.put(
        f"/api/v1/projects/{project_id}/rerank",
        headers=_headers(admin_token),
        json={"enabled": enabled},
    )
    assert resp.status_code == 200, resp.text


def _install_transport(monkeypatch: pytest.MonkeyPatch, handler) -> list[httpx.Request]:
    recorded: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return handler(request)

    monkeypatch.setattr(
        rerank_config, "_rerank_transport", httpx.MockTransport(wrapped)
    )
    return recorded


def _install_reverse_ok_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> list[httpx.Request]:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        docs = payload["documents"]
        results = [
            {"index": i, "relevance_score": float(i + 1) / 10.0}
            for i in range(len(docs))
        ]
        return httpx.Response(200, json={"results": results})

    return _install_transport(monkeypatch, handler)


def _bind_fake_stores(monkeypatch: pytest.MonkeyPatch, stores: _FakeDocStores) -> None:
    monkeypatch.setattr(knowledge, "read_graph", lambda _v: stores)
    monkeypatch.setattr(knowledge, "read_vectors", lambda _v: stores)
    monkeypatch.setattr(knowledge, "embedding_embed", lambda *_a: [[1.0, 0.0]])


def test_rest_and_mcp_rerank_matrix_and_capabilities(rerank_env, monkeypatch):
    client, admin_token, _ = rerank_env
    _configure_platform(client, admin_token)

    chunks = [
        *_make_chunks(3, category="metrics"),
        {
            "ref": "chunk:rules#r0",
            "doc_id": "doc:rules",
            "path": "docs/rules/refund.md",
            "section": "退款规则",
            "content": "支付销售额统计扣除当日退款金额。",
            "category": "rules",
        },
        {
            "ref": "chunk:rules#r1",
            "doc_id": "doc:rules2",
            "path": "docs/rules/refund2.md",
            "section": "",
            "content": "支付销售额不包含未支付订单。",
            "category": "rules",
        },
    ]
    extra_entities = [
        {"ref": "table:shop.orders", "name": "orders", "comment": "支付销售额订单表"},
        {"ref": "field:shop.orders.amount", "name": "amount", "comment": "支付销售额"},
        {"ref": "task:build_orders", "name": "build_orders", "has_output": True},
        {"ref": "concept:gmv", "name": "支付销售额", "synonyms": ["GMV"]},
    ]
    stores = _FakeDocStores(chunks=chunks, extra_entities=extra_entities)
    _bind_fake_stores(monkeypatch, stores)

    recorded = _install_reverse_ok_transport(monkeypatch)
    wh_enabled = _create_project(client, admin_token, "wh-enabled", "warehouse")
    wh_disabled = _create_project(client, admin_token, "wh-disabled", "warehouse")
    doc_proj = _create_project(client, admin_token, "doc-proj", "document")

    _enable_project_rerank(client, admin_token, wh_enabled, True)
    # Force a setting row on document project directly to prove type gate still blocks it.
    with sessions().begin() as db:
        db.add(ProjectSetting(project_id=doc_proj, key="rerank_enabled", value="true"))

    recorded.clear()

    # 1. get_capabilities ranking_version == "6" for both warehouse and document projects
    server = create_mcp()
    from semantica_dataagent.auth import Requester

    admin = client.get("/api/v1/me", headers=_headers(admin_token))
    assert admin.status_code == 200, admin.text
    requester = Requester(id=admin.json()["user_id"], role="admin", token=admin_token)
    for pid in (wh_enabled, doc_proj):
        with bind_mcp_context(requester, project_id=pid):
            caps = call_registered(server, "get_capabilities", {})
            assert caps.structuredContent["ranking_version"] == "6"

    # 2. Warehouse enabled + scope=docs -> reranks and REST == MCP order
    baseline_res = knowledge._search_with_meta(
        "支付销售额", "docs", 5, project_id=wh_disabled
    )
    assert baseline_res.rerank_status == "off"
    assert baseline_res.rerank_reason == "disabled"
    assert len(recorded) == 0

    rest_resp = client.get(
        "/api/v1/search",
        headers=_headers(admin_token),
        params={
            "query": "支付销售额",
            "scope": "docs",
            "top_k": 5,
            "project": wh_enabled,
        },
    )
    assert rest_resp.status_code == 200, rest_resp.text
    rest_hits = rest_resp.json()
    assert len(recorded) == 1
    assert recorded[0].headers["authorization"] == "Bearer sk-secret-rerank-token-999"

    with bind_mcp_context(requester, project_id=wh_enabled):
        mcp_res = call_registered(
            server,
            "search_knowledge",
            {"query": "支付销售额", "scope": "docs", "top_k": 5},
        )
    mcp_hits = mcp_res.structuredContent["result"]
    assert [h["ref"] for h in rest_hits] == [h["ref"] for h in mcp_hits]
    assert [h["ref"] for h in rest_hits] == list(
        reversed([h["ref"] for h in baseline_res.hits])
    )
    # RRF scores preserved on hits (non-monotonic after rerank!)
    assert [h["score"] for h in rest_hits] == list(
        reversed([h["score"] for h in baseline_res.hits])
    )

    # 3. Warehouse enabled + scope=docs + category -> reranks
    calls_before = len(recorded)
    cat_resp = client.get(
        "/api/v1/search",
        headers=_headers(admin_token),
        params={
            "query": "支付销售额",
            "scope": "docs",
            "category": "rules",
            "top_k": 5,
            "project": wh_enabled,
        },
    )
    assert cat_resp.status_code == 200
    assert len(recorded) == calls_before + 1
    assert [h["ref"] for h in cat_resp.json()] == ["chunk:rules#r1", "chunk:rules#r0"]

    # 4. Warehouse enabled + scope=all + category -> MUST NOT rerank
    calls_before = len(recorded)
    all_cat_res = knowledge._search_with_meta(
        "支付销售额", "all", 5, category="rules", project_id=wh_enabled
    )
    assert all_cat_res.rerank_status == "off"
    assert all_cat_res.rerank_reason == "scope_not_docs"
    assert len(recorded) == calls_before

    # 5. tables / fields / tasks / concepts -> MUST NOT rerank
    for scope in ("tables", "fields", "tasks", "concepts"):
        res = knowledge._search_with_meta("支付销售额", scope, 5, project_id=wh_enabled)
        assert res.rerank_status == "off"
        assert res.rerank_reason == "scope_not_docs"
    assert len(recorded) == calls_before

    # 6. Document project -> MUST NOT rerank
    doc_res = knowledge._search_with_meta("支付销售额", "docs", 5, project_id=doc_proj)
    assert doc_res.rerank_status == "off"
    assert doc_res.rerank_reason == "non_warehouse"
    assert len(recorded) == calls_before


def test_untrusted_project_type_never_reranks(monkeypatch):
    monkeypatch.setattr(project_context, "generation_is_readable", lambda *_: True)
    stores = _FakeDocStores(chunks=_make_chunks(3))
    _bind_fake_stores(monkeypatch, stores)
    recorded = _install_reverse_ok_transport(monkeypatch)
    monkeypatch.setattr(
        knowledge,
        "settings",
        lambda: {
            "knowledge_generation": "g",
            "rerank_enabled": "true",
            "rerank_url": "https://rerank.example.test",
            "rerank_model": "BAAI/bge-reranker-v2-m3",
            # Deliberately omit _project_type to simulate untrusted values
        },
    )
    res = knowledge._search_with_meta("支付销售额", "docs", 5)
    assert res.rerank_status == "off"
    assert res.rerank_reason == "untrusted_project_type"
    assert len(recorded) == 0


def test_input_formatting_empty_body_and_token_budget_trimming(monkeypatch):
    cfg = rerank_config.RerankConfig(
        url="https://rerank.example.test",
        model="m1",
        timeout_seconds=5.0,
        concurrency=2,
        max_candidates=30,
        query_max_tokens=4,
        passage_max_tokens=8,
        batch_max_tokens=20,
    )
    candidates = [
        {"ref": "chunk:empty#0", "section": "Sec", "content": "   "},
        {"ref": "chunk:doc#1", "section": "指标", "content": "支付销售额包含退款"},
        {
            "ref": "chunk:doc#2",
            "section": "",
            "path": "secret/path.md",
            "content": "订单金额",
        },
        {
            "ref": "chunk:doc#3",
            "section": "超预算",
            "content": "这一段会被整批预算截掉",
        },
    ]
    batch = rerank_client.build_rerank_inputs("支付销售额是多少", candidates, cfg)
    assert batch.skip_reason is None
    assert batch.query == "支付销售"
    assert batch.query_tokens == 4
    # Empty body skipped; idx 1 and idx 2 kept; idx 3 trimmed by batch_max_tokens=20
    assert batch.original_indices == (1, 2)
    assert batch.documents[0] == "指标\n支付销售额包"
    assert "secret/path.md" not in batch.documents[1]
    assert batch.documents[1] == "订单金额"

    # Fewer than 2 eligible passages -> skipped, 0 HTTP calls
    calls = 0

    def fail_if_called(_req):
        nonlocal calls
        calls += 1
        raise AssertionError("must not call HTTP")

    transport = httpx.MockTransport(fail_if_called)
    out, outcome = rerank_client.rerank_docs_candidates(
        "支付销售额",
        [
            {"ref": "chunk:empty#0", "content": ""},
            {"ref": "chunk:only#1", "content": "唯一有效段落"},
        ],
        config=cfg,
        ranking_version="6",
        transport=transport,
    )
    assert outcome.status == "skipped"
    assert outcome.reason == "insufficient_candidates"
    assert calls == 0
    assert [item["ref"] for item in out] == ["chunk:empty#0", "chunk:only#1"]


@pytest.mark.parametrize("top_k", [1, 5, 30, 31, 100])
def test_prefix_limit_top_k_preserves_slots_beyond_30(rerank_env, monkeypatch, top_k):
    client, admin_token, _ = rerank_env
    _configure_platform(client, admin_token)
    wh_id = _create_project(client, admin_token, "wh-topk", "warehouse")
    recorded = _install_reverse_ok_transport(monkeypatch)
    _enable_project_rerank(client, admin_token, wh_id, True)
    recorded.clear()

    chunks = _make_chunks(45)
    # Insert an empty-content chunk at index 1 to ensure it stays at index 1
    chunks[1]["content"] = "  "
    stores = _FakeDocStores(chunks=chunks)
    _bind_fake_stores(monkeypatch, stores)

    rt_before = knowledge.round_trip_counts()
    res = knowledge._search_with_meta("支付销售额", "docs", top_k, project_id=wh_id)
    rt_after = knowledge.round_trip_counts()
    assert (rt_after["neo4j"] - rt_before["neo4j"]) + (
        rt_after["milvus"] - rt_before["milvus"]
    ) <= 5

    assert len(res.hits) == min(top_k, 45)
    if top_k == 1:
        # candidate_limit=3, graph_limit=50 -> fulltext returns all 45, prefix <= 30 reranked
        assert res.rerank_status == "applied"
        assert len(recorded) == 1
    else:
        assert res.rerank_status == "applied"
        assert len(recorded) == 1
        assert res.hits[1]["ref"] == chunks[1]["ref"]  # empty body stayed at slot 1

    if top_k >= 31:
        # Items at index >= 30 must remain untouched in exact original order
        assert [h["ref"] for h in res.hits[30:]] == [c["ref"] for c in chunks[30:top_k]]


def test_ties_preserve_rrf_order_and_ambiguity_preserved(monkeypatch):
    cfg = rerank_config.RerankConfig(
        url="https://rerank.example.test",
        model="m1",
        timeout_seconds=5.0,
        concurrency=2,
        max_candidates=30,
        query_max_tokens=256,
        passage_max_tokens=512,
        batch_max_tokens=8192,
    )
    candidates = [
        {
            "ref": "chunk:a#0",
            "doc_id": "d1",
            "content": "支付销售额口径 A",
            "score": 0.5,
            "sources": ["fulltext"],
            "confidence": "medium",
        },
        {
            "ref": "chunk:b#1",
            "doc_id": "d2",
            "content": "支付销售额口径 B",
            "score": 0.4,
            "sources": ["vector"],
            "confidence": "low",
        },
        {
            "ref": "chunk:c#2",
            "doc_id": "d3",
            "content": "支付销售额口径 C",
            "score": 0.3,
            "sources": ["fulltext", "vector"],
            "confidence": "high",
        },
    ]
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            json={
                "results": [
                    {"index": 0, "relevance_score": 0.8},
                    {"index": 1, "relevance_score": 0.8},
                    {"index": 2, "relevance_score": 0.95},
                ]
            },
        )
    )
    out, outcome = rerank_client.rerank_docs_candidates(
        "支付销售额", candidates, config=cfg, ranking_version="6", transport=transport
    )
    assert outcome.status == "applied"
    assert [h["ref"] for h in out] == ["chunk:c#2", "chunk:a#0", "chunk:b#1"]
    # Exact tie (0 and 1 both 0.8) kept original RRF order (a before b)
    assert out[0]["score"] == 0.3
    assert out[0]["confidence"] == "high"
    assert out[0]["sources"] == ["fulltext", "vector"]
    for hit in out:
        assert "rerank_status" not in hit

    marked = knowledge.mark_ambiguity(out, "支付销售额")
    assert all(hit["ambiguous"] is True for hit in marked)
    assert marked[0]["ambiguity_refs"] == ["chunk:a#0", "chunk:b#1", "chunk:c#2"]


@pytest.mark.parametrize(
    ("mode", "expected_reason", "expected_calls"),
    [
        ("timeout", "timeout", 1),
        ("429", "rate_limited", 1),
        ("500", "http_error", 1),
        ("redirect", "http_error", 1),
        ("transport_error", "transport_error", 1),
        ("non_json", "invalid_response", 1),
        ("missing_index", "invalid_response", 1),
        ("duplicate_index", "invalid_response", 1),
        ("nan_score", "invalid_response", 1),
        ("concurrency_exhausted", "concurrency_exhausted", 0),
        ("invalid_config", "invalid_config", 0),
    ],
)
def test_whole_batch_fallback_on_all_errors(
    rerank_env, monkeypatch, mode, expected_reason, expected_calls
):
    client, admin_token, _ = rerank_env
    _configure_platform(client, admin_token, extra={"rerank_concurrency": "1"})
    _install_reverse_ok_transport(monkeypatch)
    wh_id = _create_project(client, admin_token, "wh-err", "warehouse")

    chunks = _make_chunks(4)
    stores = _FakeDocStores(chunks=chunks)
    _bind_fake_stores(monkeypatch, stores)

    true_baseline = knowledge.search("支付销售额", "docs", 5, project_id=wh_id)
    _enable_project_rerank(client, admin_token, wh_id, True)

    if mode == "invalid_config":
        # Remove platform URL after enabling to trigger runtime invalid_config
        client.put(
            "/api/v1/settings",
            headers=_headers(admin_token),
            json={"values": {"rerank_url": ""}},
        )

    def handler(request: httpx.Request) -> httpx.Response:
        if mode == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if mode == "429":
            return httpx.Response(429, json={"error": "rate limited"})
        if mode == "500":
            return httpx.Response(500, json={"error": "boom"})
        if mode == "redirect":
            return httpx.Response(302, headers={"location": "https://other.test"})
        if mode == "transport_error":
            raise httpx.ConnectError("refused", request=request)
        if mode == "non_json":
            return httpx.Response(200, content=b"not-json")
        if mode == "missing_index":
            return httpx.Response(
                200, json={"results": [{"index": 0, "relevance_score": 1.0}]}
            )
        if mode == "duplicate_index":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"index": 0, "relevance_score": 0.9},
                        {"index": 0, "relevance_score": 0.8},
                        {"index": 1, "relevance_score": 0.7},
                        {"index": 2, "relevance_score": 0.6},
                    ]
                },
            )
        if mode == "nan_score":
            return httpx.Response(
                200,
                content=b'{"results":[{"index":0,"relevance_score":NaN},{"index":1,"relevance_score":0.5},{"index":2,"relevance_score":0.4},{"index":3,"relevance_score":0.3}]}',
            )
        return httpx.Response(200, json={})

    recorded = _install_transport(monkeypatch, handler)

    if mode == "concurrency_exhausted":
        with rerank_client._SLOT_GATE.try_slot(1) as acquired:
            assert acquired is True
            res = knowledge._search_with_meta("支付销售额", "docs", 5, project_id=wh_id)
    else:
        res = knowledge._search_with_meta("支付销售额", "docs", 5, project_id=wh_id)

    assert res.rerank_status == "fallback"
    assert res.rerank_reason == expected_reason
    assert len(recorded) == expected_calls
    assert res.hits == true_baseline


def test_logging_records_metadata_without_secret_query_or_content(
    rerank_env, monkeypatch, caplog
):
    client, admin_token, _ = rerank_env
    _configure_platform(client, admin_token)
    wh_id = _create_project(client, admin_token, "wh-log", "warehouse")
    _install_reverse_ok_transport(monkeypatch)
    _enable_project_rerank(client, admin_token, wh_id, True)

    secret_query = "SECRET_QUERY_MARKER_XYZ"
    secret_content = "SECRET_PASSAGE_CONTENT_ABC"
    chunks = [
        {
            "ref": "chunk:1#0",
            "doc_id": "d1",
            "section": "S1",
            "content": secret_content,
        },
        {
            "ref": "chunk:2#1",
            "doc_id": "d2",
            "section": "S2",
            "content": "other content",
        },
    ]
    _bind_fake_stores(monkeypatch, _FakeDocStores(chunks=chunks))
    _install_reverse_ok_transport(monkeypatch)

    with caplog.at_level(logging.INFO, logger=rerank_client.LOGGER.name):
        res = knowledge._search_with_meta(secret_query, "docs", 5, project_id=wh_id)

    assert res.rerank_status == "applied"
    messages = [
        rec.getMessage()
        for rec in caplog.records
        if rec.name == rerank_client.LOGGER.name
    ]
    assert len(messages) == 1
    msg = messages[0]
    assert f"project_id={wh_id}" in msg
    assert "scope=docs" in msg
    assert "status=applied" in msg
    assert "reason=ok" in msg
    assert "model=BAAI/bge-reranker-v2-m3" in msg
    assert "candidate_count=2" in msg
    assert "elapsed_ms=" in msg
    assert "sk-secret-rerank-token-999" not in msg
    assert secret_query not in msg
    assert secret_content not in msg


def test_forked_child_resets_rerank_slot_gate():
    held = threading.Event()
    release = threading.Event()

    def hold():
        with rerank_client._SLOT_GATE._lock:
            held.set()
            release.wait(10)

    thread = threading.Thread(target=hold, name="rerank-lock-holder", daemon=True)
    thread.start()
    assert held.wait(5)
    try:
        pid = os.fork()
        if pid == 0:
            try:
                with rerank_client._SLOT_GATE.try_slot(1) as acquired:
                    if not acquired:
                        os._exit(3)
            except BaseException:  # noqa: BLE001
                os._exit(2)
            os._exit(0)

        deadline = time.monotonic() + 5
        while True:
            reaped, status = os.waitpid(pid, os.WNOHANG)
            if reaped == pid:
                break
            if time.monotonic() >= deadline:
                os.kill(pid, signal.SIGABRT)
                _, status = os.waitpid(pid, 0)
                break
            time.sleep(0.02)
    finally:
        release.set()
        thread.join(5)

    assert os.waitstatus_to_exitcode(status) == 0


def test_total_deadline_cancels_slow_trickle_stream_and_releases_slot():
    released_chunks = []

    class _SlowTrickleStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for idx in range(5):
                await asyncio.sleep(0.06)
                released_chunks.append(idx)
                yield b'{"results":' if idx == 0 else b"[]"

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, stream=_SlowTrickleStream())
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": i, "relevance_score": float(i)}
                    for i in range(len(body["documents"]))
                ]
            },
        )

    cfg = rerank_config.RerankConfig(
        url="https://rerank.example.test",
        model="m1",
        timeout_seconds=0.14,
        concurrency=1,
        max_candidates=30,
        query_max_tokens=32,
        passage_max_tokens=64,
        batch_max_tokens=1024,
    )
    transport = httpx.MockTransport(handler)
    items = [
        {"ref": "chunk:a#0", "section": "S0", "content": "正文 0"},
        {"ref": "chunk:b#1", "section": "S1", "content": "正文 1"},
    ]

    started = time.monotonic()
    out1, outcome1 = rerank_client.rerank_docs_candidates(
        "测试口径", items, config=cfg, ranking_version="6", transport=transport
    )
    elapsed = time.monotonic() - started
    assert outcome1.status == "fallback"
    assert outcome1.reason == "timeout"
    assert [item["ref"] for item in out1] == ["chunk:a#0", "chunk:b#1"]
    assert elapsed < 0.8
    assert 0 < len(released_chunks) < 5

    # Slot concurrency=1 must have been cleanly released for the next request.
    out2, outcome2 = rerank_client.rerank_docs_candidates(
        "测试口径", items, config=cfg, ranking_version="6", transport=transport
    )
    assert outcome2.status == "applied"
    assert [item["ref"] for item in out2] == ["chunk:b#1", "chunk:a#0"]


def test_total_deadline_does_not_wait_for_dns_worker(monkeypatch):
    dns_started = threading.Event()
    release_dns = threading.Event()

    def blocked_dns(*_args, **_kwargs):
        dns_started.set()
        release_dns.wait(timeout=2)
        raise socket.gaierror

    monkeypatch.setattr(socket, "getaddrinfo", blocked_dns)
    started = time.monotonic()
    try:
        with pytest.raises(httpx.TimeoutException):
            rerank_config.post_rerank_json(
                url="https://rerank.example.test/v1/rerank",
                headers={},
                body={},
                timeout_seconds=0.2,
            )
        assert dns_started.is_set()
        assert time.monotonic() - started < 1.5
    finally:
        release_dns.set()


def test_overflow_oversized_and_deep_responses_fallback_whole_batch(
    rerank_env, monkeypatch
):
    client, admin_token, _ = rerank_env
    _configure_platform(client, admin_token)
    _install_reverse_ok_transport(monkeypatch)
    wh_id = _create_project(client, admin_token, "wh-bad-json", "warehouse")
    chunks = _make_chunks(4)
    _bind_fake_stores(monkeypatch, _FakeDocStores(chunks=chunks))
    baseline = knowledge.search("支付销售额", "docs", 5, project_id=wh_id)
    _enable_project_rerank(client, admin_token, wh_id, True)

    huge_int = "1" + ("0" * 400)
    overflow_body = (
        '{"results":[{"index":0,"relevance_score":'
        + huge_int
        + '},{"index":1,"relevance_score":0.5},{"index":2,"relevance_score":0.4},{"index":3,"relevance_score":0.3}]}'
    ).encode("utf-8")
    deep_body = (b"[" * 1500) + b"0" + (b"]" * 1500)
    oversized_body = b'{"results": [], "pad": "' + (b"x" * (1_048_600)) + b'"}'

    for raw_body in (overflow_body, deep_body, oversized_body):
        _install_transport(
            monkeypatch, lambda _req, b=raw_body: httpx.Response(200, content=b)
        )
        res = knowledge._search_with_meta("支付销售额", "docs", 5, project_id=wh_id)
        assert res.rerank_status == "fallback"
        assert res.rerank_reason == "invalid_response"
        assert res.hits == baseline

        rest = client.get(
            "/api/v1/search",
            headers=_headers(admin_token),
            params={
                "query": "支付销售额",
                "scope": "docs",
                "top_k": 5,
                "project": wh_id,
            },
        )
        assert rest.status_code == 200
        assert [item["ref"] for item in rest.json()] == [
            item["ref"] for item in baseline
        ]


def test_scheme_a_runtime_guard_and_long_section_preserves_content():
    cfg_insecure = rerank_config.RerankConfig(
        url="http://internal.rerank.local/v1/rerank",
        model="m1",
        timeout_seconds=5.0,
        concurrency=2,
        max_candidates=30,
        query_max_tokens=32,
        passage_max_tokens=8,
        batch_max_tokens=1024,
    )
    calls = 0

    def fail_transport(_req):
        nonlocal calls
        calls += 1
        raise AssertionError("must not issue HTTP request for insecure_url")

    items = [
        {
            "ref": "chunk:long-sec#0",
            "section": "一 二 三 四 五 六 七 八 九 十 十一 十二",
            "content": "核心口径正文必须保留",
        },
        {
            "ref": "chunk:long-sec#1",
            "section": "章节二",
            "content": "第二段正文保留",
        },
    ]
    batch = rerank_client.build_rerank_inputs("口径", items, cfg_insecure)
    assert len(batch.documents) == 2
    assert "核" in batch.documents[0] and "心" in batch.documents[0]

    out, outcome = rerank_client.rerank_docs_candidates(
        "口径",
        items,
        config=cfg_insecure,
        ranking_version="6",
        api_key="sk-secret",
        transport=httpx.MockTransport(fail_transport),
    )
    assert outcome.status == "fallback"
    assert outcome.reason == "insecure_url"
    assert calls == 0
    assert [x["ref"] for x in out] == ["chunk:long-sec#0", "chunk:long-sec#1"]
