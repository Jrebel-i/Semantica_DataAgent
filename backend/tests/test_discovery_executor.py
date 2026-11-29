"""Tests for controlled AST SQL builder, personal DTB token execution, and QueryAudit (#303)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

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
    from semantica_dataagent.db import Token, digest, sessions

    admin_token = initialize()
    with sessions()() as db:
        owner_id = db.get(Token, digest(admin_token)).id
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

    # Missing personal DTB token -> 400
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


def test_fetch_query_history_success_and_query_audit_persistence(db_env, monkeypatch):
    from semantica_dataagent import discovery_executor, project_context
    from semantica_dataagent.db import QueryAudit, sessions
    from semantica_dataagent.dtb_ai_gateway import DtbAiGatewayExecutor

    owner_id, _ = db_env
    _save_personal_token(owner_id, "real-user-dtb-tok-999")
    _enable_dtb_executor()

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-Agent-Key") == "real-user-dtb-tok-999"
        if request.url.path == "/async-execute":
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
        raise AssertionError(f"Unexpected path {request.url.path}")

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
    fetched = asyncio.run(
        discovery_executor.fetch_query_history(owner_id=owner_id, config=cfg)
    )
    assert fetched.raw_row_count == 2
    assert len(fetched.records) == 1
    assert fetched.records[0].caller == "analyst_a"
    assert fetched.records[0].database == "shop"

    with sessions()() as db:
        audit = db.get(QueryAudit, fetched.audit_id)
        assert audit is not None
        assert audit.owner_id == owner_id
        assert audit.kind == "discovery_history"
        assert audit.status == "succeeded"
        assert audit.row_count == 2
        assert audit.elapsed_ms >= 0
        assert "LIMIT 5000" in audit.sql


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
