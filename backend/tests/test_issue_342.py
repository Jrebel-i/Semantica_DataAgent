import json
from collections import Counter

from semantica_dataagent.dtb_snapshot import DtbSnapshotReader


def test_dtb_dimension_records_keep_catalog_and_default_identity(tmp_path):
    for directory, meta in (
        ("hive", {"catalog": "hive", "qualified_table": "hive.shop.orders"}),
        ("internal", {"catalog": "internal", "database": "shop", "table": "orders"}),
        ("qualified", {"qualified_table": "hive.shop.orders", "table": "orders"}),
        (
            "qualified_db",
            {
                "qualified_table": "hive.shop.orders",
                "database": "shop",
                "table": "orders",
            },
        ),
        ("default", {"database": "shop", "table": "orders"}),
    ):
        root = tmp_path / "dimensions" / directory
        (root / "current").mkdir(parents=True)
        (root / "meta.json").write_text(
            json.dumps({**meta, "columns": [{"name": "code"}]})
        )
        (root / "current" / "rows.jsonl").write_text(
            json.dumps({"code": directory}) + "\n"
        )
    records = DtbSnapshotReader()._dimensions(tmp_path, {}, {}, Counter())
    items = {r.data["value"]: r.data for r in records}

    def assert_content_id(value: str, prefix: str) -> None:
        assert value.startswith(prefix)
        digest = value[len(prefix):]
        assert len(digest) == 64
        assert all(character in "0123456789abcdef" for character in digest)

    assert (
        items["hive"]["catalog"],
        items["hive"]["database"],
        items["hive"]["table"],
    ) == ("hive", "shop", "orders")
    assert_content_id(items["hive"]["row_id"], "hive.shop.orders:")
    assert_content_id(items["internal"]["row_id"], "internal.shop.orders:")
    assert (items["qualified"]["catalog"], items["qualified"]["database"]) == (
        "hive",
        "shop",
    )
    assert items["qualified_db"]["catalog"] == "hive"
    assert "catalog" not in items["default"]
    assert_content_id(items["default"]["row_id"], "shop.orders:")


def test_dimension_groups_and_incremental_selection_are_catalog_scoped():
    from semantica_dataagent.canonical import Record
    from semantica_dataagent.dimension_stage import prepare
    from semantica_dataagent.knowledge import (
        compute_entity_hashes,
        select_incremental_records,
    )

    records = [
        Record(
            "dimension_value",
            {
                "catalog": catalog,
                "database": "shop",
                "table": "orders",
                "field": field,
                "value": value,
                "row_id": "1",
            },
        )
        for catalog, code, name in (
            ("hive", "A", "Hive"),
            ("internal", "A", "Internal"),
        )
        for field, value in (("order_code", code), ("order_name", name))
    ]
    values, statuses = prepare(records, 10)
    codes = [v for v in values if v["field"] == "order_code"]
    assert {(v.get("catalog"), tuple(v["aliases"]), v["ref"]) for v in codes} == {
        ("hive", ("Hive",), "dimension_value:hive.shop.orders.order_code.A"),
        (
            "internal",
            ("Internal",),
            "dimension_value:internal.shop.orders.order_code.A",
        ),
    }
    assert len(statuses) == 4
    hashes = compute_entity_hashes(records)
    hive_key = next(key for key in hashes if "hive" in key)
    assert {
        r.data["catalog"] for r in select_incremental_records(records, {hive_key})
    } == {"hive"}
    assert len(hashes) == 2


def test_lookup_rejects_ambiguous_two_part_name(monkeypatch):
    from types import SimpleNamespace

    import pytest

    from semantica_dataagent import dimension_api
    from semantica_dataagent.mcp_contract import ToolInvalidInput

    monkeypatch.setattr(dimension_api.knowledge, "settings", dict)
    monkeypatch.setattr(
        dimension_api.project_context,
        "from_values",
        lambda _: SimpleNamespace(generation="g"),
    )
    monkeypatch.setattr(dimension_api.knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(
        dimension_api.knowledge,
        "execute",
        lambda _store, query, _params: (
            [
                {"catalog": "hive", "database": "shop", "table": "orders"},
                {"catalog": "internal", "database": "shop", "table": "orders"},
            ]
            if "RETURN DISTINCT" in query
            else []
        ),
    )
    with pytest.raises(ToolInvalidInput) as exc:
        dimension_api.lookup_dim_values("shop.orders", "A")
    assert all(
        name in str(exc.value)
        for name in ("422", "hive.shop.orders", "internal.shop.orders")
    )


def test_dimension_relationships_are_catalog_scoped(monkeypatch):
    from types import SimpleNamespace

    from semantica_dataagent import relationships

    for incremental in (False, True):
        edges = set()

        def fake_link(storage, label, where, params, query, generation, edges=edges):
            if label != "SDADimensionValue":
                return
            for field_catalog in ("hive", "internal"):
                for value_catalog in ("hive", "internal"):
                    if (
                        "coalesce(f.catalog, '') = coalesce(n.catalog, '')" not in query
                        or field_catalog == value_catalog
                    ):
                        edges.add((field_catalog, value_catalog))

        monkeypatch.setattr(relationships, "_link_nodes", fake_link)
        monkeypatch.setattr(
            relationships, "delete_batches", lambda *args, **kwargs: None
        )
        storage = SimpleNamespace(
            is_incremental=incremental,
            build_id=1,
            rebuilt_field_tables={
                ("hive", "shop", "orders"),
                ("internal", "shop", "orders"),
            },
            rebuilt_dim_tables=set(),
            execute=lambda *args: [],
        )
        relationships.reconcile(storage, [], "g")
        assert edges == {("hive", "hive"), ("internal", "internal")}


def test_single_catalog_preserves_original_dimension_reference():
    from semantica_dataagent.canonical import Record
    from semantica_dataagent.dimension_stage import prepare
    from semantica_dataagent.knowledge import (
        _resolve_legacy_dimensions,
        compute_entity_hashes,
    )

    records = [
        Record(
            "field",
            {"catalog": "hive", "database": "shop", "table": "orders", "name": "code"},
        ),
        Record(
            "dimension_value",
            {
                "catalog": "hive",
                "database": "shop",
                "table": "orders",
                "field": "code",
                "value": "A",
            },
        ),
    ]
    resolved, _ = _resolve_legacy_dimensions(records)
    values, _ = prepare(resolved, 10)
    assert [v["ref"] for v in values] == ["dimension_value:shop.orders.code.A"]
    assert values[0]["catalog"] == "hive"
    multi, _ = _resolve_legacy_dimensions(
        records
        + [
            Record(
                "field",
                {
                    "catalog": "internal",
                    "database": "shop",
                    "table": "orders",
                    "name": "code",
                },
            )
        ]
    )
    multi_values, _ = prepare(multi, 10)
    assert multi_values[0]["ref"] == "dimension_value:hive.shop.orders.code.A"
    assert (
        compute_entity_hashes(resolved)["dim_table:hive.shop.orders"]
        != compute_entity_hashes(multi)["dim_table:hive.shop.orders"]
    )


def test_ambiguous_legacy_dimensions_remain_unattached_through_build(
    tmp_path, monkeypatch
):
    from test_dtb_ossie import _make_fake_stores
    from test_entity_incremental_build import _run_build, _setup_db, _wire_stores

    from semantica_dataagent.dimension_api import lookup_dim_values

    _setup_db(tmp_path, monkeypatch)
    source = tmp_path / "source"
    source.mkdir()
    tables = []
    fields = []
    for database, catalogs in (
        ("two", ("hive", "internal")),
        ("default", ("hive", "internal", "")),
        ("single", ("hive",)),
    ):
        for catalog in catalogs:
            scope = {"catalog": catalog} if catalog else {}
            tables.append(
                {**scope, "database": database, "name": "orders", "comment": "orders"}
            )
            fields.append(
                {
                    **scope,
                    "database": database,
                    "table": "orders",
                    "name": "code",
                    "type": "string",
                    "comment": "code",
                    "partition": False,
                }
            )
    dimensions = [
        {"database": database, "table": "orders", "field": "code", "value": "legacy"}
        for database in ("two", "default", "single")
    ]
    for name, rows in (
        ("tables.json", tables),
        ("fields.json", fields),
        ("dimension_values.json", dimensions),
    ):
        (source / name).write_text(json.dumps(rows))
    graph, vectors = _make_fake_stores()
    settings = _wire_stores(monkeypatch, source, graph, vectors)
    build = _run_build(settings, "full")
    assert build["status"] == "succeeded", build["error"]
    nodes = [n for n in graph.nodes if "SDADimensionValue" in n["labels"]]
    assert {n["props"]["database"] for n in nodes} == {"two", "default", "single"}
    for database in ("default", "two"):
        node = next(n for n in nodes if n["props"]["database"] == database)
        assert not any(
            r["type"] == "HAS_VALUE" and r["end"] == node["id"] for r in graph.rels
        )
        assert all(
            "dimension_count" not in n["props"]
            for n in graph.nodes
            if "SDAField" in n["labels"] and n["props"].get("database") == database
        )
        for catalog in (
            ("hive", "internal") if database == "two" else ("hive", "internal", "")
        ):
            assert (
                lookup_dim_values(f"{database}.orders", "legacy", catalog=catalog) == []
            )
        assert node["props"].get("ambiguous_catalog") is True
    single = next(n for n in nodes if n["props"]["database"] == "single")
    assert any(
        r["type"] == "HAS_VALUE" and r["end"] == single["id"] for r in graph.rels
    )
    assert [
        r["value"] for r in lookup_dim_values("single.orders", "legacy", catalog="hive")
    ] == ["legacy"]


def test_lookup_two_part_prefers_unique_default_catalog(monkeypatch):
    from types import SimpleNamespace

    from semantica_dataagent import dimension_api

    monkeypatch.setattr(dimension_api.knowledge, "settings", dict)
    monkeypatch.setattr(
        dimension_api.project_context,
        "from_values",
        lambda _: SimpleNamespace(generation="g"),
    )
    monkeypatch.setattr(dimension_api.knowledge, "read_graph", lambda _: object())

    def execute(_store, query, params):
        if "RETURN DISTINCT" in query:
            return [
                {"catalog": "", "database": "shop", "table": "orders"},
                {"catalog": "hive", "database": "shop", "table": "orders"},
            ]
        if "MATCH (v:" in query:
            return (
                [
                    {
                        "item": {
                            "ref": "dimension_value:shop.orders.code.A",
                            "database": "shop",
                            "table": "orders",
                            "field": "code",
                            "value": "A",
                        }
                    }
                ]
                if params["catalog"] == ""
                else []
            )
        return []

    monkeypatch.setattr(dimension_api.knowledge, "execute", execute)
    assert [
        hit["value"] for hit in dimension_api.lookup_dim_values("shop.orders", "A")
    ] == ["A"]


def test_partition_values_use_the_selected_catalog(monkeypatch):
    from semantica_dataagent import knowledge, sample_api

    def values(database, table, field, *, catalog=None):
        return {"hive": ["2025-01-01"], "internal": ["2026-01-01"]}.get(catalog, [])

    monkeypatch.setattr(knowledge, "dimension_values", values)
    metadata = {"catalog": "hive", "database": "shop", "name": "orders"}
    latest, error = sample_api._knowledge_partitions(
        metadata, [{"name": "dt", "partition": True}]
    )
    assert error is None
    assert latest == [{"field": "dt", "value": "2025-01-01"}]


def test_fk_dimension_reads_keep_catalogs_separate(monkeypatch):
    from types import SimpleNamespace

    from semantica_dataagent import fk_probing, knowledge

    tables = [
        {
            "catalog": cat,
            "database": "shop",
            "name": "orders",
            "fields": [{"name": "code"}],
        }
        for cat in ("hive", "internal")
    ]
    indexed = fk_probing._index_physical_tables(tables)
    monkeypatch.setattr(knowledge, "settings", dict)
    monkeypatch.setattr(
        fk_probing.project_context,
        "from_values",
        lambda *args: SimpleNamespace(generation="g"),
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(
        knowledge,
        "execute",
        lambda *_: [
            {
                "catalog": "hive",
                "database": "shop",
                "table": "orders",
                "field": "code",
                "values": ["h1", "h2"],
            },
            {
                "catalog": "internal",
                "database": "shop",
                "table": "orders",
                "field": "code",
                "values": ["i1", "i2"],
            },
        ],
    )
    result = fk_probing._load_generation_dimension_values(indexed, project_id="default")
    assert result[("hive.shop.orders", "code")] == {"h1", "h2"}
    assert result[("internal.shop.orders", "code")] == {"i1", "i2"}


def test_dimension_values_unqualified_rejects_ambiguous_catalogs(monkeypatch):
    from types import SimpleNamespace

    import pytest

    from semantica_dataagent import knowledge
    from semantica_dataagent.mcp_contract import ToolInvalidInput

    monkeypatch.setattr(knowledge, "_project_settings", lambda _: {})
    monkeypatch.setattr(
        knowledge.project_context,
        "from_values",
        lambda _: SimpleNamespace(generation="g"),
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())

    def execute(_store, query, params):
        if "SDATable" in query:
            return [{"catalog": "hive"}, {"catalog": "internal"}]
        return [{"value": "wrong"}]

    monkeypatch.setattr(knowledge, "execute", execute)
    with pytest.raises(
        ToolInvalidInput, match="hive.shop.orders.*internal.shop.orders"
    ):
        knowledge.dimension_values("shop", "orders", "code")


def test_dimension_values_resolves_single_or_default_catalog(monkeypatch):
    from types import SimpleNamespace

    from semantica_dataagent import knowledge

    monkeypatch.setattr(knowledge, "_project_settings", lambda _: {})
    monkeypatch.setattr(
        knowledge.project_context,
        "from_values",
        lambda _: SimpleNamespace(generation="g"),
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    catalogs = ["hive"]

    def execute(_store, query, params):
        if "SDATable" in query:
            return [{"catalog": catalog} for catalog in catalogs]
        return [{"value": params["catalog"] or "default"}]

    monkeypatch.setattr(knowledge, "execute", execute)
    assert knowledge.dimension_values("shop", "orders", "code") == ["hive"]
    catalogs.append("")
    assert knowledge.dimension_values("shop", "orders", "code") == ["default"]
    assert knowledge.dimension_values("shop", "orders", "code", catalog="hive") == [
        "hive"
    ]


def test_fk_values_distinguish_catalog_case(monkeypatch):
    from types import SimpleNamespace

    from semantica_dataagent import fk_probing, knowledge

    tables = [
        {
            "catalog": c,
            "database": "shop",
            "name": "orders",
            "fields": [{"name": "code"}],
        }
        for c in ("Hive", "hive")
    ]
    indexed = fk_probing._index_physical_tables(tables)
    monkeypatch.setattr(knowledge, "settings", dict)
    monkeypatch.setattr(
        fk_probing.project_context,
        "from_values",
        lambda *args: SimpleNamespace(generation="g"),
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(
        knowledge,
        "execute",
        lambda *_: [
            {
                "catalog": c,
                "database": "shop",
                "table": "orders",
                "field": "code",
                "values": values,
            }
            for c, values in [("Hive", ["A", "B"]), ("hive", ["C", "D"])]
        ],
    )
    result = fk_probing._load_generation_dimension_values(indexed, project_id="default")
    assert result.get(("Hive.shop.orders", "code")) == {"A", "B"}
    assert result.get(("hive.shop.orders", "code")) == {"C", "D"}


def test_sample_metadata_uses_default_or_lists_catalog_candidates(monkeypatch):
    import pytest

    from semantica_dataagent import knowledge, sample_api
    from semantica_dataagent.mcp_contract import ToolInvalidInput

    rows = [
        {"database": "shop", "name": "orders"},
        {"catalog": "hive", "database": "shop", "name": "orders"},
    ]
    monkeypatch.setattr(knowledge, "describe", lambda **kwargs: rows)
    monkeypatch.setattr(sample_api.project_context, "read_generation", lambda *_: "test")
    assert sample_api._table_metadata("shop.orders") == rows[0]
    rows[0]["catalog"] = "lake"
    with pytest.raises(ToolInvalidInput) as exc:
        sample_api._table_metadata("shop.orders")
    assert "hive.shop.orders" in str(exc.value) and "lake.shop.orders" in str(exc.value)


def test_sample_metadata_matches_catalog_case_exactly(monkeypatch):
    import pytest

    from semantica_dataagent import knowledge, sample_api
    from semantica_dataagent.mcp_contract import ToolInvalidInput

    rows = [
        {"catalog": catalog, "database": "shop", "name": "orders"}
        for catalog in ("Hive", "hive")
    ]
    monkeypatch.setattr(knowledge, "describe", lambda **kwargs: rows)
    monkeypatch.setattr(sample_api.project_context, "read_generation", lambda *_: "test")
    assert sample_api._table_metadata("Hive.shop.orders") == rows[0]
    assert sample_api._table_metadata("hive.shop.orders") == rows[1]
    with pytest.raises(ToolInvalidInput):
        sample_api._table_metadata("HIVE.shop.orders")


def test_fk_index_preserves_dots_within_catalog_and_database():
    from semantica_dataagent import fk_probing

    tables = [
        {"catalog": cat, "database": db, "name": "orders", "fields": [{"name": "code"}]}
        for cat, db in (("a.b", "c"), ("a", "b.c"))
    ]
    indexed = fk_probing._index_physical_tables(tables)
    assert len(indexed) == 2
    assert {(row.catalog, row.database) for row in indexed.values()} == {
        ("a.b", "c"),
        ("a", "b.c"),
    }
