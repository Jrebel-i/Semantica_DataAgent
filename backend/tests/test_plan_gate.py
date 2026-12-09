"""Query planning and claim gates through the HTTP boundary."""

# ruff: noqa: I001 — initialize the app before importing its modules
import json
import os
import secrets
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
from semantica_dataagent.relationship_identity import relationship_ref
from semantica_dataagent.app import app  # noqa: F401
from semantica_dataagent import knowledge, plan_gate, query_api
from semantica_dataagent.db import (
    EntityHealthStatus,
    GenerationPointer,
    QueryExecution,
    QueryPlanBinding,
    sessions,
)
from sqlalchemy import select
from test_query_execution import (
    ORDERS_METRIC,
    ORDERS_TABLE,
    SEMANTIC_ORDERS_REF,
    SEMANTIC_ORDERS_SQL,
    _configure_partition_plan,
    _seed_published_generation,
)
from test_query_execution import (
    client as query_client,
)

client = query_client


@pytest.fixture
def personal_llm_sk(client):
    c, headers = client
    stub_key = f"sk-stub-{secrets.token_hex(16)}"
    response = c.put(
        "/api/v1/me/llm-key", headers=headers, json={"api_key": stub_key}
    )
    assert response.status_code == 200, response.text
    return stub_key


def test_business_plan_requires_a_binding(client, monkeypatch):
    _configure_partition_plan(monkeypatch)
    c, headers = client
    response = c.post("/api/v1/queries/plan", headers=headers, json={"sql": "SELECT 1"})
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "binding_unresolved"


ITEMS = {
    "ref": "table:shop.items",
    "database": "shop",
    "name": "items",
    "fields": [
        {"name": name, "partition": False} for name in ("price", "order_id", "total")
    ],
}
ITEMS_METRIC = {
    "ref": "metric:item-total",
    "definition_version": "mv1:bbbbbbbbbbbb",
    "expression": "SUM(price)",
    "dialect": "doris",
    "table_refs": [ITEMS["ref"]],
}


@pytest.fixture
def published(client, monkeypatch):
    _seed_published_generation()
    metrics = [dict(ORDERS_METRIC)]
    relationships = []
    tables = [ORDERS_TABLE, ITEMS]
    submitted = []

    class Executor:
        async def estimate(self, _sql):
            return {}

        async def submit(self, sql, _limit):
            submitted.append(sql)
            return "query-key"

        async def wait(self, _key):
            return {"columns": ["value"], "data": [[1]]}

        def bind(self, _config, _token):
            return self

    monkeypatch.setattr(knowledge, "describe", lambda **_: tables)
    monkeypatch.setattr(
        plan_gate, "_load_published", lambda *_: (tables, metrics, relationships)
    )
    monkeypatch.setattr(
        query_api,
        "_config",
        lambda: (Executor(), {"row_limit": 10, "confirmation_ttl_seconds": 60}),
    )
    monkeypatch.setattr(
        plan_gate,
        "_published_metric_versions",
        lambda _project, generation, refs: {
            metric["ref"]: metric["definition_version"]
            for metric in metrics
            if generation == "published-orders" and metric["ref"] in refs
        },
    )
    c, headers = client
    assert (
        c.put(
            "/api/v1/me/dtb-token", headers=headers, json={"token": "test-key"}
        ).status_code
        == 200
    )
    return metrics, relationships, submitted


def _plan(client, sql=SEMANTIC_ORDERS_SQL, **body):
    c, headers = client
    return c.post("/api/v1/queries/plan", headers=headers, json={"sql": sql, **body})


def _execute(client, plan_id):
    c, headers = client
    return c.post(f"/api/v1/queries/{plan_id}/execute", headers=headers, json={})


@pytest.mark.parametrize("source", ["explicit", "inferred"])
def test_persists_metric_version_and_reverse_index(client, published, source):
    args = {"metric_refs": [SEMANTIC_ORDERS_REF]} if source == "explicit" else {}
    result = _plan(client, **args)
    assert result.status_code == 200, result.text
    query_id = result.json()["id"]
    version = ORDERS_METRIC["definition_version"]
    with sessions()() as db:
        binding = db.scalar(
            select(QueryPlanBinding).filter_by(
                metric_ref=SEMANTIC_ORDERS_REF, version=version
            )
        )
        assert (binding.query_id, binding.binding_source) == (query_id, source)
    with sqlite3.connect(os.environ["DATAAGENT_DB_PATH"]) as connection:
        revision = connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchall()
        from alembic.script import ScriptDirectory
        from semantica_dataagent.cli import _migration_config

        expected_head = ScriptDirectory.from_config(
            _migration_config()
        ).get_current_head()
        assert revision == [(expected_head,)]
        lookup = connection.execute(
            "EXPLAIN QUERY PLAN SELECT query_id FROM query_plan_bindings WHERE metric_ref=? AND version=?",
            (SEMANTIC_ORDERS_REF, version),
        ).fetchone()
        assert "ix_query_plan_bindings_metric_version" in lookup[-1]
        connection.execute("DELETE FROM query_executions WHERE id=?", (query_id,))
        assert connection.execute(
            "SELECT count(*) FROM query_plan_bindings"
        ).fetchone() == (0,)


@pytest.mark.parametrize("suffix", ["missing", "another-project", "retired-generation"])
def test_explicit_ref_must_be_in_published_project(client, published, suffix):
    result = _plan(client, metric_refs=[SEMANTIC_ORDERS_REF, f"metric:{suffix}"])
    assert result.status_code == 422
    assert result.json()["detail"]["metric_refs"] == [f"metric:{suffix}"]


def test_binding_unresolved_rejects_non_metric_refs_with_recovery_guidance(
    client, published
):
    result = _plan(client, metric_refs=["document:metric-semantics/orders.md"])
    assert result.status_code == 422
    detail = result.json()["detail"]
    assert detail["code"] == "binding_unresolved"
    assert detail["metric_refs"] == ["document:metric-semantics/orders.md"]
    message = detail["message"]
    assert "未命中已发布指标" in message
    assert "metric:..." in message
    assert "document:*" in message
    assert "field:*" in message
    assert "POST /api/v1/queries/plan" in message
    assert 'semantic_mode: "manual"' in message
    assert "不要原样重复提交" in message


def test_explicit_dependencies_must_be_in_query(client, published):
    metrics, _, _ = published
    metrics.append(ITEMS_METRIC)
    result = _plan(client, metric_refs=[ITEMS_METRIC["ref"]])
    assert result.status_code == 422
    assert result.json()["detail"]["code"] == "binding_unresolved"


def test_inference_with_alias_and_cte(client, published):
    result = _plan(
        client,
        "WITH fact AS (SELECT total FROM shop.orders) SELECT SUM(f.total) FROM fact f",
    )
    assert result.status_code == 200, result.text


def test_inference_refuses_multiple_metric_variants(client, published):
    metrics, _, _ = published
    other = "metric:order-net"
    metrics.append({**ORDERS_METRIC, "ref": other, "filters": ["paid = true"]})
    result = _plan(client)
    assert result.status_code == 422
    assert result.json()["detail"]["code"] == "binding_ambiguous"
    assert result.json()["detail"]["candidates"] == [other, SEMANTIC_ORDERS_REF]
    assert _plan(client, metric_refs=[other]).status_code == 200


def test_explicit_omission_is_ambiguous(client, published):
    metrics, _, _ = published
    metrics.append(ITEMS_METRIC)
    result = _plan(
        client,
        "SELECT SUM(total) FROM shop.orders UNION ALL SELECT SUM(price) FROM shop.items",
        metric_refs=[SEMANTIC_ORDERS_REF],
    )
    assert result.status_code == 422
    assert result.json()["detail"]["code"] == "binding_ambiguous"
    assert result.json()["detail"]["candidates"] == [ITEMS_METRIC["ref"]]


def _mark_unhealthy(status):
    with sessions().begin() as db:
        db.add(
            EntityHealthStatus(
                project_id="default",
                entity_ref=SEMANTIC_ORDERS_REF,
                status=status,
                repair_proposal_id="repair-1",
            )
        )


@pytest.mark.parametrize("status", ["stale", "pending_analysis"])
def test_unhealthy_metric_blocks_planning_and_claim(client, published, status):
    result = _plan(client)
    assert result.status_code == 200, result.text
    query_id = result.json()["id"]
    _mark_unhealthy(status)
    for rejected in [_plan(client), _execute(client, query_id)]:
        assert rejected.status_code == 409
        assert rejected.json()["detail"]["code"] == "metric_stale"
        assert rejected.json()["detail"]["repair_proposal_id"] == "repair-1"
    assert not published[2]
    with sessions()() as db:
        assert db.get(QueryExecution, query_id).status == "planned"


def test_manual_rest_requires_sql_execute_and_ignores_claimed_source(client, published):
    c, headers = client
    _mark_unhealthy("stale")
    result = _plan(
        client,
        "SELECT SUM(total) AS `order-total` FROM shop.orders",
        semantic_mode="manual",
    )
    assert result.status_code == 200, result.text
    assert "warnings" in result.json()
    with sessions()() as db:
        assert (
            db.get(QueryPlanBinding, (result.json()["id"], SEMANTIC_ORDERS_REF)) is None
        )
    payload = {"sql": SEMANTIC_ORDERS_SQL, "semantic_mode": "manual", "source": "rest"}
    assert c.post("/api/v1/queries/plan", json=payload).status_code == 401
    other = c.post(
        "/api/v1/tokens", headers=headers, json={"name": "other", "role": "user"}
    ).json()["token"]
    denied = c.post(
        "/api/v1/queries/plan?project=default",
        headers={"Authorization": f"Bearer {other}"},
        json=payload,
    )
    assert denied.status_code in {403, 404}


def test_grain_entity_and_time_dimensions(client, published):
    metrics, _, _ = published
    metrics[0]["grain_json"] = json.dumps(
        {
            "entity_keys": ["field:shop.orders.customer_id"],
            "time": {
                "field_ref": "field:shop.orders.created",
                "unit": "day",
                "timezone": "UTC",
            },
        }
    )
    under = _plan(client, "SELECT customer_id, SUM(total) FROM shop.orders GROUP BY 1")
    assert under.status_code == 422
    assert under.json()["detail"]["field_ref"] == "field:shop.orders.created"
    exact = _plan(
        client,
        "SELECT customer_id, DATE_TRUNC(created, 'day') AS day, SUM(total) FROM shop.orders GROUP BY 1, day",
    )
    assert exact.status_code == 200, exact.text
    assert not exact.json().get("warnings")
    finer = _plan(
        client, "SELECT customer_id, created, SUM(total) FROM shop.orders GROUP BY 1, 2"
    )
    assert finer.status_code == 200, finer.text
    assert "细于声明粒度" in finer.json()["warnings"][0]


@pytest.mark.parametrize(
    ("cardinality", "code"),
    [
        ("unknown", "cardinality_unknown"),
        ("one_to_many", "fanout_risk"),
        ("many_to_many", "fanout_risk"),
    ],
)
def test_relationship_cardinality_and_pre_dedup(client, published, cardinality, code):
    metrics, relationships, _ = published
    ref = relationship_ref(
        (None, "shop", "orders"), (None, "shop", "items"), [("id", "order_id")]
    )
    metrics[0]["dependencies_json"] = json.dumps(
        {"table_refs": [ORDERS_TABLE["ref"]], "relationship_refs": [ref]}
    )
    relationships.append(
        {
            "left_ref": ORDERS_TABLE["ref"],
            "right_ref": ITEMS["ref"],
            "relationship": {
                "ref": ref,
                "cardinality": cardinality,
                "from_columns": ["id"],
                "to_columns": ["order_id"],
            },
        }
    )
    result = _plan(
        client,
        "SELECT SUM(o.total) FROM shop.orders o JOIN shop.items i ON o.id = i.order_id",
    )
    assert result.status_code == 422
    assert result.json()["detail"]["code"] == code
    if cardinality != "unknown":
        result = _plan(
            client,
            "WITH i AS (SELECT DISTINCT order_id FROM shop.items) SELECT SUM(o.total) FROM shop.orders o JOIN i ON o.id = i.order_id",
        )
        assert result.status_code == 200, result.text

        preaggregated = (
            "WITH o AS (SELECT id, SUM(total) AS total FROM shop.orders GROUP BY id) "
        )
        join = " FROM o JOIN shop.items i ON o.id = i.order_id"
        result = _plan(client, preaggregated + "SELECT o.total" + join)
        assert result.status_code == 200, result.text
        reaggregated = _plan(client, preaggregated + "SELECT SUM(o.total)" + join)
        assert reaggregated.status_code == 422
        assert reaggregated.json()["detail"]["code"] == "fanout_risk"


@pytest.mark.parametrize(
    ("condition", "status", "code"),
    [
        ("expired", 410, None),
        ("failed", 409, "replan_required"),
        ("revision_changed", 409, "replan_required"),
        ("legacy", 409, "project_revision_changed"),
    ],
)
def test_claim_requires_fresh_planning(client, published, condition, status, code):
    result = _plan(client)
    assert result.status_code == 200, result.text
    query_id = result.json()["id"]
    with sessions().begin() as db:
        row = db.get(QueryExecution, query_id)
        if condition == "expired":
            row.created_at = datetime.now(UTC) - timedelta(seconds=61)
        elif condition == "revision_changed":
            db.scalar(
                select(GenerationPointer).filter_by(project_id="default")
            ).generation = "replacement"
        elif condition == "legacy":
            row.plan_data = json.dumps({"project_id": "default"})
        else:
            row.status = "failed"
    result = _execute(client, query_id)
    assert result.status_code == status, result.text
    if code:
        assert result.json()["detail"]["code"] == code
    assert not published[2]


def test_concurrent_rest_claim_only_submits_once(client, published):
    result = _plan(client)
    assert result.status_code == 200, result.text
    query_id = result.json()["id"]
    barrier = Barrier(2)

    def claim():
        barrier.wait(timeout=5)
        return _execute(client, query_id)

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.submit(claim), pool.submit(claim)
        responses = [first.result(timeout=15), second.result(timeout=15)]
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert len(published[2]) == 1


def test_unreachable_cte_cannot_supply_binding(client, published):
    result = _plan(
        client, "WITH unused AS (SELECT SUM(total) FROM shop.orders) SELECT 1"
    )
    assert result.status_code == 422
    assert result.json()["detail"]["code"] == "binding_unresolved"


def test_aggregate_on_wrong_table_cannot_bind(client, published):
    result = _plan(
        client,
        "SELECT SUM(i.total) FROM shop.orders o JOIN shop.items i ON o.id = i.order_id",
    )
    assert result.status_code == 422
    assert result.json()["detail"]["code"] == "binding_unresolved"


def test_grain_rechecked_when_outer_query_rolls_up_metric(client, published):
    metrics, _, _ = published
    metrics[0]["grain_json"] = json.dumps(
        {"entity_keys": ["field:shop.orders.customer_id"], "time": None}
    )
    sql = (
        "WITH per_customer AS (SELECT customer_id, SUM(total) AS subtotal "
        "FROM shop.orders GROUP BY customer_id) SELECT SUM(subtotal) FROM per_customer"
    )
    result = _plan(client, sql)
    assert result.status_code == 422, result.text
    assert result.json()["detail"]["code"] == "grain_mismatch"


def test_inference_requires_the_same_aggregate_formula(client, published):
    metrics, _, _ = published
    metrics[0]["expression"] = "SUM(total) / COUNT(*)"
    valid = _plan(
        client, "SELECT SUM(o.total) / COUNT(*) AS subtotal FROM shop.orders o"
    )
    assert valid.status_code == 200, valid.text
    result = _plan(client, "SELECT COUNT(*) / SUM(o.total) FROM shop.orders o")
    assert result.status_code == 422, result.text
    assert result.json()["detail"]["code"] == "binding_unresolved"


def test_alternate_join_key_cannot_bypass_declared_cardinality(client, published):
    metrics, edges, _ = published
    declared = relationship_ref(
        (None, "shop", "orders"), (None, "shop", "items"), [("id", "order_id")]
    )
    metrics[0]["dependencies_json"] = json.dumps(
        {"table_refs": [ORDERS_TABLE["ref"]], "relationship_refs": [declared]}
    )
    for ref, cardinality, column in [
        (declared, "unknown", "order_id"),
        (
            relationship_ref(
                (None, "shop", "orders"), (None, "shop", "items"), [("id", "price")]
            ),
            "one_to_one",
            "price",
        ),
    ]:
        edges.append(
            {
                "left_ref": ORDERS_TABLE["ref"],
                "right_ref": ITEMS["ref"],
                "relationship": {
                    "ref": ref,
                    "cardinality": cardinality,
                    "from_columns": ["id"],
                    "to_columns": [column],
                },
            }
        )
    result = _plan(
        client,
        "SELECT SUM(o.total) FROM shop.orders o JOIN shop.items i ON o.id = i.price",
    )
    assert result.status_code == 422, result.text
    detail = result.json()["detail"]
    assert detail["code"] == "cardinality_unknown"
    assert "confirmable_relationships" in detail["message"]
    assert "/api/v1/relationships/cardinality" in detail["message"]
    assert 'semantic_mode: "manual"' in detail["message"]


def test_declared_relationship_missing_from_published_joins_has_recovery_guidance(
    client, published
):
    metrics, _, _ = published
    declared = relationship_ref(
        (None, "shop", "orders"), (None, "shop", "items"), [("id", "missing")]
    )
    metrics[0]["dependencies_json"] = json.dumps(
        {"table_refs": [ORDERS_TABLE["ref"]], "relationship_refs": [declared]}
    )
    result = _plan(
        client,
        "SELECT SUM(o.total) FROM shop.orders o JOIN shop.items i ON o.id = i.order_id",
        metric_refs=[SEMANTIC_ORDERS_REF],
    )
    assert result.status_code == 422, result.text
    detail = result.json()["detail"]
    assert detail["code"] == "cardinality_unknown"
    assert detail["relationship_refs"] == [declared]
    assert detail["confirmable_relationships"] == []
    message = detail["message"]
    assert "未出现在已发布 JOIN 路径中" in message
    assert "relationship_refs" in message
    assert "POST /api/v1/queries/plan" in message
    assert 'semantic_mode: "manual"' in message
    assert "不要原样重复提交" in message


def test_physical_many_to_one_does_not_imply_derived_join_key_uniqueness(
    client, published
):
    _, edges, _ = published
    catalog = {
        "ref": "table:shop.catalog",
        "database": "shop",
        "name": "catalog",
        "fields": [{"name": "price", "partition": False}],
    }
    base = knowledge.describe
    with pytest.MonkeyPatch.context() as monkeypatch:
        tables = [*base(), catalog]
        monkeypatch.setattr(knowledge, "describe", lambda **_: tables)
        monkeypatch.setattr(
            plan_gate, "_load_published", lambda *_: (tables, published[0], edges)
        )
        for left, right, cardinality, left_column, right_column in [
            (ORDERS_TABLE, ITEMS, "many_to_one", "id", "order_id"),
            (ITEMS, catalog, "one_to_many", "price", "price"),
        ]:
            edges.append(
                {
                    "left_ref": left["ref"],
                    "right_ref": right["ref"],
                    "relationship": {
                        "ref": relationship_ref(
                            (None, "shop", left["name"]),
                            (None, "shop", right["name"]),
                            [(left_column, right_column)],
                        ),
                        "cardinality": cardinality,
                        "from_columns": [left_column],
                        "to_columns": [right_column],
                    },
                }
            )
        for detail in [
            "SELECT i.order_id FROM shop.items i JOIN shop.catalog c ON i.price=c.price",
            "SELECT order_id FROM shop.items GROUP BY GROUPING SETS ((order_id, price), (order_id))",
        ]:
            result = _plan(
                client,
                f"WITH detail AS ({detail}) "
                "SELECT SUM(o.total) FROM shop.orders o JOIN detail d ON o.id=d.order_id",
            )
            assert result.status_code == 422, result.text
            assert result.json()["detail"]["code"] == "fanout_risk"


def test_claim_holds_sqlite_writer_lock_during_health_recheck(
    client, published, monkeypatch
):
    result = _plan(client)
    assert result.status_code == 200, result.text
    query_id = result.json()["id"]
    real_gate = query_api.evaluate_plan_gate
    competing_errors = []

    def check_with_competing_writer(*args, **kwargs):
        real_gate(*args, **kwargs)
        with closing(
            sqlite3.connect(os.environ["DATAAGENT_DB_PATH"], timeout=0)
        ) as competitor:
            try:
                competitor.execute(
                    "INSERT INTO entity_health_status(project_id, entity_ref, status) VALUES (?,?,?)",
                    ("default", SEMANTIC_ORDERS_REF, "pending_analysis"),
                )
            except sqlite3.OperationalError as exc:
                competing_errors.append(str(exc))

    monkeypatch.setattr(query_api, "evaluate_plan_gate", check_with_competing_writer)
    result = _execute(client, query_id)
    assert result.status_code == 200, result.text
    assert competing_errors == ["database is locked"]
    assert len(published[2]) == 1


def test_explicit_binding_rejects_a_different_calculation_on_the_same_table(
    client, published
):
    result = _plan(
        client,
        "SELECT COUNT(total) FROM shop.orders",
        metric_refs=[SEMANTIC_ORDERS_REF],
    )
    assert result.status_code == 422, result.text
    detail = result.json()["detail"]
    assert detail["code"] == "binding_mismatch"
    assert detail["metric_ref"] == SEMANTIC_ORDERS_REF
    assert detail["expected_dependencies"]["table_refs"] == [ORDERS_TABLE["ref"]]
    assert "expected_dependencies" in detail["message"]
    assert "request_clarification" in detail["message"]
    assert "不要原样重试" in detail["message"]


def test_claim_compares_each_bound_version_when_revision_is_unchanged(
    client, published
):
    metrics, _, submitted = published
    metrics.append(ITEMS_METRIC.copy())
    sql = (
        "SELECT SUM(total) FROM shop.orders UNION ALL SELECT SUM(price) FROM shop.items"
    )
    planned = _plan(client, sql, metric_refs=[SEMANTIC_ORDERS_REF, ITEMS_METRIC["ref"]])
    assert planned.status_code == 200, planned.text
    metrics[1]["definition_version"] = "mv1:updated"
    response = _execute(client, planned.json()["id"])
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "replan_required"
    assert response.json()["detail"]["metric_ref"] == ITEMS_METRIC["ref"]
    assert not submitted


def _seed_candidate_generation(name):
    from semantica_dataagent.db import KnowledgeGeneration

    with sessions().begin() as db:
        db.add(
            KnowledgeGeneration(
                name=name,
                project_id="default",
                build_id=0,
                created_at=datetime.now(UTC).isoformat(),
                deleting=False,
            )
        )


def _eval_headers(client, generation, *, baseline="published-orders"):
    from semantica_dataagent.mcp_context import (
        EVAL_BASELINE_HEADER,
        EVAL_HEADER,
        EVAL_MODE_HEADER,
    )

    c, headers = client
    issued = c.post(
        "/api/v1/eval-tokens",
        headers=headers,
        json={"project_id": "default", "generation": generation},
    )
    assert issued.status_code == 201, issued.text
    return {
        **headers,
        EVAL_HEADER: issued.json()["token"],
        EVAL_MODE_HEADER: "docs",
        **({EVAL_BASELINE_HEADER: baseline} if baseline is not None else {}),
    }


def test_candidate_eval_plan_and_claim_bind_the_candidate_generation(
    client, published, monkeypatch
):
    candidate = "candidate-orders"
    _seed_candidate_generation(candidate)
    eval_headers = _eval_headers(client, candidate)
    loaded = []
    checked = []

    monkeypatch.setattr(
        plan_gate,
        "_load_published",
        lambda _project, generation, _tables: (
            loaded.append(generation) or ([ORDERS_TABLE], [dict(ORDERS_METRIC)], [])
        ),
    )
    monkeypatch.setattr(
        plan_gate,
        "_published_metric_versions",
        lambda _project, generation, _refs: (
            checked.append(generation)
            or {SEMANTIC_ORDERS_REF: ORDERS_METRIC["definition_version"]}
        ),
    )
    c, _ = client
    planned = c.post(
        "/api/v1/queries/plan",
        headers=eval_headers,
        json={"sql": SEMANTIC_ORDERS_SQL},
    )
    assert planned.status_code == 200, planned.text
    assert loaded == [candidate]
    query_id = planned.json()["id"]
    with sessions()() as db:
        saved = json.loads(db.get(QueryExecution, query_id).plan_data)
    assert saved["evaluation_generation"] == candidate

    executed = c.post(
        f"/api/v1/queries/{query_id}/execute", headers=eval_headers, json={}
    )
    assert executed.status_code == 200, executed.text
    assert checked == [candidate]
    assert len(published[2]) == 1


@pytest.mark.parametrize("baseline", [None, "older-published-generation"])
def test_candidate_eval_requires_the_unchanged_baseline_pointer(
    client, published, baseline
):
    candidate = "candidate-orders"
    _seed_candidate_generation(candidate)
    eval_headers = _eval_headers(client, candidate, baseline=baseline)
    c, _ = client
    response = c.post(
        "/api/v1/queries/plan",
        headers=eval_headers,
        json={"sql": SEMANTIC_ORDERS_SQL},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "evaluation_generation_changed"


def test_normal_plan_still_binds_the_published_generation(
    client, published, monkeypatch
):
    loaded = []
    monkeypatch.setattr(
        plan_gate,
        "_load_published",
        lambda _project, generation, _tables: (
            loaded.append(generation) or ([ORDERS_TABLE], [dict(ORDERS_METRIC)], [])
        ),
    )
    result = _plan(client)
    assert result.status_code == 200, result.text
    assert loaded == ["published-orders"]


@pytest.mark.parametrize(
    ("citation", "returns_data", "warns"),
    [(True, False, True), (False, False, False), (True, True, False)],
)
def test_answer_warns_only_for_stale_retrieval_citations(
    client, personal_llm_sk, monkeypatch, citation, returns_data, warns
):
    from semantica_dataagent.agent_plugin import done_event
    from semantica_dataagent.agent_types import AgentEvent
    from test_conversation_share import _provider, _install_runner

    c, headers = client
    answer = "订单总额的定义。"
    if citation:
        answer += f"\n引用：`{SEMANTIC_ORDERS_REF}`"
    events = [AgentEvent("query_result", {})] if returns_data else []
    _install_runner(monkeypatch, [[*events, done_event(answer)]])
    with sessions().begin() as db:
        db.add(
            EntityHealthStatus(
                project_id="default", entity_ref=SEMANTIC_ORDERS_REF, status="stale"
            )
        )
    token = headers["Authorization"].removeprefix("Bearer ")
    provider = _provider(c, token)
    response = c.post(
        "/api/v1/conversations/ask",
        headers=headers,
        json={
            "question": f"解释 {SEMANTIC_ORDERS_REF}",
            "agent": "pi",
            "provider_id": provider["id"],
            "model": "model-a",
        },
    )
    assert response.status_code == 200, response.text
    events = {
        event: json.loads(data)
        for block in response.text.strip().split("\n\n")
        for event, data in [block.removeprefix("event: ").split("\ndata: ", 1)]
    }
    assert ("已标记为 stale" in events["done"]["text"]) == warns
    conversation_id = events["conversation"]["conversation_id"]
    history = c.get(f"/api/v1/conversations/{conversation_id}", headers=headers)
    assert history.status_code == 200, history.text
    assert history.json()["turns"][0]["answer"] == events["done"]["text"]


def test_snapshot_migration_preserves_existing_binding_and_index(client, published):
    from alembic import command
    from semantica_dataagent.cli import _migration_config

    planned = _plan(client)
    assert planned.status_code == 200, planned.text
    query_id = planned.json()["id"]
    config = _migration_config()
    command.downgrade(config, "0070")
    with sqlite3.connect(os.environ["DATAAGENT_DB_PATH"]) as db:
        assert "metric_snapshot" not in {
            column[1] for column in db.execute("PRAGMA table_info(query_plan_bindings)")
        }
        old = db.execute(
            "SELECT * FROM query_plan_bindings WHERE query_id = ?", (query_id,)
        ).fetchone()
        assert old == (
            query_id,
            SEMANTIC_ORDERS_REF,
            ORDERS_METRIC["definition_version"],
            "inferred",
        )
    command.upgrade(config, "0071")
    with sqlite3.connect(os.environ["DATAAGENT_DB_PATH"]) as db:
        assert db.execute(
            "SELECT * FROM query_plan_bindings WHERE query_id = ?", (query_id,)
        ).fetchone() == (*old, None)
        assert "ix_query_plan_bindings_metric_version" in {
            index[1] for index in db.execute("PRAGMA index_list(query_plan_bindings)")
        }


@pytest.mark.parametrize("explicit", [False, True])
def test_deprecated_metrics_are_not_selected_for_new_plans(client, published, explicit):
    metrics, _, _ = published
    metrics[0]["deprecated"] = True
    metrics[0]["replaced_by"] = "replacement"
    body = {"metric_refs": [SEMANTIC_ORDERS_REF]} if explicit else {}
    response = _plan(client, **body)
    assert response.status_code == 422, response.text
    if explicit:
        assert response.json()["detail"]["replaced_by"] == "metric:replacement"


@pytest.mark.parametrize("lifecycle", ["active", "suppressed"])
def test_plan_uses_only_effective_relationship_for_declared_join(
    client, published, lifecycle
):
    metrics, edges, _ = published
    ref = relationship_ref(
        (None, "shop", "orders"), (None, "shop", "items"), [("id", "order_id")]
    )
    metrics[0]["dependencies_json"] = json.dumps(
        {"table_refs": [ORDERS_TABLE["ref"]], "relationship_refs": [ref]}
    )
    edges.append(
        {
            "left_ref": ORDERS_TABLE["ref"],
            "right_ref": ITEMS["ref"],
            "relationship": {
                "ref": ref,
                "cardinality": "one_to_one",
                "from_columns": ["id"],
                "to_columns": ["order_id"],
                "state": json.dumps({"lifecycle": lifecycle}),
            },
        }
    )
    result = _plan(
        client,
        "SELECT SUM(o.total) FROM shop.orders o JOIN shop.items i ON o.id = i.order_id",
        metric_refs=[SEMANTIC_ORDERS_REF],
    )
    if lifecycle == "active":
        assert result.status_code == 200, result.text
    else:
        assert result.status_code == 422, result.text
        detail = result.json()["detail"]
        assert detail["code"] == "cardinality_unknown"
        assert detail["confirmable_relationships"] == []
