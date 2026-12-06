"""MCP structured Concept and Metric reads (#640)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_mcp_contract import call_registered

CONCEPT = "concept:i640-orders"
METRIC = "metric:i640-count"
STANDALONE_METRIC = "metric:i640-standalone"
DOC = "document:i640/rules.md"
GRAIN = {
    "entity_keys": ["field:shop.orders.id"],
    "time": {
        "field_ref": "field:shop.orders.created_at",
        "unit": "day",
        "timezone": "Asia/Shanghai",
    },
}
DEPENDENCIES = {
    "table_refs": ["table:shop.orders"],
    "field_refs": {
        "expression": ["field:shop.orders.id"],
        "filter": ["field:shop.orders.dt"],
        "grain": [
            "field:shop.orders.id",
            "field:shop.orders.created_at",
        ],
    },
    "relationship_refs": [],
}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    token = initialize()
    with TestClient(app, base_url="http://127.0.0.1:8000") as test_client:
        yield test_client, token


def _evidence(owner_kind, attribute, status="fresh"):
    return {
        "owner_kind": owner_kind,
        "owner_ref": CONCEPT if owner_kind == "concept" else METRIC,
        "attribute": attribute,
        "doc_ref": DOC,
        "category": "i640",
        "project_id": "default",
        "generation": "i640_generation",
        "section_ref": None,
        "section_path": None,
        "line_start": None,
        "line_end": None,
        "anchor_sha256": None,
        "status": status,
    }


CONCEPT_EVIDENCE = _evidence("concept", "description")
METRIC_EVIDENCE = _evidence("metric_definition", "expression")


def _install_fake_graph(monkeypatch):
    from semantica_dataagent import knowledge

    monkeypatch.setattr(
        knowledge,
        "settings",
        lambda project_id=None: {
            "knowledge_generation": "i640_generation",
            "_project_id": project_id or "default",
            "_project_type": "warehouse",
            "neo4j_uri": "bolt://127.0.0.1:1",
            "neo4j_user": "neo4j",
            "neo4j_password": "secret",
            "milvus_uri": "http://127.0.0.1:1",
        },
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _values: object())

    def execute(_store, query, params):
        if params["ref"].endswith(":missing"):
            return []
        if "AS concept" in query:
            return [
                {
                    "concept": {
                        "ref": CONCEPT,
                        "name": "订单",
                        "description": None,
                        "synonyms": [],
                        "source": "overrides",
                        "evidence": [CONCEPT_EVIDENCE],
                    },
                    "mappings": [
                        {
                            "target": {
                                "ref": "field:shop.orders.id",
                                "catalog": None,
                                "database": "shop",
                                "table": "orders",
                                "name": "id",
                            },
                            "edge": {
                                "description": "订单编号",
                                "condition": "id IS NOT NULL",
                                "is_primary": True,
                            },
                        }
                    ],
                    "metrics": [
                        {
                            "ref": METRIC,
                            "name": "订单数",
                            "expression": "COUNT(*)",
                            "dialect": "doris",
                            "grain_json": json.dumps(GRAIN),
                            "evidence": [METRIC_EVIDENCE],
                        }
                    ],
                    "documents": [{"ref": DOC, "name": "rules.md"}],
                }
            ]
        if "AS metric" in query:
            return [
                {
                    "metric": {
                        "ref": params["ref"],
                        "name": "订单数",
                        "description": None,
                        "concept_ref": (
                            None if params["ref"] == STANDALONE_METRIC else CONCEPT
                        ),
                        "expression": "COUNT(*)",
                        "dialect": "doris",
                        "grain_json": json.dumps(GRAIN),
                        "dependencies_json": json.dumps(DEPENDENCIES),
                        "evidence": [METRIC_EVIDENCE],
                    }
                }
            ]
        return []

    monkeypatch.setattr(knowledge, "execute", execute)


def _call(name, arguments):
    from semantica_dataagent.app import create_mcp

    return call_registered(create_mcp(), name, arguments)


def test_search_knowledge_scope_exposes_concepts_and_metrics(client):
    from semantica_dataagent.app import create_mcp

    _client, _token = client
    tools = create_mcp()._tool_manager.list_tools()
    scope = next(tool for tool in tools if tool.name == "search_knowledge").parameters[
        "properties"
    ]["scope"]
    assert scope["enum"] == [
        "tables",
        "fields",
        "docs",
        "tasks",
        "concepts",
        "metrics",
        "all",
    ]


def test_search_knowledge_passes_category_scope_error_through(client):
    _client, _token = client

    result = _call(
        "search_knowledge",
        {"query": "orders", "scope": "metrics", "category": "i640"},
    )

    assert result.isError
    assert result.structuredContent["code"] == "invalid_input"
    assert result.structuredContent["message"] == "category requires docs or all scope"


def test_read_concept_returns_mapping_metric_and_evidence(client, monkeypatch):
    _client, _token = client
    _install_fake_graph(monkeypatch)

    result = _call("read_concept", {"ref": CONCEPT})

    assert not result.isError, result.structuredContent
    assert result.structuredContent == {
        "ref": CONCEPT,
        "name": "订单",
        "description": None,
        "synonyms": [],
        "source": "overrides",
        "evidence": [CONCEPT_EVIDENCE],
        "maps_to": [
            {
                "ref": "field:shop.orders.id",
                "name": "shop.orders.id",
                "description": "订单编号",
                "condition": "id IS NOT NULL",
                "is_primary": True,
            }
        ],
        "metrics": [
            {
                "ref": METRIC,
                "name": "订单数",
                "expression": "COUNT(*)",
                "dialect": "doris",
                "grain": GRAIN,
                "evidence": [METRIC_EVIDENCE],
            }
        ],
        "documents": [{"ref": DOC, "name": "rules.md"}],
    }


def test_read_metric_returns_definition_dependencies_and_evidence(client, monkeypatch):
    _client, _token = client
    _install_fake_graph(monkeypatch)

    result = _call("read_metric", {"ref": METRIC})

    assert not result.isError, result.structuredContent
    assert result.structuredContent == {
        "ref": METRIC,
        "name": "订单数",
        "description": None,
        "concept_ref": CONCEPT,
        "expression": "COUNT(*)",
        "dialect": "doris",
        "grain": GRAIN,
        "dependencies": DEPENDENCIES,
        "table_refs": ["table:shop.orders"],
        "fields": [
            "field:shop.orders.created_at",
            "field:shop.orders.dt",
            "field:shop.orders.id",
        ],
        "evidence": [METRIC_EVIDENCE],
    }


def test_read_standalone_metric_returns_definition_and_evidence(client, monkeypatch):
    _client, _token = client
    _install_fake_graph(monkeypatch)

    result = _call("read_metric", {"ref": STANDALONE_METRIC})

    assert not result.isError, result.structuredContent
    assert result.structuredContent == {
        "ref": STANDALONE_METRIC,
        "name": "订单数",
        "description": None,
        "concept_ref": None,
        "expression": "COUNT(*)",
        "dialect": "doris",
        "grain": GRAIN,
        "dependencies": DEPENDENCIES,
        "table_refs": ["table:shop.orders"],
        "fields": [
            "field:shop.orders.created_at",
            "field:shop.orders.dt",
            "field:shop.orders.id",
        ],
        "evidence": [METRIC_EVIDENCE],
    }


@pytest.mark.parametrize(
    ("name", "arguments", "missing"),
    [
        ("read_concept", {"ref": "concept:missing"}, "Concept not found"),
        ("read_metric", {"ref": "metric:missing"}, "Metric not found"),
    ],
)
def test_unknown_structured_ref_is_invalid_input(
    client, monkeypatch, name, arguments, missing
):
    _client, _token = client
    _install_fake_graph(monkeypatch)

    result = _call(name, arguments)

    assert result.isError
    assert result.structuredContent["code"] == "invalid_input"
    assert result.structuredContent["message"] == missing


def test_structured_read_tools_are_read_only_warehouse_tools(client):
    from semantica_dataagent.mcp_context import DEFAULT_EVAL_ALLOWED_TOOLS
    from semantica_dataagent.permissions import MCP_TOOL_PERMISSIONS
    from semantica_dataagent.project_types import TOOL_PROJECT_TYPES

    _client, _token = client
    for name in ("read_concept", "read_metric"):
        assert MCP_TOOL_PERMISSIONS[name] == "knowledge.read"
        assert TOOL_PROJECT_TYPES[name] == ("warehouse",)
        assert name in DEFAULT_EVAL_ALLOWED_TOOLS


def test_read_only_evaluation_rejects_online_write_tools(client):
    from semantica_dataagent.auth import Requester
    from semantica_dataagent.mcp_context import bind_mcp_context

    _client, token = client
    me = _client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"}).json()
    requester = Requester(id=me["user_id"], role=me["role"], token=token)
    with bind_mcp_context(requester, project_id="default", evaluation_read_only=True):
        result = _call("propose_query", {"sql": "SELECT 1"})

    assert result.isError
    assert result.structuredContent["code"] == "invalid_input"
    assert "只读评测" in result.structuredContent["message"]
