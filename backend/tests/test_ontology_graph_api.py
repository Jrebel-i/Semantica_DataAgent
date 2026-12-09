"""API contract for the ontology graph."""

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient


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


@pytest.mark.parametrize("params", [{"depth": 0}, {"depth": 4}])
def test_rejects_invalid_parameters(client, params):
    c, headers = client
    assert (
        c.get("/api/v1/ontology-graph", params=params, headers=headers).status_code
        == 422
    )


def test_rejects_invalid_kinds_and_limit(client):
    c, headers = client
    for params in ({"kinds": "table,unknown"}, {"limit": 501}):
        assert (
            c.get("/api/v1/ontology-graph", params=params, headers=headers).status_code
            == 422
        )
