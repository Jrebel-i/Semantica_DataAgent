import json

import pytest
from override_fixtures import seed_override_entries
from test_model_storage import FIELD, TABLE, write

from semantica_dataagent import revisions
from semantica_dataagent.canonical import CanonicalAdapter
from semantica_dataagent.knowledge_refs import entries_from_data, knowledge_ref
from semantica_dataagent.relationship_identity import relationship_ref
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
        seed_override_entries(
            tmp_path,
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
    seed_override_entries(
        tmp_path,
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
            "candidates": [
                {"id": "override", "value": "已删除字段", "provenance": approved},
            ],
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


@pytest.mark.parametrize(
    ("inherited_layer", "incoming_origin", "verified", "winner", "effective"),
    [
        ("L1", "llm", False, "source", "旧口径"),
        ("L0b", "llm", False, "override", "新口径"),
        ("L2", "md", True, "override", "新口径"),
        ("L0a", "human", True, "override", "新口径"),
    ],
)
def test_description_precedence_preserves_origin_and_verification(
    tmp_path, monkeypatch, inherited_layer, incoming_origin, verified, winner, effective
):
    monkeypatch.setattr(
        "semantica_dataagent.semantic_overrides._load_legacy_sqlite_comments",
        lambda _: ({}, {}),
    )
    defaults = {"confidence": None, "derived_from": [], "evidence_refs": []}
    inherited = {
        **defaults,
        "origin": "md",
        "verified": False,
        "layer": inherited_layer,
    }
    incoming = {
        **defaults,
        "origin": incoming_origin,
        "verified": verified,
        "layer": "L1" if verified else "L2",
    }
    write(
        tmp_path,
        "model/concepts/sales.yaml",
        {
            "id": "sales",
            "concepts": [
                {
                    "ref": "concept:sales",
                    "name": "销售",
                    "description": "旧口径",
                    "provenance": {"attributes": {"description": inherited}},
                }
            ],
        },
    )
    seed_override_entries(
        tmp_path,
        {
            "version": 1,
            "concepts": {
                "sales": {
                    "description": "新口径",
                    "origin": incoming_origin,
                    "verified_by_human": verified,
                }
            },
        },
    )
    result = apply_overrides_detailed(
        CanonicalAdapter().read(tmp_path, {}).records, source_dir=tmp_path
    )
    fact = result.records[0].data
    assert (fact["description"], fact["provenance"]["attributes"]["description"]) == (
        effective,
        inherited if winner == "source" else incoming,
    )
    reason = (
        {"override": "Lower source layer priority"}
        if winner == "source"
        else {"source": "Superseded by the effective override"}
    )
    assert [item.model_dump(mode="json") for item in result.adjudications] == [
        {
            "fact_ref": "concept:sales",
            "attribute": "description",
            "build_id": None,
            "stage": "build",
            "candidates": [
                {"id": "source", "value": "旧口径", "provenance": inherited},
                {"id": "override", "value": "新口径", "provenance": incoming},
            ],
            "winners": [winner],
            "rejected_reasons": reason,
        }
    ]


def test_l1_cannot_write_legacy_physical_field(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "semantica_dataagent.semantic_overrides._load_legacy_sqlite_comments",
        lambda _: ({}, {}),
    )
    write(tmp_path, DATASET, {"table": TABLE, "fields": [FIELD]})
    from semantica_dataagent.semantic_overrides import override_entry_path

    path = override_entry_path("fields", "shop.orders.id")
    write(
        tmp_path,
        path.as_posix(),
        {
            "id": path.stem,
            "section": "fields",
            "key": "shop.orders.id",
            "value": {
                "database": "shop",
                "table": "orders",
                "name": "id",
                "type": "bigint",
            },
        },
    )
    with pytest.raises(
        ValueError, match=r"value.*is not valid under any of the given schemas"
    ):
        apply_overrides_detailed(
            CanonicalAdapter().read(tmp_path, {}).records, source_dir=tmp_path
        )


@pytest.mark.parametrize("override_name", ["order_link", "renamed_link"])
def test_rejected_relationship_uses_the_resolved_catalog(
    tmp_path, monkeypatch, override_name
):
    monkeypatch.setattr(
        "semantica_dataagent.semantic_overrides._load_legacy_sqlite_comments",
        lambda _: ({}, {}),
    )
    write(
        tmp_path,
        DATASET,
        {
            "table": {**TABLE, "catalog": "warehouse"},
            "fields": [{**FIELD, "catalog": "warehouse"}],
        },
    )
    join = {
        "name": "order_link",
        "from_database": "shop",
        "from_table": "orders",
        "from_columns": ["id"],
        "to_database": "shop",
        "to_table": "orders",
        "to_columns": ["id"],
    }
    write(
        tmp_path,
        "relationships.json",
        [
            {
                **join,
                "from_catalog": "warehouse",
                "to_catalog": "warehouse",
                "origin": "dtb",
            },
        ],
    )
    seed_override_entries(
        tmp_path,
        {
            "version": 1,
            "relationships": {override_name: {**join, "name": override_name}},
        },
    )
    result = apply_overrides_detailed(
        CanonicalAdapter().read(tmp_path, {}).records, source_dir=tmp_path
    )
    endpoint = ("warehouse", "shop", "orders")
    expected_ref = relationship_ref(endpoint, endpoint, [("id", "id")])
    [relationship] = [rec.data for rec in result.records if rec.kind == "relationship"]
    assert relationship["identity"] == {"id": expected_ref}
    assert "identity" not in relationship["provenance"]["attributes"]
    source = {
        "origin": "dtb",
        "layer": "L0b",
        "verified": False,
        "confidence": None,
        "derived_from": [],
        "evidence_refs": [],
    }
    override = {**source, "origin": "human", "layer": "L1", "verified": True}
    assert [item.model_dump(mode="json") for item in result.adjudications] == [
        {
            "fact_ref": expected_ref,
            "attribute": attribute,
            "build_id": None,
            "stage": "build",
            "candidates": [
                {"id": "source", "value": ["id"], "provenance": source},
                {"id": "override", "value": ["id"], "provenance": override},
            ],
            "winners": ["source"],
            "rejected_reasons": {
                "override": f"Class 1: relationships.{override_name} cannot replace a DTB JOIN"
            },
        }
        for attribute in ("from_columns", "to_columns")
    ]


def test_incomplete_relationship_override_is_stale_without_a_fact_ref(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "semantica_dataagent.semantic_overrides._load_legacy_sqlite_comments",
        lambda _: ({}, {}),
    )
    write(tmp_path, DATASET, {"table": TABLE, "fields": [FIELD]})
    seed_override_entries(
        tmp_path,
        {
            "version": 1,
            "relationships": {
                "order_link": {
                    "name": "order_link",
                    "from_database": "shop",
                    "from_table": "orders",
                    "from_columns": ["id", "id"],
                    "to_database": "shop",
                    "to_table": "orders",
                    "to_columns": ["id"],
                }
            },
        },
    )
    result = apply_overrides_detailed(
        CanonicalAdapter().read(tmp_path, {}).records, source_dir=tmp_path
    )
    assert result.stale_overrides == [
        {
            "kind": "relationship",
            "key": "order_link",
            "reason": "relationship 'order_link': from_columns and to_columns must be equal non-empty",
        }
    ]
    assert result.adjudications == []
    assert all(rec.kind != "relationship" for rec in result.records)


def test_document_alias_is_applied_before_recording_the_effective_value(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "semantica_dataagent.semantic_overrides._load_legacy_sqlite_comments",
        lambda _: ({}, {}),
    )
    write(
        tmp_path,
        "model/concepts/sales.yaml",
        {
            "id": "sales",
            "concepts": [
                {"ref": "concept:sales", "name": "销售"},
            ],
        },
    )
    seed_override_entries(
        tmp_path,
        {
            "version": 1,
            "concepts": {
                "sales": {"references": ["document:rules/old.md"]},
            },
        },
    )
    records = CanonicalAdapter().read(tmp_path, {}).records
    before = apply_overrides_detailed(records, source_dir=tmp_path)
    after = apply_overrides_detailed(
        records,
        source_dir=tmp_path,
        document_aliases={"document:rules/old.md": "document:rules/new.md"},
    )
    [(_, override)] = revisions.active_entries(tmp_path, kind="overrides")
    assert entries_from_data(after.records[0].data) == [
        {
            "id": override.data["id"],
            "rev": override.rev,
            "ref": knowledge_ref(override.data["id"], override.rev),
            "state": {
                "lifecycle": "active",
                "credibility": "verified",
                "review": {"status": "none"},
            },
        }
    ]
    assert after.records[0].data["references"] == ["document:rules/new.md"]
    assert after.adjudications[0].candidates[0].value == ["document:rules/new.md"]
    fingerprints = after.records[0].data["fingerprints"]
    assert (
        fingerprints["entry_effective_version"]
        != before.records[0].data["fingerprints"]["entry_effective_version"]
    )
    assert (
        fingerprints["l0b_inference_fingerprint"]
        == before.records[0].data["fingerprints"]["l0b_inference_fingerprint"]
    )
