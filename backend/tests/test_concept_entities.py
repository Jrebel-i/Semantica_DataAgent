import json
from dataclasses import replace
from pathlib import Path

import pytest

from semantica_dataagent import knowledge, project_context
from semantica_dataagent.canonical import CanonicalAdapter, Record
from semantica_dataagent.markdown import MarkdownAdapter
from semantica_dataagent.refs import bounded_ref

CONCEPT = Record(
    "concept",
    {
        "ref": "concept:booking",
        "name": "航班预订",
        "description": "航班订单",
        "synonyms": ["机票预订", "订票"],
        "maps_to": [
            {"ref": "field:shop.bookings.id", "is_primary": True},
            {"ref": "field:shop.bookings.status", "condition": "status = 'paid'"},
        ],
        "source": "overrides",
    },
    "concepts.json",
)
METRIC = Record(
    "metric_definition",
    {
        "ref": "metric:booking",
        "name": "预订量",
        "expression": "COUNT(*)",
        "dialect": "hive",
        "concept_ref": "concept:booking",
        "filters": ["status = 'paid'"],
        "grain": "按航班统计",
        "source": "ossie",
    },
    "metric_definitions.json",
)


@pytest.mark.parametrize(
    ("record", "invalid_ref"),
    [(CONCEPT, "metric:booking"), (METRIC, "metric_definition:booking")],
)
def test_canonical_reads_and_validates_each_ontology_row(tmp_path, record, invalid_ref):
    path = tmp_path / record.source_file
    path.write_text(json.dumps([record.data]), encoding="utf-8")
    assert CanonicalAdapter().read(tmp_path, {}).records == [record]

    path.write_text(
        json.dumps([record.data, {**record.data, "ref": invalid_ref}]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=r"does not match"):
        CanonicalAdapter().read(tmp_path, {})


@pytest.mark.parametrize(
    ("record", "field", "value"),
    [
        (CONCEPT, "name", "出票"),
        (CONCEPT, "description", "有效航班订单"),
        (CONCEPT, "synonyms", ["预订"]),
        (CONCEPT, "maps_to", [{"ref": "field:shop.bookings.id", "is_primary": False}]),
        (CONCEPT, "source", "discovery"),
        (CONCEPT, "references", ["document:manual/booking.md"]),
        (METRIC, "name", "出票量"),
        (METRIC, "expression", "COUNT(DISTINCT id)"),
        (METRIC, "dialect", "doris"),
        (METRIC, "concept_ref", "concept:ticket"),
        (METRIC, "filters", ["status = 'issued'"]),
        (METRIC, "grain", "按航线统计"),
        (METRIC, "source", "discovery"),
    ],
)
def test_entity_hash_changes_with_record_data(record, field, value):
    before = knowledge.compute_entity_hashes([record])
    after = knowledge.compute_entity_hashes(
        [replace(record, data={**record.data, field: value})]
    )
    assert knowledge.hash_difference(before, after) == {
        "added": set(),
        "changed": {record.data["ref"]},
        "deleted": set(),
    }


def test_hash_ignores_mapping_key_order_and_concept_list_order():
    reordered = dict(reversed(CONCEPT.data.items()))
    reordered["synonyms"] = CONCEPT.data["synonyms"][::-1]
    reordered["maps_to"] = [
        dict(reversed(mapping.items())) for mapping in CONCEPT.data["maps_to"][::-1]
    ]
    before = knowledge.compute_entity_hashes([CONCEPT])
    assert set(before) == {"concept:booking"}
    assert knowledge.compute_entity_hashes([replace(CONCEPT, data=reordered)]) == before


@pytest.mark.parametrize("record", [CONCEPT, METRIC])
def test_incremental_selection_uses_raw_ref_for_each_kind(record):
    long_record = replace(
        record, data={**record.data, "ref": record.data["ref"] + "a" * 2100}
    )
    records = [CONCEPT, METRIC, long_record]
    for target in (record, long_record):
        ref = target.data["ref"]
        assert knowledge.select_incremental_records(records, {ref}) == [target]


@pytest.mark.parametrize("record", [CONCEPT, METRIC])
def test_duplicate_refs_report_both_sources(record):
    duplicate = replace(record, source_file=f"second/{record.source_file}")
    with pytest.raises(
        ValueError,
        match=(
            f"Duplicate {record.kind} reference '{record.data['ref']}': "
            f"{record.source_file} vs {duplicate.source_file}"
        ),
    ):
        knowledge.validate_records([record, duplicate])


def test_metric_may_reference_a_concept_outside_the_batch():
    assert knowledge.validate_records([METRIC]) is None


def test_build_indexes_include_type_specific_lookups():
    class RecordingGraph:
        def __init__(self):
            self.queries = []

        def execute_query(self, query, parameters):
            self.queries.append(query)
            return {"success": True, "records": []}

    graph = RecordingGraph()
    knowledge.ensure_build_indexes(graph)
    for name, label, properties in (
        ("concept_generation_ref", "Concept", "n.generation, n.ref"),
        ("concept_generation_name", "Concept", "n.generation, n.name"),
        ("metric_definition_generation_ref", "MetricDefinition", "n.generation, n.ref"),
        (
            "metric_definition_generation_name",
            "MetricDefinition",
            "n.generation, n.name",
        ),
        ("entity_generation_ref", "Entity", "n.generation, n.ref"),
    ):
        query = (
            f"CREATE INDEX {project_context.index_name(name)} IF NOT EXISTS "
            f"FOR (n:{project_context.label(label)}) ON ({properties})"
        )
        assert graph.queries.count(query) == 1


@pytest.mark.parametrize("record", [CONCEPT, METRIC])
def test_storage_refs_are_bounded_but_identifiers_and_hash_keys_are_raw(record):
    ref = record.data["ref"] + "a" * 2100
    long_record = replace(record, data={**record.data, "ref": ref})

    assert knowledge._entity_ref(record) == record.data["ref"]
    assert knowledge._entity_ref(long_record) == bounded_ref(ref)
    assert knowledge._record_identifier(long_record) == ref
    assert set(knowledge.compute_entity_hashes([long_record])) == {ref}


def test_legacy_canonical_and_markdown_records_keep_baseline_results():
    demo = Path(__file__).resolve().parents[2] / "samples" / "demo"
    canonical = CanonicalAdapter().read(demo, {}).records
    markdown = MarkdownAdapter().read(demo, {}).records
    table_records = [
        r
        for r in canonical
        if r.data.get("database") == "shop"
        and (
            (r.kind == "table" and r.data["name"] == "orders")
            or (r.kind == "field" and r.data["table"] == "orders")
        )
    ]
    task = next(
        r for r in canonical if r.kind == "task" and r.data["name"] == "load_orders"
    )
    document = next(r for r in markdown if r.data["path"] == "sales.md")
    records = [*table_records, task, document]

    assert knowledge.validate_records(records) is None
    assert knowledge.compute_entity_hashes(records) == {
        "table:shop.orders": "e4ec2049ad842ffee689c2da89f872397ee4af18e7b9486c5d2598f1db69f293",
        "task:load_orders": "48652c600334bc93ce3c86b3b3eea35cf8e0dd2eea3c498c5eb878465a2bb6bc",
        "document:metrics/sales.md": "32bf2bc746ac3e40c401d5c023ee950fb123e283a3f78a404ecdd42a10b542a6",
    }
    assert knowledge.select_incremental_records(records, {"task:load_orders"}) == [task]
    assert knowledge.select_incremental_records(
        records, {"table:shop.orders", "document:metrics/sales.md"}
    ) == [*table_records, document]


def test_reference_list_order_is_ignored_but_clearing_changes_hash():
    refs = ["document:manual/booking.md", "document:ossie/flights.md"]
    original = replace(CONCEPT, data={**CONCEPT.data, "references": refs})
    reordered = replace(original, data={**original.data, "references": refs[::-1]})
    cleared = replace(original, data={**original.data, "references": []})
    before = knowledge.compute_entity_hashes([original])
    assert knowledge.compute_entity_hashes([reordered]) == before
    assert knowledge.hash_difference(
        before, knowledge.compute_entity_hashes([cleared])
    )["changed"] == {CONCEPT.data["ref"]}
