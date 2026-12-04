"""Document chunk scoping and docs-only graph expansion (#583)."""

import pytest

from semantica_dataagent import knowledge


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("document:metrics/orders.md#chunk-1", "docs"),
        ("document:metrics/orders.md#chunk-12#0123456789abcdef", "docs"),
        ("chunk:legacy", "docs"),
        ("document:metrics/orders.md", "documents"),
        ("document:metrics/%23chunk-1.md", "documents"),
        ("table:shop.orders", "tables"),
    ],
)
def test_scope_for_item_recognizes_document_chunks_without_overmatching(ref, expected):
    assert knowledge._scope_for_item({"ref": ref}) == expected


class _Vectors:
    def __init__(self, metadata=()):
        self.metadata = list(metadata)

    def search(self, **kwargs):
        return [
            [
                {"entity": {"metadata": item}}
                for item in self.metadata
                if f'"{knowledge._scope_for_item(item)}"' in kwargs["filter"]
            ]
        ]


@pytest.fixture
def search_env(monkeypatch):
    values = {
        "knowledge_generation": "g",
        "_project_type": "warehouse",
        "_project_id": "default",
        "embedding_url": "http://embedding",
        "embedding_model": "model",
        "rerank_enabled": "false",
    }
    monkeypatch.setattr(knowledge, "settings", lambda *_: values)
    monkeypatch.setattr(
        knowledge.project_context, "generation_is_readable", lambda *_: True
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(knowledge, "embed", lambda *_: [[1.0, 0.0]])
    return values


def test_docs_scope_does_not_run_graph_expansion(monkeypatch, search_env):
    queries = []
    chunk = {
        "ref": "document:metrics/orders.md#chunk-1",
        "name": "orders.md#chunk-1",
        "generation": "g",
        "category": "metrics",
        "content": "订单口径",
    }

    def execute(store, query, parameters):
        queries.append(query)
        if "db.index.fulltext.queryNodes" in query:
            return [{"source": "fulltext", "item": chunk}]
        return []

    monkeypatch.setattr(knowledge, "execute", execute)
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: _Vectors())

    hits = knowledge.search("订单口径", "docs", 5)

    assert [hit["ref"] for hit in hits] == [chunk["ref"]]
    assert len(queries) == 1
    assert "db.index.fulltext.queryNodes" in queries[0]
    assert all("MATCH (seed:SDAEntity" not in query for query in queries)


def test_has_maps_to_ignores_cross_generation_edges(monkeypatch, search_env):
    queries = []
    concept_a = {
        "ref": "concept:orders_a",
        "name": "订单甲",
        "generation": "g",
    }
    concept_b = {
        "ref": "concept:orders_b",
        "name": "订单乙",
        "generation": "g",
    }
    table = {
        "ref": "table:shop.other",
        "name": "other",
        "generation": "g",
    }
    stale_maps = [{"generation": "old"}]

    def execute(store, query, parameters):
        queries.append(query)
        if "db.index.fulltext.queryNodes" not in query:
            guarded = "[m:MAPS_TO]->(:SDAEntity {generation:$generation})" in query
            has_maps_to = any(
                not guarded or row["generation"] == parameters["generation"]
                for row in stale_maps
            )
            return [
                {"seed_ref": seed, "item": None, "has_maps_to": has_maps_to}
                for seed in parameters["seeds"]
            ]
        return [
            {
                "source": "alias",
                "item": {
                    "hits": [concept_a, concept_b],
                    "refs": [concept_a["ref"], concept_b["ref"]],
                },
            },
            {"source": "fulltext", "item": table},
        ]

    monkeypatch.setattr(knowledge, "execute", execute)
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: _Vectors([table]))

    hits = {hit["ref"]: hit for hit in knowledge.search("订单", "all", 5)}

    assert table["ref"] in hits
    assert hits[table["ref"]]["confidence"] == "medium"
    graph_query = next(query for query in queries if "MATCH (seed:SDAEntity" in query)
    assert "[m:MAPS_TO]->(:SDAEntity {generation:$generation})" in graph_query
