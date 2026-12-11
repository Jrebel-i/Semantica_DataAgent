"""Ontology stage contract tests, with Cypher execution covered by the e2e harness."""

from types import SimpleNamespace

import pytest

from semantica_dataagent.canonical import Record
from semantica_dataagent.knowledge import (
    _precompute_texts_for_selected,
    _should_run_stage,
)
from semantica_dataagent.refs import bounded_ref
from semantica_dataagent.stage_contract import StageResult
from semantica_dataagent.stages import STAGES

GENERATION = "new_generation"
CONCEPT = "concept:orders"
FIELD = "field:retail.dw.orders.id"
TABLE = "table:retail.dw.orders"
MISSING = "field:retail.dw.orders.removed"
METRIC = "metric:order-count"


class RecordingStorage:
    build_id = 17
    generation = "old_generation"
    is_incremental = False
    previous_generation = None
    all_records = None

    def __init__(self, endpoints=()):
        self._settings = {}
        self.endpoints = set(endpoints)
        self.calls = []
        self.vectors = []

    def execute(self, query, params):
        self.calls.append((" ".join(query.split()), params))
        if "refs" in params and params["generation"] == GENERATION:
            return [{"ref": ref} for ref in params["refs"] if ref in self.endpoints]
        if ":REFERENCED_BY" in query:
            return [
                row for row in params["rows"] if row["target_ref"] in self.endpoints
            ]
        return []

    def add_vectors(self, refs, texts, metadata):
        self.vectors.extend(zip(refs, texts, metadata, strict=True))

    def precompute_vectors(self, *args):
        pytest.fail("ontology stage must not precompute vectors")

    def params_for(self, clause):
        matches = [params for query, params in self.calls if clause in query]
        assert len(matches) == 1, (clause, self.calls)
        return matches[0]


def _stage():
    stage = next((s for s in STAGES if s.__module__.endswith(".concept_stage")), None)
    assert stage is not None, "STAGES must write ontology records"
    return stage


def test_writes_ontology_nodes_and_validated_edges_with_provenance():
    storage = RecordingStorage([FIELD, TABLE])
    concept = Record(
        "concept",
        {
            "ref": CONCEPT,
            "name": "订单",
            "description": "零售订单",
            "synonyms": ["交易"],
            "source": "ossie",
            "maps_to": [
                {
                    "ref": FIELD,
                    "description": "编号",
                    "is_primary": False,
                    "condition": "id > 0",
                },
                {"ref": FIELD, "description": "重复映射"},
                {"ref": TABLE, "description": None},
                {"ref": MISSING},
            ],
        },
        "ossie/sales.yaml",
        "ossie/sales.yaml#orders",
        ("ossie/sales.yaml",),
    )
    metric = Record(
        "metric_definition",
        {
            "ref": METRIC,
            "name": "订单数",
            "expression": "COUNT(*)",
            "dialect": "hive",
            "concept_ref": CONCEPT,
            "filters": ["id > 0"],
            "grain": "order",
            "source": "overrides",
        },
        "overrides/semantic_overrides.yaml",
    )
    result = _stage()([concept, metric], GENERATION, storage)

    assert result == StageResult(
        counts={
            "concept": 1,
            "metric_definition": 1,
            "maps_to_edge": 2,
            "referenced_by_edge": 0,
            "concept_dangling_references": 0,
            "concept_duplicate_references": 0,
            "has_metric_edge": 1,
            "depends_on_edge": 0,
            "concept_dangling_maps_to": 1,
            "concept_duplicate_maps_to": 1,
            "metric_definition_orphan": 0,
        },
        warnings=[
            f"concept {CONCEPT} maps_to 重复指向 {FIELD}，保留首条映射",
            f"concept {CONCEPT} maps_to 指向不存在的端点 {MISSING}",
        ],
    )
    assert all(params["generation"] == GENERATION for _, params in storage.calls)
    assert storage.params_for("CREATE (n:SDAEntity:SDAConcept)")["rows"] == [
        {
            "ref": CONCEPT,
            "name": "订单",
            "description": "零售订单",
            "synonyms": ["交易"],
            "mapping_refs": [FIELD, FIELD, TABLE, MISSING],
            "source": "ossie",
            "class": 3,
            "origin": "dtb",
            "verified_by_human": False,
            "source_file": "ossie/sales.yaml",
            "source_key": "ossie/sales.yaml#orders",
            "source_files": ["ossie/sales.yaml"],
            "build_id": 17,
        }
    ]
    assert storage.params_for("CREATE (n:SDAEntity:SDAMetricDefinition)")["rows"] == [
        {
            **{key: value for key, value in metric.data.items() if key != "grain"},
            "class": 2,
            "origin": "human",
            "verified_by_human": False,
            "grain_json": '{"description": "order", "legacy_unstructured": true}',
            "grain_is_structured": False,
            "source_file": metric.source_file,
            "source_key": metric.source_file,
            "source_files": [],
            "build_id": 17,
        }
    ]
    lookup = storage.params_for("n:SDAField OR n:SDATable")
    assert set(lookup["refs"]) == {FIELD, TABLE, MISSING}
    assert storage.params_for("CREATE (c)-[r:MAPS_TO]")["rows"] == [
        {
            "concept_ref": CONCEPT,
            "target_ref": FIELD,
            "properties": {
                "description": "编号",
                "is_primary": False,
                "condition": "id > 0",
            },
        },
        {"concept_ref": CONCEPT, "target_ref": TABLE, "properties": {}},
    ]
    assert storage.params_for("CREATE (c)-[:HAS_METRIC]")["rows"] == [
        {"concept_ref": CONCEPT, "metric_ref": METRIC},
    ]


def test_limits_mapping_warnings_and_keeps_orphan_and_unlinked_metrics():
    storage = RecordingStorage([FIELD])
    refs = [f"field:db.orders.missing_{i}" for i in range(23)]
    records = [
        Record(
            "concept",
            {
                "ref": CONCEPT,
                "name": "订单",
                "maps_to": [{"ref": ref} for ref in [*refs, FIELD, FIELD, FIELD]],
            },
        ),
        Record(
            "metric_definition",
            {
                "ref": METRIC,
                "expression": "COUNT(*)",
                "dialect": "hive",
                "concept_ref": "concept:absent",
            },
        ),
        Record(
            "metric_definition",
            {"ref": "metric:unlinked", "expression": "SUM(id)", "dialect": "doris"},
        ),
    ]

    result = _stage()(records, GENERATION, storage)

    assert result.counts["concept_dangling_maps_to"] == 23
    assert result.counts["concept_duplicate_maps_to"] == 2
    assert result.counts["metric_definition_orphan"] == 1
    assert result.counts["metric_definition"] == 2
    assert result.counts["maps_to_edge"] == 1
    assert result.counts["has_metric_edge"] == 0
    assert result.warnings == [
        *(f"concept {CONCEPT} maps_to 指向不存在的端点 {ref}" for ref in refs[:20]),
        "concept maps_to 另有 5 条",
        f"metric_definition {METRIC} concept_ref 指向不存在的概念 concept:absent",
    ]
    assert (
        len(storage.params_for("CREATE (n:SDAEntity:SDAMetricDefinition)")["rows"]) == 2
    )
    assert all(":HAS_METRIC" not in q for q, _ in storage.calls)


@pytest.mark.parametrize(
    "record",
    [
        Record("concept", {"ref": CONCEPT, "name": "订单"}),
        Record(
            "metric_definition",
            {"ref": METRIC, "expression": "COUNT(*)", "dialect": "hive"},
        ),
    ],
)
def test_duplicate_refs_fail_before_any_write(record):
    storage = RecordingStorage()
    stage = _stage()
    with pytest.raises(ValueError, match=record.data["ref"]):
        stage([record, record], GENERATION, storage)
    assert not storage.calls


def test_legacy_records_do_not_access_storage():
    storage = RecordingStorage()
    assert (
        _stage()([Record("table", {"name": "orders"})], GENERATION, storage)
        == StageResult()
    )
    assert storage.calls == []
    assert storage.vectors == []
    assert _precompute_texts_for_selected([], []) == []


def test_stage_runs_after_documents_and_uses_full_records_for_incremental_storage():
    stage = _stage()
    modules = [writer.__module__.rsplit(".", 1)[-1] for writer in STAGES]
    assert modules.index("table_stage") < modules.index("concept_stage")
    assert modules[
        modules.index("document_stage") + 1 : modules.index("task_stage")
    ] == ["concept_stage"]
    assert _should_run_stage(stage, [], SimpleNamespace(is_incremental=True))

    storage = RecordingStorage()
    storage.is_incremental = True
    storage.all_records = [
        Record("concept", {"ref": CONCEPT, "name": "订单", "maps_to": []}),
        Record(
            "metric_definition",
            {
                "ref": METRIC,
                "expression": "COUNT(*)",
                "dialect": "hive",
                "concept_ref": CONCEPT,
            },
        ),
    ]
    result = stage([], GENERATION, storage)
    assert result.counts["concept"] == result.counts["has_metric_edge"] == 1
    assert result.counts["maps_to_edge"] == 0
    assert all(
        "refs" not in params and ":MAPS_TO" not in q for q, params in storage.calls
    )


def test_long_refs_match_the_bounded_refs_used_by_the_graph():
    concept_ref = "concept:" + "orders-" * 1000
    metric_ref = "metric:" + "count-" * 1000
    field_ref = FIELD + "id" * 1100
    storage = RecordingStorage([bounded_ref(field_ref)])
    records = [
        Record(
            "concept",
            {"ref": concept_ref, "name": "订单", "maps_to": [{"ref": field_ref}]},
        ),
        Record(
            "metric_definition",
            {
                "ref": metric_ref,
                "expression": "COUNT(*)",
                "dialect": "hive",
                "concept_ref": concept_ref,
            },
        ),
    ]

    result = _stage()(records, GENERATION, storage)

    assert result.counts["maps_to_edge"] == result.counts["has_metric_edge"] == 1
    assert storage.params_for("CREATE (n:SDAEntity:SDAConcept)")["rows"][0][
        "ref"
    ] == bounded_ref(concept_ref)
    metric_row = storage.params_for("CREATE (n:SDAEntity:SDAMetricDefinition)")["rows"][
        0
    ]
    assert (metric_row["ref"], metric_row["concept_ref"]) == (
        bounded_ref(metric_ref),
        bounded_ref(concept_ref),
    )
    assert [
        (ref, text, meta["scope"], meta["ref"]) for ref, text, meta in storage.vectors
    ] == [
        (
            bounded_ref(metric_ref),
            f"{metric_ref} COUNT(*)",
            "metrics",
            bounded_ref(metric_ref),
        ),
        (bounded_ref(concept_ref), "订单", "concepts", bounded_ref(concept_ref)),
    ]
    assert storage.params_for("CREATE (c)-[r:MAPS_TO]")["rows"] == [
        {
            "concept_ref": bounded_ref(concept_ref),
            "target_ref": bounded_ref(field_ref),
            "properties": {},
        }
    ]
    assert storage.params_for("CREATE (c)-[:HAS_METRIC]")["rows"] == [
        {"concept_ref": bounded_ref(concept_ref), "metric_ref": bounded_ref(metric_ref)}
    ]


def test_limits_orphan_warnings_without_undercounting_metrics():
    records = [
        Record(
            "metric_definition",
            {
                "ref": f"metric:count-{i}",
                "expression": "COUNT(*)",
                "dialect": "hive",
                "concept_ref": "concept:absent",
            },
        )
        for i in range(23)
    ]

    result = _stage()(records, GENERATION, RecordingStorage())

    assert (
        result.counts["metric_definition"]
        == result.counts["metric_definition_orphan"]
        == 23
    )
    assert len(result.warnings) == 21
    assert result.warnings[-1] == "metric_definition concept_ref 另有 3 条"


@pytest.mark.parametrize("synonyms", [["贸易", "交易"], ["交易", "贸易"]])
def test_concept_embedding_text_is_deterministic(synonyms):
    record = Record(
        "concept",
        {
            "ref": CONCEPT,
            "name": "订单",
            "description": "零售订单",
            "synonyms": synonyms,
        },
    )
    storage = RecordingStorage()
    _stage()([record], GENERATION, storage)

    assert [text for _, text, _ in storage.vectors] == ["订单 零售订单 交易 贸易"]


def test_incremental_precompute_matches_full_ontology_snapshot():
    changed = Record("concept", {"ref": CONCEPT, "name": "订单", "synonyms": ["交易"]})
    unchanged = Record("concept", {"ref": "concept:returns", "name": "退货"})
    metric = Record(
        "metric_definition",
        {"ref": METRIC, "name": "订单数", "expression": "COUNT(*)", "dialect": "hive"},
    )
    table = Record("table", {"name": "orders"})
    selected = [table, changed, metric]
    records = [*selected, unchanged]
    storage = RecordingStorage()
    storage.is_incremental = True
    storage.all_records = records
    _stage()(selected, GENERATION, storage)

    budget = _precompute_texts_for_selected(selected, records)
    assert budget == ["orders", "订单 交易", "订单数 COUNT(*)", "退货"]
    assert sorted(budget[1:]) == sorted(text for _, text, _ in storage.vectors)


def test_precompute_includes_metric_without_concept():
    table = Record("table", {"name": "orders", "comment": "Retail orders"})
    metric = Record(
        "metric_definition",
        {"ref": METRIC, "name": "订单数", "expression": "COUNT(*)", "dialect": "hive"},
    )
    records = [table, metric]

    assert _precompute_texts_for_selected(records, records) == [
        "orders Retail orders",
        "订单数 COUNT(*)",
    ]
    storage = RecordingStorage()
    _stage()(records, GENERATION, storage)
    assert [
        (ref, text, metadata["scope"]) for ref, text, metadata in storage.vectors
    ] == [
        (METRIC, "订单数 COUNT(*)", "metrics"),
    ]


def test_incremental_concept_snapshot_writes_bounded_document_links():
    concept_ref = CONCEPT + "a" * 2100
    category = "a" * 1800
    path = "nested/" + "b" * 300 + ".md"
    raw_doc_ref = f"document:{category}/{path}"
    storage = RecordingStorage()
    stage = _stage()
    document_stage = STAGES[STAGES.index(stage) - 1]
    storage.rebuilt_doc_refs = set()
    document_stage(
        [Record("document", {"category": category, "path": path, "content": "# 订单"})],
        GENERATION,
        storage,
    )
    storage.endpoints.update(storage.rebuilt_doc_refs)
    (stored_doc_ref,) = storage.rebuilt_doc_refs
    assert stored_doc_ref != raw_doc_ref

    storage.is_incremental = True
    storage.all_records = [
        Record(
            "concept",
            {
                "ref": concept_ref,
                "name": "订单",
                "references": [raw_doc_ref, stored_doc_ref],
            },
        )
    ]
    result = stage([], GENERATION, storage)
    assert result.counts.get("referenced_by_edge") == 1
    assert result.counts["concept_duplicate_references"] == 1
    assert result.counts["concept_dangling_references"] == 0
    (concept,) = storage.params_for("CREATE (n:SDAEntity:SDAConcept)")["rows"]
    assert concept["ref"] == bounded_ref(concept_ref)
    assert "references" not in concept
    assert storage.params_for(":REFERENCED_BY") == {
        "generation": GENERATION,
        "rows": [{"concept_ref": concept["ref"], "target_ref": stored_doc_ref}],
    }


def test_missing_document_refs_are_counted_and_diagnostics_are_bounded():
    refs = [f"document:ossie/missing-{i}.md" for i in range(30)]
    concept = Record("concept", {"ref": CONCEPT, "name": "订单", "references": refs})
    result = _stage()([concept], GENERATION, RecordingStorage())

    assert result.counts.get("concept_dangling_references") == 30
    assert result.counts["referenced_by_edge"] == 0
    assert not result.errors
    assert len(result.warnings) == 21
    assert CONCEPT in result.warnings[0] and refs[0] in result.warnings[0]
    assert result.warnings[-1] == "concept references 另有 10 条"


def test_evidence_rows_preserve_distinct_keys_and_keep_first_duplicate():
    storage = RecordingStorage()
    storage._settings = {"_project_id": "warehouse"}
    doc = "document:rules%20archive/orders.md"
    evidence = [{"attribute": "description", "doc_ref": doc}]
    concept = Record(
        "concept",
        {
            "ref": CONCEPT,
            "name": "Orders",
            "evidence": evidence * 2,
            "references": [doc],
        },
        "concept.json",
    )
    metric = Record(
        "metric_definition",
        {
            "ref": METRIC,
            "expression": "COUNT(*)",
            "dialect": "hive",
            "evidence": [{"attribute": "expression", "doc_ref": doc}],
        },
        "metric.json",
    )
    _stage()([concept, metric], GENERATION, storage)
    rows = storage.params_for(":HAS_EVIDENCE")["rows"]
    assert [
        (
            row["owner_ref"],
            row["attribute"],
            row["doc_ref"],
            row["category"],
            row["project_id"],
        )
        for row in rows
    ] == [
        (CONCEPT, "description", doc, "rules archive", "warehouse"),
        (CONCEPT, "references", doc, "rules archive", "warehouse"),
        (METRIC, "expression", doc, "rules archive", "warehouse"),
    ]
    assert len({row["ref"] for row in rows}) == 3
    assert (
        "evidence"
        not in storage.params_for("CREATE (n:SDAEntity:SDAConcept)")["rows"][0]
    )
    assert (
        "evidence"
        not in storage.params_for("CREATE (n:SDAEntity:SDAMetricDefinition)")["rows"][0]
    )


def test_migration_obligation_links_evidence_refs(initialized_app_db):
    import json

    from semantica_dataagent import migration_obligations
    from semantica_dataagent.db import (
        CoverageStatement,
        MigrationObligation,
        sessions,
    )

    doc_ref = "document:policy/refund.md"
    statement = "退款窗口为 7 天"
    key = migration_obligations.obligation_key(doc_ref, statement)
    with sessions().begin() as db:
        db.add(
            CoverageStatement(
                project_id="default",
                generation=GENERATION,
                doc_ref=doc_ref,
                unit_ref="chunk:001",
                statement_key="statement-key",
                category="policy",
                disposition="expressed",
                evidence={
                    "target": CONCEPT,
                    "section_ref": None,
                    "statement": statement,
                },
            )
        )
        db.add(
            MigrationObligation(
                project_id="default",
                snapshot_id="snapshot-1",
                doc_ref=doc_ref,
                obligation_key=key,
                origin_snapshot="snapshot-1",
                category="policy",
                status="expressed",
                resolved_by=None,
            )
        )
    storage = RecordingStorage([FIELD])
    storage._settings = {"project_id": "default"}
    concept = Record(
        "concept",
        {
            "ref": CONCEPT,
            "name": "订单",
            "description": "退款窗口为 7 天",
            "source": "overrides",
            "evidence": [
                {
                    "attribute": "description",
                    "doc_ref": doc_ref,
                }
            ],
            "provenance": {
                "attributes": {
                    "description": {
                        "origin": "human",
                        "layer": "L1",
                        "verified": True,
                        "confidence": None,
                        "derived_from": [],
                        "evidence_refs": [],
                    }
                }
            },
        },
        "model/overrides/refund.yaml",
    )

    _stage()([concept], GENERATION, storage)

    row = storage.params_for("CREATE (n:SDAEntity:SDAConcept)")["rows"][0]
    provenance = json.loads(row["provenance"])
    assert provenance["attributes"]["description"]["evidence_refs"] == [
        "evidence:"
        + __import__("hashlib")
        .sha256(json.dumps((CONCEPT, "description", doc_ref, None)).encode())
        .hexdigest()
    ]
    assert provenance["attributes"]["description"]["obligation_key"] == key
    evidence_rows = storage.params_for("CREATE (owner)-[:HAS_EVIDENCE]")["rows"]
    assert evidence_rows[0]["source_obligation_key"] == key
