import pytest
from jsonschema import Draft202012Validator, ValidationError

from semantica_dataagent import canonical

CONCEPT = {"ref": "concept:flights__booking-2", "name": "航班预订"}
METRIC = {
    "ref": "metric:flights__booking-2__bookings",
    "expression": "COUNT(*)",
    "dialect": "hive",
}


@pytest.mark.parametrize("kind", ["concept", "metric_definition"])
def test_canonical_loads_valid_draft_2020_12_schema(kind):
    try:
        schema, validator = canonical._load_schema_and_validator(kind)
    except FileNotFoundError:
        pytest.fail(f"Canonical schema for {kind} is missing")
    assert isinstance(validator, Draft202012Validator)
    Draft202012Validator.check_schema(schema)


@pytest.mark.parametrize(
    ("kind", "record"),
    [
        pytest.param("concept", CONCEPT, id="concept-minimal"),
        pytest.param(
            "concept",
            {
                **CONCEPT,
                "description": "航班订单",
                "synonyms": ["机票预订"],
                "source": "overrides",
                "maps_to": [
                    {"ref": "field:shop.bookings.id"},
                    {
                        "ref": "field:shop.bookings.status",
                        "description": "订单状态",
                        "is_primary": True,
                        "condition": "status = 'paid'",
                    },
                ],
            },
            id="concept-mapped",
        ),
        pytest.param(
            "concept", {**CONCEPT, "maps_to": []}, id="concept-clear-mappings"
        ),
        pytest.param("metric_definition", METRIC, id="metric-hive-minimal"),
        pytest.param(
            "metric_definition",
            {
                **METRIC,
                "name": "预订量",
                "dialect": "spark",
                "concept_ref": CONCEPT["ref"],
                "filters": ["status = 'paid'"],
                "grain": "按航班统计",
                "source": "ossie",
            },
            id="metric-spark",
        ),
        pytest.param(
            "metric_definition",
            {**METRIC, "dialect": "doris", "source": "discovery"},
            id="metric-doris",
        ),
    ],
)
def test_schema_accepts_valid_record(kind, record):
    _, validator = canonical._load_schema_and_validator(kind)
    validator.validate(record)


@pytest.mark.parametrize(
    ("kind", "record", "missing"),
    [
        ("concept", CONCEPT, "ref"),
        ("concept", CONCEPT, "name"),
        ("metric_definition", METRIC, "ref"),
        ("metric_definition", METRIC, "expression"),
        ("metric_definition", METRIC, "dialect"),
    ],
)
def test_schema_requires_fields(kind, record, missing):
    _, validator = canonical._load_schema_and_validator(kind)
    incomplete = record.copy()
    del incomplete[missing]
    with pytest.raises(ValidationError, match=f"'{missing}' is a required property"):
        validator.validate(incomplete)


@pytest.mark.parametrize(
    ("kind", "record", "keyword"),
    [
        pytest.param(
            "concept",
            {**CONCEPT, "ref": "concept:航班"},
            "pattern",
            id="concept-ref-ascii",
        ),
        pytest.param(
            "concept",
            {**CONCEPT, "ref": "concept:_flights"},
            "pattern",
            id="concept-ref-start",
        ),
        pytest.param(
            "concept",
            {**CONCEPT, "ref": CONCEPT["ref"] + "\n"},
            "not",
            id="concept-ref-trailing-newline",
        ),
        pytest.param(
            "concept", {**CONCEPT, "name": ""}, "minLength", id="concept-empty-name"
        ),
        pytest.param(
            "concept",
            {**CONCEPT, "synonyms": [""]},
            "minLength",
            id="concept-empty-synonym",
        ),
        pytest.param(
            "concept", {**CONCEPT, "source": "manual"}, "enum", id="concept-source"
        ),
        pytest.param(
            "concept",
            {**CONCEPT, "slug": "flights"},
            "additionalProperties",
            id="concept-unknown-field",
        ),
        pytest.param(
            "concept",
            {**CONCEPT, "maps_to": [{"is_primary": True}]},
            "required",
            id="mapping-missing-ref",
        ),
        pytest.param(
            "concept",
            {**CONCEPT, "maps_to": [{"ref": ""}]},
            "minLength",
            id="mapping-empty-ref",
        ),
        pytest.param(
            "concept",
            {**CONCEPT, "maps_to": [{"ref": "table:bookings", "extra": True}]},
            "additionalProperties",
            id="mapping-unknown-field",
        ),
        pytest.param(
            "concept",
            {**CONCEPT, "maps_to": [{"ref": "table:bookings", "is_primary": "true"}]},
            "type",
            id="mapping-primary-type",
        ),
        pytest.param(
            "metric_definition",
            {**METRIC, "ref": "metric:Bookings"},
            "pattern",
            id="metric-ref-lowercase",
        ),
        pytest.param(
            "metric_definition",
            {**METRIC, "ref": CONCEPT["ref"]},
            "pattern",
            id="metric-ref-prefix",
        ),
        pytest.param(
            "metric_definition",
            {**METRIC, "concept_ref": "flights"},
            "pattern",
            id="metric-concept-ref",
        ),
        pytest.param(
            "metric_definition",
            {**METRIC, "ref": METRIC["ref"] + "\n"},
            "not",
            id="metric-ref-trailing-newline",
        ),
        pytest.param(
            "metric_definition",
            {**METRIC, "concept_ref": CONCEPT["ref"] + "\n"},
            "not",
            id="metric-concept-ref-trailing-newline",
        ),
        pytest.param(
            "metric_definition",
            {**METRIC, "expression": ""},
            "minLength",
            id="metric-empty-expression",
        ),
        pytest.param(
            "metric_definition",
            {**METRIC, "dialect": "postgres"},
            "enum",
            id="metric-dialect",
        ),
        pytest.param(
            "metric_definition",
            {**METRIC, "source": "manual"},
            "enum",
            id="metric-source",
        ),
        pytest.param(
            "metric_definition",
            {**METRIC, "filters": [1]},
            "type",
            id="metric-filter-type",
        ),
        pytest.param(
            "metric_definition",
            {**METRIC, "slug": "bookings"},
            "additionalProperties",
            id="metric-unknown-field",
        ),
    ],
)
def test_schema_rejects_invalid_record(kind, record, keyword):
    _, validator = canonical._load_schema_and_validator(kind)
    with pytest.raises(ValidationError) as error:
        validator.validate(record)
    assert error.value.validator == keyword
