"""Tests for controlled AST SQL builder, personal AI Gov Dev Key execution, and QueryAudit (#303)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from itertools import pairwise

import httpx
import pytest
import sqlglot
from cryptography.fernet import Fernet
from sqlglot import exp


@pytest.fixture
def db_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    from semantica_dataagent.cli import initialize
    from semantica_dataagent.db import User, digest, sessions

    admin_token = initialize()
    with sessions()() as db:
        owner_id = (
            db.query(User)
            .filter_by(credential_digest=digest(admin_token))
            .one_or_none()
            .id
        )
    return owner_id, admin_token


def _save_personal_token(owner_id: str, plaintext: str) -> None:
    from semantica_dataagent.crypto import encrypt
    from semantica_dataagent.db import PersonalDtbToken, sessions

    with sessions().begin() as db:
        row = db.get(PersonalDtbToken, owner_id)
        if row is None:
            db.add(
                PersonalDtbToken(owner_id=owner_id, encrypted_token=encrypt(plaintext))
            )
        else:
            row.encrypted_token = encrypt(plaintext)


def _enable_dtb_executor(
    base_url: str = "http://dtb.local", timeout_seconds: int = 30
) -> None:
    from semantica_dataagent import project_context
    from semantica_dataagent.db import sessions

    with sessions().begin() as db:
        project_context.upsert_plugin_config(
            db,
            "executor",
            "dtb_ai_gateway",
            True,
            {
                "base_url": base_url,
                "row_limit": 5000,
                "download_limit": 20000,
                "timeout_seconds": timeout_seconds,
            },
        )


def test_build_query_history_sql_uses_ast_with_time_bound_and_limit():
    from semantica_dataagent import discovery_executor, project_context

    cfg = {
        **project_context.DISCOVERY_PRESETS["doris_audit_log"],
        "lookback_days": 7,
        "max_queries": 1500,
    }
    now = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
    sql = discovery_executor.build_query_history_sql(
        cfg, now=now, database_filter=["shop", "dw"]
    )
    tree = sqlglot.parse_one(sql, read="doris")
    assert isinstance(tree, exp.Select)
    # Mandatory LIMIT
    limit_node = tree.args.get("limit")
    assert limit_node is not None
    assert int(limit_node.expression.this) == 1500
    # Mandatory time lower-bound predicate
    gtes = list(tree.find_all(exp.GTE))
    assert any(
        isinstance(g.this, exp.Column)
        and g.this.name == "time"
        and isinstance(g.expression, exp.Literal)
        and g.expression.this == "2026-11-12 12:00:00"
        for g in gtes
    ), sql
    # Status and database IN filters
    ins = list(tree.find_all(exp.In))
    assert len(ins) == 2, sql
    assert "__internal_schema" in sql and "audit_log" in sql


def test_build_query_history_sql_single_status_and_three_part_table():
    from semantica_dataagent import discovery_executor, project_context

    cfg = {
        **project_context.DISCOVERY_PRESETS["dtb_tracking_table"],
        "success_statuses": ["SUCCESS"],
        "caller_column": None,
        "dialect_column": None,
        "lookback_days": 3,
        "max_queries": 200,
    }
    sql = discovery_executor.build_query_history_sql(
        cfg, now=datetime(2026, 11, 19, 0, 0, 0, tzinfo=UTC)
    )
    tree = discovery_executor.ensure_readonly_select_sql(sql, require_limit=True)
    assert isinstance(tree, exp.Select)
    assert "mysql" in sql and "data_tool_box_emr" in sql and "query_history" in sql
    assert "`caller`" not in sql and "`dialect`" not in sql
    assert "2026-11-16 00:00:00" in sql


@pytest.mark.parametrize(
    ("preset", "expected_sql"),
    [
        (
            "dtb_tracking_table",
            (
                "SELECT `query_sql` AS `sql_text`, `status` AS `exec_status`, "
                "`create_time` AS `exec_time`, `database_name` AS `database_name`, "
                "`user_name` AS `caller`, `engine_type` AS `dialect` "
                "FROM `mysql`.`data_tool_box_emr`.`query_history` "
                "WHERE `create_time` >= '2026-11-12 00:00:00' "
                "AND `status` IN ('SUCCESS', 'SUCCEEDED', 'FINISHED') "
                "ORDER BY `create_time` DESC LIMIT 5000"
            ),
        ),
        (
            "dtb_execute_query_audit",
            (
                "SELECT `sql` AS `sql_text`, `event_phase` AS `exec_status`, "
                "`request_time` AS `exec_time`, `source_service` AS `caller` "
                "FROM `hive`.`ods`.`ods_bd_dtb_execute_query` "
                "WHERE (((`request_time` >= '2026-11-12 00:00:00' "
                "AND `event_phase` = 'end') AND `day_num` >= '20261112' "
                "AND `day_num` <= '20261119' AND (`error_message` IS NULL "
                "OR CHAR_LENGTH(`error_message`) = 0)) AND `query_entry` = 'dtb-data-query') "
                "AND (`source_service` IS NULL OR NOT `source_service` IN "
                "('ai-gov', 'codex', 'codex-skill', 'probe', 'fx-alert-checker')) "
                "ORDER BY `request_time` DESC LIMIT 5000"
            ),
        ),
    ],
)
def test_dtb_presets_generate_original_sql(preset, expected_sql):
    from semantica_dataagent import discovery_executor, project_context

    config = project_context.discovery_presets()[preset]
    assert (
        discovery_executor.build_query_history_sql(
            config, now=datetime(2026, 11, 19, tzinfo=UTC)
        )
        == expected_sql
    )


@pytest.mark.parametrize(
    ("sql_column", "max_queries"),
    [("stmt", 5000), ("query_text", 50)],
    ids=["eligible-rows", "handshakes-before-limit"],
)
def test_doris_audit_query_filters_before_limit(sql_column, max_queries):
    import sqlite3
    from contextlib import closing

    from semantica_dataagent import discovery_executor, project_context

    config = {
        **project_context.discovery_presets()["doris_audit_log"],
        "source_table": "audit_log",
        "sql_column": sql_column,
        "max_queries": max_queries,
    }
    sql = discovery_executor.build_query_history_sql(
        config, now=datetime(2026, 11, 19, tzinfo=UTC)
    )
    tree = sqlglot.parse_one(sql, read="doris")
    analysis = [
        "/* dashboard */ SELECT @@session.time_zone, COUNT(*) FROM orders",
        "/* mysql-connector report */ SELECT SUM(amount) FROM orders",
        "SELECT @@session.time_zone, SUM(amount) FROM orders",
        *(f"SELECT COUNT(*) FROM orders WHERE day = {day}" for day in range(1, 48)),
    ]
    rows = [
        (
            f"/* mysql-connector-java */ SELECT @@session.autocommit AS value_{i}",
            "EOF",
            f"2026-11-18 12:01:{i:02}",
            1,
        )
        for i in range(51)
    ]
    rows.extend(
        (stmt, "OK", f"2026-11-18 12:00:{59 - i:02}", 1)
        for i, stmt in enumerate(analysis)
    )
    rows.extend(
        [
            ("INSERT INTO orders VALUES (1)", "OK", "2026-11-18 12:02:00", 0),
            (None, "EOF", "2026-11-18 12:02:01", 1),
        ]
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            f"CREATE TABLE audit_log ({sql_column}, state, time, is_query, db, user)"
        )
        db.executemany(
            f"INSERT INTO audit_log ({sql_column}, state, time, is_query) VALUES (?, ?, ?, ?)",
            rows,
        )
        selected = [row[0] for row in db.execute(tree.sql(dialect="sqlite"))]

    assert selected == analysis


@pytest.mark.parametrize(
    "bad_overrides",
    [
        {"source_table": "audit_log; DROP TABLE users"},
        {"source_table": "a.b.c.d"},
        {"sql_column": "stmt FROM dual; --"},
        {"status_column": "state' OR '1'='1"},
        {"time_column": "time; SELECT 1"},
        {"database_column": "db name"},
        {"caller_column": "user()"},
        {"success_statuses": []},
        {"success_statuses": ["EOF'; DELETE FROM t--"]},
        {"lookback_days": 0},
        {"lookback_days": 91},
        {"max_queries": 10},
        {"max_queries": 99999},
    ],
)
def test_build_query_history_sql_rejects_injection_and_invalid_values(bad_overrides):
    from semantica_dataagent import discovery_executor, project_context

    cfg = {
        **project_context.DISCOVERY_PRESETS["doris_audit_log"],
        "lookback_days": 7,
        "max_queries": 500,
        **bad_overrides,
    }
    with pytest.raises(discovery_executor.DiscoverySqlValidationError) as exc_info:
        discovery_executor.build_query_history_sql(cfg)
    assert exc_info.value.status_code == 422


@pytest.mark.parametrize(
    "bad_sql",
    [
        "DROP TABLE shop.orders",
        "DELETE FROM shop.orders WHERE id = 1",
        "INSERT INTO shop.orders VALUES (1)",
        "SELECT 1 LIMIT 1; DROP TABLE shop.orders",
        "SELECT * FROM shop.orders",  # missing LIMIT
        "SELECT * FROM shop.orders LIMIT 0",
        "SELECT * FROM shop.orders INTO OUTFILE '/tmp/x' LIMIT 1",
    ],
)
def test_ensure_readonly_select_sql_blocks_unsafe_statements(bad_sql):
    from semantica_dataagent import discovery_executor

    with pytest.raises(discovery_executor.DiscoverySqlValidationError) as exc_info:
        discovery_executor.ensure_readonly_select_sql(bad_sql, require_limit=True)
    assert exc_info.value.status_code == 422


def test_execute_missing_token_returns_400_and_unconfigured_executor_returns_503(
    db_env,
):
    from semantica_dataagent import discovery_executor

    owner_id, _ = db_env
    sql = "SELECT 1 AS x FROM shop.orders LIMIT 10"

    # Missing personal AI Gov Dev Key -> 400
    with pytest.raises(discovery_executor.DiscoveryTokenMissingError) as exc_400:
        asyncio.run(
            discovery_executor.execute_readonly_dtb_query(
                owner_id=owner_id, sql=sql, limit=10
            )
        )
    assert exc_400.value.status_code == 400

    # Personal token present, executor not enabled -> 503
    _save_personal_token(owner_id, "personal-secret-token-123")
    with pytest.raises(discovery_executor.DiscoveryExecutorUnavailableError) as exc_503:
        asyncio.run(
            discovery_executor.execute_readonly_dtb_query(
                owner_id=owner_id, sql=sql, limit=10
            )
        )
    assert exc_503.value.status_code == 503


@pytest.mark.parametrize("gateway_result", ["success", "auth_failed", "echoed_key"])
def test_fetch_query_history_and_query_audit_persistence(
    db_env, monkeypatch, caplog, gateway_result
):
    from semantica_dataagent import discovery_executor, project_context
    from semantica_dataagent.db import QueryAudit, sessions
    from semantica_dataagent.dtb_ai_gateway import DtbAiGatewayExecutor

    owner_id, _ = db_env
    admin_key = "fixture-history-gateway-key"
    monkeypatch.setenv("GATEWAY_AGENT_KEY", admin_key)
    _enable_dtb_executor()

    captured: dict = {}
    caplog.set_level("INFO", logger="httpx")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-Agent-Key") == admin_key
        if request.url.path == "/async-execute":
            if gateway_result == "auth_failed":
                return httpx.Response(401, json={"error": admin_key})
            if gateway_result == "echoed_key":
                return httpx.Response(
                    200, json={"data": {"queryKey": f"qk-{admin_key}"}}
                )
            captured["sql"] = request.read().decode("utf-8")
            return httpx.Response(200, json={"data": {"queryKey": "qk-1"}})
        if request.url.path == "/result/qk-1":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "status": "200",
                        "data": {
                            "progress": 1.0,
                            "columns": [
                                {"name": "sql_text", "type": "string"},
                                {"name": "exec_status", "type": "string"},
                                {"name": "exec_time", "type": "string"},
                                {"name": "database_name", "type": "string"},
                                {"name": "caller", "type": "string"},
                            ],
                            "data": [
                                [
                                    "SELECT SUM(amount) FROM shop.orders WHERE dt='2026-11-18'",
                                    "EOF",
                                    "2026-11-18 10:00:00",
                                    "shop",
                                    "analyst_a",
                                ],
                                [
                                    "SELECT 1",
                                    "ERR",  # filtered out defensively
                                    "2026-11-18 10:05:00",
                                    "shop",
                                    "analyst_b",
                                ],
                            ],
                        },
                    }
                },
            )
        return httpx.Response(400, json={"error": "unexpected poll"})

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(
        DtbAiGatewayExecutor,
        "bind",
        lambda self, params, tok: DtbAiGatewayExecutor(
            params["base_url"],
            tok,
            client=async_client,
            retry_delays=(),
            poll_interval=0,
        ),
    )

    cfg = project_context.discovery_config("default")
    call = discovery_executor.fetch_query_history(owner_id=owner_id, config=cfg)
    if gateway_result != "success":
        with pytest.raises(discovery_executor.DiscoveryExecutionError) as exc:
            asyncio.run(call)
        if gateway_result == "auth_failed":
            assert "服务账号认证失败" in str(exc.value)
        else:
            assert exc.value.category == "result"
        assert admin_key not in str(exc.value)
        assert admin_key not in caplog.text
        with sessions()() as db:
            audit = db.query(QueryAudit).one()
            assert audit.status == "failed"
            assert audit.kind == "discovery_history_service_account"
            assert admin_key not in audit.sql
        return

    fetched = asyncio.run(call)
    assert fetched.raw_row_count == 2
    assert len(fetched.records) == 1
    assert fetched.records[0].distinct_callers == 1
    assert fetched.records[0].weight == 1
    assert fetched.records[0].database == "shop"

    with sessions()() as db:
        audit = db.get(QueryAudit, fetched.audit_id)
        assert audit is not None
        assert audit.owner_id == owner_id
        assert audit.kind == "discovery_history_service_account"
        assert admin_key not in audit.sql
        assert audit.status == "succeeded"
        assert audit.row_count == 2
        assert audit.elapsed_ms >= 0
        assert audit.sql.endswith("LIMIT 5000")
        assert "UNION ALL" in audit.sql


def test_dtb_auth_401_aborts_immediately_and_scrubs_raw_errors(db_env, monkeypatch):
    from semantica_dataagent import discovery_executor
    from semantica_dataagent.db import QueryAudit, sessions
    from semantica_dataagent.dtb_ai_gateway import DtbAiGatewayExecutor

    owner_id, _ = db_env
    secret_tok = "satoken-super-secret-xyz"
    _save_personal_token(owner_id, secret_tok)
    _enable_dtb_executor()

    # 1. Real DTB HTTP 200 with body status "401" -> immediate 401 abort (single call, no retries)
    calls = {"count": 0}

    def auth_fail_handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(
            200,
            json={
                "data": {"status": "401", "message": f"invalid satoken={secret_tok}"}
            },
        )

    client1 = httpx.AsyncClient(transport=httpx.MockTransport(auth_fail_handler))
    monkeypatch.setattr(
        DtbAiGatewayExecutor,
        "bind",
        lambda self, params, tok: DtbAiGatewayExecutor(
            params["base_url"],
            tok,
            client=client1,
            retry_delays=(1, 2),
            poll_interval=0,
        ),
    )

    with pytest.raises(discovery_executor.DiscoveryAuthenticationError) as exc_401:
        asyncio.run(
            discovery_executor.execute_readonly_dtb_query(
                owner_id=owner_id,
                sql="SELECT 1 FROM shop.orders LIMIT 5",
                limit=5,
                kind="discovery_probe",
            )
        )
    assert exc_401.value.status_code == 401
    assert calls["count"] == 1
    assert secret_tok not in str(exc_401.value)

    # 2. Raw DTB poll errorMessage containing sensitive text must NEVER leak
    raw_secret_err = (
        f"Internal Doris error: password=db_pass_999 cookie=satoken={secret_tok}"
    )

    def raw_err_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/async-execute":
            return httpx.Response(200, json={"data": {"queryKey": "qk-err"}})
        return httpx.Response(
            200,
            json={
                "data": {
                    "status": "200",
                    "data": {"progress": 1.0, "errorMessage": raw_secret_err},
                }
            },
        )

    client2 = httpx.AsyncClient(transport=httpx.MockTransport(raw_err_handler))
    monkeypatch.setattr(
        DtbAiGatewayExecutor,
        "bind",
        lambda self, params, tok: DtbAiGatewayExecutor(
            params["base_url"],
            tok,
            client=client2,
            retry_delays=(),
            poll_interval=0,
        ),
    )

    with pytest.raises(discovery_executor.DiscoveryExecutionError) as exc_502:
        asyncio.run(
            discovery_executor.execute_readonly_dtb_query(
                owner_id=owner_id,
                sql="SELECT 1 FROM shop.orders LIMIT 5",
                limit=5,
                kind="discovery_probe",
            )
        )
    assert exc_502.value.status_code == 502
    assert "db_pass_999" not in str(exc_502.value)
    assert secret_tok not in str(exc_502.value)
    assert "Internal Doris" not in str(exc_502.value)

    with sessions()() as db:
        audits = db.query(QueryAudit).filter(QueryAudit.owner_id == owner_id).all()
        assert len(audits) == 2
        assert all(a.status == "failed" and a.kind == "discovery_probe" for a in audits)


def test_execute_enforces_timeout_and_audits_failure(db_env, monkeypatch):
    from semantica_dataagent import discovery_executor
    from semantica_dataagent.db import QueryAudit, sessions
    from semantica_dataagent.dtb_ai_gateway import DtbAiGatewayExecutor

    owner_id, _ = db_env
    _save_personal_token(owner_id, "tok-timeout")
    _enable_dtb_executor(timeout_seconds=30)

    class _SlowExecutor:
        async def submit(self, sql, limit):
            return "slow-key"

        async def wait(self, key):
            await asyncio.sleep(5)
            return {"columns": ["a"], "data": [[1]]}

    monkeypatch.setattr(
        DtbAiGatewayExecutor, "bind", lambda self, params, tok: _SlowExecutor()
    )

    with pytest.raises(discovery_executor.DiscoveryTimeoutError) as exc_timeout:
        asyncio.run(
            discovery_executor.execute_readonly_dtb_query(
                owner_id=owner_id,
                sql="SELECT 1 FROM shop.orders LIMIT 5",
                limit=5,
                timeout_seconds=0.05,
            )
        )
    assert exc_timeout.value.status_code == 504

    with sessions()() as db:
        audits = db.query(QueryAudit).filter(QueryAudit.owner_id == owner_id).all()
        assert len(audits) == 1
        assert audits[0].status == "failed"


def test_dtb_audit_query_selects_only_eligible_rows_across_partition_boundary():
    import sqlite3
    from contextlib import closing

    from semantica_dataagent import discovery_executor, project_context

    cfg = project_context.discovery_presets().get("dtb_execute_query_audit")
    assert cfg is not None, "DTB 审计预设缺失"
    tree = sqlglot.parse_one(
        discovery_executor.build_query_history_sql(
            {**cfg, "lookback_days": 1},
            now=datetime(2026, 11, 19, 0, 1, tzinfo=UTC),
        ),
        read="doris",
    )
    table = tree.find(exp.Table)
    assert (table.catalog, table.db, table.name) == (
        "hive",
        "ods",
        "ods_bd_dtb_execute_query",
    )
    where = tree.args["where"]
    assert any(
        node.this.name == "day_num" and node.expression.this == "20261118"
        for node in where.find_all(exp.GTE)
    )
    assert any(
        node.this.name == "day_num" and node.expression.this == "20261119"
        for node in where.find_all(exp.LTE)
    )
    assert any(
        node.this.name == "event_phase" and node.expression.this == "end"
        for node in where.find_all(exp.EQ)
    )
    assert any(node.this.name == "error_message" for node in where.find_all(exp.Is))
    assert any(
        isinstance(node.this, exp.In) and node.this.this.name == "source_service"
        for node in where.find_all(exp.Not)
    )

    table.replace(exp.to_table("query_audit"))
    valid = {
        "event_phase": "end",
        "request_time": "2026-11-18 00:01:00",
        "source_service": "business",
        "query_entry": "dtb-data-query",
        "error_message": None,
        "day_num": "20261118",
    }
    cases = [
        ("null error", {}),
        ("empty error", {"error_message": ""}),
        ("whitespace error", {"error_message": " \t"}),
        ("nonempty error", {"error_message": "failure"}),
        ("wrong phase", {"event_phase": "start"}),
        ("wrong entry", {"query_entry": "other"}),
        ("automated", {"source_service": "codex"}),
        ("null caller", {"source_service": None}),
        ("case variation", {"source_service": "Codex"}),
        ("space variation", {"source_service": "codex "}),
        ("previous bucket", {"day_num": "20261117"}),
        ("next bucket", {"day_num": "20261120"}),
        ("current bucket", {"day_num": "20261119"}),
        ("too early in cutoff bucket", {"request_time": "2026-11-18 00:00:59"}),
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            "CREATE TABLE query_audit (sql, event_phase, request_time, "
            "source_service, query_entry, error_message, day_num)"
        )
        db.executemany(
            "INSERT INTO query_audit VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(label, *(valid | changes).values()) for label, changes in cases],
        )
        rows = db.execute(tree.sql(dialect="sqlite")).fetchall()

    assert {row[0] for row in rows} == {
        "null error",
        "empty error",
        "null caller",
        "case variation",
        "space variation",
        "current bucket",
    }


@pytest.mark.parametrize(
    "bad_filters",
    [
        ["region = 'east'"],
        [["region) OR 1=1", "=", "east"]],
        [["region", "LIKE", "east"]],
        [["region", "=", {"sql": "1 OR 1=1"}]],
        [["region", "=", True]],
        [["region", "=", 2**63]],
        [["region", "=", "a" * 257]],
        [["region", "IN", []]],
        [["region", "IN", list(range(21))]],
        [["region", "IS NULL", "value"]],
        [["region", "=", None]],
        [["region", "=", "east"]] * 21,
        None,
    ],
)
def test_history_sql_rejects_invalid_extra_filters(bad_filters):
    from semantica_dataagent import discovery_executor, project_context

    cfg = {
        **project_context.discovery_presets()["doris_audit_log"],
        "extra_filters": bad_filters,
    }
    with pytest.raises(discovery_executor.DiscoverySqlValidationError):
        discovery_executor.build_query_history_sql(cfg)


def test_history_sql_uses_literal_filters_and_empty_exclusions():
    from semantica_dataagent import discovery_executor, project_context

    value = "quoted 'label' and \\path"
    cfg = {
        **project_context.discovery_presets()["doris_audit_log"],
        "caller_column": None,
        "extra_filters": [
            ["region", "=", value],
            ["latency", "!=", 0],
            ["team", "IN", ["a", "b"]],
            ["error", "IS NULL", None],
            ["source", "IS NOT NULL", None],
        ],
        "exclude_sources": [],
    }
    tree = sqlglot.parse_one(
        discovery_executor.build_query_history_sql(cfg), read="doris"
    )
    match = next((eq for eq in tree.find_all(exp.EQ) if eq.this.name == "region"), None)
    assert match is not None, "额外过滤未进入 WHERE"
    assert match.expression.is_string and match.expression.this == value
    where = tree.args["where"]
    assert any(node.this.name == "latency" for node in where.find_all(exp.NEQ))
    assert any(node.this.name == "team" for node in where.find_all(exp.In))
    assert any(node.this.name == "error" for node in where.find_all(exp.Is))
    assert not any(isinstance(node.this, exp.In) for node in where.find_all(exp.Not))


@pytest.mark.parametrize("missing_field", ["extra_filters", "exclude_sources"])
def test_versioned_history_snapshot_rejects_lost_filters(missing_field):
    from semantica_dataagent import discovery_executor, project_context

    cfg = {
        **project_context.discovery_presets()["doris_audit_log"],
        "preset_version": "1",
        "extra_filters": [],
        "exclude_sources": [],
    }
    del cfg[missing_field]
    with pytest.raises(
        discovery_executor.DiscoverySqlValidationError, match=missing_field
    ):
        discovery_executor.build_query_history_sql(cfg)


@pytest.mark.parametrize("preset", [None, "unknown", ["dtb_execute_query_audit"]])
def test_versioned_history_snapshot_rejects_invalid_preset(preset):
    from semantica_dataagent import discovery_executor, project_context

    cfg = {
        **project_context.discovery_presets()["doris_audit_log"],
        "preset_version": "1",
        "extra_filters": [],
        "exclude_sources": [],
    }
    if preset is None:
        del cfg["preset"]
    else:
        cfg["preset"] = preset
    with pytest.raises(discovery_executor.DiscoverySqlValidationError, match="预设"):
        discovery_executor.build_query_history_sql(cfg)


@pytest.fixture
def skewed_query_history():
    import sqlite3
    from datetime import timedelta

    anchor = datetime(2026, 11, 19, tzinfo=UTC)
    point = "SELECT id FROM orders WHERE id = {}"
    sales = (
        "SELECT SUM(o.amount) AS sales FROM orders o JOIN users u ON o.user_id = u.id "
        "WHERE o.status = '{}'"
    )
    inventory = "SELECT COUNT(*) AS inventory FROM stock WHERE qty > 0"
    rows = [
        (
            f"SELECT {column} FROM orders WHERE id = {i}",
            "EOF",
            (anchor - timedelta(seconds=i + 1)).strftime("%F %T"),
            "shop",
            "app",
            "doris",
        )
        for i, column in enumerate(["id"] * 25 + ["amount"] * 15 + ["status"] * 10)
    ]
    for day in range(1, 7):
        when = (anchor - timedelta(days=day, hours=1)).strftime("%F %T")
        rows.extend(
            (point.format(day * 100 + i), "EOF", when, "shop", "app", "doris")
            for i in range(4)
        )
        database = "shop" if day < 3 else "outlet"
        analysis = (
            inventory if day >= 5 else sales.format("paid" if day % 2 else "shipped")
        )
        rows.extend(
            (analysis, "EOF", when, database, caller, "doris")
            for caller in ("alice", "bob" if day % 2 else "alice")
        )
    # More than 16 KiB of UTF-8 data even though the character count is smaller.
    rows.append(
        ("SELECT '" + "字" * 6000 + "'", "EOF", rows[-1][2], "shop", "app", "doris")
    )
    rows.append(
        (point.format(9001), "EOF", anchor.strftime("%F %T"), "shop", "future", "doris")
    )
    rows.append(
        (point.format(9002), "EOF", "2026-11-11 23:59:59", "shop", "expired", "doris")
    )

    orders = {
        "name": "orders",
        "fields": [{"name": col} for col in ("id", "amount", "user_id", "status")],
    }
    users = {"name": "users", "fields": [{"name": "id"}]}
    tables = [
        dict(table, database=database)
        for database in ("shop", "outlet")
        for table in (orders, users)
    ] + [{"database": "outlet", "name": "stock", "fields": [{"name": "qty"}]}]
    with sqlite3.connect(":memory:") as db:
        db.create_function(
            "LENGTH",
            1,
            lambda s: len(str(s).encode("utf-8")) if s is not None else None,
        )
        db.execute(
            "CREATE TABLE history (stmt, state, time, db, user, engine, is_query)"
        )
        db.executemany("INSERT INTO history VALUES (?, ?, ?, ?, ?, ?, 1)", rows)
        yield anchor, db, tables
    db.close()


def _fetch_skewed_history(monkeypatch, fixture):
    from semantica_dataagent import discovery_executor, project_context

    anchor, db, _ = fixture
    captured = []

    async def execute(**kwargs):
        # SQLite gives STRING numeric affinity; Doris treats it as UTF-8 text.
        cursor = db.execute(kwargs["sql"].replace(" AS STRING)", " AS TEXT)"))
        rows = cursor.fetchall()
        captured.append((kwargs, rows))
        return discovery_executor.DiscoveryQueryResult(
            audit_id="fixture",
            sql=kwargs["sql"],
            columns=[col[0] for col in cursor.description],
            rows=[list(row) for row in rows],
            total_rows=len(rows),
            elapsed_ms=0,
        )

    monkeypatch.setenv("GATEWAY_AGENT_KEY", "fixture-history-key")
    monkeypatch.setattr(
        discovery_executor, "resolve_executor_plugin", lambda **kwargs: (None, {})
    )
    monkeypatch.setattr(discovery_executor, "execute_readonly_dtb_query", execute)
    cfg = {
        **project_context.DISCOVERY_PRESETS["doris_audit_log"],
        "source_table": "history",
        "dialect_column": "engine",
        "max_queries": 50,
    }
    # Exercise the original latest-N query against the same rows.
    legacy_sql = discovery_executor.build_query_history_sql(cfg, now=anchor)
    legacy_rows = db.execute(legacy_sql).fetchall()
    result = asyncio.run(
        discovery_executor.fetch_query_history(
            owner_id="fixture", config=cfg, now=anchor
        )
    )
    return result, captured, legacy_rows


def _mine_fixture_rows(rows, tables):
    from semantica_dataagent.discovery_executor import QueryHistoryRecord
    from semantica_dataagent.query_history_miner import mine_query_history

    return mine_query_history(
        [QueryHistoryRecord(*row) for row in rows],
        tables=tables,
        min_frequency=2,
        enable_llm=False,
    )


def test_query_history_sample_covers_all_buckets_with_row_byte_and_timeout_budgets(
    monkeypatch, skewed_query_history
):
    fetched, captured, _ = _fetch_skewed_history(monkeypatch, skewed_query_history)
    ((request, rows),) = captured
    # Seven one-day strata. One gets 8 slots, the other six get 7 each.
    assert {row[2][:10] for row in rows} == {f"2026-11-{day}" for day in range(12, 19)}
    assert fetched.raw_row_count == len(rows) == 44
    assert request["limit"] == 50
    assert request["timeout_seconds"] == 90
    assert all(sum(len(cell.encode("utf-8")) for cell in row) <= 16_384 for row in rows)
    assert sum(len(cell.encode("utf-8")) for row in rows for cell in row) <= 819_200


def test_query_history_sample_demotes_point_lookups_and_preserves_other_topics(
    monkeypatch, skewed_query_history
):
    from semantica_dataagent.query_history_miner import mine_query_history

    _, _, tables = skewed_query_history
    fetched, _, legacy_rows = _fetch_skewed_history(monkeypatch, skewed_query_history)
    legacy = _mine_fixture_rows(legacy_rows, tables)
    assert len(legacy.templates[:3]) == 3
    assert all("WHERE id = ?" in tpl.template_sql for tpl in legacy.templates[:3])

    mined = mine_query_history(
        fetched.records,
        tables=tables,
        min_frequency=2,
        enable_llm=False,
    )
    top = mined.templates[:3]
    assert {tuple(tpl.tables) for tpl in top} == {
        ("shop.orders", "shop.users"),
        ("outlet.orders", "outlet.users"),
        ("outlet.stock",),
    }
    assert all(not tpl.is_point_lookup for tpl in top)
    assert [tpl.execution_count for tpl in top] == [4, 4, 4]
    assert len({tpl.fingerprint for tpl in top}) == 3
    point = next(tpl for tpl in mined.templates if tpl.is_point_lookup)
    assert point.execution_count == 32
    assert point.sample_size == 44


def test_query_history_sample_preserves_weighted_templates_joins_metrics_and_filters(
    monkeypatch, skewed_query_history
):
    from semantica_dataagent.query_history_miner import mine_query_history

    _, _, tables = skewed_query_history
    fetched, captured, _ = _fetch_skewed_history(monkeypatch, skewed_query_history)
    ((_, rows),) = captured
    reference = _mine_fixture_rows(rows, tables)
    weighted = mine_query_history(
        fetched.records,
        tables=tables,
        min_frequency=2,
        enable_llm=False,
    )
    assert len(fetched.records) < len(rows)
    assert sum(record.weight for record in fetched.records) == len(rows)
    assert weighted.to_dict() == reference.to_dict()
    assert {
        (p.from_database, p.to_database, p.execution_count) for p in weighted.join_pairs
    } == {
        ("shop", "shop", 4),
        ("outlet", "outlet", 4),
    }
    assert {p.distinct_callers for p in weighted.join_pairs} == {2}
    assert (
        sum(m.execution_count for m in weighted.metrics if m.has_conflicting_variants)
        == 8
    )
    assert any(f.co_occurrence_ratio == 0.1111 for f in weighted.filter_rules)
    assert all("/44" in m.description for m in weighted.metrics)
    assert any("/36" in f.instruction for f in weighted.filter_rules)


def test_dtb_audit_sampling_prunes_each_partition_and_bounds_maximum_payload(
    monkeypatch,
):
    from semantica_dataagent import discovery_executor, project_context

    anchor = datetime(2026, 11, 19, 12, tzinfo=UTC)
    cfg = {
        **project_context.DISCOVERY_PRESETS["dtb_execute_query_audit"],
        "max_queries": 20_000,
        "probe_timeout_seconds": 9,
        "fetch_timeout_seconds": 180,
    }

    async def execute(**kwargs):
        assert kwargs["timeout_seconds"] == 180
        assert kwargs["limit"] == 20_000
        tree = discovery_executor.ensure_readonly_select_sql(kwargs["sql"])
        branches = [
            select
            for select in tree.find_all(exp.Select)
            if select.find(exp.Table)
            and isinstance(select.args["from_"].this, exp.Table)
        ]
        assert len(branches) == 7
        quotas = []
        partitions = set()
        for branch in branches:
            where = branch.args["where"]
            time_lower = next(
                n.expression.this
                for n in where.find_all(exp.GTE)
                if n.this.name == "request_time"
            )
            time_upper = next(
                n.expression.this
                for n in where.find_all(exp.LT)
                if n.this.name == "request_time"
            )
            partition_lower = next(
                n.expression.this
                for n in where.find_all(exp.GTE)
                if n.this.name == "day_num"
            )
            partition_upper = next(
                n.expression.this
                for n in where.find_all(exp.LTE)
                if isinstance(n.this, exp.Column) and n.this.name == "day_num"
            )
            partitions.add((partition_lower, partition_upper))
            assert partition_lower == time_lower[:10].replace("-", "")
            assert partition_upper == (
                time_upper[:10].replace("-", "")
                if time_upper.endswith("12:00:00")
                else partition_lower
            )
            assert (
                "2026-11-12 12:00:00"
                <= time_lower
                < time_upper
                <= "2026-11-19 12:00:00"
            )
            assert "error_message" in where.sql()
            assert "query_entry" in where.sql()
            assert "source_service" in where.sql()
            quotas.append(int(branch.args["limit"].expression.this))
            byte_limit = next(
                int(n.expression.this)
                for n in where.find_all(exp.LTE)
                if isinstance(n.this, exp.Add)
            )
            assert byte_limit * kwargs["limit"] <= 32 * 1024 * 1024
        assert sum(quotas) == 20_000 and max(quotas) - min(quotas) <= 1
        # At noon the UTC cutoff and anchor include parts of a day. Interior
        # boundaries are midnight so one day_num is never scanned by two branches.
        assert len(partitions) == 7
        ordered = sorted(partitions)
        assert all(a[1] < b[0] for a, b in pairwise(ordered))
        return discovery_executor.DiscoveryQueryResult(
            "fixture", kwargs["sql"], ["sql_text", "exec_status"], [], 0, 0
        )

    monkeypatch.setenv("GATEWAY_AGENT_KEY", "fixture-history-key")
    monkeypatch.setattr(
        discovery_executor, "resolve_executor_plugin", lambda **kwargs: (None, {})
    )
    monkeypatch.setattr(discovery_executor, "execute_readonly_dtb_query", execute)
    fetched = asyncio.run(
        discovery_executor.fetch_query_history(
            owner_id="fixture", config=cfg, now=anchor
        )
    )
    assert fetched.raw_row_count == 0
    assert fetched.records == []


@pytest.mark.parametrize(
    ("columns", "missing"),
    [(["exec_status"], "SQL 列"), (["sql_text"], "状态列")],
)
def test_query_history_requires_result_schema(monkeypatch, columns, missing):
    from semantica_dataagent import discovery_executor, project_context

    _stub_history_result(monkeypatch, columns, [])
    with pytest.raises(discovery_executor.DiscoveryExecutionError) as exc:
        asyncio.run(
            discovery_executor.fetch_query_history(
                owner_id="fixture",
                config=project_context.DISCOVERY_PRESETS["doris_audit_log"],
            )
        )
    assert exc.value.category == "schema"
    assert missing in exc.value.detail


def _stub_history_result(monkeypatch, columns, rows):
    from semantica_dataagent import discovery_executor

    timeouts = []

    async def execute(**kwargs):
        timeouts.append(kwargs["timeout_seconds"])
        return discovery_executor.DiscoveryQueryResult(
            audit_id="fixture",
            sql=kwargs["sql"],
            columns=columns,
            rows=rows,
            total_rows=len(rows),
            elapsed_ms=0,
        )

    monkeypatch.setattr(
        discovery_executor, "require_discovery_history_key", lambda: "fixture"
    )
    monkeypatch.setattr(
        discovery_executor, "resolve_executor_plugin", lambda **_: (None, {})
    )
    monkeypatch.setattr(discovery_executor, "execute_readonly_dtb_query", execute)
    return timeouts


def test_query_history_filters_empty_statuses_and_counts_weighted_rows(monkeypatch):
    from semantica_dataagent import discovery_executor, project_context

    sql = "SELECT SUM(amount) FROM shop.dwd_orders"
    _stub_history_result(
        monkeypatch,
        ["sql_text", "exec_status"],
        [[sql, None], [sql, "  "], [sql, "FAIL"], [sql], [sql, "EOF"], [sql, "ok"]],
    )
    fetched = asyncio.run(
        discovery_executor.fetch_query_history(
            owner_id="fixture",
            config=project_context.DISCOVERY_PRESETS["doris_audit_log"],
        )
    )

    assert sum(sample.weight for sample in fetched.records) == 2
    assert fetched.stage_counts["rows_after_status_filter"] == {"count": 2, "of": 6}
    assert fetched.stage_counts["rows_discarded_by_status"] == {"count": 4, "of": 6}


def test_query_history_legacy_snapshot_defaults_to_90_seconds(monkeypatch):
    from semantica_dataagent import discovery_executor, project_context

    timeouts = _stub_history_result(monkeypatch, ["sql_text", "exec_status"], [])
    config = {
        **project_context.DISCOVERY_PRESETS["doris_audit_log"],
        "probe_timeout_seconds": 9,
    }
    asyncio.run(
        discovery_executor.fetch_query_history(owner_id="fixture", config=config)
    )

    assert timeouts == [90]
