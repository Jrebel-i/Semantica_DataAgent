"""Approval impact and compatibility over stored query bindings."""

# ruff: noqa: I001 — initialize the app before importing its modules
import json

import pytest
from semantica_dataagent.app import app  # noqa: F401
from semantica_dataagent import query_api
from semantica_dataagent.db import QueryExecution, QueryPlanBinding, sessions
from test_plan_gate import (
    SEMANTIC_ORDERS_REF,
    _execute,
    _plan,
    published as published_fixture,
)
from test_query_execution import client as query_client


client = query_client
published = published_fixture


def _impact(patch):
    with sessions()() as db:
        analyze = query_api.metric_binding_impact
        return analyze(db, "default", "published-orders", patch)


def _history(query_id):
    with sessions()() as db:
        query = db.get(QueryExecution, query_id)
        binding = db.get(QueryPlanBinding, (query_id, SEMANTIC_ORDERS_REF))
        return (
            query.sql,
            query.plan_data,
            query.rows,
            binding.version,
            json.dumps(binding.metric_snapshot, sort_keys=True),
        )


@pytest.mark.parametrize("replacement", [None, "new-orders"])
@pytest.mark.parametrize("expression", ["SUM(total)", "COUNT(total)"])
def test_impact_lists_planned_and_executed_queries_and_replays(
    client, published, replacement, expression
):
    c, headers = client
    planned = _plan(client, metric_refs=[SEMANTIC_ORDERS_REF]).json()["id"]
    history = _plan(client).json()["id"]
    assert _execute(client, history).status_code == 200
    url = f"/api/v1/queries/{history}/provenance"
    before = c.get(url, headers=headers)
    assert before.status_code == 200, before.text
    stored = _history(history)

    patch = {"expression": expression, "deprecated": True}
    if replacement:
        patch["replaced_by"] = replacement
    report = _impact({"order-total": patch, "unbound": {"deprecated": True}})
    assert SEMANTIC_ORDERS_REF in report
    metric = report[SEMANTIC_ORDERS_REF]
    assert {item["query_id"]: item["status"] for item in metric["queries"]} == {
        planned: "planned",
        history: "succeeded",
    }
    assert metric["new_selection"] == "excluded"
    assert metric["old_binding"] == "preserve_snapshot_replan_on_version_change"
    assert metric["replaced_by"] == (f"metric:{replacement}" if replacement else None)
    assert metric["rollback"] == "revert_proposal_and_publish"
    expected = "consistent" if expression == "SUM(total)" else "different"
    assert {item["status"] for item in metric["replays"]} == {expected}
    assert report["metric:unbound"]["queries"] == []
    assert report["metric:unbound"]["replays"] == []
    assert c.get(url, headers=headers).content == before.content
    assert _history(history) == stored


def test_replay_marks_changed_published_version_and_claim_requires_replan(
    client, published
):
    planned = _plan(client).json()["id"]
    metrics, _, submitted = published
    metrics[0]["definition_version"] = "mv1:updated"
    report = _impact({"order-total": {"deprecated": True}})
    assert SEMANTIC_ORDERS_REF in report
    assert report[SEMANTIC_ORDERS_REF]["replays"][0]["status"] == "different"
    response = _execute(client, planned)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "replan_required"
    assert submitted == []


def test_modified_definition_keeps_the_metric_selectable_for_new_plans(
    client, published
):
    planned = _plan(client).json()["id"]
    metric = _impact({"order-total": {"expression": "COUNT(total)"}})[
        SEMANTIC_ORDERS_REF
    ]
    assert metric["new_selection"] == "current_definition"
    assert metric["replaced_by"] is None
    assert [item["query_id"] for item in metric["queries"]] == [planned]
    assert metric["replays"][0]["status"] == "different"


def test_batch_replay_preserves_all_bindings_and_project_scope(client, published):
    from semantica_dataagent.db import QueryExecution
    from test_plan_gate import ITEMS_METRIC

    metrics, _, _ = published
    metrics.append(ITEMS_METRIC.copy())
    refs = [SEMANTIC_ORDERS_REF, ITEMS_METRIC["ref"]]
    sql = (
        "SELECT SUM(total) FROM shop.orders UNION ALL SELECT SUM(price) FROM shop.items"
    )
    query_id = _plan(client, sql, metric_refs=refs).json()["id"]
    other = _plan(client, sql, metric_refs=refs).json()["id"]
    with sessions().begin() as db:
        row = db.get(QueryExecution, other)
        row.plan_data = json.dumps(
            {**json.loads(row.plan_data), "project_id": "another"}
        )

    report = _impact(
        {
            "order-total": {"deprecated": True, "replaced_by": "metric:new-orders"},
            "item-total": {"expression": "MAX(price)", "deprecated": True},
        }
    )
    for ref in refs:
        impact = report[ref]
        assert [item["query_id"] for item in impact["queries"]] == [query_id]
        assert impact["replays"] == [
            {
                "query_id": query_id,
                "status": "different",
                "checks": {"published": "matched", "proposed": "binding_mismatch"},
                "differences": {
                    ITEMS_METRIC["ref"]: {"proposed_fields": ["expression"]}
                },
            }
        ]
    assert report[SEMANTIC_ORDERS_REF]["replaced_by"] == "metric:new-orders"


def test_replay_compares_historical_snapshot_and_flags_unavailable_storage(
    client, published, monkeypatch
):
    from semantica_dataagent import plan_gate

    query_id = _plan(client).json()["id"]
    metrics, _, _ = published
    metrics[0]["filters"] = ["total > 0"]
    patch = {"order-total": {"deprecated": True}}
    replay = _impact(patch)[SEMANTIC_ORDERS_REF]["replays"][0]
    assert replay["status"] == "different"
    assert replay["differences"] == {
        SEMANTIC_ORDERS_REF: {"published_fields": ["filters"]}
    }

    def storage_unavailable(*_):
        raise OSError("storage temporarily disconnected")

    monkeypatch.setattr(plan_gate, "_load_published", storage_unavailable)
    metric = _impact(patch)[SEMANTIC_ORDERS_REF]
    assert [item["query_id"] for item in metric["queries"]] == [query_id]
    assert metric["replays"] == [
        {
            "query_id": query_id,
            "status": "unavailable",
            "reason": "definition_unavailable",
        }
    ]


def test_proposal_impact_is_visible_to_reviewers_only(client):
    import json

    from semantica_dataagent.db import CorrectionProposal

    c, headers = client
    member = c.post(
        "/api/v1/tokens",
        headers=headers,
        json={"name": "Ordinary member", "role": "user"},
    )
    assert member.status_code == 201, member.text
    member_headers = {"Authorization": f"Bearer {member.json()['token']}"}
    with sessions().begin() as db:
        proposal = CorrectionProposal(
            owner_id=member.json()["id"],
            target=SEMANTIC_ORDERS_REF,
            patch="",
            original="",
            diff="",
            reason="review metric",
            status="approved",
            gate_report=json.dumps(
                {"passed": True, "metric_binding_impact": {"metric:order-total": {}}}
            ),
        )
        db.add(proposal)
        db.flush()
        proposal_id = proposal.id

    path = f"/api/v1/corrections/{proposal_id}"
    for read_path in (path, "/api/v1/corrections"):
        reviewer = c.get(read_path, headers=headers)
        regular = c.get(read_path, headers=member_headers)
        assert reviewer.status_code == regular.status_code == 200
        reviewer_payload = reviewer.json() if read_path == path else reviewer.json()[0]
        regular_payload = regular.json() if read_path == path else regular.json()[0]
        assert "metric_binding_impact" in reviewer_payload["gate_report"]
        assert regular_payload["gate_report"] == {"passed": True}
