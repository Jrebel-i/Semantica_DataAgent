"""Concept API contract tests. The issue_427 e2e check exercises Cypher itself."""

import json
from urllib.parse import quote

import pytest
from test_api import client  # noqa: F401 - reuse the authenticated app fixture

CONCEPTS = "/api/v1/concepts"
ORDERS = "concept:sales__orders"
LIST_ROWS = [
    {
        "ref": "concept:audit",
        "name": "Audit",
        "source": "overrides",
        "maps_to_count": 0,
        "metric_count": 0,
    },
    {
        "ref": "concept:ops__orders",
        "name": "Orders",
        "source": "ossie",
        "maps_to_count": 1,
        "metric_count": 1,
    },
    {
        "ref": ORDERS,
        "name": "Orders",
        "synonyms": ["Retail Purchases"],
        "source": "ossie",
        "maps_to_count": 3,
        "metric_count": 2,
    },
]
DETAIL = {
    "ref": ORDERS,
    "name": "Orders",
    "description": None,
    "synonyms": ["Retail Purchases"],
    "source": "ossie",
    "maps_to": [
        {
            "ref": "table:retail.ops.orders",
            "name": "retail.ops.orders",
            "description": "Source table",
            "condition": "id IS NOT NULL",
            "is_primary": True,
        },
        {
            "ref": "field:retail.dw.orders.id",
            "name": "retail.dw.orders.id",
            "description": None,
            "condition": None,
            "is_primary": False,
        },
        {
            "ref": "field:shop.orders.status",
            "name": "shop.orders.status",
            "description": None,
            "condition": None,
            "is_primary": False,
        },
    ],
    "metrics": [
        {
            "ref": "metric:count",
            "name": "Count",
            "expression": "COUNT(*)",
            "dialect": "hive",
            "grain": "order",
        },
        {
            "ref": "metric:count-valid",
            "name": "Count",
            "expression": "COUNT(id)",
            "dialect": "hive",
            "grain": None,
        },
    ],
}


DOCUMENTS = [
    {"ref": "document:metrics/active-orders.md", "name": "active-orders.md"},
    {"ref": "document:trade/orders.md", "name": "orders.md"},
]


@pytest.fixture
def api(client, monkeypatch):  # noqa: F811 - imported pytest fixture
    from semantica_dataagent import knowledge, project_context

    http, token = client
    headers = {"Authorization": f"Bearer {token}"}
    store = object()
    generation = project_context.current_project().generation

    def execute(graph, _query, params):
        assert graph is store
        if params["generation"] != generation:
            return (
                [{"total": 0}] if "ref" not in params and "limit" not in params else []
            )
        if "ref" in params:
            if params["ref"] != ORDERS:
                return []
            return [
                {
                    "concept": {
                        key: DETAIL[key]
                        for key in ("ref", "name", "source", "synonyms")
                    },
                    "mappings": [
                        {
                            "target": {
                                "ref": "table:retail.ops.orders",
                                "catalog": "retail",
                                "database": "ops",
                                "name": "orders",
                            },
                            "edge": {
                                "description": "Source table",
                                "condition": "id IS NOT NULL",
                                "is_primary": True,
                            },
                        },
                        {
                            "target": {
                                "ref": "field:retail.dw.orders.id",
                                "catalog": "retail",
                                "database": "dw",
                                "table": "orders",
                                "name": "id",
                            },
                            "edge": {},
                        },
                        {
                            "target": {
                                "ref": "field:shop.orders.status",
                                "database": "shop",
                                "table": "orders",
                                "name": "status",
                            },
                            "edge": {},
                        },
                    ][::-1],
                    "documents": DOCUMENTS[::-1],
                    "metrics": [
                        DETAIL["metrics"][0],
                        {
                            key: value
                            for key, value in DETAIL["metrics"][1].items()
                            if key != "grain"
                        },
                    ][::-1],
                }
            ]

        source, name = params["source"], params["name"]
        rows = [
            row
            for row in LIST_ROWS
            if (source is None or row["source"] == source)
            and (
                name is None
                or any(
                    name.lower() in term.lower()
                    for term in [row["name"], *row.get("synonyms", [])]
                )
            )
        ]
        if "limit" not in params:
            return [{"total": len(rows)}]
        return rows[params["offset"] : params["offset"] + params["limit"]]

    monkeypatch.setattr(knowledge, "read_graph", lambda _: store)
    monkeypatch.setattr(knowledge, "execute", execute)
    return http, headers


@pytest.mark.parametrize(
    ("params", "indexes", "total"),
    [
        ({}, [0, 1, 2], 3),
        ({"source": "overrides"}, [0], 1),
        ({"source": "ossie"}, [1, 2], 2),
        ({"name": "rDeR"}, [1, 2], 2),
        ({"name": "pURCH"}, [2], 1),
        ({"source": "overrides", "name": "orders"}, [], 0),
        ({"page": 2, "page_size": 1}, [1], 3),
        ({"page": 3, "page_size": 1, "source": "ossie"}, [], 2),
    ],
)
def test_list_concepts(api, params, indexes, total):
    http, headers = api
    response = http.get(CONCEPTS, params=params, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "items": [
            {
                "synonyms": [],
                **LIST_ROWS[index],
                "mapping_state": "mapped"
                if LIST_ROWS[index]["maps_to_count"]
                else "unmapped",
            }
            for index in indexes
        ],
        "total": total,
    }


@pytest.mark.parametrize(
    "params",
    [
        {"source": "other"},
        {"source": "discovery"},
        {"status": "bogus"},
        {"page": 0},
        {"page_size": 0},
        {"page_size": 201},
    ],
)
def test_list_rejects_invalid_parameters(api, params):
    http, headers = api
    assert http.get(CONCEPTS, params=params, headers=headers).status_code == 422


@pytest.mark.parametrize("ref", [ORDERS, quote(ORDERS, safe="")])
def test_concept_detail(api, ref):
    http, headers = api
    response = http.get(f"{CONCEPTS}/{ref}", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {
        **DETAIL,
        "documents": DOCUMENTS,
        "mapping_state": "mapped",
        "dangling_targets": [],
    }


def test_missing_concept(api):
    http, headers = api
    response = http.get(f"{CONCEPTS}/concept:missing", headers=headers)
    assert response.status_code == 404
    assert response.json() == {"detail": "Concept not found"}


def test_empty_graph(api, monkeypatch):
    from semantica_dataagent import knowledge

    def execute(_store, _query, params):
        return [] if "limit" in params else [{"total": 0}]

    monkeypatch.setattr(knowledge, "execute", execute)
    response = api[0].get(CONCEPTS, headers=api[1])
    assert response.status_code == 200, response.text
    assert response.json() == {"items": [], "total": 0}


def test_list_concepts_filters_entity_health_status(api):
    from semantica_dataagent.db import EntityHealthStatus, sessions

    http, headers = api
    with sessions().begin() as db:
        db.add(
            EntityHealthStatus(
                project_id="default",
                entity_ref=ORDERS,
                status="stale",
            )
        )
        db.add(
            EntityHealthStatus(
                project_id="default",
                entity_ref="concept:ops__orders",
                status="pending_analysis",
            )
        )

    stale = http.get(CONCEPTS, params={"status": "stale"}, headers=headers)
    assert stale.status_code == 200, stale.text
    assert stale.json() == {
        "items": [{"synonyms": [], **LIST_ROWS[2], "mapping_state": "mapped"}],
        "total": 1,
    }

    active = http.get(CONCEPTS, params={"status": "active"}, headers=headers)
    assert active.status_code == 200, active.text
    assert active.json() == {
        "items": [{"synonyms": [], **LIST_ROWS[0], "mapping_state": "unmapped"}],
        "total": 1,
    }

    pending = http.get(CONCEPTS, params={"status": "pending_analysis"}, headers=headers)
    assert pending.status_code == 200, pending.text
    assert pending.json() == {
        "items": [{"synonyms": [], **LIST_ROWS[1], "mapping_state": "mapped"}],
        "total": 1,
    }

    empty = http.get(
        CONCEPTS, params={"status": "active", "name": "missing"}, headers=headers
    )
    assert empty.status_code == 200, empty.text
    assert empty.json() == {"items": [], "total": 0}


def test_unreadable_generation_returns_empty_concept_list(
    client,  # noqa: F811 - imported pytest fixture
):
    from semantica_dataagent.db import GenerationPointer, KnowledgeGeneration, sessions

    http, token = client
    with sessions().begin() as db:
        db.add(KnowledgeGeneration(name="deleting", deleting=True))
        db.add(GenerationPointer(generation="deleting"))

    response = http.get(CONCEPTS, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, response.text
    assert response.json() == {"items": [], "total": 0}


@pytest.mark.parametrize("path", [CONCEPTS, f"{CONCEPTS}/{ORDERS}"])
def test_concepts_require_project_access(api, path):
    http, headers = api
    assert http.get(path).status_code == 401
    response = http.get(path, params={"project_id": "missing"}, headers=headers)
    assert response.status_code == 404
    assert response.json() == {"detail": "Project not found"}

    token = http.post(
        "/api/v1/tokens",
        json={"name": "Nonmember", "role": "user", "projects": []},
        headers=headers,
    )
    assert token.status_code == 201, token.text
    nonmember = http.get(
        path,
        params={"project_id": "default"},
        headers={"Authorization": f"Bearer {token.json()['token']}"},
    )
    assert nonmember.status_code == 404
    assert nonmember.json() == response.json()


def test_document_project_can_browse_concepts(api, monkeypatch):
    from semantica_dataagent import knowledge

    http, headers = api
    project = http.post(
        "/api/v1/projects",
        json={"name": "Documents", "type": "document"},
        headers=headers,
    )
    assert project.status_code == 201, project.text

    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(
        knowledge,
        "execute",
        lambda _, __, params: [] if "ref" in params else [{"total": 0}],
    )
    params = {"project_id": project.json()["id"]}
    assert http.get(CONCEPTS, params=params, headers=headers).json() == {
        "items": [],
        "total": 0,
    }
    assert (
        http.get(f"{CONCEPTS}/{ORDERS}", params=params, headers=headers).status_code
        == 404
    )


def test_archived_project_uses_shared_scope(api):
    http, headers = api
    archive = http.post("/api/v1/projects/default/archive", headers=headers)
    assert archive.status_code == 200, archive.text
    for path in (CONCEPTS, f"{CONCEPTS}/{ORDERS}"):
        response = http.get(path, params={"project": "default"}, headers=headers)
        assert response.status_code == 409, response.text
        assert response.json() == {"detail": "项目已归档"}


@pytest.mark.parametrize("stored_source", [None, "discovery"])
def test_concepts_preserve_canonical_source(api, monkeypatch, stored_source):
    from semantica_dataagent import knowledge

    http, headers = api
    concept = {"ref": ORDERS, "name": "Orders"}
    if stored_source is not None:
        concept["source"] = stored_source
    summary = {
        **concept,
        "source": stored_source,
        "maps_to_count": 0,
        "metric_count": 0,
    }

    def execute(_store, _query, params):
        if "ref" in params:
            return [
                {"concept": concept, "mappings": [], "metrics": [], "documents": []}
            ]
        return [summary] if "limit" in params else [{"total": 1}]

    monkeypatch.setattr(knowledge, "execute", execute)
    listing = http.get(CONCEPTS, headers=headers)
    assert listing.json() == {
        "total": 1,
        "items": [{**summary, "synonyms": [], "mapping_state": "unmapped"}],
    }
    detail = http.get(f"{CONCEPTS}/{ORDERS}", headers=headers)
    assert detail.json() == {
        **concept,
        "source": stored_source,
        "description": None,
        "synonyms": [],
        "maps_to": [],
        "mapping_state": "unmapped",
        "dangling_targets": [],
        "metrics": [],
        "documents": [],
    }


def test_concept_detail_uses_ref_for_unnamed_metric(api, monkeypatch):
    from semantica_dataagent import knowledge

    http, headers = api
    metric = {"ref": "metric:unnamed", "expression": "COUNT(*)", "dialect": "hive"}
    monkeypatch.setattr(
        knowledge,
        "execute",
        lambda *_: [
            {
                "concept": {"ref": ORDERS, "name": "Orders"},
                "mappings": [],
                "metrics": [metric, DETAIL["metrics"][0]],
                "documents": [],
            }
        ],
    )
    response = http.get(f"{CONCEPTS}/{ORDERS}", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["metrics"] == [
        DETAIL["metrics"][0],
        {**metric, "name": "metric:unnamed", "grain": None},
    ]


SCALAR_GRAIN = {"entity_keys": [], "time": None}
TIME_GRAIN = {
    "entity_keys": [],
    "time": {
        "field_ref": "field:shop.orders.paid_at",
        "unit": "day",
        "timezone": "UTC",
    },
}
WRAPPED_GRAIN = {"description": "order", "legacy_unstructured": True}


@pytest.mark.parametrize(
    ("stored_json", "grain"),
    [
        (json.dumps(SCALAR_GRAIN), SCALAR_GRAIN),
        (json.dumps(TIME_GRAIN), TIME_GRAIN),
        (json.dumps(WRAPPED_GRAIN), WRAPPED_GRAIN),
        ("{", "order"),
        ("{}", "order"),
        ("42", "order"),
        ("null", "order"),
    ],
)
def test_concept_detail_reads_structured_grain_from_graph(
    api, monkeypatch, stored_json, grain
):
    from semantica_dataagent import knowledge

    http, headers = api

    def execute(_store, query, _params):
        assert ".grain_json" in query
        return [
            {
                "concept": {"ref": ORDERS, "name": "Orders"},
                "mappings": [],
                "metrics": [{**DETAIL["metrics"][0], "grain_json": stored_json}],
                "documents": [],
            }
        ]

    monkeypatch.setattr(knowledge, "execute", execute)
    response = http.get(f"{CONCEPTS}/{ORDERS}", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["metrics"][0]["grain"] == grain


def test_dangling_mapping_is_visible_in_detail(api, monkeypatch):
    from semantica_dataagent import knowledge

    monkeypatch.setattr(
        knowledge,
        "execute",
        lambda *_: [
            {
                "concept": {
                    "ref": ORDERS,
                    "name": "Orders",
                    "source": "overrides",
                    "mapping_refs": ["field:missing"],
                },
                "mappings": [],
                "metrics": [],
                "documents": [],
            }
        ],
    )
    response = api[0].get(f"{CONCEPTS}/{ORDERS}", headers=api[1])
    assert response.status_code == 200
    assert response.json()["mapping_state"] == "dangling"
    assert response.json()["dangling_targets"] == ["field:missing"]


def test_list_reports_dangling_when_some_mapping_targets_are_missing(api, monkeypatch):
    from semantica_dataagent import knowledge

    def execute(_store, _query, params):
        if "limit" not in params:
            return [{"total": 1}]
        return [
            {
                **LIST_ROWS[1],
                "mapping_refs": ["field:db.t.present", "field:db.t.missing"],
                "target_refs": ["field:db.t.present"],
            }
        ]

    monkeypatch.setattr(knowledge, "execute", execute)
    response = api[0].get(CONCEPTS, headers=api[1])
    assert response.status_code == 200
    assert response.json()["items"][0]["mapping_state"] == "dangling"
