"""Concept retrieval through the search entry point and its storage adapters."""

import math

import pytest
from semantica_dataagent import knowledge, table_api

SALES = {"ref": "concept:sales__orders", "name": "销售订单", "synonyms": ["订单"]}
OPS = {"ref": "concept:ops__orders", "name": "运营订单", "synonyms": ["订单"]}
TABLE = {"ref": "table:retail.dw.orders", "name": "orders"}


def _one(hits):
    assert len(hits) == 1, hits
    return hits[0]


class Stores:
    def __init__(self):
        self.metric_alias = []
        self.concepts = []
        self.fulltext = []
        self.vectors = []
        self.exact = []
        self.neighbors = []
        self.queries = []

    def execute_query(self, query, params):
        self.queries.append((query, params))
        if "RELATES_TO" in query:
            return {"success": True, "records": []}
        if "db.index.fulltext.queryNodes" not in query:
            return {"success": True, "records": self.neighbors}

        scopes = params["scopes"]
        rows = [
            {"source": "exact", "item": item}
            for item in self.exact
            if self.in_scope(item, scopes)
        ]
        if "RETURN 'alias' AS source" in query and "concepts" in scopes:
            term = params["alias_term"]
            generation = params["generation"]
            uses_contains = "CONTAINS" in query

            def matches_alias(item):
                if item.get("generation", "g") != generation:
                    return False
                values = {
                    value.strip().lower() for value in [item["name"], *item["synonyms"]]
                }
                return bool(term) and any(
                    term in value if uses_contains else term == value
                    for value in values
                )

            matches = sorted(
                (item for item in self.concepts if matches_alias(item)),
                key=lambda item: item["ref"],
            )
            rows.append(
                {
                    "source": "alias",
                    "item": {
                        "hits": matches[: params["limit"]],
                        "refs": [x["ref"] for x in matches],
                    },
                }
            )
        if "'metric_alias' AS source" in query and "metrics" in scopes:
            rows.extend(
                {"source": "metric_alias", "item": item} for item in self.metric_alias
            )
        fulltext = query.split("YIELD node, score", 1)[1]
        rows.extend(
            {"source": "fulltext", "item": item}
            for item in self.fulltext
            if self.in_scope(item, scopes)
            and (
                not item["ref"].startswith("concept:") or "node:SDAConcept" in fulltext
            )
        )
        return {"success": True, "records": rows}

    @staticmethod
    def in_scope(item, scopes):
        return item["ref"].split(":")[0] + "s" in scopes

    def search(self, **kwargs):
        self.vector_filter = kwargs["filter"]
        return [
            [
                {"entity": {"metadata": item}}
                for item in self.vectors
                if f'"{item["ref"].split(":")[0]}s"' in kwargs["filter"]
            ]
        ]


@pytest.fixture
def stores(monkeypatch, register_readable_generation):
    register_readable_generation("g")
    stores = Stores()
    original_settings = knowledge._project_settings
    monkeypatch.setattr(
        knowledge,
        "_project_settings",
        lambda project_id=None: {
            **original_settings(project_id),
            # These cases exercise the six-scope hybrid recall surface.
            "knowledge_retrieval_mode": "hybrid",
        },
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: stores)
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: stores)
    monkeypatch.setattr(knowledge, "embedding_embed", lambda *_: [[1.0, 0.0]])
    return stores


@pytest.mark.parametrize("scope", ["all", "fields", "concepts"])
def test_scope_recalls_concept_from_both_stores(stores, scope):
    stores.fulltext = [SALES, TABLE]
    stores.vectors = [SALES, TABLE]
    hits = table_api.search_knowledge("成交", scope)
    assert [(h["ref"], h["sources"]) for h in hits if h["type"] == "concept"] == [
        (SALES["ref"], ["fulltext", "vector"])
    ]
    assert (TABLE["ref"] in {h["ref"] for h in hits}) == (scope == "all")


@pytest.mark.parametrize("query", ["  销售订单  ", "  oRdErS  "])
def test_normalized_name_or_whole_synonym_is_alias(stores, query):
    stores.concepts = [{**SALES, "synonyms": [" Orders ", "订单明细"]}]
    assert table_api.search_knowledge("明细", "all") == []
    hits = table_api.search_knowledge(query, "all")
    assert [(h["ref"], h["sources"], h["confidence"]) for h in hits] == [
        (SALES["ref"], ["alias"], "medium")
    ]
    assert table_api.SearchHit.model_validate(hits[0]).sources == ["alias"]


def test_alias_query_uses_normalized_term_and_generation(stores):
    current = {**SALES, "ref": "concept:current__orders", "synonyms": [" Orders "]}
    stale = {**current, "ref": "concept:stale__orders", "generation": "old"}
    stores.concepts = [current, stale]
    hits = knowledge.search("  oRdErS  ", "all", 5)
    assert [(hit["ref"], hit["sources"], hit["confidence"]) for hit in hits] == [
        (current["ref"], ["alias"], "medium")
    ]
    alias_query, alias_params = next(
        (query, params)
        for query, params in stores.queries
        if "RETURN 'alias' AS source" in query
    )
    assert alias_params["alias_term"] == "orders"
    assert alias_params["generation"] == "g"
    assert "MATCH (n:SDAConcept {generation:$generation})" in alias_query
    assert "toLower(trim(n.name)) = $alias_term" in alias_query
    assert "CONTAINS" not in alias_query


def test_unrecognized_internal_scope_is_rejected(stores):
    with pytest.raises(ValueError, match="scope"):
        table_api.search_knowledge("订单", "concept")


def test_tables_scope_does_not_return_concepts(stores):
    stores.concepts = [SALES]
    stores.fulltext = [SALES, TABLE]
    stores.vectors = [SALES, TABLE]
    hits = knowledge.search("订单", "tables", 5)
    assert [hit["ref"] for hit in hits] == [TABLE["ref"]]


def test_blank_query_does_not_match_blank_alias(stores):
    stores.concepts = [{"ref": "concept:blank", "name": "   ", "synonyms": []}]
    assert knowledge.search("   ", "all", 5) == []


@pytest.mark.parametrize("vector", [False, True])
def test_alias_and_fulltext_are_one_confidence_channel(stores, vector):
    stores.concepts = stores.fulltext = [SALES]
    stores.vectors = [SALES] if vector else []
    hit = _one(knowledge.search("订单", "all", 1))
    assert set(hit["sources"]) == (
        {"alias", "fulltext", "vector"} if vector else {"alias", "fulltext"}
    )
    assert hit["confidence"] == ("high" if vector else "medium")


def test_shared_alias_is_capped_before_top_k(stores):
    stores.concepts = [SALES, OPS]
    stores.fulltext = stores.vectors = [SALES]
    hit = _one(knowledge.search("订单", "all", 1))
    assert hit["ref"] == SALES["ref"]
    assert set(hit["sources"]) == {"alias", "fulltext", "vector"}
    assert hit["confidence"] == "medium"


def test_fulltext_and_vector_hit_omitted_from_alias_candidates_is_capped(stores):
    stores.concepts = [
        {**SALES, "ref": f"concept:orders_{suffix}"} for suffix in "abcd"
    ]
    omitted = stores.concepts[-1]
    stores.fulltext = stores.vectors = [omitted]
    hits = knowledge.search("订单", "all", 1)
    assert [(h["ref"], h["sources"], h["confidence"]) for h in hits] == [
        (omitted["ref"], ["fulltext", "vector"], "medium")
    ]


def test_shared_alias_ceiling_does_not_raise_vector_only_confidence(stores):
    stores.concepts = [{**SALES, "ref": f"concept:orders_{i:03d}"} for i in range(301)]
    omitted = stores.concepts[-1]
    stores.vectors = [omitted]
    hits = knowledge.search("订单", "all", 100)
    assert [
        (h["sources"], h["confidence"]) for h in hits if h["ref"] == omitted["ref"]
    ] == [(["vector"], "low")]


def test_table_sharing_ambiguous_alias_caps_dual_hit(stores):
    stores.concepts = [SALES, OPS]
    stores.fulltext = stores.vectors = [TABLE]
    hit = _one(knowledge.search("订单", "all", 1))
    assert (hit["ref"], hit["sources"], hit["confidence"]) == (
        TABLE["ref"],
        ["fulltext", "vector"],
        "medium",
    )


def test_omitted_table_is_still_capped_by_shared_alias(stores):
    stores.concepts = [
        {**SALES, "ref": f"concept:orders_{suffix}"} for suffix in "abcd"
    ]
    stores.fulltext = stores.vectors = [TABLE]
    hit = _one(knowledge.search("订单", "all", 1))
    assert (hit["ref"], set(hit["sources"]), hit["confidence"]) == (
        TABLE["ref"],
        {"fulltext", "vector"},
        "medium",
    )


def test_shared_alias_does_not_cap_exact_table(stores):
    exact = {"ref": TABLE["ref"], "name": "订单"}
    stores.concepts = [SALES, OPS]
    stores.exact = [exact]
    stores.fulltext = stores.vectors = [exact]
    hit = _one(knowledge.search("订单", "all", 1))
    assert (hit["ref"], set(hit["sources"]), hit["confidence"]) == (
        TABLE["ref"],
        {"exact", "fulltext", "vector"},
        "high",
    )


def test_alias_ranking_beats_a_fulltext_only_match(stores):
    stores.concepts = [SALES]
    stores.fulltext = [TABLE]
    hits = knowledge.search("订单", "all", 5)
    assert [h["ref"] for h in hits] == [SALES["ref"], TABLE["ref"]]


def test_alias_does_not_outrank_a_dual_channel_match(stores):
    stores.concepts = [SALES]
    stores.fulltext = stores.vectors = [TABLE]
    hits = knowledge.search("订单", "all", 5)
    assert [h["ref"] for h in hits] == [TABLE["ref"], SALES["ref"]]
    assert [h["confidence"] for h in hits] == ["high", "medium"]


def test_alias_weight_is_measured_between_fulltext_and_exact():
    assert knowledge.RANKING_VERSION == "6"
    weight = knowledge.SOURCE_WEIGHTS["alias"]
    assert 1.0 < weight <= 1.5
    alias_only = weight / (knowledge.RRF_K + 1)
    fulltext_only = knowledge.SOURCE_WEIGHTS["fulltext"] / (knowledge.RRF_K + 1)
    exact_only = knowledge.SOURCE_WEIGHTS["exact"] / (knowledge.RRF_K + 1)
    alias_plus_fulltext = alias_only + fulltext_only
    fulltext_plus_vector = (
        knowledge.SOURCE_WEIGHTS["fulltext"] + knowledge.SOURCE_WEIGHTS["vector"]
    ) / (knowledge.RRF_K + 1)
    assert fulltext_only < alias_only < exact_only
    assert fulltext_plus_vector < alias_plus_fulltext


def test_legacy_ranks_scores_sources_and_confidence_match_baseline(stores):
    exact = {"ref": "table:shop.orders", "name": "orders"}
    semantic = {"ref": "field:shop.orders.amount", "name": "amount"}
    stores.exact = [exact]
    stores.fulltext = [TABLE]
    stores.vectors = [TABLE, semantic]
    hits = knowledge.search("订单", "all", 5)
    assert [(h["ref"], h["sources"], h["confidence"]) for h in hits] == [
        ("table:retail.dw.orders", ["fulltext", "vector"], "high"),
        ("table:shop.orders", ["exact"], "high"),
        ("field:shop.orders.amount", ["vector"], "low"),
    ]
    assert math.isclose(hits[0]["score"], 2 / 61)
    assert math.isclose(hits[1]["score"], 2 / 61)
    assert math.isclose(hits[2]["score"], 1 / 62)


def test_search_with_alias_and_graph_seeds_uses_at_most_five_round_trips(stores):
    stores.concepts = [SALES, OPS]
    stores.fulltext = [SALES]
    stores.vectors = [SALES]
    stores.neighbors = [{"seed_ref": SALES["ref"], "item": TABLE}]
    before = knowledge.round_trip_counts()
    hits = knowledge.search("订单", "all", 5)
    after = knowledge.round_trip_counts()
    assert hits
    assert sum(after[kind] - count for kind, count in before.items()) <= 5


@pytest.mark.parametrize("scope", ["tables", "fields", "docs", "tasks", "concepts"])
def test_every_scope_respects_the_round_trip_budget(stores, scope):
    stores.concepts = [SALES, OPS]
    stores.fulltext = [SALES, TABLE]
    stores.vectors = [SALES, TABLE]
    stores.neighbors = [{"seed_ref": SALES["ref"], "item": TABLE}]
    before = knowledge.round_trip_counts()
    knowledge.search("订单", scope, 5)
    after = knowledge.round_trip_counts()
    assert sum(after[kind] - count for kind, count in before.items()) <= 5


def test_metric_search_uses_all_candidate_pools_with_generation_filter(stores):
    metric = {
        "ref": "metric:booking-count",
        "grain_json": '{"entity_keys":[],"time":null}',
    }
    stores.exact = [metric]
    stores.fulltext = [metric]
    stores.vectors = [metric]
    stores.neighbors = [{"item": metric, "seed_ref": metric["ref"]}]
    stores.metric_alias = [metric]

    hit = _one(table_api.search_knowledge("metric:booking-count", "metrics"))
    assert hit["type"] == "metric"
    assert hit["ref"] == metric["ref"]
    assert hit["sources"] == ["exact", "alias", "fulltext", "vector", "graph"]
    assert hit["grain"] == {"entity_keys": [], "time": None}

    lexical, graph = (query for query, _ in stores.queries)
    fulltext = lexical.split("YIELD node, score", 1)[1]
    assert fulltext.index("node.generation = $generation") < fulltext.index("LIMIT")
    assert fulltext.index("$category IN") < fulltext.index("LIMIT")
    assert "node:SDAMetricDefinition" in fulltext
    assert "HAS_METRIC" in graph and "DEPENDS_ON" in graph
    assert 'metadata["generation"] == "g"' in stores.vector_filter


def test_metric_scope_rejects_category(stores):
    with pytest.raises(ValueError, match="category requires"):
        knowledge.search("booking", "metrics", 5, category="rules")
    assert stores.queries == []


def test_metric_alias_does_not_masquerade_as_exact_in_all_scope(stores):
    metric = {"ref": "metric:orders", "name": "orders"}
    stores.exact = [TABLE]
    stores.metric_alias = [metric]

    hits = table_api.search_knowledge("orders", "all")
    assert [hit["ref"] for hit in hits] == [TABLE["ref"], metric["ref"]]
    by_ref = {hit["ref"]: hit for hit in hits}
    assert by_ref[TABLE["ref"]]["sources"] == ["exact"]
    assert by_ref[metric["ref"]]["sources"] == ["alias"]


def test_exact_branch_orders_before_limit(stores):
    knowledge.search("orders", "all", 5)
    lexical = stores.queries[0][0]
    exact_branch = lexical.split("UNION ALL", 1)[0]
    assert exact_branch.index("ORDER BY n.ref") < exact_branch.index("LIMIT")


def test_category_all_filters_metric_vectors_by_evidence(stores):
    knowledge.search("booking", "all", 5, category="规则")
    assert 'metadata["scope"] == "metrics"' in stores.vector_filter
    assert (
        'json_contains(metadata["evidence_categories"], "规则")' in stores.vector_filter
    )
