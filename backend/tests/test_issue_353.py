"""Reserved Lucene words stay literal in both lookup entry points."""

import pytest

from semantica_dataagent import dimension_api, knowledge


@pytest.mark.parametrize(
    ("keyword", "escaped"),
    [
        ("AND", r"\AND"),
        ("OR", r"\OR"),
        ("NOT", r"\NOT"),
        ("库存 AND OR NOT", r"库存 \AND \OR \NOT"),
        ("a:b", r"a\:b"),
    ],
)
def test_lookup_dim_values_escapes_reserved_words(monkeypatch, keyword, escaped):
    from types import SimpleNamespace

    queries = []

    def execute(_store, query, params):
        if "RETURN DISTINCT" in query:
            return [{"catalog": "", "database": "shop", "table": "orders"}]
        if "queryNodes" in query:
            queries.append(params["query"])
        return []

    monkeypatch.setattr(dimension_api.knowledge, "settings", dict)
    monkeypatch.setattr(
        dimension_api.project_context,
        "from_values",
        lambda _: SimpleNamespace(generation="g"),
    )
    monkeypatch.setattr(dimension_api.knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(dimension_api.knowledge, "execute", execute)

    dimension_api.lookup_dim_values("shop.orders", keyword)

    assert queries == [escaped]


@pytest.mark.parametrize(
    ("query", "escaped"),
    [
        ("AND", r"\AND"),
        ("OR", r"\OR"),
        ("NOT", r"\NOT"),
        ("库存 AND OR NOT", r"库存 \AND \OR \NOT"),
        ("a:b", r"a\:b"),
    ],
)
def test_search_escapes_reserved_words(monkeypatch, query, escaped):
    terms = []

    class Vectors:
        def search(self, **kwargs):
            return [[]]

    def execute(_graph, cypher, params):
        if "db.index.fulltext.queryNodes" in cypher:
            terms.append(params["term"])
        return []

    monkeypatch.setattr(knowledge, "settings", lambda: {"knowledge_generation": "test"})
    monkeypatch.setattr(knowledge, "embed", lambda *_: [[1.0, 0.0]])
    monkeypatch.setattr(
        knowledge.project_context, "generation_is_readable", lambda *_: True
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: Vectors())
    monkeypatch.setattr(knowledge, "execute", execute)

    knowledge.search(query, "tables", 5)

    assert terms == [escaped]
