"""Exercise automatic proposal retries against real correction review transactions."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from semantica_dataagent import (
    corrections,
    eval_questions,
    historical_tickets,
    knowledge,
    knowledge_synthesizer,
    project_context,
    proposal_suppression,
)
from semantica_dataagent.auth import Requester
from semantica_dataagent.db import CorrectionProposal, User, digest, sessions
from semantica_dataagent.mcp_context import bind_mcp_context
from semantica_dataagent.project_api import create_project_record
from test_historical_tickets import _configure
from test_knowledge_synthesizer import _mock_warehouse_graph

TITLE = "每日退款金额统计"
SQL = "SELECT SUM(amount) FROM shop.refunds"
TARGET = "document:knowledge/rules/refund.md"
PATCH = "# 退款口径\n\n统计净销售额时扣减已完成退款。\n"
COOLDOWN_KEY = "proposal_suppression_cooldown_days"


@pytest.fixture
def proposals(tmp_path, monkeypatch):
    from semantica_dataagent.app import app

    token = _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(project_context, "wake_build_queue", lambda: None)
    _mock_warehouse_graph(monkeypatch, [], [])
    monkeypatch.setattr(knowledge, "existing_refs", lambda *args: set())
    monkeypatch.setattr(
        knowledge_synthesizer, "resolve_llm_provider", lambda *a, **k: None
    )
    project = create_project_record("Refund Review", "warehouse")
    other = create_project_record("Other Review", "warehouse")
    with sessions()() as db:
        token_id = (
            db.query(User).filter_by(credential_digest=digest(token)).one_or_none().id
        )
    return (
        TestClient(app, headers={"Authorization": f"Bearer {token}"}),
        Requester(id=token_id, role="admin", token=token),
        project.id,
        other.id,
    )


def _retry(
    path,
    project,
    requester,
    *,
    run_id="initial",
    frequency=10,
    callers=2,
    sources=(),
    tables=("shop.refunds",),
):
    if path == "ticket":
        decision, proposal_id, _, _ = historical_tickets.propose_ticket_from_discovery(
            project,
            run_id=run_id,
            tpl=SimpleNamespace(
                fingerprint="refund-template",
                tables=tables,
                distinct_callers=callers,
            ),
            candidate_sql=SQL,
            eval_dialect="doris",
            fallback_title=TITLE,
            fallback_caliber="仅统计已完成退款。",
            requester=requester,
            query_history_sample={
                "matches": frequency,
                "size": 100,
                "fixture_extra": 99,
            },
        )
        return proposal_id if decision == "proposed" else None

    # Match the runner's raw cluster input and its persisted, candidate-specific evidence.
    cluster = {
        "fingerprint": "refund-template",
        "tables": list(tables),
        "execution_count": frequency,
    }
    additional_clusters = [
        {**cluster, "fingerprint": source, "execution_count": 1} for source in sources
    ]
    with bind_mcp_context(requester), corrections.trusted_discovery_source():
        candidates = knowledge_synthesizer.synthesize_proposals(
            project_id=project,
            source_type="discovery",
            description=TITLE,
            raw_evidence={
                "run_id": run_id,
                "sql_clusters": [cluster, *additional_clusters],
            },
            skip_duplicates=True,
            llm_fn=lambda _: {
                "route": "new_document",
                "target": TARGET,
                "patch": PATCH,
                "reason": "整理已完成退款的统计口径",
            },
        )
        if not candidates:
            return None
        candidate = candidates[0]
        result = corrections.propose_in_project(
            project,
            target=candidate.target,
            patch=candidate.patch,
            reason=candidate.reason,
            target_kind=candidate.target_kind,
            source="discovery",
            evidence={
                "run_id": run_id,
                "query_history_frequency": frequency,
                "sql_clusters": [cluster, *additional_clusters],
            },
        )
    return result["proposal_id"]


def _review(client, project, proposal_id, action):
    response = client.post(
        f"/api/v1/corrections/{proposal_id}/{action}", params={"project": project}
    )
    assert response.status_code == 200, response.text
    return response.json()


def _pending(project):
    with sessions()() as db:
        return (
            db.query(CorrectionProposal)
            .filter_by(project_id=project, status="pending")
            .count()
        )


@pytest.mark.parametrize("path", ["synthesis", "ticket"])
@pytest.mark.parametrize("action", ["reject", "revert"])
def test_same_evidence_adds_zero_pending_after_review(proposals, path, action):
    client, requester, project, other = proposals
    original = _retry(path, project, requester)
    assert original
    if action == "revert":
        _review(client, project, original, "approve")
    reviewed = _review(client, project, original, action)
    assert reviewed["status"] == {"reject": "rejected", "revert": "reverted"}[action]
    evidence = reviewed["evidence"]["trigger_evidence"]
    if path == "ticket":
        assert evidence["query_history_sample"] == {"matches": 10, "size": 100}
        assert "query_history_frequency" not in evidence
    else:
        assert evidence["query_history_frequency"] == 10
    if action == "revert":
        assert reviewed["revert_commit_sha"]
        assert reviewed["reverted_at"]

    _retry(path, project, requester, run_id="repeat")
    assert _pending(project) == 0
    assert _retry(path, other, requester, run_id="repeat")
    assert _pending(other) == 1
    with sessions()() as db:
        row = db.get(CorrectionProposal, original)
        assert row.status == reviewed["status"]
        assert row.gate_report


@pytest.mark.parametrize(
    "path,increment",
    [
        ("ticket", {"frequency": 15}),
        ("ticket", {"callers": 3}),
        ("ticket", {"tables": ("shop.refunds", "shop.payments")}),
        ("synthesis", {"frequency": 15}),
        ("synthesis", {"tables": ("shop.refunds", "shop.payments")}),
        ("synthesis", {"sources": ("reviewed-source",)}),
    ],
)
def test_new_evidence_creates_pending_proposal(proposals, path, increment):
    client, requester, project, _ = proposals
    original = _retry(path, project, requester)
    assert original
    _review(client, project, original, "reject")
    assert _retry(path, project, requester, run_id="small", frequency=14) is None
    assert _retry(path, project, requester, run_id="new", **increment)
    assert _pending(project) == 1


@pytest.mark.parametrize("path", ["synthesis", "ticket"])
def test_project_can_release_suppression(proposals, path):
    client, requester, project, other = proposals
    for project_id in (project, other):
        proposal = _retry(path, project_id, requester)
        assert proposal
        _review(client, project_id, proposal, "reject")
    response = client.put(
        "/api/v1/settings",
        params={"project": project},
        json={"values": {COOLDOWN_KEY: "0"}},
    )
    assert response.status_code == 200, response.text
    assert _retry(path, project, requester)
    assert _retry(path, other, requester) is None
    assert _pending(other) == 0


def test_cooldown_starts_at_review_and_expires(proposals):
    client, requester, project, _ = proposals
    proposal = _retry("ticket", project, requester)
    assert proposal
    with sessions().begin() as db:
        db.get(CorrectionProposal, proposal).created_at = datetime.now(UTC) - timedelta(
            days=40
        )
        project_context.write_project_setting_value(db, project, COOLDOWN_KEY, "2")
    _review(client, project, proposal, "reject")
    assert _retry("ticket", project, requester) is None
    with sessions().begin() as db:
        db.get(CorrectionProposal, proposal).reviewed_at = datetime.now(
            UTC
        ) - timedelta(days=3)
    assert _retry("ticket", project, requester)


def test_retry_with_new_evidence_still_obeys_ticket_leakage_gate(proposals):
    client, requester, project, _ = proposals
    proposal = _retry("ticket", project, requester)
    assert proposal
    _review(client, project, proposal, "reject")
    eval_questions.upsert_eval_question(
        project,
        question=TITLE,
        caliber="仅统计已完成退款。",
        reference_sql=SQL,
        dialect="doris",
        split="holdout",
        answer_confirmed=True,
    )

    decision, proposal_id, reason, _ = historical_tickets.propose_ticket_from_discovery(
        project,
        run_id="more-executions",
        tpl=SimpleNamespace(
            fingerprint="refund-template",
            tables=["shop.refunds"],
            execution_count=100,
        ),
        candidate_sql=SQL,
        eval_dialect="doris",
        fallback_title=TITLE,
        fallback_caliber="仅统计已完成退款。",
        requester=requester,
    )
    assert (decision, proposal_id, reason) == (
        "deduplicated",
        None,
        "eval_benchmark_leakage_guard",
    )
    assert _pending(project) == 0


@pytest.mark.parametrize("damaged", [False, True])
def test_override_retry_uses_candidate_tables_and_readable_evidence(proposals, damaged):
    from semantica_dataagent.discovery_runner import _enrich_proposal_evidence

    client, _, project, _ = proposals
    structured = {
        "version": 1,
        "metrics": {
            "refunds": {
                "name": "refunds",
                "expression": "SUM(amount)",
                "tables": ["shop.refunds"],
            }
        },
    }
    candidate = SimpleNamespace(
        target="metric:refunds",
        target_kind="override",
        structured_patch=structured,
        reason="退款金额",
        patch="",
        resolved_path="overrides/semantic_overrides.yaml",
    )
    clusters = [
        {
            "fingerprint": fingerprint,
            "tables": tables,
            "execution_count": count,
            "distinct_callers": 2,
            "template_sql": SQL,
            "dialect": "doris",
        }
        for fingerprint, tables, count in [
            ("join", ["shop.refunds", "shop.payments"], 10),
            ("payments", ["shop.payments"], 100),
        ]
    ]
    evidence, _, _ = _enrich_proposal_evidence(
        candidate,
        run_id="first",
        enable_fk_probing=False,
        cluster_summaries=clusters,
        passed_outcomes=[],
    )
    assert [cluster["fingerprint"] for cluster in evidence["sql_clusters"]] == ["join"]
    with sessions().begin() as db:
        row = CorrectionProposal(
            project_id=project,
            owner_id="fixture",
            target=candidate.target,
            target_kind="override",
            patch="",
            original="",
            diff="",
            reason=candidate.reason,
            structured_patch=json.dumps(structured),
            gate_report=json.dumps({"evidence": {"trigger_evidence": evidence}}),
        )
        db.add(row)
        db.flush()
        proposal_id = row.id
    _review(client, project, proposal_id, "reject")

    if damaged:
        with sessions().begin() as db:
            db.get(CorrectionProposal, proposal_id).gate_report = "{"

    def duplicate():
        return knowledge_synthesizer.check_duplicate_candidate(
            project,
            target=candidate.target,
            target_kind="override",
            resolved_path=candidate.resolved_path,
            patch="",
            structured_patch=structured,
            reason=candidate.reason,
            raw_evidence={"sql_clusters": clusters},
        ).is_duplicate

    assert duplicate()
    clusters[0]["distinct_callers"] += 1
    assert duplicate() is damaged


def test_discovery_ticket_retry_matches_rejected_synthesis_sql(proposals):
    client, requester, project, _ = proposals
    with bind_mcp_context(requester), corrections.trusted_discovery_source():
        created = corrections.propose_in_project(
            project,
            target="document:knowledge/historical-tickets/curated-refunds.md",
            target_kind="document",
            patch=historical_tickets.render_ticket_markdown(
                title="汇总退款金额", caliber="只含已完成退款", reference_sql=SQL
            ),
            reason="核对退款汇总口径",
            source="discovery",
            evidence={
                "query_history_frequency": 10,
                "distinct_callers": 2,
                "sql_clusters": [
                    {
                        "fingerprint": "refund-template",
                        "tables": ["shop.refunds"],
                        "execution_count": 10,
                    }
                ],
            },
        )
    _review(client, project, created["proposal_id"], "reject")
    _retry("ticket", project, requester)
    assert _pending(project) == 0
    assert _retry("ticket", project, requester, frequency=15) is None
    assert _retry("ticket", project, requester, callers=3)


@pytest.mark.parametrize("explicit_project", [False, True])
def test_cooldown_setting_round_trip_and_clear(proposals, explicit_project):
    client, _, project, other = proposals
    endpoint = "/api/v1/settings"
    params = {"project": project} if explicit_project else {}
    other_params = {"project": other}

    initial = client.get(endpoint, params=params)
    assert initial.status_code == 200
    assert initial.json().get(COOLDOWN_KEY) == "30"

    for value in ("0", "30", "3650", "", "0", None):
        expected = value or "30"
        saved = client.put(
            endpoint, params=params, json={"values": {COOLDOWN_KEY: value}}
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()[COOLDOWN_KEY] == expected
        assert client.get(endpoint, params=params).json()[COOLDOWN_KEY] == expected
        assert client.get(endpoint, params=other_params).json()[COOLDOWN_KEY] == "30"
        if explicit_project:
            assert client.get(endpoint).json()[COOLDOWN_KEY] == "30"

    stored_project = project if explicit_project else "default"
    with sessions()() as db:
        assert (
            project_context.read_project_setting_value(db, stored_project, COOLDOWN_KEY)
            is None
        )


@pytest.mark.parametrize("value", ["3651", "-1", "abc", " ", " 0 ", "０", "9" * 4301])
def test_cooldown_setting_rejects_invalid_values(proposals, value):
    client, _, _, _ = proposals
    response = client.put("/api/v1/settings", json={"values": {COOLDOWN_KEY: value}})
    assert response.status_code == 422
    assert response.json()["detail"] == "Invalid proposal suppression cooldown"
    assert client.get("/api/v1/settings").json()[COOLDOWN_KEY] == "30"


@pytest.mark.parametrize("value", [None, "", " ", " 0 ", "abc", "-1", "3651", "０"])
def test_duplicate_pool_defaults_to_thirty_days(proposals, value):
    _, _, project, _ = proposals
    now = datetime.now(UTC)
    with sessions().begin() as db:
        project_context.write_project_setting_value(db, project, COOLDOWN_KEY, value)
        db.add_all(
            CorrectionProposal(
                id=proposal_id,
                project_id=project,
                owner_id="fixture",
                target=TARGET,
                patch=PATCH,
                original="",
                diff="",
                reason=TITLE,
                status="rejected",
                reviewed_at=now - timedelta(days=age),
            )
            for proposal_id, age in (("recent", 29), ("expired", 31))
        )
    with sessions()() as db:
        pool = proposal_suppression.duplicate_pool(db, project, ("pending",))
        assert {row.id for row in pool} == {"recent"}


@pytest.mark.parametrize("raww,days", [("007", 7), ("0030", 30)])
def test_cooldown_leading_zeros_use_same_reading(proposals, raww, days):
    client, _, project, _ = proposals
    saved = client.put(
        "/api/v1/settings",
        params={"project": project},
        json={"values": {COOLDOWN_KEY: raww}},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()[COOLDOWN_KEY] == str(days)
    assert client.get("/api/v1/settings", params={"project": project}).json()[
        COOLDOWN_KEY
    ] == str(days)
    now = datetime.now(UTC)
    with sessions().begin() as db:
        db.add_all(
            CorrectionProposal(
                id=proposal_id,
                project_id=project,
                owner_id="fixture",
                target=TARGET,
                patch=PATCH,
                original="",
                diff="",
                reason=TITLE,
                status="rejected",
                reviewed_at=now - timedelta(days=age),
            )
            for proposal_id, age in (("inside", days - 1), ("outside", days + 1))
        )
    with sessions()() as db:
        assert (
            project_context.read_proposal_suppression_cooldown_days(db, project) == days
        )
        pool = proposal_suppression.duplicate_pool(db, project, ("pending",))
        assert {row.id for row in pool} == {"inside"}


@pytest.mark.parametrize("value", ["3651", "-1", "abc", " ", "1.5"])
def test_cooldown_setting_rejects_invalid_values_in_project_scope(proposals, value):
    client, _, project, _ = proposals
    response = client.put(
        "/api/v1/settings",
        params={"project": project},
        json={"values": {COOLDOWN_KEY: value}},
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "Invalid proposal suppression cooldown"
    assert (
        client.get("/api/v1/settings", params={"project": project}).json()[COOLDOWN_KEY]
        == "30"
    )


def test_cooldown_archived_project_is_read_only(proposals):
    client, _, project, _ = proposals
    saved = client.put(
        "/api/v1/settings",
        params={"project": project},
        json={"values": {COOLDOWN_KEY: "7"}},
    )
    assert saved.status_code == 200, saved.text
    assert client.post(f"/api/v1/projects/{project}/archive").status_code == 200, (
        "archive failed"
    )
    read = client.get("/api/v1/settings", params={"project": project})
    assert read.status_code == 200
    assert read.json()[COOLDOWN_KEY] == "7"
    blocked = client.put(
        "/api/v1/settings",
        params={"project": project},
        json={"values": {COOLDOWN_KEY: "0"}},
    )
    assert blocked.status_code == 409
    assert (
        client.get("/api/v1/settings", params={"project": project}).json()[COOLDOWN_KEY]
        == "7"
    )


@pytest.mark.parametrize(
    "previous,current,blocked",
    [
        ({"matches": 10, "size": 100}, {"matches": 15, "size": 100}, False),
        ({"matches": 10, "size": 100}, {"matches": 14, "size": 100}, True),
        ({"matches": 20, "size": 200}, {"matches": 15, "size": 100}, False),
        ({"matches": 10, "size": 100}, {"matches": 30, "size": 300}, True),
        ({"matches": 1, "size": 100}, {"matches": 5, "size": 200}, True),
        ({"matches": 40, "size": 100}, {"matches": 100, "size": 200}, True),
        ({"matches": 0, "size": 100}, {"matches": 5, "size": 100}, False),
        ({"matches": 10}, {"matches": 50, "size": 100}, True),
    ],
    ids=[
        "equal-threshold",
        "equal-below",
        "unequal-growth",
        "unequal-flat",
        "unequal-below-absolute",
        "unequal-below-relative",
        "zero-known",
        "size-missing",
    ],
)
def test_sample_frequency_cooldown(previous, current, blocked):
    proposal = CorrectionProposal(
        status="rejected",
        gate_report=json.dumps(
            {"discovery_evidence": {"query_history_sample": previous}}
        ),
    )
    assert (
        proposal_suppression.blocks_retry(proposal, {"query_history_sample": current})
        is blocked
    )


@pytest.mark.parametrize(
    "invalid_sample",
    [
        pytest.param(None, id="null"),
        pytest.param({"size": 100}, id="matches-missing"),
        pytest.param({"matches": 10}, id="size-missing"),
        pytest.param({"matches": None, "size": 100}, id="matches-null"),
        pytest.param({"matches": "10", "size": 100}, id="matches-string"),
        pytest.param({"matches": False, "size": 100}, id="matches-bool"),
        pytest.param({"matches": 0, "size": True}, id="size-bool"),
        pytest.param({"matches": 0, "size": 0}, id="size-zero"),
        pytest.param({"matches": 101, "size": 100}, id="matches-exceed-size"),
        pytest.param([10, 100], id="not-a-mapping"),
    ],
)
def test_invalid_sample_frequency_stays_unknown_in_both_directions(invalid_sample):
    invalid = {"query_history_sample": invalid_sample}
    high_frequency = {"query_history_sample": {"matches": 40, "size": 100}}

    assert not proposal_suppression._has_new_evidence(high_frequency, invalid, None)
    assert not proposal_suppression._has_new_evidence(invalid, high_frequency, None)
    # A fabricated 0/1 also fails the five-match growth threshold. Check the
    # decoder result to distinguish that regression from an unknown frequency.
    assert proposal_suppression._frequency(invalid, "query_history_frequency") is None


def test_other_evidence_can_release_cooldown_with_unknown_frequency():
    previous = {"query_history_sample": None, "distinct_callers": 2}
    current = {
        "query_history_sample": {"matches": 40, "size": 100},
        "distinct_callers": 3,
    }
    assert proposal_suppression._has_new_evidence(previous, current, None)


@pytest.mark.parametrize(
    "previous,current,blocked",
    [
        ({"query_history_frequency": 10}, {"query_history_frequency": 15}, False),
        ({"query_history_frequency": 10}, {"query_history_frequency": 14}, True),
        (
            {"query_history_frequency": 10},
            {"query_history_sample": {"matches": 40, "size": 100}},
            True,
        ),
        (
            {"query_history_sample": {"matches": 10, "size": 100}},
            {"query_history_frequency": 40},
            True,
        ),
        ({"tables": ["shop.refunds"]}, {"query_history_frequency": 40}, True),
        ({"query_history_frequency": 10}, {"tables": ["shop.refunds"]}, True),
        ({"query_history_frequency": None}, {"query_history_frequency": 40}, True),
        ({"query_history_frequency": 40}, {"query_history_frequency": None}, True),
        (
            {"sql_clusters": [{"fingerprint": "refund"}]},
            {"query_history_frequency": 40},
            True,
        ),
        (
            {"query_history_frequency": 40},
            {"sql_clusters": [{"fingerprint": "refund"}]},
            True,
        ),
        ({"query_history_frequency": 0}, {"query_history_frequency": 5}, False),
    ],
    ids=[
        "legacy-growth",
        "legacy-below",
        "legacy-to-sample",
        "sample-to-legacy",
        "previous-missing",
        "current-missing",
        "previous-legacy-null",
        "current-legacy-null",
        "previous-cluster-count-missing",
        "current-cluster-count-missing",
        "legacy-zero-known",
    ],
)
def test_legacy_or_missing_frequency_cooldown(previous, current, blocked):
    same_table = {"tables": ["shop.refunds"]}
    proposal = CorrectionProposal(
        status="rejected",
        gate_report=json.dumps({"discovery_evidence": {**same_table, **previous}}),
    )
    assert (
        proposal_suppression.blocks_retry(proposal, {**same_table, **current})
        is blocked
    )


@pytest.mark.parametrize("matches,blocked", [(15, False), (14, True)])
def test_raw_sample_clusters_compare_only_candidate_tables(matches, blocked):
    previous = {
        "query_history_sample": {"matches": 10, "size": 100},
        "sql_clusters": [{"fingerprint": "refund", "tables": ["shop.refunds"]}],
        "tables": ["shop.refunds"],
    }
    proposal = CorrectionProposal(
        status="rejected", gate_report=json.dumps({"discovery_evidence": previous})
    )
    current = {
        "sql_clusters": [
            {
                "fingerprint": "refund",
                "tables": ["shop.refunds"],
                "query_history_sample": {"matches": matches, "size": 100},
            },
            {
                "fingerprint": "sales",
                "tables": ["shop.sales"],
                "query_history_sample": {"matches": 40, "size": 100},
            },
        ]
    }
    patch = {"metrics": {"refund": {"tables": ["shop.refunds"]}}}
    assert (
        proposal_suppression.blocks_retry(proposal, current, structured_patch=patch)
        is blocked
    )


@pytest.mark.parametrize(
    "ref",
    [
        "field:shop.refunds.amount",
        "table:shop.refunds",
        "field:hive.shop.refunds.amount",
        "table:hive.shop.refunds",
    ],
    ids=["field", "table", "catalog-field", "catalog-table"],
)
def test_concept_mappings_scope_retry_evidence_to_mapped_tables(ref):
    previous = {
        "sql_clusters": [
            {
                "fingerprint": "refund",
                "tables": ["shop.refunds"],
                "query_history_sample": {"matches": 10, "size": 100},
            }
        ]
    }
    proposal = CorrectionProposal(
        status="rejected", gate_report=json.dumps({"discovery_evidence": previous})
    )
    current = {
        "sql_clusters": [
            {
                "fingerprint": "refund",
                "tables": ["shop.refunds"],
                "query_history_sample": {"matches": 10, "size": 100},
            },
            {
                "fingerprint": "sales",
                "tables": ["shop.sales"],
                "query_history_sample": {"matches": 40, "size": 100},
            },
        ]
    }
    patch = {
        "concepts": {
            "refund_amount": {
                "name": "退款金额",
                "maps_to": [{"ref": ref}],
            }
        }
    }
    assert (
        proposal_suppression.blocks_retry(proposal, current, structured_patch=patch)
        is True
    )


def _tableless_concept_evidence():
    return {
        "sql_clusters": [
            {
                "fingerprint": "gmv",
                "template_sql": "SELECT COUNT(*) FROM shop.dwd_orders WHERE gmv > 0",
                "tables": ["shop.dwd_orders"],
                "query_history_sample": {"matches": 3, "size": 100},
                "distinct_callers": 3,
            }
        ]
    }


def test_tableless_concept_ignores_unrelated_new_tables():
    previous = _tableless_concept_evidence()
    proposal = CorrectionProposal(
        status="rejected", gate_report=json.dumps({"discovery_evidence": previous})
    )
    current = {
        "sql_clusters": [
            *previous["sql_clusters"],
            {
                "fingerprint": "city",
                "template_sql": "SELECT COUNT(*) FROM shop.dim_city",
                "tables": ["shop.dim_city"],
                "query_history_sample": {"matches": 40, "size": 100},
                "distinct_callers": 6,
            },
        ]
    }
    patch = {"concepts": {"gmv_metric": {"name": "成交额"}}}
    assert (
        proposal_suppression.blocks_retry(proposal, current, structured_patch=patch)
        is True
    )


def test_tableless_concept_retries_on_new_relevant_cluster():
    previous = _tableless_concept_evidence()
    proposal = CorrectionProposal(
        status="rejected", gate_report=json.dumps({"discovery_evidence": previous})
    )
    current = {
        "sql_clusters": [
            *previous["sql_clusters"],
            {
                "fingerprint": "gmv_filtered",
                "template_sql": "SELECT COUNT(*) FROM shop.dwd_orders WHERE gmv > 10",
                "tables": ["shop.dwd_orders"],
                "query_history_sample": {"matches": 4, "size": 100},
                "distinct_callers": 4,
            },
        ]
    }
    patch = {"concepts": {"gmv_metric": {"name": "成交额"}}}
    assert (
        proposal_suppression.blocks_retry(proposal, current, structured_patch=patch)
        is False
    )


@pytest.mark.parametrize("incomplete_side", ["current", "previous"])
@pytest.mark.parametrize(
    "invalid_count",
    [
        pytest.param({}, id="missing"),
        pytest.param({"query_history_sample": None}, id="null"),
        pytest.param(
            {"query_history_sample": {"matches": "5", "size": 100}}, id="invalid"
        ),
    ],
)
def test_partial_cluster_frequency_keeps_cooldown(incomplete_side, invalid_count):
    # Skipping the second cluster would make 10/100 to 15/100 look like growth.
    previous = {"query_history_sample": {"matches": 10, "size": 100}}
    current = {"query_history_sample": {"matches": 15, "size": 100}}
    if incomplete_side == "current":
        current = {"sql_clusters": [current, invalid_count]}
    else:
        previous = {"sql_clusters": [previous, invalid_count]}

    proposal = CorrectionProposal(
        status="rejected", gate_report=json.dumps({"discovery_evidence": previous})
    )
    assert proposal_suppression.blocks_retry(proposal, current) is True


def test_complete_cluster_frequencies_accumulate_and_release_cooldown():
    previous = {
        "sql_clusters": [
            {"query_history_sample": {"matches": 6, "size": 100}},
            {"query_history_sample": {"matches": 4, "size": 100}},
        ]
    }
    current = {
        "sql_clusters": [
            {"query_history_sample": {"matches": 9, "size": 100}},
            {"query_history_sample": {"matches": 6, "size": 100}},
        ]
    }
    proposal = CorrectionProposal(
        status="rejected", gate_report=json.dumps({"discovery_evidence": previous})
    )
    assert proposal_suppression.blocks_retry(proposal, current) is False


@pytest.mark.parametrize("inconsistent_side", ["current", "previous"])
@pytest.mark.parametrize(
    "second_cluster",
    [
        pytest.param(
            {"query_history_sample": {"matches": 5, "size": 50}}, id="different-size"
        ),
        pytest.param({"execution_count": 5}, id="legacy-count"),
    ],
)
def test_inconsistent_cluster_denominators_keep_cooldown(
    inconsistent_side, second_cluster
):
    previous = {"query_history_sample": {"matches": 10, "size": 100}}
    current = {"query_history_sample": {"matches": 15, "size": 100}}
    if inconsistent_side == "current":
        current = {"sql_clusters": [previous, second_cluster]}
    else:
        previous = {
            "sql_clusters": [
                {"query_history_sample": {"matches": 5, "size": 100}},
                second_cluster,
            ]
        }

    proposal = CorrectionProposal(
        status="rejected", gate_report=json.dumps({"discovery_evidence": previous})
    )
    assert proposal_suppression.blocks_retry(proposal, current) is True


@pytest.mark.parametrize(
    "second_matches,blocked",
    [
        pytest.param(60, True, id="above-size"),
        pytest.param(40, False, id="equal-to-size"),
    ],
)
def test_current_cluster_total_must_not_exceed_sample_size(second_matches, blocked):
    previous = {"query_history_sample": {"matches": 60, "size": 100}}
    current = {
        "sql_clusters": [
            {"query_history_sample": {"matches": 60, "size": 100}},
            {"query_history_sample": {"matches": second_matches, "size": 100}},
        ]
    }
    proposal = CorrectionProposal(
        status="rejected", gate_report=json.dumps({"discovery_evidence": previous})
    )
    assert proposal_suppression.blocks_retry(proposal, current) is blocked


def test_previous_cluster_total_above_sample_size_is_unknown(monkeypatch):
    from unittest.mock import Mock

    previous = {
        "sql_clusters": [
            {"query_history_sample": {"matches": 60, "size": 100}},
            {"query_history_sample": {"matches": 60, "size": 100}},
        ]
    }
    current = {"query_history_sample": {"matches": 100, "size": 100}}
    proposal = CorrectionProposal(
        status="rejected", gate_report=json.dumps({"discovery_evidence": previous})
    )
    # Even a full current sample cannot outgrow a fabricated rate above 100%.
    # Observe the inputs while still running the real growth comparison.
    compare = Mock(wraps=proposal_suppression._frequency_grew)
    monkeypatch.setattr(proposal_suppression, "_frequency_grew", compare)

    assert proposal_suppression.blocks_retry(proposal, current) is True
    compare.assert_called_once_with(None, (100, 100))


@pytest.mark.parametrize(
    ("previous", "current", "blocked"),
    [
        ({"chunk_sha256": "a" * 64}, {"chunk_sha256": "b" * 64}, False),
        ({"chunk_sha256": "a" * 64}, {"chunk_sha256": "a" * 64}, True),
        (
            {"chunk_sha256": "a" * 64},
            {"chunk_sha256": "b" * 64, "chunk_ref": "another"},
            True,
        ),
        ({"chunk_sha256": None}, {"chunk_sha256": "b" * 64}, True),
        ({"chunk_sha256": "a" * 64}, {"chunk_sha256": None}, True),
        (
            {"chunk_ref": None, "chunk_sha256": "a" * 64},
            {"chunk_ref": None, "chunk_sha256": "b" * 64},
            True,
        ),
    ],
)
def test_document_retry_requires_a_changed_hash_for_the_same_chunk(
    previous, current, blocked
):
    identity = {"chunk_ref": "document:metrics/orders.md#chunk-2"}
    proposal = CorrectionProposal(
        status="rejected",
        gate_report=json.dumps({"evidence": {"trigger_evidence": identity | previous}}),
    )
    assert proposal_suppression.blocks_retry(proposal, identity | current) is blocked


@pytest.mark.parametrize(
    ("previous_section", "current_section", "changes", "blocked"),
    [
        pytest.param("订单数", "指标 / 订单数", {}, False, id="new-parent"),
        pytest.param(
            "指标 / 订单数", "指标 / 订单数", {"start_line": 20}, True, id="same-path"
        ),
        pytest.param(
            "订单数", "退款数", {"chunk_ref": "another"}, True, id="different-chunk"
        ),
        pytest.param("", "订单数", {}, False, id="heading-added"),
        pytest.param("订单数", "", {}, False, id="heading-removed"),
        pytest.param(None, "订单数", {}, True, id="legacy-missing-section"),
        pytest.param("订单数", None, {}, True, id="current-missing-section"),
        pytest.param("订单数", ["订单数"], {}, True, id="malformed-section"),
        pytest.param(
            None, "订单数", {"chunk_sha256": "b" * 64}, False, id="legacy-body-changed"
        ),
    ],
)
def test_document_retry_compares_known_section_paths_for_the_same_chunk(
    previous_section, current_section, changes, blocked
):
    evidence = {
        "chunk_ref": "document:metrics/orders.md#chunk-2",
        "chunk_sha256": "a" * 64,
        "start_line": 10,
    }
    previous = evidence.copy()
    if previous_section is not None:
        previous["section"] = previous_section
    proposal = CorrectionProposal(
        status="rejected",
        gate_report=json.dumps({"evidence": {"trigger_evidence": previous}}),
    )
    current = evidence | {"section": current_section} | changes
    assert proposal_suppression.blocks_retry(proposal, current) is blocked
