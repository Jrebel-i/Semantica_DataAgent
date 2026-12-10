"""API contract for the ontology graph."""

from __future__ import annotations

from collections import defaultdict

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

CURRENT = "g_current"
OLD = "g_old"
LABELS = {
    "table": ["SDAEntity", "SDATable"],
    "field": ["SDAEntity", "SDAField"],
    "concept": ["SDAEntity", "SDAConcept"],
    "metric": ["SDAEntity", "SDAMetricDefinition"],
}


class FakeGraph:
    """Small graph store that applies the same generation filter as Neo4j."""

    def __init__(self, nodes, relationships=(), lineage=()):
        self.nodes = list(nodes)
        self.relationships = list(relationships)
        self.lineage = list(lineage)
        self.documents = {}
        self.queries = []

    @staticmethod
    def _kind(node):
        labels = set(node["labels"])
        for kind in ("table", "field", "concept", "metric"):
            if LABELS[kind][-1] in labels:
                return kind
        return None

    def execute_query(self, query, parameters):
        assert parameters["generation"] == CURRENT
        self.queries.append(query)
        if "RETURN count(DISTINCT d) AS count" in query:
            return {
                "success": True,
                "records": [
                    {
                        "count": len(
                            {d["ref"] for docs in self.documents.values() for d in docs}
                        )
                    }
                ],
            }
        if "RETURN ref AS source, count, documents" in query:
            return {
                "success": True,
                "records": [
                    {
                        "source": ref,
                        "count": len(self.documents[ref]),
                        "documents": self.documents[ref][: parameters["per_concept"]],
                    }
                    for ref in sorted(parameters["concepts"])
                    if ref in self.documents
                ],
            }
        nodes = [
            node
            for node in self.nodes
            if node["props"]["generation"] == parameters["generation"]
        ]
        if "count(*) AS count" in query:
            counts = defaultdict(int)
            for node in nodes:
                kind = self._kind(node)
                if kind is not None:
                    counts[kind] += 1
            return {
                "success": True,
                "records": [
                    {"labels": LABELS[kind], "count": counts[kind]}
                    for kind in ("table", "field", "concept", "metric")
                    if counts[kind]
                ],
            }
        if "UNWIND $tables AS table" in query:
            tables = {
                (row["catalog"], row["database"], row["table"])
                for row in parameters["tables"]
            }
            return {
                "success": True,
                "records": [
                    {"node": node["props"]}
                    for node in nodes
                    if self._kind(node) == "field"
                    and (
                        node["props"].get("catalog") or "",
                        node["props"]["database"],
                        node["props"]["table"],
                    )
                    in tables
                ],
            }
        if "SDALineageTable" in query:
            return {
                "success": True,
                "records": [
                    {
                        "source_name": row["source_name"],
                        "target_name": row["target_name"],
                        "properties": row["properties"],
                    }
                    for row in self.lineage
                    if row["generation"] == parameters["generation"]
                ],
            }
        if "RETURN labels(n) AS labels, properties(n) AS node, degree" in query:
            by_ref = {node["props"]["ref"]: node for node in nodes}
            degrees = defaultdict(int)
            for row in self.relationships:
                if row["type"] not in {
                    "MAPS_TO",
                    "HAS_METRIC",
                    "DEPENDS_ON",
                    "RELATES_TO",
                }:
                    continue
                if row["source"] in by_ref and row["target"] in by_ref:
                    degrees[row["source"]] += 1
                    if row["target"] != row["source"]:
                        degrees[row["target"]] += 1
            node_labels = set(parameters["node_labels"])
            overview = [
                node
                for node in nodes
                if self._kind(node) in {"table", "concept", "metric"}
                and node_labels.intersection(node["labels"])
            ]
            if "WHERE EXISTS {" in query:
                mapped_targets = {
                    row["target"]
                    for row in self.relationships
                    if row["type"] == "MAPS_TO"
                    and row["source"] in by_ref
                    and self._kind(by_ref[row["source"]]) == "concept"
                }
                mapped_tables = mapped_targets | {
                    row["source"]
                    for row in self.relationships
                    if row["type"] == "HAS_FIELD" and row["target"] in mapped_targets
                }
                overview = [
                    node
                    for node in overview
                    if self._kind(node) != "table"
                    or node["props"]["ref"] in mapped_tables
                ]
            if "WHERE target:SDATable OR target:SDAField" in query:
                mapped_concepts = {
                    row["source"]
                    for row in self.relationships
                    if row["type"] == "MAPS_TO"
                    and row["target"] in by_ref
                    and self._kind(by_ref[row["target"]]) in {"table", "field"}
                }
                overview = [
                    node
                    for node in overview
                    if self._kind(node) != "concept"
                    or node["props"]["ref"] in mapped_concepts
                ]
            if "ORDER BY degree DESC, n.ref ASC" in query:
                overview.sort(
                    key=lambda node: (
                        -degrees[node["props"]["ref"]],
                        node["props"]["ref"],
                    )
                )
            else:
                overview.sort(key=lambda node: node["props"]["ref"])
            return {
                "success": True,
                "records": [
                    {
                        "labels": node["labels"],
                        "node": node["props"],
                        "degree": degrees[node["props"]["ref"]],
                    }
                    for node in overview[: parameters["limit"]]
                ],
            }
        if "WHERE n.ref IN $refs RETURN properties(n) AS node" in query:
            return {
                "success": True,
                "records": [
                    {"node": node["props"]}
                    for node in nodes
                    if self._kind(node) == "table"
                    and node["props"]["ref"] in parameters["refs"]
                ],
            }
        if (
            "MATCH (n:SDATable {generation:$generation})" in query
            and "RETURN properties(n) AS node" in query
        ):
            return {
                "success": True,
                "records": [
                    {"node": node["props"]}
                    for node in nodes
                    if self._kind(node) == "table"
                ],
            }
        if "RETURN labels(n) AS labels, properties(n) AS node" in query:
            return {
                "success": True,
                "records": [
                    {"labels": node["labels"], "node": node["props"]}
                    for node in nodes
                    if self._kind(node) in {"table", "concept", "metric"}
                ],
            }
        if "type(r) AS type" in query:
            by_ref = {node["props"]["ref"]: node for node in nodes}
            return {
                "success": True,
                "records": [
                    {
                        "source": row["source"],
                        "target": row["target"],
                        "type": row["type"],
                        "target_labels": by_ref[row["target"]]["labels"],
                        "properties": row.get("properties") or {},
                    }
                    for row in self.relationships
                    if row["source"] in by_ref and row["target"] in by_ref
                ],
            }
        raise AssertionError(f"unhandled query: {query}")


def _node(ref, kind, name, *, generation=CURRENT, database="shop", **props):
    node = {"generation": generation, "ref": ref, "name": name, **props}
    if kind in {"table", "field"}:
        node["database"] = database
    if kind == "field":
        node["table"] = ref.removeprefix(f"field:{database}.").rsplit(".", 1)[0]
    return {"labels": LABELS[kind], "props": node}


def _relationship(source, target, kind, **properties):
    return {
        "source": source,
        "target": target,
        "type": kind,
        "properties": properties,
    }


def _view(ref, kind, name, layer=None):
    return {
        "ref": ref,
        "kind": kind,
        "name": name,
        "layer": layer or ("L0a" if kind in {"table", "field"} else "L1"),
        "status": "active",
    }


def _default_graph():
    nodes = [
        _node("table:shop.orders", "table", "orders"),
        _node("table:shop.customers", "table", "customers"),
        _node("table:shop.products", "table", "products"),
        _node("field:shop.orders.id", "field", "id"),
        _node("field:shop.orders.customer_id", "field", "customer_id"),
        _node("field:shop.customers.id", "field", "id"),
        _node("field:shop.customers.name", "field", "name"),
        _node("field:shop.products.id", "field", "id"),
        _node("field:shop.products.name", "field", "name"),
        _node("concept:sales", "concept", "销售", layer="L1"),
        _node("concept:customer_name", "concept", "客户名", layer="L1"),
        _node("metric:gmv", "metric", "GMV", layer="L1"),
    ]
    relationships = [
        _relationship("concept:sales", "table:shop.orders", "MAPS_TO"),
        _relationship("concept:customer_name", "field:shop.customers.name", "MAPS_TO"),
        _relationship("concept:sales", "metric:gmv", "HAS_METRIC"),
        _relationship(
            "metric:gmv", "field:shop.orders.id", "DEPENDS_ON", role="measure"
        ),
        _relationship(
            "table:shop.orders",
            "table:shop.customers",
            "RELATES_TO",
            ref="relationship:orders_customers",
            cardinality="many_to_one",
            from_columns=["customer_id"],
            to_columns=["id"],
        ),
    ]
    return FakeGraph(nodes, relationships)


def _install_graph(monkeypatch, graph):
    from semantica_dataagent import knowledge

    monkeypatch.setattr(
        knowledge,
        "settings",
        lambda project_id=None: {
            "_project_id": project_id or "default",
            "knowledge_generation": CURRENT,
        },
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _values: graph)
    return graph


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    token = initialize()
    with TestClient(app) as test_client:
        yield test_client, {"Authorization": f"Bearer {token}"}


@pytest.fixture
def graph_client(client, monkeypatch):
    c, headers = client
    graph = _install_graph(monkeypatch, _default_graph())
    return c, headers, graph


def _default_nodes():
    return [
        _view("concept:sales", "concept", "销售"),
        _view("metric:gmv", "metric", "GMV"),
        _view("table:shop.orders", "table", "orders"),
        _view("concept:customer_name", "concept", "客户名"),
        _view("table:shop.customers", "table", "customers"),
        _view("table:shop.products", "table", "products"),
    ]


def _maps_edge():
    return {
        "kind": "maps_to",
        "source": "concept:sales",
        "target": "table:shop.orders",
        "ref": "edge:maps_to:concept%3Asales:table%3Ashop.orders",
    }


def _metric_edge():
    return {
        "kind": "depends_on",
        "source": "concept:sales",
        "target": "metric:gmv",
        "ref": "edge:depends_on:concept%3Asales:metric%3Agmv",
    }


def _join_edge():
    return {
        "ref": "relationship:orders_customers",
        "cardinality": "many_to_one",
        "from_columns": ["customer_id"],
        "to_columns": ["id"],
        "kind": "join",
        "source": "table:shop.orders",
        "target": "table:shop.customers",
    }


def _default_response():
    return {
        "generation": CURRENT,
        "nodes": _default_nodes(),
        "edges": [_maps_edge(), _metric_edge(), _join_edge()],
        "truncated": True,
        "total_nodes": 12,
        "hidden_edges": 2,
        "focus_found": True,
    }


def test_empty_generation_returns_empty_graph(client):
    c, headers = client
    response = c.get("/api/v1/ontology-graph", headers=headers)
    assert response.status_code == 200
    assert response.json() == {
        "generation": "default",
        "nodes": [],
        "edges": [],
        "truncated": False,
        "total_nodes": 0,
        "hidden_edges": 0,
        "focus_found": True,
    }


@pytest.mark.parametrize(
    "params",
    [{"depth": 0}, {"depth": 4}, {"limit": 0}, {"limit": 501}, {"kinds": "unknown"}],
)
def test_rejects_invalid_parameters(client, params):
    c, headers = client
    assert (
        c.get("/api/v1/ontology-graph", params=params, headers=headers).status_code
        == 422
    )


def test_openapi_declares_typed_graph_response(client):
    from semantica_dataagent.app import app

    document = app.openapi()
    operation = document["paths"]["/api/v1/ontology-graph"]["get"]
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/OntologyGraphView"
    }
    schemas = document["components"]["schemas"]
    assert set(schemas["GraphNode"]["properties"]) == {
        "ref",
        "kind",
        "name",
        "layer",
        "status",
    }
    assert {"kind", "source", "target"} <= set(schemas["GraphEdge"]["properties"])
    assert set(schemas["OntologyGraphView"]["properties"]) == {
        "generation",
        "nodes",
        "edges",
        "truncated",
        "total_nodes",
        "hidden_edges",
        "focus_found",
    }


def test_graph_nodes_edges_and_hidden_edges(graph_client):
    c, headers, graph = graph_client
    response = c.get(
        "/api/v1/ontology-graph", params={"include_tables": True}, headers=headers
    )
    assert response.status_code == 200, response.text
    assert response.json() == _default_response()
    assert len(graph.queries) == 4


def test_expand_returns_fields_and_related_edges(graph_client):
    c, headers, _ = graph_client
    response = c.get(
        "/api/v1/ontology-graph",
        params={"include_tables": True, "expand": "table:shop.orders"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "generation": CURRENT,
        "nodes": [
            _view("concept:sales", "concept", "销售"),
            _view("metric:gmv", "metric", "GMV"),
            _view("table:shop.orders", "table", "orders"),
            _view("concept:customer_name", "concept", "客户名"),
            _view("table:shop.customers", "table", "customers"),
            _view("table:shop.products", "table", "products"),
            _view("field:shop.orders.customer_id", "field", "customer_id"),
            _view("field:shop.orders.id", "field", "id"),
        ],
        "edges": [
            {
                "kind": "has_field",
                "source": "table:shop.orders",
                "target": "field:shop.orders.customer_id",
                "ref": (
                    "edge:has_field:table%3Ashop.orders:field%3Ashop.orders.customer_id"
                ),
            },
            {
                "kind": "has_field",
                "source": "table:shop.orders",
                "target": "field:shop.orders.id",
                "ref": "edge:has_field:table%3Ashop.orders:field%3Ashop.orders.id",
            },
            _maps_edge(),
            _metric_edge(),
            {
                "role": "measure",
                "kind": "depends_on",
                "source": "metric:gmv",
                "target": "field:shop.orders.id",
                "ref": ("edge:depends_on:metric%3Agmv:field%3Ashop.orders.id"),
            },
            _join_edge(),
        ],
        "truncated": True,
        "total_nodes": 12,
        "hidden_edges": 1,
        "focus_found": True,
    }


def test_unknown_expand_table_is_ignored(graph_client):
    c, headers, _ = graph_client
    response = c.get(
        "/api/v1/ontology-graph",
        params={"include_tables": True, "expand": "table:missing.table"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json() == _default_response()


def test_expanding_field_target_restores_maps_to_edge(graph_client):
    c, headers, _ = graph_client
    response = c.get(
        "/api/v1/ontology-graph",
        params={"include_tables": True, "expand": "table:shop.customers"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "generation": CURRENT,
        "nodes": [
            _view("concept:sales", "concept", "销售"),
            _view("metric:gmv", "metric", "GMV"),
            _view("table:shop.orders", "table", "orders"),
            _view("concept:customer_name", "concept", "客户名"),
            _view("table:shop.customers", "table", "customers"),
            _view("table:shop.products", "table", "products"),
            _view("field:shop.customers.id", "field", "id"),
            _view("field:shop.customers.name", "field", "name"),
        ],
        "edges": [
            {
                "kind": "has_field",
                "source": "table:shop.customers",
                "target": "field:shop.customers.id",
                "ref": (
                    "edge:has_field:table%3Ashop.customers:field%3Ashop.customers.id"
                ),
            },
            {
                "kind": "has_field",
                "source": "table:shop.customers",
                "target": "field:shop.customers.name",
                "ref": (
                    "edge:has_field:table%3Ashop.customers:field%3Ashop.customers.name"
                ),
            },
            {
                "kind": "maps_to",
                "source": "concept:customer_name",
                "target": "field:shop.customers.name",
                "ref": (
                    "edge:maps_to:concept%3Acustomer_name:field%3Ashop.customers.name"
                ),
            },
            _maps_edge(),
            _metric_edge(),
            _join_edge(),
        ],
        "truncated": True,
        "total_nodes": 12,
        "hidden_edges": 1,
        "focus_found": True,
    }


def test_unknown_focus_returns_empty_graph_but_full_total(graph_client):
    c, headers, _ = graph_client
    response = c.get(
        "/api/v1/ontology-graph",
        params={"focus": "table:missing.table", "depth": 3},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "generation": CURRENT,
        "nodes": [],
        "edges": [],
        "truncated": False,
        "total_nodes": 12,
        "hidden_edges": 0,
        "focus_found": False,
    }


def test_known_focus_and_depth_return_exact_neighborhood(graph_client):
    c, headers, _ = graph_client
    response = c.get(
        "/api/v1/ontology-graph",
        params={"include_tables": True, "focus": "table:shop.orders", "depth": 2},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "generation": CURRENT,
        "nodes": [
            _view("table:shop.orders", "table", "orders"),
            _view("table:shop.customers", "table", "customers"),
            _view("concept:sales", "concept", "销售"),
            _view("metric:gmv", "metric", "GMV"),
        ],
        "edges": [_maps_edge(), _metric_edge(), _join_edge()],
        "truncated": True,
        "total_nodes": 12,
        "hidden_edges": 1,
        "focus_found": True,
    }


def test_depth_is_ignored_without_focus(graph_client):
    c, headers, _ = graph_client
    response = c.get(
        "/api/v1/ontology-graph",
        params={"include_tables": True, "depth": 3},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json() == _default_response()


def test_kinds_filters_nodes_and_hides_cross_kind_edges(graph_client):
    c, headers, _ = graph_client
    response = c.get(
        "/api/v1/ontology-graph",
        params={"include_tables": True, "kinds": "table"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "generation": CURRENT,
        "nodes": [
            _view("table:shop.orders", "table", "orders"),
            _view("table:shop.customers", "table", "customers"),
            _view("table:shop.products", "table", "products"),
        ],
        "edges": [_join_edge()],
        "truncated": True,
        "total_nodes": 12,
        "hidden_edges": 1,
        "focus_found": True,
    }


def test_other_generation_nodes_and_edges_are_not_returned(graph_client):
    c, headers, graph = graph_client
    graph.nodes.extend(
        [
            _node("table:shop.old", "table", "old", generation=OLD),
            _node("field:shop.old.id", "field", "id", generation=OLD),
        ]
    )
    graph.relationships.append(
        _relationship("table:shop.old", "table:shop.orders", "RELATES_TO")
    )
    response = c.get(
        "/api/v1/ontology-graph", params={"include_tables": True}, headers=headers
    )
    assert response.status_code == 200, response.text
    assert response.json() == _default_response()


def test_limit_truncates_nodes_and_reports_full_total(client, monkeypatch):
    c, headers = client
    nodes = [
        _node(f"table:big.t{index:03d}", "table", f"t{index:03d}", database="big")
        for index in range(201)
    ]
    _install_graph(monkeypatch, FakeGraph(nodes))
    response = c.get(
        "/api/v1/ontology-graph",
        params={"include_tables": True, "limit": 200},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "generation": CURRENT,
        "nodes": [
            _view(f"table:big.t{index:03d}", "table", f"t{index:03d}")
            for index in range(200)
        ],
        "edges": [],
        "truncated": True,
        "total_nodes": 201,
        "hidden_edges": 0,
        "focus_found": True,
    }


def test_overview_limit_takes_highest_degree_tables(client, monkeypatch):
    c, headers = client
    nodes = [
        _node(f"table:rank.{name}", "table", name, database="rank")
        for name in ("a", "b", "c")
    ]
    nodes.append(_node("field:rank.helper", "field", "helper", database="rank"))
    relationships = [
        _relationship("table:rank.c", "table:rank.b", "RELATES_TO"),
        _relationship("table:rank.c", "field:rank.helper", "RELATES_TO"),
    ]
    _install_graph(monkeypatch, FakeGraph(nodes, relationships))
    response = c.get(
        "/api/v1/ontology-graph",
        params={"include_tables": True, "limit": 2},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert [node["ref"] for node in body["nodes"]] == [
        "table:rank.c",
        "table:rank.b",
    ]
    assert body["total_nodes"] == 4
    assert body["truncated"] is True
    assert body["hidden_edges"] == 1


def test_single_table_field_expansion_caps_at_300(client, monkeypatch):
    c, headers = client
    nodes = [_node("table:cap.wide", "table", "wide", database="cap")]
    nodes.extend(
        _node(f"field:cap.wide.f{index:03d}", "field", f"f{index:03d}", database="cap")
        for index in range(301)
    )
    _install_graph(monkeypatch, FakeGraph(nodes))
    response = c.get(
        "/api/v1/ontology-graph",
        params={"include_tables": True, "expand": "table:cap.wide", "limit": 500},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    fields = [
        _view(f"field:cap.wide.f{index:03d}", "field", f"f{index:03d}")
        for index in range(300)
    ]
    assert response.json() == {
        "generation": CURRENT,
        "nodes": [_view("table:cap.wide", "table", "wide"), *fields],
        "edges": [
            {
                "kind": "has_field",
                "source": "table:cap.wide",
                "target": f"field:cap.wide.f{index:03d}",
                "ref": (
                    f"edge:has_field:table%3Acap.wide:field%3Acap.wide.f{index:03d}"
                ),
            }
            for index in range(300)
        ],
        "truncated": True,
        "total_nodes": 302,
        "hidden_edges": 0,
        "focus_found": True,
    }


def test_lineage_tables_fold_to_table_refs(client, monkeypatch):
    c, headers = client
    graph = FakeGraph(
        [
            _node("table:flow.source", "table", "source", database="flow"),
            _node("table:flow.sink", "table", "sink", database="flow"),
        ],
        lineage=[
            {
                "generation": CURRENT,
                "source_name": "flow.source",
                "target_name": "flow.sink",
                "properties": {
                    "task_id": "copy",
                    "upstream": "flow.source",
                    "downstream": "flow.sink",
                },
            }
        ],
    )
    _install_graph(monkeypatch, graph)
    response = c.get(
        "/api/v1/ontology-graph", params={"include_tables": True}, headers=headers
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "generation": CURRENT,
        "nodes": [
            _view("table:flow.sink", "table", "sink"),
            _view("table:flow.source", "table", "source"),
        ],
        "edges": [
            {
                "task_id": "copy",
                "upstream": "flow.source",
                "downstream": "flow.sink",
                "kind": "lineage",
                "source": "table:flow.source",
                "target": "table:flow.sink",
                "ref": ("edge:lineage:table%3Aflow.source:table%3Aflow.sink"),
            }
        ],
        "truncated": False,
        "total_nodes": 2,
        "hidden_edges": 0,
        "focus_found": True,
    }


def test_project_member_without_knowledge_read_is_forbidden(graph_client):
    c, admin_headers, _ = graph_client
    project = c.post(
        "/api/v1/projects",
        headers=admin_headers,
        json={"name": "Graph Permissions", "type": "warehouse"},
    )
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    user = c.post(
        "/api/v1/admin/users",
        headers=admin_headers,
        json={"name": "No Graph Read", "role": "user"},
    )
    assert user.status_code == 201, user.text
    role = c.post(
        "/api/v1/admin/roles",
        headers=admin_headers,
        json={
            "name": "Graph Project Only",
            "scope": "project",
            "delegatable": True,
            "permissions": ["project.read"],
        },
    )
    assert role.status_code == 201, role.text
    member = c.put(
        f"/api/v1/projects/{project_id}/members/{user.json()['id']}",
        headers=admin_headers,
        json={"role_ids": [role.json()["id"]]},
    )
    assert member.status_code == 200, member.text
    denied = c.get(
        "/api/v1/ontology-graph",
        params={"include_tables": True, "project": project_id},
        headers={"Authorization": f"Bearer {user.json()['token']}"},
    )
    assert denied.status_code == 403
    allowed = c.get(
        "/api/v1/ontology-graph",
        params={"include_tables": True, "project": project_id},
        headers=admin_headers,
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json() == _default_response()


def test_mapped_overview_filters_before_limit_and_suppresses_hidden_fields(
    client, monkeypatch
):
    c, headers = client
    graph = FakeGraph(
        [
            _node("concept:one", "concept", "one"),
            _node("table:shop.orders", "table", "orders"),
            _node("table:shop.unmapped", "table", "unmapped"),
            _node("field:shop.orders.id", "field", "id"),
        ],
        [
            _relationship("concept:one", "field:shop.orders.id", "MAPS_TO"),
            _relationship("table:shop.orders", "field:shop.orders.id", "HAS_FIELD"),
        ],
    )
    _install_graph(monkeypatch, graph)
    response = c.get(
        "/api/v1/ontology-graph",
        params={"include_tables": True, "mapped": "only"},
        headers=headers,
    )
    assert response.status_code == 200
    query = next(q for q in graph.queries if "degree DESC" in q)
    assert "WHERE EXISTS {" in query and "HAS_FIELD" in query
    assert (
        query.index("WHERE EXISTS {") < query.index("ORDER BY") < query.index("LIMIT")
    )
    assert response.json()["hidden_edges"] == 0
    assert response.json()["total_nodes"] == 4
    assert {n["ref"] for n in response.json()["nodes"]} == {
        "concept:one",
        "table:shop.orders",
    }
    expanded = c.get(
        "/api/v1/ontology-graph",
        params={
            "include_tables": True,
            "mapped": "only",
            "expand": "table:shop.orders",
        },
        headers=headers,
    ).json()
    assert any(e["kind"] == "maps_to" for e in expanded["edges"])
    focused = c.get(
        "/api/v1/ontology-graph",
        params={
            "include_tables": True,
            "mapped": "only",
            "focus": "table:shop.unmapped",
        },
        headers=headers,
    ).json()
    assert focused["focus_found"] is True


def test_default_overview_query_omits_table_branch(client, monkeypatch):
    c, headers = client
    graph = FakeGraph([])
    _install_graph(monkeypatch, graph)
    assert c.get("/api/v1/ontology-graph", headers=headers).status_code == 200
    query = next(q for q in graph.queries if "degree DESC" in q)
    assert query == (
        "CALL () { MATCH (n:SDAConcept {generation:$generation}) RETURN n "
        "UNION ALL MATCH (n:SDAMetricDefinition {generation:$generation}) RETURN n } "
        "OPTIONAL MATCH (n)-[r:MAPS_TO|HAS_METRIC|DEPENDS_ON|RELATES_TO]-"
        "(m:SDAEntity {generation:$generation}) WITH n, count(r) AS degree "
        "WHERE any(label IN labels(n) WHERE label IN $node_labels) "
        "RETURN labels(n) AS labels, properties(n) AS node, degree "
        "ORDER BY degree DESC, n.ref ASC LIMIT $limit"
    )


def test_datasource_graph_requires_knowledge_read(graph_client, monkeypatch):
    from semantica_dataagent import datasource_graph

    c, headers, _ = graph_client
    project = c.post(
        "/api/v1/projects",
        headers=headers,
        json={"name": "Physical permissions", "type": "warehouse"},
    ).json()
    user = c.post(
        "/api/v1/admin/users",
        headers=headers,
        json={"name": "Physical no read", "role": "user"},
    ).json()
    role = c.post(
        "/api/v1/admin/roles",
        headers=headers,
        json={
            "name": "Physical project only",
            "scope": "project",
            "delegatable": True,
            "permissions": ["project.read"],
        },
    ).json()
    assert (
        c.put(
            f"/api/v1/projects/{project['id']}/members/{user['id']}",
            headers=headers,
            json={"role_ids": [role["id"]]},
        ).status_code
        == 200
    )

    queries = []

    def execute(graph, query, params):
        queries.append(params)
        return [
            {
                "total": 2001,
                "groups": [
                    {
                        "catalog": "warehouse",
                        "database": "shop",
                        "source_file": None,
                        "source_files": [
                            "ossie/shop/tables.yaml",
                            "pulls/secondary/tables.yaml",
                        ],
                        "ref_prefix": "table:warehouse.shop.",
                        "tables": [["orders", None, 3]],
                    },
                    {
                        "catalog": "warehouse",
                        "database": "shop",
                        "source_file": "pulls/shop/legacy.yaml",
                        "source_files": None,
                        "ref_prefix": None,
                        "tables": [
                            ["line.items", "table:warehouse.shop.line%2Eitems", 5]
                        ],
                    },
                ],
            }
        ]

    monkeypatch.setattr(datasource_graph.knowledge, "execute", execute)
    assert (
        c.get(
            "/api/v1/datasource-graph",
            params={"project": project["id"]},
            headers={"Authorization": f"Bearer {user['token']}"},
        ).status_code
        == 403
    )
    assert queries == []

    response = c.get(
        "/api/v1/datasource-graph", params={"project": project["id"]}, headers=headers
    )
    assert response.status_code == 200
    assert len(queries) == 1
    result = response.json()
    assert result["total_tables"] == 2001
    assert result["truncated"] is True
    (instance,) = result["instances"]
    assert instance["id"] == "shop"
    assert instance["databases"] == [
        {
            "name": "shop",
            "tables": [
                {
                    "name": "orders",
                    "ref": "table:warehouse.shop.orders",
                    "database": "shop",
                    "catalog": "warehouse",
                    "field_count": 3,
                },
                {
                    "name": "line.items",
                    "ref": "table:warehouse.shop.line%2Eitems",
                    "database": "shop",
                    "catalog": "warehouse",
                    "field_count": 5,
                },
            ],
        }
    ]


def test_source_documents_are_opt_in_and_only_linked_to_their_concept(
    client, monkeypatch
):
    c, headers = client
    graph = _default_graph()
    source = "concept:sales"
    target = "document:sales/orders.md"
    graph.documents = {source: [{"ref": target, "name": "orders.md"}]}
    _install_graph(monkeypatch, graph)

    default = c.get("/api/v1/ontology-graph", headers=headers).json()
    assert all(node["kind"] != "document" for node in default["nodes"])
    assert all(edge["kind"] != "derived_from" for edge in default["edges"])

    enabled = c.get(
        "/api/v1/ontology-graph",
        params={"include_documents": "true"},
        headers=headers,
    ).json()
    assert [node for node in enabled["nodes"] if node["kind"] == "document"] == [
        _view(target, "document", "orders.md", "L0b")
    ]
    assert [
        (edge["source"], edge["target"])
        for edge in enabled["edges"]
        if edge["kind"] == "derived_from"
    ] == [(source, target)]
    assert enabled["total_nodes"] == default["total_nodes"] + 1


def test_source_document_caps_report_omitted_edges(client, monkeypatch):
    from semantica_dataagent import ontology_graph

    c, headers = client
    graph = _default_graph()
    graph.documents = {
        "concept:sales": [
            {"ref": f"document:sales/orders-{i:02}.md", "name": f"orders-{i:02}.md"}
            for i in range(12)
        ],
    }
    _install_graph(monkeypatch, graph)
    params = {"include_documents": "true", "kinds": "concept", "mapped": "only"}

    response = c.get("/api/v1/ontology-graph", params=params, headers=headers)
    assert response.status_code == 200
    data = response.json()
    edges = [edge for edge in data["edges"] if edge["kind"] == "derived_from"]
    assert [edge["target"] for edge in edges] == [
        f"document:sales/orders-{i:02}.md" for i in range(10)
    ]
    assert data["truncated"] is True
    # Suppressed table/metric endpoints count in both views.
    baseline = c.get(
        "/api/v1/ontology-graph",
        params={**params, "include_documents": "false"},
        headers=headers,
    ).json()
    assert data["hidden_edges"] == baseline["hidden_edges"] + 2

    monkeypatch.setattr(ontology_graph, "GRAPH_LIMIT", 3)
    response = c.get("/api/v1/ontology-graph", params=params, headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert len(data["nodes"]) == 3
    assert [
        edge["target"] for edge in data["edges"] if edge["kind"] == "derived_from"
    ] == ["document:sales/orders-00.md"]
    assert data["truncated"] is True
    assert data["hidden_edges"] == baseline["hidden_edges"] + 11


@pytest.mark.parametrize("params", [{}, {"include_tables": False}])
def test_overview_excludes_tables_by_default(graph_client, params):
    client, headers, _ = graph_client
    response = client.get("/api/v1/ontology-graph", params=params, headers=headers)

    assert response.status_code == 200
    assert {node["kind"] for node in response.json()["nodes"]} == {"concept", "metric"}


@pytest.mark.parametrize("focus", [None, "concept:sales", "table:shop.orders"])
def test_disabled_tables_only_allow_an_explicit_table_focus(graph_client, focus):
    client, headers, _ = graph_client
    params = {"include_tables": False, "expand": "table:shop.orders"}
    if focus is not None:
        params["focus"] = focus
    response = client.get("/api/v1/ontology-graph", params=params, headers=headers)

    assert response.status_code == 200
    assert response.json()["focus_found"]
    physical_refs = {
        node["ref"]
        for node in response.json()["nodes"]
        if node["kind"] in ("table", "field")
    }
    assert physical_refs == ({focus} if focus == "table:shop.orders" else set())


def test_mapped_overview_filters_concepts_without_returning_physical_nodes(
    client, monkeypatch
):
    c, headers = client
    graph = FakeGraph(
        [
            _node("concept:table", "concept", "mapped to table"),
            _node("concept:field", "concept", "mapped to field"),
            _node("concept:unmapped", "concept", "unmapped"),
            _node("concept:stale", "concept", "stale map"),
            _node("metric:one", "metric", "metric"),
            _node("table:shop.orders", "table", "orders"),
            _node("field:shop.orders.id", "field", "id"),
            _node("table:shop.old", "table", "old", generation=OLD),
        ],
        [
            _relationship("concept:table", "table:shop.orders", "MAPS_TO"),
            _relationship("concept:field", "field:shop.orders.id", "MAPS_TO"),
            _relationship("concept:stale", "table:shop.old", "MAPS_TO"),
        ],
    )
    _install_graph(monkeypatch, graph)
    response = c.get(
        "/api/v1/ontology-graph", params={"mapped": "only"}, headers=headers
    )

    assert response.status_code == 200
    assert {n["ref"] for n in response.json()["nodes"]} == {
        "concept:table",
        "concept:field",
        "metric:one",
    }
