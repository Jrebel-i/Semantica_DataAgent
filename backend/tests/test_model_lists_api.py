"""Read-only model list endpoints."""

import pytest
from test_api import client  # noqa: F401


@pytest.mark.parametrize("path", ["/api/v1/metrics", "/api/v1/overrides"])
def test_model_lists_require_access(client, path):
    http, token = client
    assert http.get(path).status_code == 401
    response = http.get(
        path,
        params={"project": "missing"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 404


@pytest.mark.parametrize("path", ["/api/v1/metrics", "/api/v1/overrides"])
def test_model_lists_empty(client, monkeypatch, path):
    from semantica_dataagent import knowledge, semantic_overrides

    http, token = client
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(knowledge, "execute", lambda *args: [{"total": 0}])
    monkeypatch.setattr(
        semantic_overrides, "_resolve_project_source_dir", lambda _: None
    )
    response = http.get(path, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, response.text
    assert response.json() == {"items": [], "total": 0}


def test_metrics_pagination(client, monkeypatch):
    from semantica_dataagent import knowledge

    http, token = client
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())

    def execute(_store, _query, params):
        if "limit" not in params:
            return [{"total": 2}]
        assert params["offset"] == 1
        return [
            {
                "ref": "metric:b",
                "name": "B",
                "concept_ref": "concept:b",
                "dialect": "sql",
                "expression": "count(*)",
                "mapping_refs": ["field:missing"],
                "target_refs": [],
                "maps_to_count": 0,
            }
        ]

    monkeypatch.setattr(knowledge, "execute", execute)
    response = http.get(
        "/api/v1/metrics",
        params={"cursor": 2, "page_size": 1},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["mapping_state"] == "dangling"
    assert response.json()["total"] == 2


def test_overrides_use_build_snapshot_and_skip_stale(client, monkeypatch, tmp_path):
    import json
    from semantica_dataagent import project_context, semantic_overrides
    from semantica_dataagent.db import Build, sessions

    http, token = client
    generation = project_context.current_project().generation
    with sessions().begin() as db:
        db.add(
            Build(
                project_id="default",
                generation=generation,
                status="succeeded",
                started_at="now",
                counts="{}",
                source_commit="snapshot",
                stale_overrides=json.dumps([{"kind": "concept", "key": "old"}]),
            )
        )
    monkeypatch.setattr(
        semantic_overrides, "_resolve_project_source_dir", lambda _: tmp_path
    )

    def snapshot(root, commit):
        assert root == tmp_path and commit == "snapshot"
        return {"concepts": {"old": {}, "new": {}}, "metrics": {"sales": {}}}

    monkeypatch.setattr(semantic_overrides, "read_model_overrides_at", snapshot)
    response = http.get(
        "/api/v1/overrides",
        params={"page": 2, "page_size": 1},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 2
    assert response.json()["items"][0]["target"] == "sales"
    assert response.json()["items"][0]["status"] == "applied"


@pytest.mark.parametrize("path", ["/api/v1/metrics", "/api/v1/overrides"])
def test_nonmember_cannot_read_model_lists(client, path):
    http, token = client
    headers = {"Authorization": f"Bearer {token}"}
    created = http.post(
        "/api/v1/tokens",
        json={"name": "Nonmember", "role": "user", "projects": []},
        headers=headers,
    )
    assert created.status_code == 201
    response = http.get(
        path,
        params={"project": "default"},
        headers={"Authorization": f"Bearer {created.json()['token']}"},
    )
    assert response.status_code == 404
