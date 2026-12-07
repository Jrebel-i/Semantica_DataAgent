import json

import pytest
from test_model_storage import FIELD, TABLE, write

from semantica_dataagent.canonical import CanonicalAdapter
from semantica_dataagent.semantic_overrides import apply_overrides_detailed

DATASET = "model/datasets/shop/orders.yaml"


@pytest.mark.parametrize("layer", ["L0a", "L0b", "L1", "L2"])
def test_physical_field_requires_l0a(tmp_path, layer):
    field = {
        **FIELD,
        "provenance": {"attributes": {"type": {"origin": "dtb", "layer": layer}}},
    }
    write(tmp_path, DATASET, {"table": TABLE, "fields": [field]})
    if layer == "L0a":
        assert CanonicalAdapter().read(tmp_path, {}).records[-1].data == field
    else:
        with pytest.raises(ValueError, match=r"orders.yaml: .*type.*L0a"):
            CanonicalAdapter().read(tmp_path, {})


def test_l1_edit_changes_effective_version_only(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "semantica_dataagent.semantic_overrides._load_legacy_sqlite_comments",
        lambda _: ({}, {}),
    )
    write(tmp_path, DATASET, {"table": TABLE, "fields": [FIELD]})

    def build(comment):
        write(
            tmp_path,
            "overrides/semantic_overrides.yaml",
            {
                "version": 1,
                "fields": {
                    "shop.orders.id": {
                        "database": "shop",
                        "table": "orders",
                        "name": "id",
                        "comment": comment,
                    }
                },
            },
        )
        records = CanonicalAdapter().read(tmp_path, {}).records
        return apply_overrides_detailed(records, source_dir=tmp_path).records[-1].data

    first = build("人工确认")
    assert first["comment"] == "人工确认"
    actual = first.get("provenance", {}).get("attributes", {})
    assert actual == {
        key: {
            "origin": "human" if key == "comment" else "md",
            "layer": "L1" if key == "comment" else "L0a",
            "verified": key == "comment",
            "confidence": None,
            "derived_from": [],
            "evidence_refs": [],
        }
        for key in FIELD
    }
    second = build("人工复核")
    base = "l0b_inference_fingerprint"
    version = "entry_effective_version"
    assert first["fingerprints"][base] == second["fingerprints"][base]
    assert first["fingerprints"][version] != second["fingerprints"][version]
    changed_type = {**FIELD, "type": "bigint"}
    write(tmp_path, DATASET, {"table": TABLE, "fields": [changed_type]})
    third = build("人工复核")
    assert second["fingerprints"][base] != third["fingerprints"][base]
    assert second["fingerprints"][version] != third["fingerprints"][version]
    assert json.dumps(build("人工复核"), sort_keys=True) == json.dumps(
        third, sort_keys=True
    )


def test_overlay_records_winner_and_inherited_candidate(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "semantica_dataagent.semantic_overrides._load_legacy_sqlite_comments",
        lambda _: ({}, {}),
    )
    write(tmp_path, DATASET, {"table": TABLE, "fields": [FIELD]})
    write(
        tmp_path,
        "overrides/semantic_overrides.yaml",
        {
            "version": 1,
            "fields": {
                "shop.orders.id": {
                    "database": "shop",
                    "table": "orders",
                    "name": "id",
                    "comment": "人工确认",
                },
                "shop.orders.gone": {
                    "database": "shop",
                    "table": "orders",
                    "name": "gone",
                    "comment": "已删除字段",
                },
            },
        },
    )
    records = CanonicalAdapter().read(tmp_path, {}).records
    result = apply_overrides_detailed(records, source_dir=tmp_path)
    inherited = {
        "origin": "md",
        "layer": "L0a",
        "verified": False,
        "confidence": None,
        "derived_from": [],
        "evidence_refs": [],
    }
    approved = {**inherited, "origin": "human", "layer": "L1", "verified": True}
    assert [
        record.model_dump(mode="json")
        for record in getattr(result, "adjudications", ())
    ] == [
        {
            "fact_ref": "field:shop.orders.gone",
            "attribute": "comment",
            "stage": "build",
            "build_id": None,
            "candidates": [{"id": "override", "value": None, "provenance": None}],
            "winners": [],
            "rejected_reasons": {"override": "Field shop.orders.gone not found"},
        },
        {
            "fact_ref": "field:shop.orders.id",
            "attribute": "comment",
            "stage": "build",
            "build_id": None,
            "candidates": [
                {"id": "source", "value": FIELD["comment"], "provenance": inherited},
                {"id": "override", "value": "人工确认", "provenance": approved},
            ],
            "winners": ["override"],
            "rejected_reasons": {"source": "Superseded by the effective override"},
        },
    ]
