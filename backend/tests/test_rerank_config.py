"""Tests for platform rerank settings, pre-enable protocol probe, and project toggle isolation (#482)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.delenv("DATAAGENT_RERANK_API_KEY", raising=False)
    from semantica_dataagent import rerank_config
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    monkeypatch.setattr(rerank_config, "_rerank_transport", None)
    admin_token = initialize()
    with TestClient(app) as client:
        yield client, admin_token, tmp_path


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_project(
    client: TestClient,
    admin_token: str,
    name: str,
    project_type: str = "warehouse",
) -> str:
    resp = client.post(
        "/api/v1/projects",
        headers=_headers(admin_token),
        json={"name": name, "type": project_type},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _create_user(
    client: TestClient,
    admin_token: str,
    name: str,
    projects: list[dict[str, str]],
) -> tuple[str, str]:
    resp = client.post(
        "/api/v1/tokens",
        headers=_headers(admin_token),
        json={"name": name, "role": "user", "projects": projects},
    )
    assert resp.status_code == 201, resp.text
    payload = resp.json()
    return payload["id"], payload["token"]


def _configure_valid_platform(
    client: TestClient,
    admin_token: str,
    *,
    url: str = "https://rerank.example.test",
    model: str = "BAAI/bge-reranker-v2-m3",
    extra: dict[str, str | None] | None = None,
) -> dict[str, str | None]:
    values: dict[str, str | None] = {
        "rerank_url": url,
        "rerank_model": model,
        **(extra or {}),
    }
    resp = client.put(
        "/api/v1/settings",
        headers=_headers(admin_token),
        json={"values": values},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _install_ok_transport(
    monkeypatch: pytest.MonkeyPatch,
    *,
    recorded: list[httpx.Request] | None = None,
    ordered_reverse: bool = True,
):
    from semantica_dataagent import rerank_config

    def handler(request: httpx.Request) -> httpx.Response:
        if recorded is not None:
            recorded.append(request)
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["model"]
        assert payload["query"]
        assert len(payload["documents"]) == 2
        results = (
            [
                {"index": 1, "relevance_score": 0.91},
                {"index": 0, "relevance_score": 0.23},
            ]
            if ordered_reverse
            else [
                {"index": 0, "relevance_score": 0.85},
                {"index": 1, "relevance_score": 0.15},
            ]
        )
        return httpx.Response(200, json={"object": "rerank", "results": results})

    monkeypatch.setattr(
        rerank_config, "_rerank_transport", httpx.MockTransport(handler)
    )


def test_platform_rerank_settings_crud_permissions_and_clearing(env):
    from semantica_dataagent import rerank_config

    client, admin_token, _ = env
    warehouse_id = _create_project(client, admin_token, "Warehouse A", "warehouse")
    _, user_token = _create_user(
        client,
        admin_token,
        "proj-admin",
        [{"project_id": warehouse_id, "role": "admin"}],
    )

    assert client.get("/api/v1/settings").status_code == 401
    assert client.put("/api/v1/settings", json={"values": {}}).status_code == 401
    assert (
        client.get("/api/v1/settings", headers=_headers(user_token)).status_code == 403
    )
    assert (
        client.put(
            "/api/v1/settings",
            headers=_headers(user_token),
            json={"values": {"rerank_url": "https://rerank.example.test"}},
        ).status_code
        == 403
    )

    initial = client.get("/api/v1/settings", headers=_headers(admin_token))
    assert initial.status_code == 200
    for key in rerank_config.RERANK_SETTING_KEYS:
        assert initial.json()[key] is None

    saved = {
        "rerank_url": "https://rerank.example.test/v1/rerank",
        "rerank_model": "BAAI/bge-reranker-v2-m3",
        "rerank_timeout_seconds": "12.5",
        "rerank_concurrency": "4",
        "rerank_max_candidates": "20",
        "rerank_query_max_tokens": "128",
        "rerank_passage_max_tokens": "512",
        "rerank_batch_max_tokens": "4096",
    }
    updated = client.put(
        "/api/v1/settings",
        headers=_headers(admin_token),
        json={"values": saved},
    )
    assert updated.status_code == 200, updated.text
    for key, expected in saved.items():
        assert updated.json()[key] == expected

    fetched = client.get("/api/v1/settings", headers=_headers(admin_token)).json()
    for key, expected in saved.items():
        assert fetched[key] == expected

    # Empty string and null clear stored rows and revert runtime budgets to positive defaults.
    cleared = client.put(
        "/api/v1/settings",
        headers=_headers(admin_token),
        json={
            "values": {
                "rerank_url": "",
                "rerank_model": None,
                "rerank_timeout_seconds": "",
                "rerank_concurrency": None,
                "rerank_max_candidates": "",
                "rerank_query_max_tokens": None,
                "rerank_passage_max_tokens": "",
                "rerank_batch_max_tokens": None,
            }
        },
    )
    assert cleared.status_code == 200, cleared.text
    for key in rerank_config.RERANK_SETTING_KEYS:
        assert cleared.json()[key] is None

    defaults = rerank_config.rerank_config_from_values(cleared.json())
    assert defaults.timeout_seconds > 0
    assert defaults.concurrency > 0
    assert defaults.max_candidates > 0
    assert defaults.query_max_tokens > 0
    assert defaults.passage_max_tokens > 0
    assert defaults.batch_max_tokens > 0

    # Project-scoped /api/v1/settings only manages cooldown and rejects rerank keys.
    assert (
        client.put(
            "/api/v1/settings",
            params={"project": warehouse_id},
            headers=_headers(admin_token),
            json={"values": {"rerank_url": "https://rerank.example.test"}},
        ).status_code
        == 422
    )
    for forbidden in ("rerank_api_key", "rerank_api_key_env", "rerank_enabled"):
        resp = client.put(
            "/api/v1/settings",
            headers=_headers(admin_token),
            json={"values": {forbidden: "value"}},
        )
        assert resp.status_code == 422


def test_platform_rerank_settings_validation_rejects_bad_urls_models_and_budgets(env):
    client, admin_token, _ = env
    headers = _headers(admin_token)

    credential = "user:" + "secret-pass@"
    bad_urls = [
        f"http://{credential}rerank.example.test/rerank",
        "http://user@rerank.example.test/rerank",
        "http://@rerank.example.test/rerank",
        "https://rerank.example.test/rerank?token=abc",
        "https://rerank.example.test/rerank?",
        "https://rerank.example.test/rerank#section",
        "https://rerank.example.test/rerank#",
        "ftp://rerank.example.test/rerank",
        "bolt://rerank.example.test:7687",
        "file:///etc/passwd",
        "rerank.example.test/rerank",
        "http:///rerank",
        "https://rerank.example.test:badport/rerank",
        "   ",
        " https://rerank.example.test/rerank",
        "https://rerank.example.test/rerank\n",
    ]
    for bad_url in bad_urls:
        resp = client.put(
            "/api/v1/settings",
            headers=headers,
            json={"values": {"rerank_url": bad_url}},
        )
        assert resp.status_code == 422, (bad_url, resp.text)
        assert credential not in resp.text
        assert (
            client.get("/api/v1/settings", headers=headers).json()["rerank_url"] is None
        )

    for bad_model in ("   ", " model ", "\tmodel", "model\n", "x" * 501):
        resp = client.put(
            "/api/v1/settings",
            headers=headers,
            json={"values": {"rerank_model": bad_model}},
        )
        assert resp.status_code == 422, (bad_model, resp.text)

    bad_budgets = [
        ("rerank_timeout_seconds", "0"),
        ("rerank_timeout_seconds", "0.0"),
        ("rerank_timeout_seconds", "-0.0"),
        ("rerank_timeout_seconds", "-1"),
        ("rerank_timeout_seconds", "nan"),
        ("rerank_timeout_seconds", "inf"),
        ("rerank_timeout_seconds", "-inf"),
        ("rerank_timeout_seconds", "1_0"),
        ("rerank_timeout_seconds", "3600.1"),
        ("rerank_timeout_seconds", "many"),
        ("rerank_timeout_seconds", " "),
        ("rerank_timeout_seconds", " 5 "),
        ("rerank_concurrency", "0"),
        ("rerank_concurrency", "-1"),
        ("rerank_concurrency", "1.5"),
        ("rerank_concurrency", "65"),
        ("rerank_concurrency", "many"),
        ("rerank_concurrency", " "),
        ("rerank_concurrency", "０"),
        ("rerank_max_candidates", "0"),
        ("rerank_max_candidates", "-1"),
        ("rerank_max_candidates", "31"),
        ("rerank_max_candidates", "1.5"),
        ("rerank_query_max_tokens", "0"),
        ("rerank_query_max_tokens", "-5"),
        ("rerank_passage_max_tokens", "0"),
        ("rerank_passage_max_tokens", "-1"),
        ("rerank_batch_max_tokens", "0"),
        ("rerank_batch_max_tokens", "-1"),
    ]
    for key, value in bad_budgets:
        resp = client.put(
            "/api/v1/settings",
            headers=headers,
            json={"values": {key: value}},
        )
        assert resp.status_code == 422, (key, value, resp.text)
        assert key in resp.json()["detail"]


def test_rerank_credentials_env_var_only_and_never_leaked(
    env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    from semantica_dataagent import rerank_config

    client, admin_token, _ = env
    headers = _headers(admin_token)
    secret = "rerank-env-secret-a7b9c3"
    monkeypatch.setenv("DATAAGENT_RERANK_API_KEY", f"  {secret}  ")
    _configure_valid_platform(client, admin_token)

    seen_auth: list[str | None] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization"))
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 0, "relevance_score": 0.9},
                    {"index": 1, "relevance_score": 0.2},
                ]
            },
        )

    monkeypatch.setattr(
        rerank_config, "_rerank_transport", httpx.MockTransport(ok_handler)
    )
    caplog.set_level(logging.DEBUG)

    enabled = client.put(
        "/api/v1/projects/default/rerank",
        headers=headers,
        json={"enabled": True},
    )
    assert enabled.status_code == 200, enabled.text
    assert seen_auth == [f"Bearer {secret}"]

    # Reject attempts to choose a custom env var or inline api_key in project API.
    for extra in ({"api_key": secret}, {"api_key_env": "CUSTOM_ENV"}):
        rejected = client.put(
            "/api/v1/projects/default/rerank",
            headers=headers,
            json={"enabled": True, **extra},
        )
        assert rejected.status_code == 422

    # Error responses echoing secret in upstream JSON or transport error must be scrubbed.
    def echo_error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"error": {"message": f"Invalid token Bearer {secret}"}},
        )

    monkeypatch.setattr(
        rerank_config, "_rerank_transport", httpx.MockTransport(echo_error_handler)
    )
    failed_http = client.put(
        "/api/v1/projects/default/rerank",
        headers=headers,
        json={"enabled": True},
    )
    assert failed_http.status_code == 502

    def raising_transport(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with header Bearer {secret}")

    monkeypatch.setattr(
        rerank_config, "_rerank_transport", httpx.MockTransport(raising_transport)
    )
    failed_transport = client.put(
        "/api/v1/projects/default/rerank",
        headers=headers,
        json={"enabled": True},
    )
    assert failed_transport.status_code == 503

    settings_get = client.get("/api/v1/settings", headers=headers)
    rerank_get = client.get("/api/v1/projects/default/rerank", headers=headers)
    audit_get = client.get("/api/v1/projects/default/audit", headers=headers)
    db_bytes = Path(os.environ["DATAAGENT_DB_PATH"]).read_bytes()

    for text_blob in (
        enabled.text,
        failed_http.text,
        failed_transport.text,
        settings_get.text,
        rerank_get.text,
        audit_get.text,
        caplog.text,
    ):
        assert secret not in text_blob
    assert secret.encode() not in db_bytes

    # Empty/whitespace env var omits Authorization header cleanly.
    seen_auth.clear()
    monkeypatch.setenv("DATAAGENT_RERANK_API_KEY", "   ")
    monkeypatch.setattr(
        rerank_config, "_rerank_transport", httpx.MockTransport(ok_handler)
    )
    assert (
        client.put(
            "/api/v1/projects/default/rerank",
            headers=headers,
            json={"enabled": True},
        ).status_code
        == 200
    )
    assert seen_auth == [None]


def test_pre_enable_validation_and_protocol_probe_pass_and_fail_cases(
    env, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent import rerank_config
    from semantica_dataagent.db import Setting, sessions

    client, admin_token, _ = env
    headers = _headers(admin_token)
    warehouse_id = _create_project(client, admin_token, "Sales Warehouse", "warehouse")

    probe_calls = 0

    def counting_fail_if_called(_request: httpx.Request) -> httpx.Response:
        nonlocal probe_calls
        probe_calls += 1
        return httpx.Response(200, json={"results": []})

    monkeypatch.setattr(
        rerank_config, "_rerank_transport", httpx.MockTransport(counting_fail_if_called)
    )

    # Incomplete platform config rejects before hitting endpoint.
    assert (
        client.put(
            f"/api/v1/projects/{warehouse_id}/rerank",
            headers=headers,
            json={"enabled": True},
        ).status_code
        == 422
    )
    _configure_valid_platform(client, admin_token, model="")
    assert (
        client.put(
            f"/api/v1/projects/{warehouse_id}/rerank",
            headers=headers,
            json={"enabled": True},
        ).status_code
        == 422
    )
    assert probe_calls == 0

    # Tampered non-positive DB budget rejects before hitting endpoint.
    _configure_valid_platform(client, admin_token)
    with sessions().begin() as db:
        db.add(Setting(key="rerank_concurrency", value="0"))
    assert (
        client.put(
            f"/api/v1/projects/{warehouse_id}/rerank",
            headers=headers,
            json={"enabled": True},
        ).status_code
        == 422
    )
    assert probe_calls == 0
    with sessions().begin() as db:
        db.query(Setting).filter(Setting.key == "rerank_concurrency").delete()

    # Probe failure cases block enabling and keep project toggle False.
    bad_responses = [
        (
            "http-404",
            lambda _req: httpx.Response(404, json={"detail": "not found"}),
            502,
        ),
        ("http-500", lambda _req: httpx.Response(500, json={"detail": "boom"}), 502),
        (
            "redirect-302",
            lambda _req: httpx.Response(302, headers={"Location": "http://evil"}),
            502,
        ),
        (
            "timeout",
            lambda req: (_ for _ in ()).throw(
                httpx.ReadTimeout("timed out", request=req)
            ),
            503,
        ),
        (
            "connect-error",
            lambda req: (_ for _ in ()).throw(httpx.ConnectError("down", request=req)),
            503,
        ),
        ("non-json", lambda _req: httpx.Response(200, content=b"plain text"), 502),
        (
            "wrong-shape",
            lambda _req: httpx.Response(
                200, json={"data": [{"index": 0, "embedding": [0.1]}]}
            ),
            502,
        ),
        (
            "missing-item",
            lambda _req: httpx.Response(
                200, json={"results": [{"index": 0, "relevance_score": 0.9}]}
            ),
            502,
        ),
        (
            "duplicate-index",
            lambda _req: httpx.Response(
                200,
                json={
                    "results": [
                        {"index": 0, "relevance_score": 0.9},
                        {"index": 0, "relevance_score": 0.2},
                    ]
                },
            ),
            502,
        ),
        (
            "out-of-range-index",
            lambda _req: httpx.Response(
                200,
                json={
                    "results": [
                        {"index": 0, "relevance_score": 0.9},
                        {"index": 2, "relevance_score": 0.2},
                    ]
                },
            ),
            502,
        ),
        (
            "bool-index",
            lambda _req: httpx.Response(
                200,
                json={
                    "results": [
                        {"index": False, "relevance_score": 0.9},
                        {"index": 1, "relevance_score": 0.2},
                    ]
                },
            ),
            502,
        ),
        (
            "bool-score",
            lambda _req: httpx.Response(
                200,
                json={
                    "results": [
                        {"index": 0, "relevance_score": True},
                        {"index": 1, "relevance_score": 0.2},
                    ]
                },
            ),
            502,
        ),
        (
            "nan-score",
            lambda _req: httpx.Response(
                200,
                content=b'{"results":[{"index":0,"relevance_score":NaN},{"index":1,"relevance_score":0.2}]}',
            ),
            502,
        ),
        (
            "inf-score",
            lambda _req: httpx.Response(
                200,
                content=b'{"results":[{"index":0,"relevance_score":Infinity},{"index":1,"relevance_score":0.2}]}',
            ),
            502,
        ),
    ]
    for case_name, handler, expected_status in bad_responses:
        monkeypatch.setattr(
            rerank_config, "_rerank_transport", httpx.MockTransport(handler)
        )
        resp = client.put(
            f"/api/v1/projects/{warehouse_id}/rerank",
            headers=headers,
            json={"enabled": True},
        )
        assert resp.status_code == expected_status, (case_name, resp.text)
        assert (
            client.get(
                f"/api/v1/projects/{warehouse_id}/rerank", headers=headers
            ).json()["enabled"]
            is False
        )

    # Probe pass with base URL -> normalizes to /rerank, accepts sorted descending scores.
    recorded: list[httpx.Request] = []
    _install_ok_transport(monkeypatch, recorded=recorded, ordered_reverse=True)
    enabled = client.put(
        f"/api/v1/projects/{warehouse_id}/rerank",
        headers=headers,
        json={"enabled": True},
    )
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["enabled"] is True
    assert recorded[-1].url.path == "/rerank"

    # Full /v1/rerank endpoint URL is NOT double-suffixed.
    _configure_valid_platform(
        client, admin_token, url="https://rerank.example.test/v1/rerank"
    )
    recorded.clear()
    enabled_v1 = client.put(
        f"/api/v1/projects/{warehouse_id}/rerank",
        headers=headers,
        json={"enabled": True},
    )
    assert enabled_v1.status_code == 200, enabled_v1.text
    assert enabled_v1.json()["enabled"] is True
    assert recorded[-1].url.path == "/v1/rerank"

    # Disabling must succeed even when endpoint is unreachable or platform config is cleared.
    monkeypatch.setattr(
        rerank_config,
        "_rerank_transport",
        httpx.MockTransport(
            lambda req: (_ for _ in ()).throw(httpx.ConnectError("down", request=req))
        ),
    )
    assert (
        client.put(
            "/api/v1/settings",
            headers=headers,
            json={"values": {"rerank_url": None, "rerank_model": None}},
        ).status_code
        == 200
    )
    disabled = client.put(
        f"/api/v1/projects/{warehouse_id}/rerank",
        headers=headers,
        json={"enabled": False},
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["enabled"] is False
    assert disabled.json()["platform_configured"] is False


def test_project_rerank_permissions_document_rejection_and_frozen_409(
    env, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent import rerank_config
    from semantica_dataagent.db import Project, sessions

    client, admin_token, _ = env
    headers = _headers(admin_token)
    wh_id = _create_project(client, admin_token, "WH Rerank", "warehouse")
    doc_id = _create_project(client, admin_token, "Doc Project", "document")

    _, pa_token = _create_user(
        client, admin_token, "pa", [{"project_id": wh_id, "role": "admin"}]
    )
    _, member_token = _create_user(
        client, admin_token, "member", [{"project_id": wh_id, "role": "member"}]
    )
    _, outsider_token = _create_user(client, admin_token, "outsider", [])

    _configure_valid_platform(client, admin_token)
    probe_calls = 0

    def counting_ok(request: httpx.Request) -> httpx.Response:
        nonlocal probe_calls
        probe_calls += 1
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 0, "relevance_score": 0.9},
                    {"index": 1, "relevance_score": 0.1},
                ]
            },
        )

    monkeypatch.setattr(
        rerank_config, "_rerank_transport", httpx.MockTransport(counting_ok)
    )

    # Auth & access boundaries
    assert client.get(f"/api/v1/projects/{wh_id}/rerank").status_code == 401
    assert (
        client.put(
            f"/api/v1/projects/{wh_id}/rerank", json={"enabled": True}
        ).status_code
        == 401
    )
    for bad_path in (
        f"/api/v1/projects/{wh_id}/rerank",
        "/api/v1/projects/missing/rerank",
    ):
        assert client.get(bad_path, headers=_headers(outsider_token)).status_code == 404
        assert (
            client.put(
                bad_path, headers=_headers(outsider_token), json={"enabled": True}
            ).status_code
            == 404
        )

    # Regular member can read, cannot modify.
    assert (
        client.get(
            f"/api/v1/projects/{wh_id}/rerank", headers=_headers(member_token)
        ).status_code
        == 200
    )
    assert (
        client.put(
            f"/api/v1/projects/{wh_id}/rerank",
            headers=_headers(member_token),
            json={"enabled": True},
        ).status_code
        == 403
    )

    # Document project cannot enable rerank (422) and does not call probe.
    doc_get = client.get(f"/api/v1/projects/{doc_id}/rerank", headers=headers)
    assert doc_get.status_code == 200
    assert doc_get.json()["enabled"] is False
    assert doc_get.json()["supported"] is False
    assert doc_get.json()["project_type"] == "document"

    doc_put = client.put(
        f"/api/v1/projects/{doc_id}/rerank",
        headers=headers,
        json={"enabled": True},
    )
    assert doc_put.status_code == 422
    assert probe_calls == 0

    # Project admin can enable active warehouse project.
    pa_put = client.put(
        f"/api/v1/projects/{wh_id}/rerank",
        headers=_headers(pa_token),
        json={"enabled": True},
    )
    assert pa_put.status_code == 200
    assert pa_put.json()["enabled"] is True
    assert probe_calls == 1

    # Archived project: GET still works, PUT returns 409 "项目已归档" and does not probe.
    assert (
        client.post(f"/api/v1/projects/{wh_id}/archive", headers=headers).status_code
        == 200
    )
    archived_get = client.get(
        f"/api/v1/projects/{wh_id}/rerank", headers=_headers(member_token)
    )
    assert archived_get.status_code == 200
    assert archived_get.json()["enabled"] is True

    for target_state in (False, True):
        archived_put = client.put(
            f"/api/v1/projects/{wh_id}/rerank",
            headers=_headers(pa_token),
            json={"enabled": target_state},
        )
        assert archived_put.status_code == 409
        assert archived_put.json()["detail"] == "项目已归档"
    assert probe_calls == 1

    # Deleting project: GET still works, PUT returns 409 "项目已归档" and does not probe.
    with sessions().begin() as db:
        db.get(Project, wh_id).status = "deleting"
    deleting_get = client.get(f"/api/v1/projects/{wh_id}/rerank", headers=headers)
    assert deleting_get.status_code == 200
    assert deleting_get.json()["enabled"] is True
    for target_state in (False, True):
        deleting_put = client.put(
            f"/api/v1/projects/{wh_id}/rerank",
            headers=headers,
            json={"enabled": target_state},
        )
        assert deleting_put.status_code == 409
        assert deleting_put.json()["detail"] == "项目已归档"
    assert probe_calls == 1


def test_cross_project_isolation_all_four_combinations_and_uniform_storage(
    env, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent import knowledge, project_context
    from semantica_dataagent.db import ProjectSetting, Setting, sessions

    client, admin_token, _ = env
    headers = _headers(admin_token)
    other_id = _create_project(client, admin_token, "Warehouse Two", "warehouse")

    _configure_valid_platform(client, admin_token)
    _install_ok_transport(monkeypatch)

    def assert_states(expected_default: bool, expected_other: bool) -> None:
        assert (
            client.get("/api/v1/projects/default/rerank", headers=headers).json()[
                "enabled"
            ]
            is expected_default
        )
        assert (
            client.get(f"/api/v1/projects/{other_id}/rerank", headers=headers).json()[
                "enabled"
            ]
            is expected_other
        )
        default_ctx = project_context.current_project("default")
        other_ctx = project_context.current_project(other_id)
        assert default_ctx.rerank_enabled is expected_default
        assert other_ctx.rerank_enabled is expected_other

        default_vals = knowledge.settings()
        other_vals = knowledge._project_settings(other_id)
        assert knowledge._project_settings() == default_vals
        assert default_vals["_project_type"] == "warehouse"
        assert other_vals["_project_type"] == "warehouse"
        assert (
            project_context.parse_rerank_enabled(default_vals["rerank_enabled"])
            is expected_default
        )
        assert (
            project_context.parse_rerank_enabled(other_vals["rerank_enabled"])
            is expected_other
        )

    # 1. Both missing -> both disabled.
    assert_states(False, False)

    # 2. Default ON (stored in ProjectSetting!) + other MISSING -> default ON, other OFF.
    assert (
        client.put(
            "/api/v1/projects/default/rerank",
            headers=headers,
            json={"enabled": True},
        ).status_code
        == 200
    )
    with sessions()() as db:
        default_ps = db.get(ProjectSetting, ("default", "rerank_enabled"))
        assert default_ps is not None and default_ps.value == "true"
        assert db.get(Setting, "rerank_enabled") is None
        assert db.get(ProjectSetting, (other_id, "rerank_enabled")) is None
    assert_states(True, False)

    # 3. Default ON + other explicitly OFF -> default ON, other OFF.
    assert (
        client.put(
            f"/api/v1/projects/{other_id}/rerank",
            headers=headers,
            json={"enabled": False},
        ).status_code
        == 200
    )
    assert_states(True, False)

    # 4. Default OFF + other ON -> default OFF, other ON.
    assert (
        client.put(
            "/api/v1/projects/default/rerank",
            headers=headers,
            json={"enabled": False},
        ).status_code
        == 200
    )
    assert (
        client.put(
            f"/api/v1/projects/{other_id}/rerank",
            headers=headers,
            json={"enabled": True},
        ).status_code
        == 200
    )
    assert_states(False, True)

    # Poisoning global Setting must NEVER leak to default or other projects.
    with sessions().begin() as db:
        db.query(ProjectSetting).filter(ProjectSetting.key == "rerank_enabled").delete()
        db.add(Setting(key="rerank_enabled", value="true"))
        db.add(Setting(key="_project_type", value="document"))
    assert_states(False, False)


@pytest.mark.parametrize(
    "raw_value",
    [None, "", "   ", "\t\n", "false", "0", "no", "off", "garbage"],
    ids=[
        "missing",
        "empty",
        "spaces",
        "whitespace",
        "false",
        "zero",
        "no",
        "off",
        "garbage",
    ],
)
def test_strict_parsing_missing_empty_whitespace_and_untrusted_type(
    env, raw_value: str | None
):
    from semantica_dataagent import project_context
    from semantica_dataagent.db import ProjectSetting, sessions

    client, admin_token, _ = env
    headers = _headers(admin_token)
    wh_id = _create_project(client, admin_token, "Strict Parse WH", "warehouse")

    with sessions().begin() as db:
        db.query(ProjectSetting).filter(
            ProjectSetting.project_id == wh_id,
            ProjectSetting.key == "rerank_enabled",
        ).delete()
        if raw_value is not None:
            db.add(
                ProjectSetting(project_id=wh_id, key="rerank_enabled", value=raw_value)
            )

    assert project_context.parse_rerank_enabled(raw_value) is False
    assert project_context.current_project(wh_id).rerank_enabled is False
    assert (
        client.get(f"/api/v1/projects/{wh_id}/rerank", headers=headers).json()[
            "enabled"
        ]
        is False
    )

    # Untrusted / missing _project_type in from_values must never enable rerank.
    assert (
        project_context.from_values({"rerank_enabled": "true"}).rerank_enabled is False
    )
    assert (
        project_context.from_values(
            {"_project_type": "document", "rerank_enabled": "true"}
        ).rerank_enabled
        is False
    )
    assert (
        project_context.from_values(
            {"_project_type": "warehouse", "rerank_enabled": "true"}
        ).rerank_enabled
        is True
    )


def test_document_project_carries_real_project_type_and_stays_disabled(env):
    from semantica_dataagent import knowledge, project_context
    from semantica_dataagent.db import ProjectSetting, sessions

    client, admin_token, _ = env
    doc_id = _create_project(client, admin_token, "Doc Strict", "document")

    # Even if a row is manually written to ProjectSetting, document projects stay disabled.
    with sessions().begin() as db:
        db.add(ProjectSetting(project_id=doc_id, key="rerank_enabled", value="true"))

    ctx = project_context.current_project(doc_id)
    assert ctx.project_type == "document"
    assert ctx.values["_project_type"] == "document"
    assert ctx.rerank_enabled is False
    assert knowledge._project_settings(doc_id)["_project_type"] == "document"
    assert (
        client.get(
            f"/api/v1/projects/{doc_id}/rerank", headers=_headers(admin_token)
        ).json()["enabled"]
        is False
    )


def test_scheme_a_http_https_loopback_policy(env, monkeypatch: pytest.MonkeyPatch):
    from semantica_dataagent import rerank_config

    client, admin_token, _ = env
    headers = _headers(admin_token)
    wh_id = _create_project(client, admin_token, "WH Scheme A", "warehouse")
    _install_ok_transport(monkeypatch)

    # 1. No API key -> internal non-loopback http:// is allowed
    monkeypatch.delenv("DATAAGENT_RERANK_API_KEY", raising=False)
    r_no_key = client.put(
        "/api/v1/settings",
        headers=headers,
        json={
            "values": {
                "rerank_url": "http://internal.rerank.local/v1/rerank",
                "rerank_model": "m1",
            }
        },
    )
    assert r_no_key.status_code == 200, r_no_key.text
    assert (
        client.get(f"/api/v1/projects/{wh_id}/rerank", headers=headers).json()[
            "platform_configured"
        ]
        is True
    )

    # Clear first before setting env secret, then test with secret configured
    client.put("/api/v1/settings", headers=headers, json={"values": {"rerank_url": ""}})
    monkeypatch.setenv("DATAAGENT_RERANK_API_KEY", "sk-prod-secret-token")

    # 2. With API key -> remote http:// rejected with 422 and 0 probe calls
    probe_calls = 0

    def fail_probe(_req):
        nonlocal probe_calls
        probe_calls += 1
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        rerank_config, "_rerank_transport", httpx.MockTransport(fail_probe)
    )
    r_bad_http = client.put(
        "/api/v1/settings",
        headers=headers,
        json={
            "values": {
                "rerank_url": "http://internal.rerank.local/v1/rerank",
                "rerank_model": "m1",
            }
        },
    )
    assert r_bad_http.status_code == 422
    with pytest.raises(ValueError, match="HTTPS"):
        rerank_config.probe_rerank_endpoint(
            rerank_config.rerank_config_from_values(
                {
                    "rerank_url": "http://internal.rerank.local/v1/rerank",
                    "rerank_model": "m1",
                },
                require_configured=True,
            ),
            api_key="sk-prod-secret-token",
        )
    assert probe_calls == 0

    # 3. With API key -> loopback http://127.0.0.1 and https:// are allowed
    _install_ok_transport(monkeypatch)
    for ok_url in ("http://127.0.0.1:9000/v1/rerank", "https://rerank.example.test"):
        resp = client.put(
            "/api/v1/settings",
            headers=headers,
            json={"values": {"rerank_url": ok_url, "rerank_model": "m1"}},
        )
        assert resp.status_code == 200, (ok_url, resp.text)
        assert (
            client.get(f"/api/v1/projects/{wh_id}/rerank", headers=headers).json()[
                "platform_configured"
            ]
            is True
        )


def test_probe_hardening_overflow_slow_stream_and_no_upstream_body_echo(
    env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):

    from semantica_dataagent import rerank_config

    client, admin_token, _ = env
    headers = _headers(admin_token)
    _configure_valid_platform(
        client,
        admin_token,
        extra={"rerank_timeout_seconds": "0.15"},
    )

    huge_int = "1" + ("0" * 400)
    overflow_json = (
        '{"results":[{"index":0,"relevance_score":'
        + huge_int
        + '},{"index":1,"relevance_score":0.2}]}'
    ).encode("utf-8")
    deep_json = (b"[" * 1500) + b"0" + (b"]" * 1500)
    oversized_json = b'{"results": [], "pad": "' + (b"x" * 1_048_600) + b'"}'

    for bad_bytes in (overflow_json, deep_json, oversized_json):
        monkeypatch.setattr(
            rerank_config,
            "_rerank_transport",
            httpx.MockTransport(lambda _r, b=bad_bytes: httpx.Response(200, content=b)),
        )
        resp = client.put(
            "/api/v1/projects/default/rerank",
            headers=headers,
            json={"enabled": True},
        )
        assert resp.status_code == 502

    # Upstream error body echoing probe query or arbitrary sensitive details must NOT appear in logs/detail
    upstream_leak = f"UPSTREAM_ERR_{rerank_config.PROBE_QUERY}_SECRET_BODY"
    monkeypatch.setattr(
        rerank_config,
        "_rerank_transport",
        httpx.MockTransport(
            lambda _r: httpx.Response(500, json={"error": {"message": upstream_leak}})
        ),
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=rerank_config.LOGGER.name):
        err_resp = client.put(
            "/api/v1/projects/default/rerank",
            headers=headers,
            json={"enabled": True},
        )
    assert err_resp.status_code == 502
    assert err_resp.json()["detail"] == "重排服务返回 HTTP 500"
    assert upstream_leak not in err_resp.text
    assert rerank_config.PROBE_QUERY not in err_resp.text
    for rec in caplog.records:
        msg = rec.getMessage()
        assert upstream_leak not in msg
        assert rerank_config.PROBE_QUERY not in msg

    # Slow trickle streaming response exceeding total deadline -> 503 timeout
    class _SlowProbeStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(5):
                await asyncio.sleep(0.06)
                yield b'{"results":[]}'

    monkeypatch.setattr(
        rerank_config,
        "_rerank_transport",
        httpx.MockTransport(lambda _r: httpx.Response(200, stream=_SlowProbeStream())),
    )
    timed_out = client.put(
        "/api/v1/projects/default/rerank",
        headers=headers,
        json={"enabled": True},
    )
    assert timed_out.status_code == 503


def test_access_log_redacts_search_query_and_settings_probe_binding(
    env, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent import rerank_api, rerank_config
    from semantica_dataagent.app import _RedactDownloadAccess

    # 1. Access log filter must strip query string on /api/v1/search?
    filt = _RedactDownloadAccess()
    rec = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        (
            "127.0.0.1:1234",
            "GET",
            "/api/v1/search?query=秘密口径&scope=docs",
            "1.1",
            200,
        ),
        None,
    )
    assert filt.filter(rec) is True
    assert rec.args[2] == "/api/v1/search?[redacted]"
    assert "秘密口径" not in rec.getMessage()

    client, admin_token, _ = env
    headers = _headers(admin_token)
    wh_id = _create_project(client, admin_token, "WH Config Bind", "warehouse")
    _configure_valid_platform(client, admin_token, model="model-v1")

    # 2. Racing platform config change during enable probe -> 409 and project stays disabled
    def racing_probe(_config, **_kw):
        client.put(
            "/api/v1/settings",
            headers=headers,
            json={"values": {"rerank_model": "model-v2"}},
        )

    monkeypatch.setattr(rerank_api, "probe_rerank_endpoint", racing_probe)
    raced = client.put(
        f"/api/v1/projects/{wh_id}/rerank",
        headers=headers,
        json={"enabled": True},
    )
    assert raced.status_code == 409
    assert (
        client.get(f"/api/v1/projects/{wh_id}/rerank", headers=headers).json()[
            "enabled"
        ]
        is False
    )

    # Restore real probe and enable wh_id cleanly
    monkeypatch.setattr(
        rerank_api, "probe_rerank_endpoint", rerank_config.probe_rerank_endpoint
    )
    _install_ok_transport(monkeypatch)
    enabled = client.put(
        f"/api/v1/projects/{wh_id}/rerank",
        headers=headers,
        json={"enabled": True},
    )
    assert enabled.status_code == 200

    # Archived projects keep their switch when restored, so their settings still require a probe.
    assert (
        client.post(f"/api/v1/projects/{wh_id}/archive", headers=headers).status_code
        == 200
    )
    monkeypatch.setattr(
        rerank_config,
        "_rerank_transport",
        httpx.MockTransport(lambda _r: httpx.Response(502, json={"error": "bad"})),
    )
    bad_update = client.put(
        "/api/v1/settings",
        headers=headers,
        json={"values": {"rerank_url": "https://broken.example.test"}},
    )
    assert bad_update.status_code == 502
    assert (
        client.get("/api/v1/settings", headers=headers).json()["rerank_url"]
        == "https://rerank.example.test"
    )

    _install_ok_transport(monkeypatch)
    good_update = client.put(
        "/api/v1/settings",
        headers=headers,
        json={"values": {"rerank_url": "https://new-good.example.test"}},
    )
    assert good_update.status_code == 200
    assert (
        client.get("/api/v1/settings", headers=headers).json()["rerank_url"]
        == "https://new-good.example.test"
    )
