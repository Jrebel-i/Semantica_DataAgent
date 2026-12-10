"""Dataset ontology records emitted by the Ossie adapter (#425)."""

import hashlib
import json
import shutil
from dataclasses import asdict
from pathlib import Path

import pytest
import yaml
from cryptography.fernet import Fernet

from semantica_dataagent import knowledge, ossie_source, semantic_overrides
from semantica_dataagent.canonical import Record, _load_schema_and_validator
from semantica_dataagent.filters import (
    DEFAULT_FILTERS,
    filter_ontology,
    filter_records,
    filter_source_records,
)
from semantica_dataagent.refs import MAX_REF_BYTES


def _dataset(name, source, **properties):
    return {"name": name, "source": source, **properties}


def _metric(name, dialect):
    expression = "COUNT(*)"
    return {
        "name": name,
        "expression": (
            {"sql": expression}
            if dialect is None
            else {"dialects": [{"dialect": dialect, "expression": expression}]}
        ),
    }


def _model(root, filename, name, datasets, **properties):
    path = root / "ossie" / filename
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        yaml.safe_dump(
            {"version": "0.3.0.dev0", "name": name, "datasets": datasets, **properties},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )


def _records(result, kind):
    return [record for record in result.records if record.kind == kind]


def _refs(result, kind):
    return {record.data["ref"] for record in _records(result, kind)}


def _suffix(*names):
    return hashlib.sha256("\0".join(names).encode()).hexdigest()[:8]


@pytest.mark.parametrize(
    "database_rules",
    [
        pytest.param({"database_include": ["d*"]}, id="include"),
        pytest.param({"database_exclude": ["op*"]}, id="exclude"),
    ],
)
def test_database_filters_remove_only_ontology_with_all_targets_filtered(
    tmp_path, database_rules
):
    fixture = Path(__file__).parent / "e2e" / "fixtures" / "issue_425" / "ossie"
    shutil.copytree(fixture, tmp_path / "ossie")
    _model(
        tmp_path,
        "computed.yaml",
        "computed",
        [
            _dataset(
                "orders",
                "ops.orders",
                fields=[{"name": "doubled", "expression": {"sql": "id * 2"}}],
                metrics=[_metric("count", "Hive")],
            )
        ],
    )
    records = ossie_source.OssieAdapter().read(tmp_path, {}).records
    sales = next(r for r in records if r.data.get("ref") == "concept:sales__orders")
    sales.data["maps_to"].append({"ref": "field:retail.ops.orders.id"})
    unresolved = Record(
        "concept",
        {
            "ref": "concept:unresolved",
            "name": "待补充",
            "maps_to": [
                {"ref": "field:retail.ops.orders.id"},
                {"ref": "field:retail.ops.orders.missing"},
            ],
        },
    )
    records.append(unresolved)

    kept, count = filter_records(records, {**DEFAULT_FILTERS, **database_rules})

    assert {r.data["ref"] for r in kept if r.kind == "concept"} == {
        "concept:computed__orders",
        "concept:sales__orders",
        "concept:sales_____1d4d4e85",
        "concept:unresolved",
    }
    assert {r.data["ref"] for r in kept if r.kind == "metric_definition"} == {
        "metric:computed__orders__count",
        "metric:sales__orders__count",
        "metric:sales______total_4b4e7a71",
    }
    assert count == 5  # two tables, one field, one concept and its metric
    assert sales in kept and sales.data["maps_to"] == [
        {"ref": "field:retail.dw.orders.id"},
        {"ref": "field:retail.ops.orders.id"},
    ]
    assert unresolved in kept
    knowledge.validate_records(kept)


def _filter_records_fixture():
    return [
        Record("table", {"database": "ops", "name": "orders"}),
        Record("field", {"database": "ops", "table": "orders", "name": "id"}),
        Record("table", {"database": "dw", "name": "orders"}),
        Record("field", {"database": "dw", "table": "orders", "name": "id"}),
        Record(
            "concept",
            {
                "ref": "concept:retargeted",
                "name": "改指向订单",
                "maps_to": [{"ref": "field:dw.orders.id"}],
            },
        ),
        Record(
            "metric_definition",
            {
                "ref": "metric:retargeted",
                "name": "订单数",
                "expression": "COUNT(*)",
                "dialect": "hive",
                "concept_ref": "concept:retargeted",
            },
        ),
        Record(
            "concept",
            {
                "ref": "concept:excluded-only",
                "name": "仅排除库",
                "maps_to": [{"ref": "field:ops.orders.id"}],
            },
        ),
        Record(
            "metric_definition",
            {
                "ref": "metric:excluded-only",
                "name": "排除库指标",
                "expression": "COUNT(*)",
                "dialect": "hive",
                "concept_ref": "concept:excluded-only",
            },
        ),
        Record("concept", {"ref": "concept:no-mappings", "name": "暂无映射"}),
    ]


def test_filter_source_records_returns_excluded_database_endpoints():
    records = _filter_records_fixture()
    kept, filtered_targets = filter_source_records(
        records, {**DEFAULT_FILTERS, "database_exclude": ["ops"]}
    )

    assert filtered_targets == {"table:ops.orders", "field:ops.orders.id"}
    assert {
        record.data["database"] for record in kept if "database" in record.data
    } == {"dw"}
    assert {record.data["ref"] for record in kept if record.kind == "concept"} == {
        "concept:retargeted",
        "concept:excluded-only",
        "concept:no-mappings",
    }


def test_filter_ontology_keeps_concept_retargeted_by_override():
    records = _filter_records_fixture()
    source_records, filtered_targets = filter_source_records(
        records, {**DEFAULT_FILTERS, "database_exclude": ["ops"]}
    )

    kept, removed = filter_ontology(source_records, filtered_targets)

    assert removed == 2
    assert {record.data["ref"] for record in kept if "ref" in record.data} == {
        "concept:retargeted",
        "metric:retargeted",
        "concept:no-mappings",
    }


def test_filter_records_composes_source_and_ontology_filters():
    records = _filter_records_fixture()

    kept, removed = filter_records(
        records, {**DEFAULT_FILTERS, "database_exclude": ["ops"]}
    )

    assert removed == 4
    assert {record.data["ref"] for record in kept if "ref" in record.data} == {
        "concept:retargeted",
        "metric:retargeted",
        "concept:no-mappings",
    }


def test_database_exclude_removes_concept_with_unbounded_mapping_ref():
    table_name = "orders_" + "a" * MAX_REF_BYTES
    table = Record("table", {"database": "ops", "name": table_name})
    field = Record("field", {"database": "ops", "table": table_name, "name": "id"})
    full_ref = f"field:ops.{table_name}.id"
    concept = Record(
        "concept",
        {
            "ref": "concept:ops-orders",
            "name": "订单",
            "maps_to": [{"ref": full_ref}],
        },
    )
    assert full_ref != knowledge.reference(field.kind, field.data)

    kept, removed = filter_records(
        [table, field, concept], {**DEFAULT_FILTERS, "database_exclude": ["ops"]}
    )

    assert kept == []
    assert removed == 3


def test_datasets_emit_concepts_linked_to_canonical_fields(tmp_path):
    fields = [
        {"name": "code", "expression": {"sql": '"code.part"'}, "description": "标识"},
        {"name": "amount", "expression": {"sql": "amount"}},
        {"name": "calculated", "expression": {"sql": "amount * 2"}},
    ]
    _model(
        tmp_path,
        "sales.yaml",
        "sales",
        [
            _dataset(
                "orders",
                "retail.dw.orders",
                description="订单；汇总",
                ai_context={
                    "instructions": "汇总；按日",
                    "synonyms": [" 订单量 ", "", "订单量", "交易"],
                },
                fields=fields,
            ),
            _dataset(
                "refunds",
                "dw.refunds",
                fields=[{"name": "order_id", "expression": {"sql": "order_id"}}],
            ),
        ],
        relationships=[
            {
                "name": "order_refunds",
                "from": "orders",
                "to": "refunds",
                "from_columns": ["amount"],
                "to_columns": ["order_id"],
            }
        ],
    )
    _model(tmp_path, "ops.yaml", "ops", [_dataset("orders", "ops.orders")])

    result = ossie_source.OssieAdapter().read(tmp_path, {})
    concepts = _records(result, "concept")
    assert [r.data["ref"] for r in concepts] == [
        "concept:ops__orders",
        "concept:sales__orders",
        "concept:sales__refunds",
    ]
    assert result.stats["concepts"] == 3
    assert result.stats["metric_definitions"] == 0
    assert "metric_definitions_skipped" not in result.stats
    assert concepts[0].data == {
        "ref": "concept:ops__orders",
        "name": "orders",
        "source": "ossie",
        "maps_to": [],
        "references": ["document:ossie/ops.md"],
        "evidence": [{"attribute": "name", "doc_ref": "document:ossie/ops.md"}],
        "class": 3,
        "origin": "dtb",
        "verified_by_human": False,
    }
    orders = concepts[1]
    assert orders.source_file == "ossie/sales.yaml"
    assert orders.source_files == ("ossie/sales.yaml",)
    assert orders.source_key is None
    physical = {
        r.data["name"]: knowledge.reference("field", r.data)
        for r in _records(result, "field")
        if r.data.get("catalog") == "retail"
    }
    assert physical == {
        "amount": "field:retail.dw.orders.amount",
        "code.part": "field:retail.dw.orders.code%2Epart",
    }
    assert orders.data == {
        "ref": "concept:sales__orders",
        "name": "orders",
        "description": "订单；汇总；按日",
        "synonyms": ["订单量", "交易"],
        "references": ["document:ossie/sales.md"],
        "evidence": [
            {"attribute": "description", "doc_ref": "document:ossie/sales.md"}
        ],
        "class": 3,
        "origin": "dtb",
        "verified_by_human": False,
        "source": "ossie",
        "maps_to": [
            {"ref": physical["amount"]},
            {"ref": physical["code.part"], "description": "标识"},
        ],
    }
    assert len(_records(result, "relationship")) == 1
    kinds = [record.kind for record in result.records]
    assert kinds == sorted(
        kinds, key=["table", "field", "relationship", "concept", "document"].index
    )
    _, validator = _load_schema_and_validator("concept")
    for concept in concepts:
        validator.validate(concept.data)


def test_lossy_refs_are_stable_when_datasets_and_files_change(tmp_path, monkeypatch):
    datasets = [
        _dataset("plain", "db.plain"),
        _dataset("A.B 中", "db.mixed", metrics=[_metric("Count.All", None)]),
        _dataset("中文", "db.chinese"),
    ]
    extra = _dataset("A/B 文", "db.extra")
    _model(tmp_path, "zzz.yaml", "sales", datasets)
    _model(tmp_path, "aaa.yaml", "-团队", [_dataset("plain", "db.other")])

    adapter = ossie_source.OssieAdapter()
    initial = adapter.read(tmp_path, {})
    expected = {
        "concept:sales__plain",
        f"concept:sales__a_b___{_suffix('sales', 'A.B 中')}",
        f"concept:sales_____{_suffix('sales', '中文')}",
        f"concept:x-____plain_{_suffix('-团队', 'plain')}",
    }
    assert _refs(initial, "concept") == expected
    for kind in ("concept", "metric_definition"):
        _, validator = _load_schema_and_validator(kind)
        for record in _records(initial, kind):
            validator.validate(record.data)
    metric_refs = _refs(initial, "metric_definition")
    assert metric_refs == {
        f"metric:sales__a_b____count_all_{_suffix('sales', 'A.B 中', 'Count.All')}"
    }

    collect_files = ossie_source._collect_model_files
    monkeypatch.setattr(
        ossie_source,
        "_collect_model_files",
        lambda *args: list(reversed(collect_files(*args))),
    )
    _model(tmp_path, "zzz.yaml", "sales", [extra, *reversed(datasets)])
    added = adapter.read(tmp_path, {})
    assert _refs(added, "concept") == expected | {
        f"concept:sales__a_b___{_suffix('sales', 'A/B 文')}",
    }
    assert _refs(added, "metric_definition") == metric_refs
    _model(tmp_path, "zzz.yaml", "sales", list(reversed(datasets)))
    removed = adapter.read(tmp_path, {})
    assert _records(removed, "concept") == _records(initial, "concept")
    assert _records(removed, "metric_definition") == _records(
        initial, "metric_definition"
    )


def test_global_collisions_suffix_every_member_and_relink_metrics(
    tmp_path, monkeypatch
):
    _model(
        tmp_path,
        "a.yaml",
        "a",
        [_dataset("b__c", "db.first", metrics=[_metric("m", None)])],
    )
    _model(
        tmp_path,
        "b.yaml",
        "a__b",
        [_dataset("c", "db.second", metrics=[_metric("m", None)])],
    )

    adapter = ossie_source.OssieAdapter()
    result = adapter.read(tmp_path, {})
    assert _refs(result, "concept") == {
        f"concept:a__b__c_{_suffix('a', 'b__c')}",
        f"concept:a__b__c_{_suffix('a__b', 'c')}",
    }
    assert {
        r.data["ref"]: r.data["concept_ref"]
        for r in _records(result, "metric_definition")
    } == {
        f"metric:a__b__c__m_{_suffix('a', 'b__c', 'm')}": f"concept:a__b__c_{_suffix('a', 'b__c')}",
        f"metric:a__b__c__m_{_suffix('a__b', 'c', 'm')}": f"concept:a__b__c_{_suffix('a__b', 'c')}",
    }
    collect_files = ossie_source._collect_model_files
    monkeypatch.setattr(
        ossie_source,
        "_collect_model_files",
        lambda *args: list(reversed(collect_files(*args))),
    )
    reversed_result = adapter.read(tmp_path, {})
    for kind in ("concept", "metric_definition"):
        assert _records(reversed_result, kind) == _records(result, kind)


def test_dataset_metrics_use_selected_expression_and_supported_dialect(tmp_path):
    preferred = {
        "name": "preferred",
        "expression": {
            "dialects": [
                {"dialect": "Hive", "expression": "COUNT(*)"},
                {"dialect": "OSSIE_SQL_2026", "expression": "SUM(amount)"},
            ]
        },
    }
    _model(
        tmp_path,
        "main.yaml",
        "sales",
        [
            _dataset(
                "orders",
                "db.orders",
                metrics=[
                    _metric("standard", None),
                    _metric("hive", "HiVe"),
                    _metric("doris", "Doris"),
                    _metric("spark", "SPARK"),
                    _metric("ansi", "ANSI_SQL"),
                    _metric("unknown", "other"),
                    _metric("nonstandard_ossie", "ossie_sql_2026"),
                    preferred,
                ],
            )
        ],
        metrics=[_metric("model_only", None)],
    )

    result = ossie_source.OssieAdapter().read(tmp_path, {})
    metrics = _records(result, "metric_definition")
    assert len(metrics) == 5
    assert result.stats["metric_definitions"] == 5
    assert result.stats["metric_definitions_skipped"] == 3
    assert result.stats["metrics"] == 9
    assert [
        (r.data["name"], r.data["expression"], r.data["dialect"]) for r in metrics
    ] == [
        ("doris", "COUNT(*)", "doris"),
        ("hive", "COUNT(*)", "hive"),
        ("preferred", "SUM(amount)", "spark"),
        ("spark", "COUNT(*)", "spark"),
        ("standard", "COUNT(*)", "spark"),
    ]
    _, validator = _load_schema_and_validator("metric_definition")
    for metric in metrics:
        validator.validate(metric.data)
        assert metric.data["ref"] == f"metric:sales__orders__{metric.data['name']}"
        assert metric.data["concept_ref"] == "concept:sales__orders"
        assert metric.data["source"] == "ossie"
        assert metric.source_file == "ossie/main.yaml"
        assert metric.source_files == ("ossie/main.yaml",)
        assert metric.source_key is None
    document = _records(result, "document")[0]
    assert "model_only" in document.data["content"]
    assert "ANSI_SQL" in document.data["content"]


def test_ossie_concept_maps_survive_synonym_override_and_can_be_cleared(
    tmp_path, monkeypatch
):
    from override_fixtures import seed_override_entries

    from semantica_dataagent.cli import initialize

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    initialize()
    _model(
        tmp_path,
        "main.yaml",
        "sales",
        [
            _dataset(
                "orders",
                "db.orders",
                fields=[{"name": "order_id", "expression": {"sql": "id"}}],
                metrics=[_metric("count", None)],
            )
        ],
    )
    result = ossie_source.OssieAdapter().read(tmp_path, {})
    assert _refs(result, "concept") == {"concept:sales__orders"}
    original = _records(result, "concept")[0].data["maps_to"]
    assert original == [{"ref": "field:db.orders.id"}]
    override = {"synonyms": ["交易"]}
    doc = {"version": 1, "concepts": {"sales__orders": override}}
    for expected in (original, []):
        seed_override_entries(tmp_path, doc)
        records = semantic_overrides.apply_overrides_detailed(
            result.records, source_dir=tmp_path
        ).records
        concept = next(r.data for r in records if r.kind == "concept")
        assert concept["source"] == "overrides"
        assert concept["synonyms"] == ["交易"]
        assert concept["maps_to"] == expected
        knowledge.validate_records(records)
        assert {
            "concept:sales__orders",
            "metric:sales__orders__count",
        } <= knowledge.compute_entity_hashes(records).keys()
        override["maps_to"] = []


def test_reports_both_names_and_files_if_suffix_still_collides(tmp_path):
    # The plain ref in the second file occupies the suffixed ref from the first.
    _model(tmp_path, "first.yaml", "a", [_dataset("b__c", "db.one")])
    _model(
        tmp_path,
        "second.yaml",
        "a__b",
        [_dataset("c", "db.three"), _dataset(f"c_{_suffix('a', 'b__c')}", "db.two")],
    )
    with pytest.raises(ValueError, match="collision") as error:
        ossie_source.OssieAdapter().read(tmp_path, {})
    for expected in (
        "ossie/first.yaml",
        "ossie/second.yaml",
        "'b__c'",
        f"'c_{_suffix('a', 'b__c')}'",
    ):
        assert expected in str(error.value)


def test_tpcds_legacy_records_and_hashes_match_archived_baseline(tmp_path):
    # Digests from running the same fixture against git archive 0a53cdc.
    expected = {
        "table": "d03c02a70658f99f4e39cb29c26e7a4eabcfc9d4e66e1b033e14d6f1e9cf7b4b",
        "field": "443e881f87951fd902093ebe607e702bdeb86512e143257e335a15679b1adc05",
        "relationship": "5bd479c65c29fe37789350b10d2d62e4bbb0917995a31f588fb5d6c9d30c5ad6",
        "document": "06f559fe7aabe052d863ca138288c9a8d5d977af70f940afc16c1fbc1a6b0db4",
    }
    models = tmp_path / "ossie"
    models.mkdir()
    fixture = Path(__file__).parent / "fixtures" / "ossie" / "tpcds_semantic_model.yaml"
    shutil.copyfile(fixture, models / fixture.name)
    result = ossie_source.OssieAdapter().read(tmp_path, {})

    structural_provenance = {
        "class": 1,
        "origin": "dtb",
        "verified_by_human": False,
    }

    def legacy_payload(record):
        payload = asdict(record)
        if record.kind in {"table", "field", "relationship"}:
            assert {
                key: record.data.get(key) for key in structural_provenance
            } == structural_provenance
            payload["data"] = {
                key: value
                for key, value in payload["data"].items()
                if key not in structural_provenance
            }
        return payload

    def digest(value):
        payload = json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
        return hashlib.sha256(payload).hexdigest()

    for kind, expected_digest in expected.items():
        assert (
            digest([legacy_payload(record) for record in _records(result, kind)])
            == expected_digest
        ), kind
    assert (
        digest(result.hashes)
        == "471e27ce163068276df95830d44e129cbdc4b7fa14682c18202a5bcd09e5c754"
    )


def test_concepts_reference_the_actual_document_when_model_stems_collide(tmp_path):
    _model(tmp_path, "a.yaml", "A/B", [_dataset("orders", "db.orders")])
    _model(tmp_path, "b.yaml", "A_B", [_dataset("refunds", "db.refunds")])
    result = ossie_source.OssieAdapter().read(tmp_path, {"category": "业务 资料"})

    assert {
        record.data["name"]: record.data.get("references")
        for record in _records(result, "concept")
    } == {
        "orders": ["document:%E4%B8%9A%E5%8A%A1%20%E8%B5%84%E6%96%99/A_B.md"],
        "refunds": [
            "document:%E4%B8%9A%E5%8A%A1%20%E8%B5%84%E6%96%99/A_B_6c1908f9.md",
        ],
    }


def test_b_rebuild_preserves_document_concept_content_and_evidence(
    tmp_path, monkeypatch
):
    from semantica_dataagent.cli import initialize
    from semantica_dataagent.concept_stage import write
    from test_concept_stage import GENERATION, RecordingStorage

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    initialize()
    entry = {
        "name": "订单",
        "description": "文档定义",
        "synonyms": ["交易"],
        "maps_to": [{"ref": "field:db.orders.id"}],
        "evidence": [
            {"attribute": "description", "doc_ref": "document:docs/orders.md"}
        ],
    }
    overrides = semantic_overrides.normalize_override_document(
        {"version": 1, "concepts": {"doc_orders": entry}}
    )
    monkeypatch.setattr(
        semantic_overrides, "read_model_overrides", lambda _: (overrides, [])
    )
    observed = []
    for field in ("id", "new_id"):
        _model(
            tmp_path,
            "main.yaml",
            "sales",
            [
                _dataset(
                    "orders",
                    "db.orders",
                    fields=[{"name": field, "expression": {"sql": field}}],
                )
            ],
        )
        source = ossie_source.OssieAdapter().read(tmp_path, {})
        records = semantic_overrides.apply_overrides_detailed(
            source.records, source_dir=tmp_path
        ).records
        concept = next(
            r
            for r in records
            if r.kind == "concept" and r.data["ref"] == "concept:doc_orders"
        )
        store = RecordingStorage([f"field:db.orders.{field}"])
        result = write([concept], GENERATION, store)
        node = store.params_for("CREATE (n:SDAEntity:SDAConcept)")["rows"][0]
        evidence = store.params_for(":HAS_EVIDENCE")["rows"]
        observed.append((node, evidence, result.counts["concept_dangling_maps_to"]))
    for key in ("name", "description", "synonyms"):
        assert observed[0][0][key] == observed[1][0][key] == entry[key]
    assert observed[0][1] == observed[1][1]
    assert [item[2] for item in observed] == [0, 1]
