"""Describe and SQL metadata follow a single project read generation."""

import json
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from semantica_dataagent import (
    knowledge,
    mcp_context,
    project_context,
    query_api,
    sample_api,
    sql_validation,
)
from semantica_dataagent.db import (
    Build,
    KnowledgeGeneration,
    MigrationGenerationState,
    Setting,
    generation_pointer,
    sessions,
)
from semantica_dataagent.migration_category_state import NoReadableGeneration
from test_api import client  # noqa: F401
from test_eval_credentials import _mcp_call

SERVING = "describe_serving"
CANDIDATE = "describe_candidate"
TABLE = "/api/v1/tables/shop/orders"


@pytest.fixture
def catalog(client, monkeypatch):  # noqa: F811
    http, token = client
    headers = {"Authorization": f"Bearer {token}"}
    monkeypatch.setenv("DATAAGENT_NEO4J_AUTH", "neo4j/fixture-password")
    with sessions().begin() as db:
        db.merge(Setting(key="neo4j_uri", value="bolt://127.0.0.1:7687"))
        db.merge(Setting(key="neo4j_user", value="neo4j"))
        for generation in (SERVING, CANDIDATE):
            build = Build(
                project_id="default",
                status="succeeded",
                started_at="2026-01-01T00:00:00Z",
                counts="{}",
                generation=generation,
            )
            db.add(build)
            db.flush()
            db.add(KnowledgeGeneration(name=generation, build_id=build.id))
    response = http.post(f"/api/v1/generations/{SERVING}/switch", headers=headers)
    assert response.status_code == 200, response.text

    class Graph:
        def execute_query(self, query, params):
            generation = params["generation"]
            assert generation in (SERVING, CANDIDATE)
            if "SDAChunk" in query:
                records = [{"ref": f"chunk:{generation}", "content": "shop.orders"}]
            elif "HAS_FIELD" in query and (
                not params.get("names") or "shop.orders" in params["names"]
            ):
                records = [
                    {
                        "table": {
                            "name": "orders",
                            "database": "shop",
                            "ref": "table:shop.orders",
                            "comment": generation,
                        },
                        "fields": [
                            {
                                "name": "dt",
                                "type": "date",
                                "comment": "业务日期",
                                "partition": generation == CANDIDATE,
                            }
                        ],
                    }
                ]
            else:
                records = []
            return {"success": True, "records": records}

    graph = Mock(side_effect=lambda _: Graph())
    monkeypatch.setattr(knowledge, "_read_graph", graph)
    return http, token, headers, graph


def test_describe_explicit_generation_overrides_pointer_and_binding(catalog):
    assert knowledge.describe(generation=CANDIDATE)[0]["comment"] == CANDIDATE
    assert knowledge.describe()[0]["comment"] == SERVING
    with project_context.bind_evaluation_read("default", CANDIDATE):
        assert knowledge.describe()[0]["comment"] == CANDIDATE
        assert (
            knowledge.describe(project_id="default", generation=SERVING)[0]["comment"]
            == SERVING
        )


def test_rest_table_detail_pins_read_generation_until_next_request(
    catalog, monkeypatch
):
    http, _, headers, _ = catalog
    original = knowledge.describe

    def switch_then_describe(**kwargs):
        with sessions().begin() as db:
            generation_pointer(db, "default").generation = CANDIDATE
        return original(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(knowledge, "describe", switch_then_describe)
        assert http.get(TABLE, headers=headers).json()["comment"] == SERVING
    assert http.get(TABLE, headers=headers).json()["comment"] == CANDIDATE


def test_rest_missing_table_and_unreadable_generation(catalog):
    http, token, headers, graph = catalog
    missing = http.get("/api/v1/tables/shop/missing", headers=headers)
    assert missing.status_code == 404, missing.text
    assert missing.json()["detail"] == "Table not found"

    with sessions().begin() as db:
        db.get(KnowledgeGeneration, SERVING).deleting = True
    graph.reset_mock()
    for path in ("/api/v1/tables", TABLE):
        response = http.get(path, headers=headers)
        assert response.status_code == 503, response.text
        assert response.json()["code"] == "no_readable_generation"

    response = _mcp_call(
        http,
        token,
        "describe_tables",
        {"names": ["shop.orders"]},
        extra_headers={"Host": "127.0.0.1:8000"},
    )
    assert response.status_code == 200, response.text
    payload = (
        response.json()
        if "application/json" in response.headers["content-type"]
        else json.loads(
            next(
                line[6:]
                for line in response.text.splitlines()
                if line.startswith("data: ")
            )
        )
    )
    assert payload["result"]["isError"], payload
    assert payload["result"]["structuredContent"]["code"] == "no_readable_generation"
    graph.assert_not_called()


def test_rest_evaluation_plan_uses_bound_partition_metadata(catalog, monkeypatch):
    http, _, headers, _ = catalog
    token, _ = mcp_context.issue_eval_credential("default", generation=CANDIDATE)
    describe = Mock(wraps=knowledge.describe)
    monkeypatch.setattr(knowledge, "describe", describe)
    monkeypatch.setattr(query_api, "_call_config", lambda _: None)
    response = http.post(
        "/api/v1/queries/plan",
        headers={
            **headers,
            mcp_context.EVAL_MODE_HEADER: "structured",
            mcp_context.EVAL_HEADER: token,
            mcp_context.EVAL_BASELINE_HEADER: SERVING,
        },
        json={"sql": "SELECT * FROM shop.orders"},
    )
    assert response.status_code == 422, response.text
    assert "dt" in response.json()["detail"]
    assert describe.call_args.kwargs.get("generation") == CANDIDATE


def test_sample_metadata_and_sql_evidence_use_bound_generation(catalog):
    assert sample_api._table_metadata("shop.orders")["comment"] == SERVING
    serving = sql_validation.load_snapshot()
    with project_context.bind_evaluation_read("default", CANDIDATE):
        assert sample_api._table_metadata("shop.orders")["comment"] == CANDIDATE
        candidate = sql_validation.load_snapshot()
    for snapshot, generation in ((serving, SERVING), (candidate, CANDIDATE)):
        assert snapshot.tables[0]["comment"] == generation
        assert snapshot.document_loader([("shop", "orders")])[0]["ref"] == (
            f"chunk:{generation}"
        )

    with sessions().begin() as db:
        db.add(
            MigrationGenerationState(
                project_id="default",
                generation=CANDIDATE,
                abandoned_at=datetime.now(UTC),
            )
        )
    with (
        project_context.bind_evaluation_read("default", CANDIDATE),
        pytest.raises(NoReadableGeneration),
    ):
        sql_validation.load_snapshot()
