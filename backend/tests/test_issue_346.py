"""Catalog selection for task-lineage table locations."""

from semantica_dataagent.canonical import Record
from semantica_dataagent.task_stage import _table_resolver


def tables(*catalogs):
    return [
        Record("table", {"catalog": cat, "database": "shop", "name": "orders"})
        for cat in catalogs
    ]


def test_qualified_table_selects_its_catalog():
    resolve, warnings = _table_resolver(tables("hive", "internal"))
    assert resolve("hive.shop.orders") == ("hive", "shop", "orders")
    assert not warnings


def test_unqualified_multiple_catalogs_are_rejected_with_candidates():
    resolve, warnings = _table_resolver(tables("hive", "internal"))
    assert resolve("shop.orders") is None
    assert warnings == {
        "WARNING: Ambiguous lineage table shop.orders: hive.shop.orders, internal.shop.orders"
    }


def test_unqualified_unique_or_default_table_is_selected():
    resolve, _ = _table_resolver(tables("hive"))
    assert resolve("shop.orders") == ("hive", "shop", "orders")
    resolve, _ = _table_resolver(tables("hive", "internal", ""))
    assert resolve("shop.orders") == ("", "shop", "orders")


def test_mixed_qualified_sources_produce_field_lineage(monkeypatch):
    from semantica_dataagent import plugins, task_stage
    from semantica_dataagent.sql_tasks import SQLTaskParser

    monkeypatch.setattr(
        plugins, "configured", lambda: [("parser", SQLTaskParser(), True, {})]
    )
    records = [
        Record("table", {"catalog": catalog, "database": db, "name": name})
        for catalog, db, name in [
            ("hive", "shop", "orders"),
            ("", "raw", "customers"),
            ("", "dest", "result"),
        ]
    ]
    records += [
        Record(
            "field", {"catalog": catalog, "database": db, "table": table, "name": field}
        )
        for catalog, db, table, field in [
            ("hive", "shop", "orders", "code"),
            ("", "raw", "customers", "id"),
            ("", "dest", "result", "code"),
            ("", "dest", "result", "id"),
        ]
    ]
    records.append(
        Record(
            "task",
            {
                "name": "mixed",
                "type": "hive",
                "sql": "INSERT INTO dest.result SELECT a.code, b.id FROM hive.shop.orders a JOIN raw.customers b ON a.code = b.id",
            },
        )
    )

    class Storage:
        all_records = None
        is_incremental = False
        build_id = 1

        def __init__(self):
            self.rebuilt_task_names = set()
            self.field_rows = []

        def execute(self, query, parameters):
            if "CREATE (a)-[r:FIELD_DEPENDS_ON]" in query:
                self.field_rows = parameters["rows"]
            if "RETURN count(*) AS deleted" in query:
                return [{"deleted": 0}]
            return []

        def add_vectors(self, *args):
            pass

    storage = Storage()
    result = task_stage.write(records, "test", storage)
    edges = {
        (
            row["source"]["catalog"],
            row["source"]["database"],
            row["source"]["name"],
            row["properties"]["upstream_field"],
            row["properties"]["downstream_field"],
        )
        for row in storage.field_rows
    }
    assert not result.failures
    assert edges == {
        ("hive", "shop", "orders", "code", "code"),
        ("", "raw", "customers", "id", "id"),
    }


def test_same_named_qualified_and_default_sources_produce_field_lineage(monkeypatch):
    from semantica_dataagent import plugins, task_stage
    from semantica_dataagent.sql_tasks import SQLTaskParser

    monkeypatch.setattr(
        plugins, "configured", lambda: [("parser", SQLTaskParser(), True, {})]
    )
    records = [
        Record("table", {"catalog": catalog, "database": db, "name": name})
        for catalog, db, name in [
            ("hive", "shop", "orders"),
            ("", "shop", "orders"),
            ("", "dest", "result"),
        ]
    ]
    records += [
        Record(
            "field", {"catalog": catalog, "database": db, "table": table, "name": field}
        )
        for catalog, db, table, field in [
            ("hive", "shop", "orders", "code"),
            ("", "shop", "orders", "id"),
            ("", "dest", "result", "code"),
            ("", "dest", "result", "id"),
        ]
    ]
    records.append(
        Record(
            "task",
            {
                "name": "mixed",
                "type": "hive",
                "sql": "INSERT INTO dest.result SELECT a.code, b.id FROM hive.shop.orders a JOIN shop.orders b ON a.code = b.id",
            },
        )
    )

    class Storage:
        all_records = None
        is_incremental = False
        build_id = 1

        def __init__(self):
            self.rebuilt_task_names = set()
            self.field_rows = []

        def execute(self, query, parameters):
            if "CREATE (a)-[r:FIELD_DEPENDS_ON]" in query:
                self.field_rows = parameters["rows"]
            if "RETURN count(*) AS deleted" in query:
                return [{"deleted": 0}]
            return []

        def add_vectors(self, *args):
            pass

    storage = Storage()
    result = task_stage.write(records, "test", storage)
    edges = {
        (
            row["source"]["catalog"],
            row["source"]["database"],
            row["source"]["name"],
            row["properties"]["upstream_field"],
            row["properties"]["downstream_field"],
        )
        for row in storage.field_rows
    }
    assert not result.failures
    assert edges == {
        ("hive", "shop", "orders", "code", "code"),
        ("", "shop", "orders", "id", "id"),
    }


def test_same_named_fully_qualified_columns_produce_field_lineage(monkeypatch):
    from semantica_dataagent import plugins, task_stage
    from semantica_dataagent.sql_tasks import SQLTaskParser

    monkeypatch.setattr(
        plugins, "configured", lambda: [("parser", SQLTaskParser(), True, {})]
    )
    records = [
        Record("table", {"catalog": catalog, "database": db, "name": name})
        for catalog, db, name in [
            ("hive", "shop", "orders"),
            ("", "shop", "orders"),
            ("", "dest", "result"),
        ]
    ]
    records += [
        Record(
            "field", {"catalog": catalog, "database": db, "table": table, "name": field}
        )
        for catalog, db, table, field in [
            ("hive", "shop", "orders", "code"),
            ("", "shop", "orders", "id"),
            ("", "dest", "result", "code"),
            ("", "dest", "result", "id"),
        ]
    ]
    records.append(
        Record(
            "task",
            {
                "name": "mixed",
                "type": "hive",
                "sql": "INSERT INTO dest.result SELECT hive.shop.orders.code, shop.orders.id FROM hive.shop.orders JOIN shop.orders ON hive.shop.orders.code = shop.orders.id",
            },
        )
    )

    class Storage:
        all_records = None
        is_incremental = False
        build_id = 1

        def __init__(self):
            self.rebuilt_task_names = set()
            self.field_rows = []

        def execute(self, query, parameters):
            if "CREATE (a)-[r:FIELD_DEPENDS_ON]" in query:
                self.field_rows = parameters["rows"]
            if "RETURN count(*) AS deleted" in query:
                return [{"deleted": 0}]
            return []

        def add_vectors(self, *args):
            pass

    storage = Storage()
    result = task_stage.write(records, "test", storage)
    edges = {
        (
            row["source"]["catalog"],
            row["source"]["database"],
            row["source"]["name"],
            row["properties"]["upstream_field"],
            row["properties"]["downstream_field"],
        )
        for row in storage.field_rows
    }
    assert not result.failures
    assert edges == {
        ("hive", "shop", "orders", "code", "code"),
        ("", "shop", "orders", "id", "id"),
    }


def test_invalid_sql_has_failed_status_and_no_edges(monkeypatch):
    from semantica_dataagent import plugins, task_stage
    from semantica_dataagent.sql_tasks import SQLTaskParser

    monkeypatch.setattr(
        plugins, "configured", lambda: [("parser", SQLTaskParser(), True, {})]
    )

    class Storage:
        all_records = None
        is_incremental = False
        build_id = 1

        def __init__(self):
            self.rebuilt_task_names = set()
            self.task_rows = []
            self.edge_rows = []

        def execute(self, query, parameters):
            if "CREATE (t:SDAEntity:SDATask)" in query:
                self.task_rows = parameters["rows"]
            if (
                "CREATE (a)-[r:DEPENDS_ON]" in query
                or "CREATE (a)-[r:FIELD_DEPENDS_ON]" in query
            ):
                self.edge_rows.extend(parameters["rows"])
            return [{"deleted": 0}] if "RETURN count(*) AS deleted" in query else []

        def add_vectors(self, *args):
            pass

    records = (
        tables("hive", "internal")
        + [
            Record(
                "field",
                {
                    "catalog": catalog,
                    "database": "shop",
                    "table": "orders",
                    "name": "code",
                },
            )
            for catalog in ("hive", "internal")
        ]
        + [
            Record(
                "task",
                {"name": "invalid", "type": "hive", "sql": "INSERT INTO x SELECT FROM"},
            )
        ]
    )
    storage = Storage()
    result = task_stage.write(records, "test", storage)
    assert storage.task_rows[0]["parse_status"] == "failed"
    assert not storage.edge_rows
    assert result.failures and not result.warnings


def test_qualified_match_takes_precedence_over_dotted_two_part_name():
    records = [
        Record("table", {"catalog": "hive", "database": "shop", "name": "orders"}),
        Record("table", {"catalog": "", "database": "hive.shop", "name": "orders"}),
    ]
    resolve, warnings = _table_resolver(records)
    assert resolve("hive.shop.orders") == ("hive", "shop", "orders")
    assert not warnings


def test_deleted_table_triggers_task_stage():
    from types import SimpleNamespace

    from semantica_dataagent import knowledge, task_stage

    storage = SimpleNamespace(
        is_incremental=True, rebuilt_table_keys=set(), _deleted_table_or_field=True
    )
    assert knowledge._should_run_stage(task_stage.write, [], storage)


def test_ambiguous_orphan_field_declaration_warns():
    from semantica_dataagent import task_stage

    class Storage:
        all_records = None
        is_incremental = False
        build_id = 1

        def __init__(self):
            self.rebuilt_task_names = set()

        def execute(self, query, parameters):
            return [{"deleted": 0}] if "RETURN count(*) AS deleted" in query else []

        def add_vectors(self, *args):
            pass

    records = tables("hive", "internal") + [
        Record(
            "field",
            {"catalog": catalog, "database": "shop", "table": "orders", "name": "code"},
        )
        for catalog in ("hive", "internal")
    ]
    records.append(
        Record(
            "column_lineage",
            {
                "task_id": "orphan",
                "upstream_table": "shop.orders",
                "upstream_field": "code",
                "downstream_table": "shop.orders",
                "downstream_field": "code",
                "evidence": "declared",
                "parse_status": "success",
            },
        )
    )
    result = task_stage.write(records, "test", Storage())
    assert result.warnings == [
        "WARNING: Ambiguous lineage table shop.orders: hive.shop.orders, internal.shop.orders"
    ]


def test_custom_parser_sql_normalization_failure_does_not_abort_build():
    from semantica_dataagent.plugins import ParseResult
    from semantica_dataagent.task_stage import _parse_with_schema

    task = Record(
        "task", {"name": "custom", "type": "hive", "sql": "INSERT INTO x SELECT FROM"}
    )
    preliminary = ParseResult(["hive.shop.orders", "shop.orders"], [], "success")
    result = _parse_with_schema(
        task, preliminary, {"hive.shop.orders": ["code"], "shop.orders": ["code"]}
    )
    assert result.status == "success"
    assert result.column_status == "failed"
