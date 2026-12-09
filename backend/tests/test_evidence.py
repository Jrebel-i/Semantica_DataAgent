"""Canonical and overlay contracts for attribute-level evidence."""

import pytest
from test_api import client  # noqa: F401 - initializes the app in route order

from semantica_dataagent.canonical import _load_schema_and_validator
from semantica_dataagent.semantic_overrides import validate_override_document

DOC = "document:finance/rules.md"
DECLARATION = {
    "attribute": "description",
    "doc_ref": DOC,
    "section_ref": "section:" + "a" * 64,
    "section_path": ["订单"],
    "line_start": 1,
    "line_end": 2,
    "anchor_sha256": "b" * 64,
}


@pytest.mark.parametrize(
    ("kind", "record", "section"),
    [
        ("concept", {"ref": "concept:orders", "name": "订单"}, "concepts"),
        (
            "metric_definition",
            {
                "ref": "metric:orders",
                "name": "订单",
                "expression": "COUNT(*)",
                "dialect": "hive",
            },
            "metrics",
        ),
    ],
)
def test_evidence_schema(kind, record, section):
    _, validator = _load_schema_and_validator(kind)
    for evidence in (
        None,
        [],
        [DECLARATION],
        [{"attribute": "description", "doc_ref": DOC}],
    ):
        fields = {} if evidence is None else {"evidence": evidence}
        assert validator.is_valid({**record, **fields})
        assert not validate_override_document(
            {
                section: {
                    "orders": {
                        **{k: v for k, v in record.items() if k != "ref"},
                        **fields,
                    }
                }
            }
        )
    for fields in (
        {"attribute": "unknown"},
        {"doc_ref": "orders.md"},
        {"line_start": 0},
        {"anchor_sha256": "bad"},
        {"status": "fresh"},
    ):
        invalid = {"evidence": [{**DECLARATION, **fields}]}
        assert not validator.is_valid({**record, **invalid})
        assert validate_override_document(
            {
                section: {
                    "orders": {
                        **{k: v for k, v in record.items() if k != "ref"},
                        **invalid,
                    }
                }
            }
        )


def test_detail_preserves_missing_concept_and_metric_evidence(client, monkeypatch):  # noqa: F811
    from semantica_dataagent import concept_api, knowledge
    from semantica_dataagent.auth import Requester
    from semantica_dataagent.project_context import from_values

    concept = {"ref": "concept:orders", "name": "Orders"}
    metric = {
        "ref": "metric:orders",
        "name": "Count",
        "expression": "COUNT(*)",
        "dialect": "hive",
    }
    shared = {
        **DECLARATION,
        "category": "finance",
        "project_id": "warehouse",
        "generation": "current",
        "status": "missing",
    }
    concept_evidence = {
        **shared,
        "owner_ref": concept["ref"],
        "owner_kind": "concept",
    }
    metric_evidence = {
        **shared,
        "owner_ref": metric["ref"],
        "owner_kind": "metric_definition",
        "attribute": "expression",
    }
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(
        knowledge,
        "execute",
        lambda *_: [
            {
                "concept": {**concept, "evidence": [concept_evidence]},
                "metrics": [{**metric, "evidence": [metric_evidence]}],
                "documents": [],
                "mappings": [],
            }
        ],
    )
    detail = concept_api.concept_detail(
        Requester(id="user", role="user", token="test"),
        from_values({"knowledge_generation": "current"}),
        concept["ref"],
    ).model_dump()
    assert detail["evidence"] == [concept_evidence]
    assert detail["metrics"][0]["evidence"] == [metric_evidence]


@pytest.mark.parametrize(
    ("kind", "record", "section"),
    [
        ("concept", {"ref": "concept:orders", "name": "订单"}, "concepts"),
        (
            "metric_definition",
            {
                "ref": "metric:orders",
                "name": "订单",
                "expression": "COUNT(*)",
                "dialect": "hive",
            },
            "metrics",
        ),
    ],
)
def test_reversed_evidence_lines_rejected_before_publication(kind, record, section):
    from semantica_dataagent.canonical import Record
    from semantica_dataagent.knowledge import validate_records

    evidence = [{**DECLARATION, "line_start": 5, "line_end": 4}]
    with pytest.raises(ValueError, match=r"evidence\[0\].*line_start"):
        validate_records([Record(kind, {**record, "evidence": evidence})])
    assert validate_override_document(
        {
            section: {
                "orders": {
                    **{k: v for k, v in record.items() if k != "ref"},
                    "evidence": evidence,
                }
            }
        }
    ) == [f"{section}.orders.evidence[0]: line_start must not exceed line_end"]
