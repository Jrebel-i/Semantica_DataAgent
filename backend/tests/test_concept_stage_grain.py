"""Regression coverage for the metric storage and Ossie interchange contracts."""

import json

import pytest
from semantica_dataagent import knowledge, ossie_export, project_context
from semantica_dataagent.canonical import Record
from semantica_dataagent.concept_api import _metric_grain
from semantica_dataagent.concept_stage import write
from semantica_dataagent.ossie_source import (
    OSSIE_TARGET_VERSION,
    SEMANTICA_VENDOR_NAME,
    OssieAdapter,
)
from semantica_dataagent.relationship_identity import relationship_ref
from semantica_dataagent.semantic_overrides import metric_definition_version
from test_concept_stage import GENERATION, RecordingStorage

SHOP = "field:dw.orders.shop_id"
AMOUNT = "field:dw.orders.amount"
STATUS = "field:dw.orders.status"
PAID = "field:dw.orders.paid_at"
TABLE = "table:dw.orders"
REL = relationship_ref(
    (None, "dw", "orders"), (None, "dw", "shop"), [("shop_id", "id")]
)
GRAIN = {
    "entity_keys": [SHOP, STATUS],
    "time": {"field_ref": PAID, "unit": "day", "timezone": "Asia/Shanghai"},
}
DEPENDENCIES = {
    "table_refs": [TABLE],
    "field_refs": {"expression": [AMOUNT, AMOUNT], "filter": [STATUS], "grain": [SHOP]},
    "relationship_refs": [REL],
}
METRIC = {
    "ref": "metric:paid-amount",
    "name": "实付金额",
    "concept_ref": "concept:amount",
    "expression": "SUM(amount)",
    "dialect": "doris",
    "filters": ["status = 1"],
    "grain": GRAIN,
    "dependencies": DEPENDENCIES,
}
CONCEPT = {"ref": "concept:amount", "name": "金额"}


class MetricStorage(RecordingStorage):
    def execute(self, query, params):
        rows = super().execute(query, params)
        if "RETURN f.ref AS ref" in query:
            return [
                {**row, "database": "dw", "table": "orders", "catalog": None}
                for row in rows
            ]
        if "DEPENDS_ON" in query:
            return [{"written": len(params["rows"])}]
        return rows


def test_structured_grain_and_role_edges_are_written_after_endpoints():
    storage = MetricStorage([SHOP, AMOUNT, STATUS, PAID])
    records = [Record("concept", CONCEPT), Record("metric_definition", METRIC)]
    write(records, GENERATION, storage)

    node = storage.params_for("CREATE (n:SDAEntity:SDAMetricDefinition)")["rows"][0]
    assert json.loads(node.get("grain_json", "null")) == GRAIN
    assert json.loads(node.get("dependencies_json", "null")) == DEPENDENCIES
    assert node["grain_is_structured"] is True
    assert node["grain_time_unit"] == "day"
    assert node["grain_entity_table_ref"] == TABLE
    assert all(not isinstance(value, dict) for value in node.values())
    assert "grain" not in node
    edges = storage.params_for("DEPENDS_ON")["rows"]
    assert len(edges) == 5
    assert {(e["target_ref"], e["role"]) for e in edges} == {
        (AMOUNT, "expression"),
        (STATUS, "filter"),
        (SHOP, "grain"),
        (STATUS, "grain"),
        (PAID, "grain"),
    }
    assert {e["metric_ref"] for e in edges} == {METRIC["ref"]}
    queries = [query for query, _ in storage.calls]
    assert next(
        i
        for i, q in enumerate(queries)
        if "CREATE (n:SDAEntity:SDAMetricDefinition)" in q
    ) < next(i for i, q in enumerate(queries) if "DEPENDS_ON" in q)


def test_missing_dependency_rejects_the_generation_before_writing_ontology():
    storage = MetricStorage([SHOP, STATUS, PAID])
    with pytest.raises(ValueError, match=f"expression.*{AMOUNT}"):
        write([Record("metric_definition", METRIC)], GENERATION, storage)
    assert all("CREATE" not in query for query, _ in storage.calls)


def test_incremental_stage_uses_current_definitions_and_new_generation():
    edited = {
        **METRIC,
        "dependencies": {
            **DEPENDENCIES,
            "field_refs": {"expression": [PAID], "filter": [], "grain": []},
        },
    }
    storage = MetricStorage([SHOP, STATUS, PAID])
    storage.is_incremental = True
    storage.all_records = [Record("metric_definition", edited)]
    result = write([], GENERATION, storage)

    params = storage.params_for("DEPENDS_ON")
    assert params["generation"] == GENERATION
    assert result.counts["depends_on_edge"] == 4
    assert {(row["target_ref"], row["role"]) for row in params["rows"]} == {
        (PAID, "expression"),
        (PAID, "grain"),
        (SHOP, "grain"),
        (STATUS, "grain"),
    }


def test_ossie_metric_and_relationship_round_trip(tmp_path, monkeypatch):
    table = {"ref": TABLE, "database": "dw", "name": "orders"}
    shop = {"ref": "table:dw.shop", "database": "dw", "name": "shop"}
    fields = [
        {"ref": ref, "name": ref.rsplit(".", 1)[1], "type": "bigint"}
        for ref in (SHOP, AMOUNT, STATUS, PAID)
    ]
    metric = {
        key: value
        for key, value in METRIC.items()
        if key not in {"grain", "dependencies"}
    }
    metric["grain_json"] = json.dumps(GRAIN)
    metric["dependencies_json"] = json.dumps(DEPENDENCIES)
    metric["definition_version"] = metric_definition_version(METRIC)
    cardinality = {"cardinality": "many_to_one", "cardinality_source": "probed"}

    def execute(store, query, params):
        if "AS fields" in query:
            return [
                {"table": table, "fields": fields},
                {"table": shop, "fields": [{"ref": "field:dw.shop.id", "name": "id"}]},
            ]
        if "AS document" in query:
            return []
        if "RELATES_TO" in query:
            return [
                {
                    "from_ref": TABLE,
                    "to_ref": shop["ref"],
                    "relationship": {
                        "ref": REL,
                        "name": "shop",
                        "from_columns": ["shop_id"],
                        "to_columns": ["id"],
                        **cardinality,
                    },
                }
            ]
        if "SDAMetricDefinition" in query:
            return [{"metric": metric, "concept_name": CONCEPT["name"]}]
        pytest.fail(f"Unexpected export query {query}")

    monkeypatch.setattr(
        knowledge, "settings", lambda: {"knowledge_generation": GENERATION}
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(knowledge, "execute", execute)
    monkeypatch.setattr(project_context, "generation_is_readable", lambda *args: True)
    root = tmp_path / "ossie"
    root.mkdir()
    exported = ossie_export.export_ossie(format="json", project_type="warehouse")
    assert "metrics" in json.loads(exported)
    (root / "export.json").write_text(
        exported,
        encoding="utf-8",
    )
    result = OssieAdapter().read(tmp_path, {})
    [reloaded] = [r.data for r in result.records if r.kind == "metric_definition"]
    assert reloaded["grain"] == GRAIN
    assert reloaded["dependencies"] == DEPENDENCIES
    expected_version = metric_definition_version(METRIC)
    assert reloaded["definition_version"] == expected_version
    assert metric_definition_version(reloaded) == expected_version
    assert any(
        r.kind == "concept" and r.data["ref"] == CONCEPT["ref"] for r in result.records
    )
    [rel] = [r.data for r in result.records if r.kind == "relationship"]
    assert {key: rel[key] for key in cardinality} == cardinality


def test_dataset_metric_imports_vendor_grain(tmp_path):
    root = tmp_path / "ossie"
    root.mkdir()
    (root / "model.json").write_text(
        json.dumps(
            {
                "version": OSSIE_TARGET_VERSION,
                "name": "sales",
                "datasets": [
                    {
                        "name": "orders",
                        "source": "dw.orders",
                        "metrics": [
                            {
                                "name": "paid",
                                "expression": {"sql": "COUNT(*)"},
                                "nonportable_extensions": [
                                    {
                                        "vendor_name": SEMANTICA_VENDOR_NAME,
                                        "data": {
                                            "grain": {"entity_keys": [], "time": None}
                                        },
                                    },
                                ],
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    [metric] = [
        r.data
        for r in OssieAdapter().read(tmp_path, {}).records
        if r.kind == "metric_definition"
    ]
    assert metric.get("grain") == {"entity_keys": [], "time": None}


def test_legacy_string_grain_migrates_and_reads_both_shapes():
    storage = MetricStorage([])
    legacy = {
        key: value
        for key, value in METRIC.items()
        if key not in {"grain", "dependencies"}
    }
    legacy.update({"ref": "metric:legacy-amount", "grain": "按订单"})
    write([Record("metric_definition", legacy)], GENERATION, storage)

    node = storage.params_for("CREATE (n:SDAEntity:SDAMetricDefinition)")["rows"][0]
    assert node["grain_json"] == (
        '{"description": "按订单", "legacy_unstructured": true}'
    )
    assert node["grain_is_structured"] is False
    assert "grain" not in node

    legacy_object = {"description": "按订单", "legacy_unstructured": True}
    assert _metric_grain(node) == legacy_object
    assert _metric_grain({"grain": "按订单"}) == "按订单"
    assert _metric_grain({"grain": "按订单", "grain_json": "{broken"}) == "按订单"


def test_table_stage_runs_before_concept_dependency_edges():
    from semantica_dataagent.stages import STAGES

    modules = [stage.__module__.rsplit(".", 1)[-1] for stage in STAGES]
    assert modules.index("table_stage") < modules.index("concept_stage")


def test_build_reconcile_persists_relationship_cardinality(monkeypatch):
    from semantica_dataagent import knowledge, relationships

    monkeypatch.setattr(
        relationships, "reconcile", lambda storage, records, generation: None
    )
    calls = []

    class Storage:
        def execute(self, query, params):
            calls.append((query, params))
            return []

    relationship = {
        "name": "shop",
        "from_database": "dw",
        "from_table": "orders",
        "from_columns": ["shop_id"],
        "to_database": "dw",
        "to_table": "shop",
        "to_columns": ["id"],
        "cardinality": "many_to_one",
        "cardinality_source": "ossie",
    }
    knowledge._reconcile_snapshot(
        Storage(), [Record("relationship", relationship)], GENERATION
    )

    [row] = calls[0][1]["rows"]
    assert calls[0][1]["generation"] == GENERATION
    assert row == {
        "ref": REL,
        "database": "dw",
        "table": "orders",
        "catalog": "",
        "cardinality": "many_to_one",
        "cardinality_source": "ossie",
    }


def test_unmapped_concept_is_written_without_mapping_edges():
    storage = MetricStorage([])
    write([Record("concept", CONCEPT)], GENERATION, storage)
    assert (
        storage.params_for("CREATE (n:SDAEntity:SDAConcept)")["rows"][0]["ref"]
        == CONCEPT["ref"]
    )
    assert not any("MAPS_TO" in query for query, _ in storage.calls)


def test_concept_preserves_declared_mapping_refs_when_target_is_missing():
    storage = MetricStorage([])
    write(
        [Record("concept", {**CONCEPT, "maps_to": [{"ref": SHOP}]})],
        GENERATION,
        storage,
    )
    node = storage.params_for("CREATE (n:SDAEntity:SDAConcept)")["rows"][0]
    assert node["mapping_refs"] == [SHOP]


def test_mapping_rebind_requires_review(monkeypatch):
    from semantica_dataagent import corrections

    monkeypatch.setattr(corrections, "_proposal_categories", lambda *_: set())
    monkeypatch.setattr(corrections, "_published_generation", lambda *_: "generation")

    class DB:
        def get(self, *_):
            return None

    patch = {"concepts": {"amount": {"maps_to": [{"ref": SHOP}]}}}
    base = {
        "concepts": {
            "amount": {"maps_to": [{"ref": STATUS}], "verified_by_human": True}
        }
    }
    decision = corrections._auto_decision(
        DB(), "project", "override", patch, base, None, {}, {}
    )
    assert decision.action == "needs_review"
