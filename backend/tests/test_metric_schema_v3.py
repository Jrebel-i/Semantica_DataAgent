"""Spec A-1 contracts at the canonical, YAML override and evolution boundaries."""

import pytest
from semantica_dataagent import evolution_gate, knowledge, semantic_overrides
from semantica_dataagent.canonical import Record, _load_schema_and_validator
from test_semantic_overrides_concepts import (
    METRIC,
    METRIC_KEY,
    REF,
    SLUG,
    apply,
    source,  # noqa: F401
)

DEFINITION = {**METRIC, "ref": f"metric:{METRIC_KEY}", "concept_ref": REF}
SCALAR = {"entity_keys": [], "time": None}
TIME_ONLY = {
    "entity_keys": [],
    "time": {
        "field_ref": "field:flights.bookings.paid_at",
        "unit": "day",
        "timezone": "Asia/Shanghai",
    },
}
LEGACY = {"description": "日", "legacy_unstructured": True}
RELATIONSHIP = {
    "name": "bookings_flight",
    "from_database": "flights",
    "from_table": "bookings",
    "from_columns": ["flight_id"],
    "to_database": "flights",
    "to_table": "flights",
    "to_columns": ["id"],
}


@pytest.fixture
def proposal_l1(source, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        knowledge, "describe", lambda **_: [{"database": "flights", "name": "bookings"}]
    )

    def validate(entry):
        return evolution_gate.validate_evolution_candidate(
            "default",
            target=DEFINITION["ref"],
            target_kind="override",
            resolved_path=semantic_overrides.OVERRIDE_RELATIVE_PATH,
            patch="",
            structured_patch={"metrics": {METRIC_KEY: entry}},
            reason="补充预订指标粒度",
            existing_overrides={},
        )

    return validate


@pytest.mark.parametrize(
    "grain",
    [{}, {"grain": "日"}, {"grain": LEGACY}, {"grain": SCALAR}, {"grain": TIME_ONLY}],
)
def test_grain_contracts_accept_legacy_and_explicit_dimensions(grain, proposal_l1):
    assert _load_schema_and_validator("metric_definition")[1].is_valid(
        {**DEFINITION, **grain}
    )
    report = proposal_l1({**METRIC, **grain})
    assert report["passed"], report["errors"]


@pytest.mark.parametrize(
    "grain",
    [
        None,
        {},
        {"entity_keys": []},
        {"entity_keys": [42], "time": None},
        {**TIME_ONLY, "time": {**TIME_ONLY["time"], "unit": "daily"}},
        {**TIME_ONLY, "time": {**TIME_ONLY["time"], "timezone": "  "}},
        {**TIME_ONLY, "time": {**TIME_ONLY["time"], "field_ref": ""}},
        {**SCALAR, **LEGACY},
    ],
)
def test_evolution_l1_rejects_invalid_grain(grain, proposal_l1):
    report = proposal_l1({**METRIC, "grain": grain})
    assert not report["passed"]
    assert any("grain" in error for error in report["errors"])
    assert not _load_schema_and_validator("metric_definition")[1].is_valid(
        {**DEFINITION, "grain": grain}
    )


def test_relationship_cardinality_and_role_grouped_dependencies():
    relationship_validator = _load_schema_and_validator("relationship")[1]
    assert relationship_validator.is_valid(RELATIONSHIP)
    for cardinality in (
        "one_to_one",
        "many_to_one",
        "one_to_many",
        "many_to_many",
        "unknown",
    ):
        for cardinality_source in ("declared", "probed", "ossie"):
            assert relationship_validator.is_valid(
                {
                    **RELATIONSHIP,
                    "cardinality": cardinality,
                    "cardinality_source": cardinality_source,
                }
            )
    assert not relationship_validator.is_valid(
        {**RELATIONSHIP, "cardinality": "unspecified"}
    )
    assert not relationship_validator.is_valid(
        {**RELATIONSHIP, "cardinality_source": "manual"}
    )

    validator = _load_schema_and_validator("metric_definition")[1]
    role_refs = {
        "expression": ["field:flights.bookings.amount"],
        "filter": ["field:flights.bookings.status"],
        "grain": ["field:flights.bookings.paid_at"],
    }
    dependencies = {
        "table_refs": ["table:flights.bookings"],
        "field_refs": role_refs,
        "relationship_refs": [knowledge.reference("relationship", RELATIONSHIP)],
    }
    assert validator.is_valid({**DEFINITION, "dependencies": dependencies})
    bounded = knowledge.reference(
        "relationship", {**RELATIONSHIP, "from_table": "long_name_" * 250}
    )
    assert validator.is_valid(
        {**DEFINITION, "dependencies": {**dependencies, "relationship_refs": [bounded]}}
    )
    for invalid in (
        {"field_refs": ["field:flights.bookings.amount"]},
        {"field_refs": {**role_refs, "join": []}},
        {"field_refs": {**role_refs, "filter": ["table:flights.bookings"]}},
        {
            "relationship_refs": [
                "rel:flights.bookings->flights.flights:bookings_flight"
            ]
        },
        {"relationship_refs": ["relationship:flights.bookings:flights.flights"]},
    ):
        assert not validator.is_valid(
            {**DEFINITION, "dependencies": {**dependencies, **invalid}}
        )
    assert not validator.is_valid({**DEFINITION, "definition_version": "mv1:ABC"})


def test_override_metric_version_tracks_semantics_and_sorts_sets(source):  # noqa: F811
    tables = [
        Record("table", {"database": "flights", "name": name})
        for name in ("bookings", "flights")
    ]
    entry = {
        **METRIC,
        "concept_ref": SLUG,
        "grain": {
            **TIME_ONLY,
            "entity_keys": [
                "field:flights.bookings.shop_id",
                "field:flights.bookings.id",
            ],
        },
        "filters": ["1 = 1", "2 = 2"],
        "tables": ["flights.bookings", "flights.flights"],
    }

    def build(*, previous=(), **changes):
        result = apply(
            source,
            {
                "concepts": {SLUG: {"name": "航班预订"}, "other": {"name": "其他概念"}},
                "metrics": {METRIC_KEY: {**entry, **changes}},
            },
            [*tables, *previous],
        )
        assert not result.stale_overrides
        (metric,) = (r.data for r in result.records if r.kind == "metric_definition")
        assert _load_schema_and_validator("metric_definition")[1].is_valid(metric)
        return metric

    original = build()
    assert original["grain"] == entry["grain"]
    version = original.get("definition_version")
    assert version == "mv1:c0cb09eeb75d"
    table_refs = [
        "table:flights.bookings",
        "table:flights.flights",
    ]
    assert original["table_refs"] == table_refs
    assert "dependencies" not in original
    assert semantic_overrides.metric_definition_version(original) == version
    declared = {
        "table_refs": table_refs,
        "field_refs": {
            "expression": ["field:flights.bookings.amount"],
            "filter": [],
            "grain": [],
        },
        "relationship_refs": [knowledge.reference("relationship", RELATIONSHIP)],
    }
    base = {name: value for name, value in original.items() if name != "table_refs"}
    previous = [Record("metric_definition", {**base, "dependencies": declared})]
    assert build(previous=previous, description="展示说明")["dependencies"] == declared
    changed = build(previous=previous, expression="COUNT(1)")
    assert changed["table_refs"] == table_refs
    assert "dependencies" not in changed
    assert version == build()["definition_version"]
    assert (
        version
        == build(table="bookings", filters=[*entry["filters"], "1 = 1"])[
            "definition_version"
        ]
    )
    assert (
        version
        == build(
            description="刷新展示说明",
            grain={
                **entry["grain"],
                "entity_keys": entry["grain"]["entity_keys"][::-1],
                "description": "按日",
            },
            filters=entry["filters"][::-1],
            tables=entry["tables"][::-1],
        )["definition_version"]
    )
    assert version != build(expression="COUNT(1)")["definition_version"]
    assert version != build(dialect="spark")["definition_version"]
    assert version != build(filters=["1 = 1"])["definition_version"]
    assert version != build(concept_ref="other")["definition_version"]
    assert (
        version
        != build(
            grain={**entry["grain"], "time": {**TIME_ONLY["time"], "timezone": "UTC"}}
        )["definition_version"]
    )
    assert version != build(tables=["flights.bookings"])["definition_version"]
    assert (
        build(grain=SCALAR)["definition_version"]
        != build(grain=TIME_ONLY)["definition_version"]
    )
    assert (
        build(grain="日")["definition_version"]
        == build(grain=LEGACY)["definition_version"]
    )
