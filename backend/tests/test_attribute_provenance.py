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
