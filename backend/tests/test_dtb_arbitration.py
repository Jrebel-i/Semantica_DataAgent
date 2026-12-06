"""DTB arbitration at the structured correction and build boundaries."""

import pytest

from semantica_dataagent.semantic_overrides import run_l1_gate


@pytest.mark.parametrize(
    ("section", "attribute", "value"),
    [
        ("tables", "primary_key", ["id"]),
        ("tables", "foreign_keys", []),
        ("tables", "lineage", []),
        ("tables", "joins", []),
        ("fields", "type", "varchar"),
        ("fields", "nullable", False),
        ("fields", "partition", True),
        ("fields", "primary_key", True),
    ],
)
def test_physical_override_is_rejected_with_class_and_attribute(
    section, attribute, value
):
    entry = {"database": "public", "name": "orders", "comment": "Orders"}
    if section == "fields":
        entry.update(table="orders", name="id")
    report = run_l1_gate(
        project_id="default",
        target="table:public.orders",
        target_kind="override",
        patch="",
        reason="Review warehouse metadata",
        structured_patch={section: {"orders": {**entry, attribute: value}}},
    )
    assert not report.passed
    assert any(
        "Class 1" in error and f"{section}.orders.{attribute}" in error
        for error in report.errors
    )


def test_unapproved_dtb_calculation_cannot_replace_platform_definition(
    tmp_path, monkeypatch
):
    from semantica_dataagent import semantic_overrides as overrides
    from semantica_dataagent.canonical import Record

    monkeypatch.setattr(overrides, "_load_legacy_sqlite_comments", lambda _: ({}, {}))
    root = tmp_path
    path = overrides.override_file_path(root)
    path.parent.mkdir()
    path.write_text(
        overrides.dump_overrides_yaml(
            {
                "metrics": {
                    "orders": {
                        "name": "Orders",
                        "expression": "SUM(id)",
                        "dialect": "spark",
                    },
                }
            }
        )
    )
    base = Record(
        "metric_definition",
        {
            "ref": "metric:orders",
            "name": "Orders",
            "expression": "COUNT(id)",
            "dialect": "spark",
            "origin": "dtb",
            "class": 2,
            "verified_by_human": False,
        },
    )
    result = overrides.apply_overrides_detailed([base], source_dir=root)
    assert result.records[0].data["expression"] == "COUNT(id)"
    assert any("Class 2" in item["reason"] for item in result.stale_overrides)


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"expression": "COUNT(DISTINCT id)"},
        {"dialect": "doris"},
        {"filters": ["id > 0"]},
        {"grain": "per day"},
        {
            "dependencies": {
                "table_refs": [],
                "field_refs": {
                    "expression": [],
                    "filter": [],
                    "grain": [],
                },
                "relationship_refs": [],
            }
        },
        None,
    ],
    ids=[
        "matching",
        "expression",
        "dialect",
        "filters",
        "grain",
        "dependencies",
        "removed",
    ],
)
def test_metric_overlay_only_applies_against_reviewed_dtb_baseline(
    tmp_path, monkeypatch, change
):
    from semantica_dataagent import semantic_overrides as overrides
    from semantica_dataagent.canonical import Record

    monkeypatch.setattr(overrides, "_load_legacy_sqlite_comments", lambda _: ({}, {}))
    base = {
        "ref": "metric:orders",
        "name": "Orders",
        "expression": "COUNT(id)",
        "dialect": "spark",
        "origin": "dtb",
        "class": 2,
        "verified_by_human": False,
    }
    monkeypatch.setattr(
        overrides, "_dtb_records", lambda *_: [Record("metric_definition", base)]
    )
    entry = {"name": "Orders", "expression": "SUM(id)", "dialect": "spark"}
    reviewed = overrides.bind_override_review(
        {"metrics": {"orders": entry}},
        tmp_path,
        "default",
        origin="human",
        verified=True,
    )
    path = overrides.override_file_path(tmp_path)
    path.parent.mkdir()
    path.write_text(overrides.dump_overrides_yaml(reviewed))
    records = (
        [Record("metric_definition", {**base, **change})] if change is not None else []
    )
    result = overrides.apply_overrides_detailed(records, source_dir=tmp_path)
    if change == {}:
        metric = next(
            record for record in result.records if record.kind == "metric_definition"
        )
        assert metric.data["expression"] == "SUM(id)"
        assert metric.data["verified_by_human"] and metric.data["origin"] == "human"
        assert result.stale_overrides == []
    else:
        assert [record.data for record in result.records] == [
            record.data for record in records
        ]
        assert "Class 2" in result.stale_overrides[0]["reason"]


@pytest.mark.parametrize(
    ("source", "origin"),
    [
        ("ossie", "dtb"),
        (None, "md"),
        ("overrides", "human"),
        ("discovery", "llm"),
    ],
)
def test_structural_provenance_uses_compatible_source_values(source, origin):
    from semantica_dataagent.semantic_overrides import structure_provenance

    assert structure_provenance("concept", {"source": source}) == {
        "origin": origin,
        "verified_by_human": False,
        "class": 3,
    }


def test_editing_approved_yaml_does_not_reuse_approval(tmp_path, monkeypatch):
    from semantica_dataagent import semantic_overrides as overrides
    from semantica_dataagent.canonical import Record

    base = Record(
        "metric_definition",
        {
            "ref": "metric:orders",
            "name": "Orders",
            "expression": "COUNT(id)",
            "dialect": "spark",
            "origin": "dtb",
        },
    )
    monkeypatch.setattr(overrides, "_dtb_records", lambda *_: [base])
    monkeypatch.setattr(overrides, "_load_legacy_sqlite_comments", lambda _: ({}, {}))
    patch = overrides.bind_override_review(
        {
            "metrics": {
                "orders": {
                    "name": "Orders",
                    "dialect": "spark",
                    "expression": "SUM(id)",
                }
            }
        },
        tmp_path,
        "default",
        origin="human",
        verified=True,
    )
    patch["metrics"]["orders"]["expression"] = "MAX(id)"
    path = overrides.override_file_path(tmp_path)
    path.parent.mkdir()
    path.write_text(overrides.dump_overrides_yaml(patch))
    result = overrides.apply_overrides_detailed([base], source_dir=tmp_path)
    assert result.records[0].data["expression"] == "COUNT(id)"
    assert result.stale_overrides


@pytest.mark.parametrize("catalog", [None, "retail"])
def test_manual_join_matches_the_exact_catalog_identity(tmp_path, monkeypatch, catalog):
    from semantica_dataagent import semantic_overrides as overrides
    from semantica_dataagent.canonical import Record

    relationship = {
        "name": "order_lines",
        "from_database": "dw",
        "from_table": "orders",
        "from_columns": ["id"],
        "to_database": "dw",
        "to_table": "lines",
        "to_columns": ["id"],
    }
    dtb = Record(
        "relationship",
        {
            **relationship,
            "from_catalog": "retail",
            "to_catalog": "retail",
        },
    )
    index = overrides._SchemaIndex.from_described(
        [
            {
                "catalog": catalog,
                "database": "dw",
                "name": table,
                "fields": [{"name": "id"}],
            }
            for table in ("orders", "lines")
        ]
    )
    monkeypatch.setattr(overrides, "_resolve_project_source_dir", lambda _: tmp_path)
    monkeypatch.setattr(overrides, "_dtb_records", lambda *_: [dtb])
    monkeypatch.setattr(overrides, "_l1_schema_index", lambda _: (index, None))
    if catalog is not None:
        relationship.update(from_catalog=catalog, to_catalog=catalog)
    report = run_l1_gate(
        target="relationship:order_lines",
        target_kind="override",
        project_id="default",
        patch="",
        reason="核对订单表关联",
        structured_patch={"relationships": {"order_lines": relationship}},
    )
    if catalog is None:
        assert report.passed, report.errors
    else:
        assert not report.passed
        assert any(
            "Class 1" in error and "DTB JOIN" in error for error in report.errors
        )
