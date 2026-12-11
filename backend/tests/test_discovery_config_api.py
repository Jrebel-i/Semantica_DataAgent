"""REST & project_context tests for project discovery config (#303)."""

from __future__ import annotations

import json
import threading

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient


@pytest.fixture
def initialized_app(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("DATAAGENT_AGENT_MODE", "local")
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    return app, initialize()


@pytest.fixture
def env(initialized_app):
    app, admin_token = initialized_app
    with TestClient(app) as client:
        yield client, admin_token


@pytest.fixture
def lifespan_discovery_scheduler(monkeypatch):
    from semantica_dataagent import discovery_scheduler

    scheduler = discovery_scheduler.DiscoveryScheduler()
    monkeypatch.setattr(discovery_scheduler, "discovery_scheduler", scheduler)
    yield
    scheduler.stop()


def _discovery_scheduler_threads():
    return [
        thread
        for thread in threading.enumerate()
        if thread.name == "dataagent-discovery-scheduler"
    ]


def test_lifespan_starts_discovery_scheduler(
    initialized_app, lifespan_discovery_scheduler
):
    app, _ = initialized_app
    assert _discovery_scheduler_threads() == []
    with TestClient(app):
        threads = _discovery_scheduler_threads()
        assert len(threads) == 1
        assert threads[0].is_alive()


def test_lifespan_stops_discovery_scheduler(
    initialized_app, lifespan_discovery_scheduler
):
    app, _ = initialized_app
    with TestClient(app):
        threads = _discovery_scheduler_threads()
        assert len(threads) == 1
    assert not threads[0].is_alive()


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_token(
    client: TestClient, admin_token: str, name: str, projects: list[dict]
) -> tuple[str, str]:
    resp = client.post(
        "/api/v1/tokens",
        headers=_headers(admin_token),
        json={"name": name, "role": "user", "projects": projects},
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    return data["id"], data["token"]


def _create_project(
    client: TestClient, admin_token: str, name: str, project_type: str = "warehouse"
) -> str:
    resp = client.post(
        "/api/v1/projects",
        headers=_headers(admin_token),
        json={"name": name, "type": project_type},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def test_discovery_config_unset_returns_explicit_defaults(env):
    client, admin_token = env
    from semantica_dataagent import project_context

    resp = client.get(
        "/api/v1/projects/default/discovery-config",
        headers=_headers(admin_token),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["preset"] == "doris_audit_log"
    assert data["source_table"] == "__internal_schema.audit_log"
    assert data["sql_column"] == "stmt"
    assert data["status_column"] == "state"
    assert data["time_column"] == "time"
    assert data["database_column"] == "db"
    assert data["caller_column"] == "user"
    assert data["dialect_column"] is None
    assert data["success_statuses"] == ["EOF", "OK"]
    assert data["extra_filters"] == [["is_query", "=", 1]]
    assert data["presets"]["doris_audit_log"]["extra_filters"] == [["is_query", "=", 1]]
    assert data["lookback_days"] == 7
    assert data["max_queries"] == 5000
    assert data["min_frequency"] == 3
    assert data["max_fk_candidates"] == 20
    assert data["sample_limit"] == 1000
    assert data["min_inclusion_ratio"] == 0.8
    assert data["probe_timeout_seconds"] == 30
    assert data["probe_concurrency"] == 2
    assert data["provider_id"] is None
    assert data["model"] is None
    assert data["schedule_cron"] is None
    assert data["timezone"] == "Asia/Shanghai"
    assert data["schedule_enabled"] is False
    assert set(data["presets"]) == {
        "doris_audit_log",
        "dtb_tracking_table",
        "dtb_execute_query_audit",
    }

    # Verify direct project_context entry point matches REST output
    ctx_cfg = project_context.discovery_config("default")
    for key, val in ctx_cfg.items():
        if key != "doc_source_categories":
            assert data[key] == val
    assert data["doc_source_categories"] == ["*"]


@pytest.mark.parametrize(
    "schedule",
    [
        {"schedule_enabled": True},
        {"schedule_enabled": True, "schedule_cron": None},
        {"schedule_cron": "  "},
        {"schedule_cron": "08:00"},
        {"schedule_cron": "60 8 * * *"},
        {"schedule_cron": "* * * * * *"},
        {"timezone": "invalid/zone"},
    ],
)
def test_discovery_schedule_rejects_invalid_config(env, schedule):
    client, admin_token = env
    response = client.put(
        "/api/v1/projects/default/discovery-config",
        headers=_headers(admin_token),
        json=schedule,
    )
    assert response.status_code == 422, response.text


def test_discovery_schedule_config_preserves_values_on_legacy_put(env):
    client, admin_token = env
    url = "/api/v1/projects/default/discovery-config"
    headers = _headers(admin_token)
    schedule = {
        "schedule_cron": "15 3 * * *",
        "timezone": "America/New_York",
        "schedule_enabled": True,
    }
    for body in (schedule, {"lookback_days": 14}):
        response = client.put(url, headers=headers, json=body)
        assert response.status_code == 200, response.text
        assert {key: response.json()[key] for key in schedule} == schedule

    response = client.put(url, headers=headers, json={"schedule_cron": None})
    assert response.status_code == 422, response.text
    response = client.put(
        url, headers=headers, json={"schedule_enabled": False, "schedule_cron": None}
    )
    assert response.status_code == 200, response.text
    saved = client.get(url, headers=headers).json()
    assert saved["schedule_enabled"] is False
    assert saved["schedule_cron"] is None
    assert saved["timezone"] == "America/New_York"


def test_discovery_config_legacy_project_uses_doris_filter_default(env):
    from semantica_dataagent import project_context
    from semantica_dataagent.db import sessions

    client, admin_token = env
    project = _create_project(client, admin_token, "legacy")
    with sessions().begin() as db:
        for key in (
            project_context.DISCOVERY_PRESET_KEY,
            project_context.DISCOVERY_PRESET_VERSION_KEY,
        ):
            project_context.write_discovery_setting(db, project, key, None)

    config = project_context.discovery_config(project)
    assert config["fetch_timeout_seconds"] == 90
    assert config["preset"] == "doris_audit_log"
    assert config["extra_filters"] == [["is_query", "=", 1]]

    with sessions().begin() as db:
        project_context.write_discovery_setting(
            db, project, project_context.DISCOVERY_EXTRA_FILTERS_KEY, "[]"
        )
    assert project_context.discovery_config(project)["extra_filters"] == []


def test_discovery_config_preset_switch_custom_override_and_audit(env):
    client, admin_token = env

    # Switch to dtb_tracking_table preset without overriding columns -> auto-applies preset defaults
    resp = client.put(
        "/api/v1/projects/default/discovery-config",
        headers=_headers(admin_token),
        json={"preset": "dtb_tracking_table", "lookback_days": 14, "max_queries": 1200},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["preset"] == "dtb_tracking_table"
    assert data["source_table"] == "mysql.data_tool_box_emr.query_history"
    assert data["sql_column"] == "query_sql"
    assert data["status_column"] == "status"
    assert data["time_column"] == "create_time"
    assert data["database_column"] == "database_name"
    assert data["caller_column"] == "user_name"
    assert data["dialect_column"] == "engine_type"
    assert data["success_statuses"] == ["SUCCESS", "SUCCEEDED", "FINISHED"]
    assert data["lookback_days"] == 14
    assert data["max_queries"] == 1200

    # Customize table/columns and explicitly clear optional dialect_column
    resp2 = client.put(
        "/api/v1/projects/default/discovery-config",
        headers=_headers(admin_token),
        json={
            "source_table": "analytics.custom_query_log",
            "sql_column": "raw_sql",
            "dialect_column": "",
            "success_statuses": ["DONE", "DONE", "OK"],
            "min_frequency": 5,
            "max_fk_candidates": 0,
            "sample_limit": 2500,
            "min_inclusion_ratio": 0.9,
            "probe_timeout_seconds": 60,
            "fetch_timeout_seconds": 300,
            "probe_concurrency": 1,
        },
    )
    assert resp2.status_code == 200, resp2.text
    data2 = resp2.json()
    assert data2["preset"] == "dtb_tracking_table"
    assert data2["source_table"] == "analytics.custom_query_log"
    assert data2["sql_column"] == "raw_sql"
    assert data2["dialect_column"] is None
    assert data2["success_statuses"] == ["DONE", "OK"]
    assert data2["min_frequency"] == 5
    assert data2["max_fk_candidates"] == 0
    assert data2["sample_limit"] == 2500
    assert data2["min_inclusion_ratio"] == 0.9
    assert data2["probe_timeout_seconds"] == 60
    assert data2["fetch_timeout_seconds"] == 300
    assert data2["probe_concurrency"] == 1

    # Persisted reload preserves cleared optional column
    reloaded = client.get(
        "/api/v1/projects/default/discovery-config",
        headers=_headers(admin_token),
    )
    assert reloaded.status_code == 200
    assert reloaded.json()["dialect_column"] is None
    assert reloaded.json()["source_table"] == "analytics.custom_query_log"

    # ProjectAudit recorded both updates
    audits = client.get(
        "/api/v1/projects/default/audit",
        headers=_headers(admin_token),
    )
    assert audits.status_code == 200
    discovery_audits = [
        item for item in audits.json() if item["action"] == "project.discovery_config"
    ]
    assert len(discovery_audits) == 2
    assert discovery_audits[0]["detail"]["source_table"] == "analytics.custom_query_log"


@pytest.mark.parametrize(
    "payload",
    [
        {"unknown_extra_field": 1},
        {"preset": "unknown_preset"},
        {"preset": None},
        {"source_table": "audit_log; DROP TABLE users"},
        {"source_table": "db.tbl WHERE 1=1"},
        {"source_table": "a.b.c.d"},
        {"source_table": "db.`audit_log`"},
        {"source_table": ""},
        {"source_table": None},
        {"sql_column": "stmt; --"},
        {"sql_column": "stmt "},
        {"status_column": "state' OR '1'='1"},
        {"time_column": "123invalid"},
        {"caller_column": "user name"},
        {"database_column": "db;select 1"},
        {"success_statuses": []},
        {"success_statuses": None},
        {"success_statuses": ["EOF", "OK'; DROP TABLE x--"]},
        {"success_statuses": ["has space"]},
        {"success_statuses": ['a"b']},
        {"lookback_days": 0},
        {"lookback_days": 91},
        {"lookback_days": True},
        {"max_queries": 49},
        {"max_queries": 20001},
        {"min_frequency": 0},
        {"min_frequency": 501},
        {"max_fk_candidates": -1},
        {"max_fk_candidates": 51},
        {"sample_limit": 99},
        {"sample_limit": 5001},
        {"min_inclusion_ratio": 0.49},
        {"min_inclusion_ratio": 1.01},
        {"probe_timeout_seconds": 4},
        {"probe_timeout_seconds": 121},
        {"fetch_timeout_seconds": 4},
        {"fetch_timeout_seconds": 301},
        {"probe_concurrency": 0},
        {"probe_concurrency": 3},
    ],
)
def test_discovery_config_rejects_injection_bounds_and_extra_fields(env, payload):
    client, admin_token = env
    resp = client.put(
        "/api/v1/projects/default/discovery-config",
        headers=_headers(admin_token),
        json=payload,
    )
    assert resp.status_code == 422, (
        f"Expected 422 for {payload!r}, got {resp.status_code}: {resp.text}"
    )


@pytest.mark.parametrize("timeout", [True, False])
def test_discovery_config_rejects_boolean_fetch_timeout(env, timeout):
    client, admin_token = env
    response = client.put(
        "/api/v1/projects/default/discovery-config",
        headers=_headers(admin_token),
        json={"fetch_timeout_seconds": timeout},
    )

    assert response.status_code == 422, response.text
    (error,) = response.json()["detail"]
    assert error["loc"] == ["body", "fetch_timeout_seconds"]
    assert "整数参数不接受布尔值" in error["msg"]


def test_discovery_config_provider_model_validation(env):
    client, admin_token = env
    from semantica_dataagent.db import Provider, sessions

    with sessions().begin() as db:
        db.add(
            Provider(
                id="prov-1",
                name="TestProvider",
                type="openai-completions",
                base_url="http://127.0.0.1:9999/v1",
                models=json.dumps(["gpt-4o-mini", "gpt-4.1"]),
            )
        )

    # Model without provider_id -> 422
    r1 = client.put(
        "/api/v1/projects/default/discovery-config",
        headers=_headers(admin_token),
        json={"model": "gpt-4o-mini"},
    )
    assert r1.status_code == 422

    # Unknown provider_id -> 422
    r2 = client.put(
        "/api/v1/projects/default/discovery-config",
        headers=_headers(admin_token),
        json={"provider_id": "missing-prov", "model": "gpt-4o-mini"},
    )
    assert r2.status_code == 422

    # Model not in provider.models -> 422
    r3 = client.put(
        "/api/v1/projects/default/discovery-config",
        headers=_headers(admin_token),
        json={"provider_id": "prov-1", "model": "not-configured"},
    )
    assert r3.status_code == 422

    # Valid provider + model -> 200
    r4 = client.put(
        "/api/v1/projects/default/discovery-config",
        headers=_headers(admin_token),
        json={"provider_id": "prov-1", "model": "gpt-4o-mini"},
    )
    assert r4.status_code == 200, r4.text
    assert r4.json()["provider_id"] == "prov-1"
    assert r4.json()["model"] == "gpt-4o-mini"

    # Clearing provider_id also clears model cleanly
    r5 = client.put(
        "/api/v1/projects/default/discovery-config",
        headers=_headers(admin_token),
        json={"provider_id": None},
    )
    assert r5.status_code == 200, r5.text
    assert r5.json()["provider_id"] is None
    assert r5.json()["model"] is None


def test_discovery_config_permissions_archived_and_document_boundaries(env):
    client, admin_token = env

    wh_id = _create_project(client, admin_token, "数仓项目A", "warehouse")
    doc_id = _create_project(client, admin_token, "文档项目B", "document")

    proj_admin_id, proj_admin_tok = _create_token(
        client, admin_token, "proj-admin", [{"project_id": wh_id, "role": "admin"}]
    )
    _, member_tok = _create_token(
        client, admin_token, "proj-member", [{"project_id": wh_id, "role": "member"}]
    )
    _, outsider_tok = _create_token(client, admin_token, "outsider", [])

    # Plain project_manager lacks discovery.manage (#514); explicit grant unlocks GET & PUT
    assert (
        client.get(
            f"/api/v1/projects/{wh_id}/discovery-config",
            headers=_headers(proj_admin_tok),
        ).status_code
        == 403
    )
    disc_role = client.post(
        "/api/v1/admin/roles",
        headers=_headers(admin_token),
        json={
            "name": "DiscoveryOps",
            "scope": "project",
            "permissions": ["project.read", "discovery.manage"],
        },
    ).json()
    assert (
        client.put(
            f"/api/v1/projects/{wh_id}/members/{proj_admin_id}",
            headers=_headers(admin_token),
            json={"role_ids": ["project_manager", disc_role["id"]]},
        ).status_code
        == 200
    )

    # Project admin with discovery.manage can GET & PUT
    assert (
        client.get(
            f"/api/v1/projects/{wh_id}/discovery-config",
            headers=_headers(proj_admin_tok),
        ).status_code
        == 200
    )
    assert (
        client.put(
            f"/api/v1/projects/{wh_id}/discovery-config",
            headers=_headers(proj_admin_tok),
            json={"lookback_days": 10},
        ).status_code
        == 200
    )

    # Regular member gets 403
    assert (
        client.get(
            f"/api/v1/projects/{wh_id}/discovery-config",
            headers=_headers(member_tok),
        ).status_code
        == 403
    )
    assert (
        client.put(
            f"/api/v1/projects/{wh_id}/discovery-config",
            headers=_headers(member_tok),
            json={"lookback_days": 12},
        ).status_code
        == 403
    )

    # Outsider and nonexistent project both return 404
    assert (
        client.get(
            f"/api/v1/projects/{wh_id}/discovery-config",
            headers=_headers(outsider_tok),
        ).status_code
        == 404
    )
    assert (
        client.put(
            f"/api/v1/projects/{wh_id}/discovery-config",
            headers=_headers(outsider_tok),
            json={"lookback_days": 12},
        ).status_code
        == 404
    )
    assert (
        client.get(
            "/api/v1/projects/nonexistent99/discovery-config",
            headers=_headers(admin_token),
        ).status_code
        == 404
    )

    # Document project returns 422 for both GET and PUT
    doc_get = client.get(
        f"/api/v1/projects/{doc_id}/discovery-config",
        headers=_headers(admin_token),
    )
    assert doc_get.status_code == 422, doc_get.text
    doc_put = client.put(
        f"/api/v1/projects/{doc_id}/discovery-config",
        headers=_headers(admin_token),
        json={"lookback_days": 10},
    )
    assert doc_put.status_code == 422, doc_put.text

    # Archived warehouse project: GET 200 (read-only), PUT 409
    arch = client.post(
        f"/api/v1/projects/{wh_id}/archive",
        headers=_headers(admin_token),
    )
    assert arch.status_code == 200, arch.text

    arch_get = client.get(
        f"/api/v1/projects/{wh_id}/discovery-config",
        headers=_headers(proj_admin_tok),
    )
    assert arch_get.status_code == 200, arch_get.text
    assert arch_get.json()["lookback_days"] == 10

    arch_put = client.put(
        f"/api/v1/projects/{wh_id}/discovery-config",
        headers=_headers(proj_admin_tok),
        json={"lookback_days": 15},
    )
    assert arch_put.status_code == 409, arch_put.text
    assert "项目已归档" in arch_put.json()["detail"]


def test_discovery_config_provider_model_used_by_project_discovery_run_trigger(
    env, monkeypatch: pytest.MonkeyPatch
):
    client, admin_token = env
    monkeypatch.setenv("GATEWAY_AGENT_KEY", "fixture-history-key")
    from semantica_dataagent import discovery_runner, project_context
    from semantica_dataagent.crypto import encrypt
    from semantica_dataagent.db import (
        PersonalDtbToken,
        Provider,
        User,
        digest,
        sessions,
    )

    with sessions().begin() as db:
        owner_id = (
            db.query(User)
            .filter_by(credential_digest=digest(admin_token))
            .one_or_none()
            .id
        )
        db.add(
            PersonalDtbToken(owner_id=owner_id, encrypted_token=encrypt("tok-cfg-run"))
        )
        project_context.upsert_plugin_config(
            db,
            "executor",
            "dtb_ai_gateway",
            True,
            {"base_url": "http://dtb.local", "timeout_seconds": 30},
        )
        db.add(
            Provider(
                id="prov-cfg",
                name="CfgProvider",
                type="openai-completions",
                base_url="http://llm-cfg.local/v1",
                models=json.dumps(["gpt-4o-mini", "gpt-4.1"]),
            )
        )

    monkeypatch.setattr(
        discovery_runner, "execute_discovery_run", lambda run_id, **kwargs: None
    )

    cfg_resp = client.put(
        "/api/v1/projects/default/discovery-config",
        headers=_headers(admin_token),
        json={"provider_id": "prov-cfg", "model": "gpt-4o-mini"},
    )
    assert cfg_resp.status_code == 200, cfg_resp.text

    # Trigger without explicit provider_id/model -> inherits discovery-config
    r1 = client.post(
        "/api/v1/projects/default/discovery/runs",
        headers=_headers(admin_token),
        json={"top_templates": 10},
    )
    assert r1.status_code == 202, r1.text
    d1 = r1.json()
    assert d1["config_snapshot"]["provider_id"] == "prov-cfg"
    assert d1["config_snapshot"]["model"] == "gpt-4o-mini"
    assert d1["top_templates"] == 10
    assert d1["enable_fk_probing"] is False

    # Mark first run completed so second run can be triggered with model-only override
    from semantica_dataagent.db import DiscoveryRun

    with sessions().begin() as db:
        db.get(DiscoveryRun, d1["id"]).status = "completed"

    r2 = client.post(
        "/api/v1/projects/default/discovery/runs",
        headers=_headers(admin_token),
        json={"model": "gpt-4.1"},
    )
    assert r2.status_code == 202, r2.text
    assert r2.json()["config_snapshot"]["provider_id"] == "prov-cfg"
    assert r2.json()["config_snapshot"]["model"] == "gpt-4.1"


def test_dtb_audit_preset_is_pinned_at_project_creation(env):
    from semantica_dataagent.db import ProjectSetting, sessions

    client, token = env
    project = _create_project(client, token, "New audit project")
    with sessions()() as db:
        preset = db.get(ProjectSetting, (project, "discovery_preset"))
        assert preset is not None and preset.value == "dtb_execute_query_audit"
        assert (
            db.get(ProjectSetting, (project, "discovery_preset_version")).value == "1"
        )
        assert db.get(ProjectSetting, ("default", "discovery_preset")) is None
    response = client.get(
        f"/api/v1/projects/{project}/discovery-config", headers=_headers(token)
    )
    assert response.json()["exclude_sources"] == [
        "ai-gov",
        "codex",
        "codex-skill",
        "probe",
        "fx-alert-checker",
    ]


def test_discovery_filter_switch_round_trip_and_rejects_corrupt_settings(env):
    from datetime import UTC, datetime

    import sqlglot
    from semantica_dataagent import discovery_executor, project_context
    from semantica_dataagent.db import ProjectSetting, sessions
    from sqlglot import exp

    client, token = env
    path = "/api/v1/projects/default/discovery-config"
    headers = _headers(token)
    original = client.get(path, headers=headers).json()
    now = datetime(2026, 11, 19, tzinfo=UTC)
    original_sql = discovery_executor.build_query_history_sql(original, now=now)
    updated = client.put(
        path,
        headers=headers,
        json={
            "preset": "dtb_execute_query_audit",
            "exclude_sources": [],
            "extra_filters": [["query_entry", "=", "dtb-data-query"]],
        },
    )
    assert updated.status_code == 200, updated.text
    persisted = client.get(path, headers=headers).json()
    assert persisted["extra_filters"] == [["query_entry", "=", "dtb-data-query"]]
    assert persisted["exclude_sources"] == []
    sql = discovery_executor.build_query_history_sql(persisted, now=now)
    assert (
        sqlglot.parse_one(sql, read="doris").find(exp.Table).name
        == "ods_bd_dtb_execute_query"
    )

    with sessions().begin() as db:
        db.get(
            ProjectSetting, ("default", "discovery_extra_filters")
        ).value = "[invalid"
    assert client.get(path, headers=headers).status_code == 422
    with pytest.raises(ValueError, match="extra_filters"):
        project_context.discovery_config("default")

    rolled_back = client.put(path, headers=headers, json={"preset": "doris_audit_log"})
    assert rolled_back.status_code == 200, rolled_back.text
    restored = client.get(path, headers=headers).json()
    assert restored["extra_filters"] == [["is_query", "=", 1]]
    assert restored["exclude_sources"] == []
    assert discovery_executor.build_query_history_sql(restored, now=now) == original_sql


@pytest.mark.parametrize(
    "payload",
    [
        {"extra_filters": ["user = 'codex'"]},
        {"extra_filters": [["user) OR 1=1", "=", "codex"]]},
        {"extra_filters": [["user", "unknown", "codex"]]},
        {"extra_filters": [["user", "IN", [False]]]},
        {"extra_filters": None},
        {"exclude_sources": None},
        {"exclude_sources": [1]},
        {"exclude_sources": [" "]},
        {"exclude_sources": ["x"] * 21},
        {"caller_column": None, "exclude_sources": ["codex"]},
    ],
)
def test_discovery_config_rejects_invalid_filters_without_saving(env, payload):
    client, token = env
    path = "/api/v1/projects/default/discovery-config"
    headers = _headers(token)
    original = client.get(path, headers=headers).json()
    response = client.put(path, headers=headers, json=payload)
    assert response.status_code == 422, response.text
    assert client.get(path, headers=headers).json() == original


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (
            "SELECT command denied to user 'analyst' for table 'ods_bd_dtb_execute_query'",
            "permission_denied",
        ),
        (
            "Table[ods_bd_dtb_execute_query] does not exist in database[ods]",
            "table_missing",
        ),
        ("timeout", "timeout"),
        ("empty", "empty"),
        ("readable", "readable"),
    ],
)
def test_dtb_audit_readability_is_bounded_and_never_falls_back(
    env, monkeypatch, failure, expected
):
    import json

    import httpx
    import sqlglot
    from semantica_dataagent import discovery_executor
    from semantica_dataagent.dtb_ai_gateway import DtbAiGatewayExecutor
    from sqlglot import exp

    client, token = env
    project = _create_project(client, token, "Readability audit project")
    headers = _headers(token)
    submitted = []

    def handler(request):
        if request.url.path == "/async-execute":
            submitted.append(json.loads(request.content))
            return httpx.Response(200, json={"data": {"queryKey": "fixture"}})
        assert request.url.path == "/result/fixture"
        if failure == "timeout":
            raise httpx.ReadTimeout("private upstream details")
        data = (
            {
                "progress": 1,
                "columns": [
                    {"name": name, "type": "boolean"}
                    for name in ("sql_text", "exec_status", "exec_time", "caller")
                ],
                "data": [[False, False, False, False]] if failure == "readable" else [],
            }
            if failure in {"empty", "readable"}
            else {"errorMessage": failure}
        )
        return httpx.Response(200, json={"data": {"status": "200", "data": data}})

    class FixturePlugin:
        def bind(self, _config, _token):
            return DtbAiGatewayExecutor(
                "http://fixture.local",
                "fixture-key",
                client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                retry_delays=(),
                poll_interval=0,
            )

    monkeypatch.setattr(
        discovery_executor,
        "resolve_discovery_dtb_runtime",
        lambda _owner_id, project_id: (
            (FixturePlugin(), {}, "fixture-key")
            if project_id == project
            else pytest.fail("检查请求使用了错误的项目")
        ),
    )
    path = f"/api/v1/projects/{project}/discovery-config"
    response = client.post(f"{path}/check", headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == expected
    assert ("Doris" in result["detail"]) == (expected not in {"empty", "readable"})
    assert "private upstream" not in response.text and "analyst" not in response.text
    assert len(submitted) == 1
    tree = sqlglot.parse_one(submitted[0]["sql"], read="doris")
    assert tree.find(exp.Table).name == "ods_bd_dtb_execute_query"
    assert tree.args["limit"].expression.this == "1"
    assert all(isinstance(node.this, exp.Is) for node in tree.expressions)
    assert {node.this.this.name for node in tree.expressions} == {
        "sql",
        "event_phase",
        "request_time",
        "source_service",
    }
    assert (
        client.get(path, headers=headers).json()["preset"] == "dtb_execute_query_audit"
    )


@pytest.mark.parametrize(
    ("error_name", "status"),
    [
        ("DiscoveryTokenMissingError", 400),
        ("DiscoveryAuthenticationError", 401),
        ("DiscoverySqlValidationError", 422),
        ("DiscoveryExecutorUnavailableError", 503),
    ],
)
def test_readability_check_http_failures_suggest_doris(
    env, monkeypatch, error_name, status
):
    from semantica_dataagent import discovery_executor

    client, token = env
    project = _create_project(client, token, "Readability failure")
    path = f"/api/v1/projects/{project}/discovery-config"

    async def reject(**kwargs):
        assert kwargs["config"]["preset"] == "dtb_execute_query_audit"
        raise getattr(discovery_executor, error_name)(
            "synthetic-private-upstream-detail"
        )

    monkeypatch.setattr(discovery_executor, "check_query_history_readable", reject)
    response = client.post(f"{path}/check", headers=_headers(token))
    assert response.status_code == status
    assert "管理员可改选 Doris 审计日志预设" in response.json()["detail"]
    assert "synthetic-private-upstream-detail" not in response.text
    assert (
        client.get(path, headers=_headers(token)).json()["preset"]
        == "dtb_execute_query_audit"
    )


def test_document_project_concepts_are_read_only(env, monkeypatch):
    from semantica_dataagent import concept_api, knowledge
    from semantica_dataagent.semantic_overrides import run_l1_gate

    client, token = env
    project = _create_project(client, token, "文档概念", "document")
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(knowledge, "execute", lambda *args: [{"total": 0}])
    monkeypatch.setattr(
        concept_api,
        "get_concept_detail",
        lambda scope, ref, **kwargs: concept_api.ConceptDetail(
            ref=ref,
            name="订单",
            source="overrides",
            maps_to=[],
            metrics=[],
            documents=[],
        ),
    )
    response = client.get(
        "/api/v1/concepts", params={"project": project}, headers=_headers(token)
    )
    assert response.status_code == 200, response.text
    detail = client.get(
        "/api/v1/concepts/concept:orders",
        params={"project": project},
        headers=_headers(token),
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["maps_to"] == []
    gate = run_l1_gate(
        target="concept:orders",
        patch="",
        reason="test",
        structured_patch={"version": 1, "concepts": {"orders": {"name": "订单"}}},
        target_kind="override",
        project_id=project,
    )
    assert not gate.passed
    assert any("Document project" in error for error in gate.errors)
