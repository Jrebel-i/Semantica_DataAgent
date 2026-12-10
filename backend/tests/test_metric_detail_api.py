import json

import pytest
from test_api import client  # noqa: F401


@pytest.fixture
def metric_api(client, monkeypatch):  # noqa: F811
    from semantica_dataagent import knowledge

    http, token = client
    node = {"ref": "metric:test", "name": "Test"}
    mappings = ["table:warehouse.orders", "field:warehouse.orders.amount"]
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(
        knowledge,
        "execute",
        lambda _store, _query, params: (
            [{"metric": node, "mappings": mappings}]
            if params["ref"] == node["ref"]
            else []
        ),
    )
    return http, {"Authorization": f"Bearer {token}"}, node


def test_metric_full_and_missing_fields(metric_api):
    http, headers, node = metric_api
    node.update(
        aggregation="sum",
        expression="SUM(amount)",
        origin="migration",
        dialect="doris",
        grain="order",
        result_alias="total",
        currency="CNY",
        unit="yuan",
        datatype="Decimal",
        desired_direction="higher_is_better",
        supported_dimensions=["date"],
        pitfall_notes=["avoid duplicates"],
        generation_status="generated",
        generation_note="note",
        review_status="current",
        certification=json.dumps({"binding": []}),
        provenance=json.dumps({"attributes": {}}),
        dependencies_json=json.dumps({"table_refs": ["table:warehouse.orders"]}),
        evidence=[
            {
                "owner_kind": "metric_definition",
                "owner_ref": "metric:test",
                "attribute": "expression",
                "doc_ref": "document:a",
                "category": "source",
                "project_id": "p",
                "generation": "g",
                "status": "fresh",
            }
        ],
        source_tables=json.dumps([{"table_ref": "table:x"}]),
        filter_conditions=json.dumps([{"field": "status", "is_mandatory": True}]),
        time_semantics=json.dumps({"default_time_column": "date"}),
        canonical_sql=json.dumps({"expression": "SELECT 1"}),
        unsupported_dimensions=json.dumps(
            [{"dimension_field": "region", "reason": "no"}]
        ),
    )
    result = http.get("/api/v1/metrics/metric%3Atest", headers=headers)
    assert result.status_code == 200
    data = result.json()
    assert data["table_refs"] == ["table:warehouse.orders"]
    assert data["fields"] == ["field:warehouse.orders.amount"]
    assert data["aggregation"] == "sum"
    assert data["origin"] == "migration"
    assert data["result_alias"] == "total"
    assert data["supported_dimensions"] == ["date"]
    assert data["pitfall_notes"] == ["avoid duplicates"]
    assert data["certification"] == {"binding": []}
    assert data["provenance"] == {"attributes": {}}
    assert data["evidence"][0]["doc_ref"] == "document:a"
    assert data["source_tables"][0]["table_ref"] == "table:x"
    assert data["filter_conditions"][0]["is_mandatory"] is True
    assert data["time_semantics"]["default_time_column"] == "date"
    assert data["canonical_sql"]["expression"] == "SELECT 1"
    assert data["unsupported_dimensions"][0]["reason"] == "no"
    node.clear()
    node.update(ref="metric:test", name="Test")
    data = http.get("/api/v1/metrics/metric%3Atest", headers=headers).json()
    assert data["aggregation"] is None
    assert data["expression"] is None
    assert data["filter_conditions"] is None


def test_bad_json_and_not_found(metric_api):
    http, headers, node = metric_api
    node.update(
        filter_conditions="{",
        source_tables="[",
        time_semantics="broken",
        canonical_sql="broken",
        unsupported_dimensions="broken",
    )
    result = http.get("/api/v1/metrics/metric%3Atest", headers=headers)
    assert result.status_code == 200
    for key in (
        "filter_conditions",
        "source_tables",
        "time_semantics",
        "canonical_sql",
        "unsupported_dimensions",
    ):
        assert result.json()[key] is None
    assert (
        http.get("/api/v1/metrics/metric%3Amissing", headers=headers).status_code == 404
    )
    assert http.get("/api/v1/metrics/metric%3Atest").status_code == 401
