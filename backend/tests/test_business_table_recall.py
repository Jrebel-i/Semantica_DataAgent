"""Business terms in documents can retrieve their associated warehouse tables."""

import pytest

from semantica_dataagent import knowledge


def test_document_business_term_recalls_english_table(monkeypatch):
    document = {
        "ref": "document:metrics/sales.md#chunk-1",
        "doc_id": "document:metrics/sales.md",
        "content": "销售额：SUM(amount)，来源表 warehouse.order_metrics。",
        "scope": "docs",
    }
    table = {
        "ref": "table:warehouse.order_metrics",
        "database": "warehouse",
        "name": "order_metrics",
        "comment": "order metrics",
    }

    class Vectors:
        def search(self, **kwargs):
            return (
                [[{"entity": {"metadata": document}}]]
                if '"docs"' in kwargs["filter"]
                else [[]]
            )

    def execute(_graph, cypher, params):
        if "db.index.fulltext.queryNodes" in cypher:
            return []
        if "seeds" in params and document["ref"] in params["seeds"]:
            return [{"item": table}]
        return []

    monkeypatch.setattr(knowledge, "settings", lambda: {"knowledge_generation": "test"})
    monkeypatch.setattr(knowledge, "embed", lambda *_: [[1.0, 0.0]])
    monkeypatch.setattr(
        knowledge.project_context, "generation_is_readable", lambda *_: True
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: Vectors())
    monkeypatch.setattr(knowledge, "execute", execute)

    hits = knowledge.search("销售额", "tables", 5)
    assert table["ref"] in [hit["ref"] for hit in hits], "业务词未召回文档关联的数仓表"


def test_document_relations_include_quoted_sql_table_names():
    from semantica_dataagent.canonical import Record
    from semantica_dataagent.relationships import reconcile

    class Storage:
        build_id = 1

        def __init__(self):
            self.links = []

        def execute(self, query, params):
            if "RETURN count(*) AS deleted" in query:
                return [{"deleted": 0}]
            if "RETURN elementId(n) AS id" in query:
                return []
            if "UNWIND $rows AS row MATCH (d:SDADocument" in query:
                self.links.extend(params["rows"])
            return []

    storage = Storage()
    records = [
        Record("table", {"database": "warehouse", "name": "order_metrics"}),
        Record(
            "document",
            {
                "category": "metrics",
                "path": "sales.md",
                "content": '销售额来自 FROM `warehouse`.`order_metrics` JOIN "warehouse"."unknown"',
            },
        ),
    ]
    reconcile(storage, records, "test")
    assert [(row["database"], row["name"]) for row in storage.links] == [
        ("warehouse", "order_metrics")
    ]


@pytest.mark.parametrize("exact_match", [False, True])
def test_inventory_turnover_uses_fused_scores_below_exact_match(
    monkeypatch, exact_match
):
    inventory = {"ref": "table:shop.inventory", "name": "inventory"}
    hubs = [{"ref": f"table:shop.{name}"} for name in ("orders", "products")]
    exact = {"ref": "table:shop.turnover", "name": "库存周转"}
    document = {"ref": "document:metrics/inventory.md#chunk-1"}

    class Vectors:
        def search(self, **kwargs):
            return [[{"entity": {"metadata": item}} for item in (document, inventory)]]

    def execute(_graph, cypher, params):
        if "db.index.fulltext.queryNodes" in cypher:
            hits = [{"source": "fulltext", "item": hub} for hub in hubs]
            if exact_match:
                hits.append({"source": "exact", "item": exact})
            return hits
        return [{"seed_ref": document["ref"], "item": inventory}]

    monkeypatch.setattr(knowledge, "settings", lambda: {"knowledge_generation": "test"})
    monkeypatch.setattr(knowledge, "embed", lambda *_: [[1.0, 0.0]])
    monkeypatch.setattr(
        knowledge.project_context, "generation_is_readable", lambda *_: True
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: Vectors())
    monkeypatch.setattr(knowledge, "execute", execute)

    hits = knowledge.search("库存周转", "tables", 5)
    expected = [exact, inventory, *hubs] if exact_match else [inventory, *hubs]
    assert [hit["ref"] for hit in hits] == [item["ref"] for item in expected]
    target = next(hit for hit in hits if hit["ref"] == inventory["ref"])
    assert set(target["sources"]) == {"vector", "graph"}


def test_exact_match_is_not_displaced_by_many_fused_tables(monkeypatch):
    exact = {"ref": "table:shop.turnover", "name": "库存周转"}
    shared = [{"ref": f"table:shop.shared_{i:03d}"} for i in range(50)]
    graph_only = [{"ref": f"table:shop.graph_{i:03d}"} for i in range(200)]

    class Vectors:
        def search(self, **kwargs):
            return [[{"entity": {"metadata": item}} for item in shared]]

    def execute(_graph, cypher, params):
        if "db.index.fulltext.queryNodes" in cypher:
            return [{"source": "exact", "item": exact}]
        return [
            {"seed_ref": shared[0]["ref"], "item": item}
            for item in (*shared, *graph_only)
        ]

    monkeypatch.setattr(knowledge, "settings", lambda: {"knowledge_generation": "test"})
    monkeypatch.setattr(knowledge, "embed", lambda *_: [[1.0, 0.0]])
    monkeypatch.setattr(
        knowledge.project_context, "generation_is_readable", lambda *_: True
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: Vectors())
    monkeypatch.setattr(knowledge, "execute", execute)

    hits = knowledge.search("库存周转", "tables", 5)
    assert hits[0]["ref"] == exact["ref"]


def test_document_and_field_relations_respect_three_part_catalog():
    from semantica_dataagent.canonical import Record
    from semantica_dataagent.relationships import reconcile

    class Storage:
        build_id = 1

        def __init__(self):
            self.queries = []
            self.links = []

        def execute(self, query, params):
            self.queries.append((query, params))
            if "RETURN count(*) AS deleted" in query:
                return [{"deleted": 0}]
            if "RETURN elementId(n) AS id" in query:
                return [{"id": "f1"}] if ":SDAField" in query else []
            if "UNWIND $rows AS row MATCH (d:SDADocument" in query:
                self.links.extend(params["rows"])
            return []

    storage = Storage()
    records = [
        Record("table", {"catalog": "hive", "database": "shop", "name": "orders"}),
        Record("table", {"catalog": "internal", "database": "shop", "name": "orders"}),
        Record("table", {"database": "shop", "name": "orders"}),
        Record("table", {"database": "warehouse", "name": "t0"}),
        Record(
            "document",
            {
                "category": "metrics",
                "path": "nested/hive.shop.orders.md",
                "content": (
                    "来自 `hive`.`shop`.`orders` 与 shop.orders，"
                    "以及字段 warehouse.t0.special_id。"
                ),
            },
        ),
    ]
    reconcile(storage, records, "test")

    assert {
        (row.get("catalog", ""), row["database"], row["name"]) for row in storage.links
    } == {
        ("hive", "shop", "orders"),
        ("", "shop", "orders"),
    }
    has_field_queries = [
        q for q, _ in storage.queries if "MERGE (t)-[:HAS_FIELD]->(n)" in q
    ]
    assert has_field_queries and all(
        "coalesce(t.catalog, '')" in q and "coalesce(n.catalog, '')" in q
        for q in has_field_queries
    )
    has_doc_queries = [
        q for q, _ in storage.queries if "MERGE (t)-[:HAS_DOCUMENT]->(d)" in q
    ]
    assert has_doc_queries and all(
        "coalesce(t.catalog, '')" in q for q in has_doc_queries
    )
