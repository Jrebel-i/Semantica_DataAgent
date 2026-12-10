"""D12 category decisions and verified read purposes through the normal entry points."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from semantica_dataagent import (
    knowledge,
    mcp_context,
    project_context,
    query_api,
    source_freeze,
)
from semantica_dataagent import migration_category_state as lifecycle
from semantica_dataagent.db import (
    Build,
    KnowledgeGeneration,
    MigrationGenerationState,
    ProjectAudit,
    ProjectSetting,
    generation_pointer,
    sessions,
)
from sqlalchemy import select
from test_eval_credentials import _mcp_call
from test_migration_scan_pages import _freeze, scan_api  # noqa: F401

PROJECT = "default"
GEN = "scan_generation"
CATEGORY = "sales"
LIST = "structured_categories"


def _state():
    with sessions()() as db:
        return lifecycle.category_states(db, PROJECT)


def _set_frozen(frozen):
    with sessions().begin() as db:
        key = source_freeze.CATEGORY_FREEZE_KEY
        if frozen:
            db.merge(
                ProjectSetting(
                    project_id=PROJECT,
                    key=key,
                    value=json.dumps(
                        {
                            "categories": {
                                CATEGORY: {
                                    "state": "frozen",
                                    "source_commit": "a" * 40,
                                    "reviewed_source_commit": "a" * 40,
                                    "frozen_at": datetime.now(UTC).isoformat(),
                                    "frozen_by": "test",
                                    "increment": {
                                        "requested_source_commit": "a" * 40,
                                        "source_commit": "a" * 40,
                                        "recalculated": False,
                                        "commit_count": 0,
                                    },
                                }
                            }
                        }
                    ),
                )
            )
        elif row := db.get(ProjectSetting, (PROJECT, key)):
            db.delete(row)


@pytest.fixture
def serving(scan_api):  # noqa: F811
    client, headers, *_ = scan_api
    with sessions().begin() as db:
        db.get(KnowledgeGeneration, GEN).d1_marked = True
    switch = client.post(f"/api/v1/generations/{GEN}/switch", headers=headers)
    assert switch.status_code == 200, switch.text
    snapshot, run_id = _freeze(GEN)
    path = f"/api/v1/migrations/{snapshot}"
    scan = client.post(f"{path}/scan", headers=headers, json={"run_id": run_id})
    assert scan.status_code == 200, scan.text
    _set_frozen(True)
    ruling = client.post(
        f"{path}/adjudications",
        headers=headers,
        json={"kind": "empty_category", "category": CATEGORY, "reason": "复核空分类"},
    )
    assert ruling.status_code == 201, ruling.text
    status = client.get(f"{path}/status", headers=headers).json()
    assert status["categories"][0]["status"]["admitted"], status
    return client, headers, path


def _adopt(serving, *, expected=200):
    client, headers, path = serving
    result = client.post(f"{path}/adopt", headers=headers, json={"category": CATEGORY})
    assert result.status_code == expected, result.text
    return result


def _status(serving):
    client, headers, path = serving
    response = client.get(
        f"{path}/status", headers=headers, params={"category": CATEGORY}
    )
    assert response.status_code == 200, response.text
    return response.json()["read_decision"]


def _search(serving, *, scope="docs", category=CATEGORY):
    client, headers, _ = serving
    return client.get(
        "/api/v1/search",
        headers=headers,
        params={"query": "订单", "scope": scope, "category": category},
    )


@pytest.mark.parametrize("failure", ["deleting", "abandoned", "admission_lost"])
def test_rest_adopt_degrade_and_restore(serving, monkeypatch, caplog, failure):
    monkeypatch.setattr(knowledge, "embed", lambda values, queries: [[1.0]])
    monkeypatch.setattr(
        knowledge, "read_vectors", lambda _: SimpleNamespace(search=lambda **_: [[]])
    )
    client, headers, _ = serving
    configured = client.put(
        "/api/v1/settings",
        headers=headers,
        json={"values": {"knowledge_retrieval_mode": "structured"}},
    )
    assert configured.status_code == 200, configured.text
    untouched = {
        "state": "pending",
        "generation": None,
        "reason": "waiting_for_scan",
        "updated_at": datetime.now(UTC).isoformat(),
        "updated_by": "fixture",
    }
    with sessions().begin() as db:
        db.add(
            ProjectSetting(
                project_id=PROJECT,
                key=lifecycle.KEY,
                value=json.dumps({"other": untouched}),
            )
        )
    assert _status(serving)["category_state"] == "pending"
    assert _status(serving)["mode"] == "rag"
    assert _search(serving).status_code == 200
    _adopt(serving)
    assert _state()[CATEGORY]["state"] == "adopted"
    assert project_context.current_project().retrieval_mode == "structured"
    assert client.get("/api/v1/projects/default/retrieval", headers=headers).json()[
        "effective_mode"
    ] == "structured"
    assert _state()[CATEGORY]["generation"] == GEN
    assert _state()["other"] == untouched
    assert _status(serving) == {
        "category_state": "adopted",
        "generation": GEN,
        "mode": "structured",
        "reason": "admitted",
        "source_doc_readable": False,
    }
    assert _search(serving).status_code == 403

    if failure == "admission_lost":
        _set_frozen(False)
    else:
        with sessions().begin() as db:
            if failure == "deleting":
                db.get(KnowledgeGeneration, GEN).deleting = True
            else:
                db.add(
                    MigrationGenerationState(
                        project_id=PROJECT,
                        generation=GEN,
                        abandoned_at=datetime.now(UTC),
                    )
                )

    result = _search(serving)
    assert result.status_code == (200 if failure == "admission_lost" else 503), (
        result.text
    )
    if failure != "admission_lost":
        assert result.json()["code"] == "no_readable_generation"
    assert _state()[CATEGORY]["state"] == "degraded"
    assert project_context.current_project().retrieval_mode == "hybrid"
    assert client.get("/api/v1/projects/default/retrieval", headers=headers).json()[
        "effective_mode"
    ] == "hybrid"
    assert _state()[CATEGORY]["updated_by"] == "system"
    assert _state()["other"] == untouched
    assert "Migration admission lost" in caplog.text

    if failure == "admission_lost":
        _set_frozen(True)
    else:
        with sessions().begin() as db:
            if failure == "deleting":
                db.get(KnowledgeGeneration, GEN).deleting = False
            else:
                db.delete(db.get(MigrationGenerationState, (PROJECT, GEN)))
    assert _status(serving) == {
        "category_state": "degraded",
        "generation": GEN,
        "mode": "hybrid",
        "reason": "admission_lost",
        "source_doc_readable": True,
    }
    result = _search(serving)
    assert result.status_code == 200, result.text
    assert project_context.current_project().migration_exclusive
    _adopt(serving)
    assert _state()[CATEGORY]["state"] == "adopted"


def test_settings_writes_and_first_adopt_are_atomic(serving):
    client, headers, _ = serving

    def put(entry, values):
        if entry == "project":
            return client.put(
                "/api/v1/projects/default/retrieval", headers=headers, json=values
            )
        params = {"project": PROJECT} if entry == "scoped_platform" else {}
        return client.put(
            "/api/v1/settings", headers=headers, params=params, json={"values": values}
        )

    def current_list():
        with sessions()() as db:
            return project_context.read_project_setting_value(db, PROJECT, LIST)

    assert put("project", {LIST: '["other"]'}).status_code == 200
    _adopt(serving, expected=409)
    assert _state() == {}
    assert current_list() == '["other"]'
    assert put("global", {LIST: "[]"}).status_code == 200
    _adopt(serving)
    assert json.loads(current_list()) == [CATEGORY]
    with sessions()() as db:
        audit = db.scalar(
            select(ProjectAudit).filter_by(action="migration_category_adopted")
        )
        assert audit.project_id == PROJECT
        assert json.loads(audit.detail)["previous_structured_categories"] == []
        assert json.loads(audit.detail)["structured_categories"] == [CATEGORY]
    for state in ("adopted", "degraded"):
        assert _state()[CATEGORY]["state"] == state
        for entry in ("project", "global", "scoped_platform"):
            for proposed in ('["sales", "other"]', "[]", None):
                response = put(
                    entry, {LIST: proposed, "knowledge_retrieval_mode": "rag"}
                )
                assert response.status_code == 409, response.text
            assert (
                put(entry, {"structured_coverage_threshold": "0.9"}).status_code == 200
            )
        assert json.loads(current_list()) == [CATEGORY]
        assert project_context.current_project().configured_retrieval_mode == "rag"
        if state == "adopted":
            _set_frozen(False)
            lifecycle.read_policy(project_context.current_project(), CATEGORY)


@pytest.mark.parametrize(
    ("state", "exclusive", "admitted", "expected"),
    [
        ("pending", False, False, ("hybrid", True, "non_exclusive")),
        ("pending", True, True, ("hybrid", True, "no_admitted_generation")),
        ("degraded", True, True, ("hybrid", True, "admission_lost")),
        ("adopted", True, False, ("hybrid", True, "admission_lost")),
        ("adopted", True, True, ("structured", False, "admitted")),
    ],
)
def test_read_decision_truth_table(state, exclusive, admitted, expected):
    decision = lifecycle.read_decision(
        state,
        GEN,
        "structured",
        exclusive=exclusive,
        readable=True,
        admitted=admitted,
    )
    assert decision.generation == GEN
    assert (decision.mode, decision.source_doc_readable, decision.reason) == expected


def _add_generation(name, *, d1=True):
    with sessions().begin() as db:
        build = Build(
            project_id=PROJECT,
            status="succeeded",
            started_at="2026-01-01T00:00:00Z",
            counts="{}",
            generation=name,
        )
        db.add(build)
        db.flush()
        db.add(KnowledgeGeneration(name=name, build_id=build.id, d1_marked=d1))


def test_switch_checks_admission_and_late_degrade_rechecks_pointer(
    serving, monkeypatch
):
    client, headers, _ = serving

    def switch(name):
        return client.post(f"/api/v1/generations/{name}/switch", headers=headers)

    _add_generation("rollback", d1=False)
    assert switch("rollback").status_code == 200
    assert switch(GEN).status_code == 200
    _adopt(serving, expected=200)
    assert switch("rollback").status_code == 409
    with sessions().begin() as db:
        assert generation_pointer(db).generation == GEN
        db.get(KnowledgeGeneration, "rollback").d1_marked = True
    assert switch("rollback").status_code == 409
    snapshot, run_id = _freeze("rollback")
    path = f"/api/v1/migrations/{snapshot}"
    response = client.post(f"{path}/scan", headers=headers, json={"run_id": run_id})
    assert response.status_code == 200, response.text
    response = client.post(
        f"{path}/adjudications",
        headers=headers,
        json={"kind": "empty_category", "category": CATEGORY, "reason": "复核空分类"},
    )
    assert response.status_code == 201, response.text
    degrade = lifecycle.degrade_cas

    def switch_before_degrade(project_id, generation, categories):
        assert generation == GEN
        assert switch("rollback").status_code == 200
        degrade(project_id, generation, categories)

    with sessions().begin() as db:
        db.get(KnowledgeGeneration, GEN).deleting = True
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "degrade_cas", switch_before_degrade)
        assert _search(serving).status_code == 503
    assert _state()[CATEGORY]["state"] == "adopted"
    assert _status(serving)["generation"] == "rollback"
    assert _status(serving)["mode"] == "structured"
    # Same pointer, admission recovered before the writer lock.
    lifecycle.degrade_cas(PROJECT, "rollback", {CATEGORY})
    assert _state()[CATEGORY]["state"] == "adopted"


def test_verified_eval_purpose_for_three_sources(serving, monkeypatch):
    client, headers, _ = serving
    runtime_token = headers["Authorization"].split()[1]
    unbound, _ = mcp_context.issue_eval_credential(PROJECT)
    bound, _ = mcp_context.issue_eval_credential(PROJECT, generation=GEN)
    _adopt(serving)
    _set_frozen(False)
    observations = []

    def observe():
        project = project_context.current_project()
        token = project_context.evidence_token(
            project, "user:1", "document:1", "section:1"
        )
        purpose = project_context.read_purpose(PROJECT)
        observations.append(
            (
                purpose,
                project_context.bound_generation(PROJECT),
                project.generation,
                bool(token),
            )
        )
        lifecycle.read_policy(project, CATEGORY)
        return []

    monkeypatch.setattr(knowledge, "search", lambda *args, **kwargs: observe())
    args = {"query": "订单", "scope": "all"}
    host = {"host": "127.0.0.1:8000"}
    response = _mcp_call(client, unbound, "search_knowledge", args, extra_headers=host)
    assert response.status_code == 200, response.text
    assert observations.pop() == ("evaluation", None, GEN, True)
    assert _state()[CATEGORY]["state"] == "adopted"

    mcp_context.register_eval_token(runtime_token, PROJECT)
    try:
        response = _mcp_call(
            client, runtime_token, "search_knowledge", args, extra_headers=host
        )
        assert response.status_code == 200, response.text
        assert observations.pop() == ("evaluation", None, GEN, True)
    finally:
        mcp_context.unregister_eval_token(runtime_token)
    assert _state()[CATEGORY]["state"] == "adopted"

    def plan_probe(*args, **kwargs):
        observe()
        return {"generation": kwargs["expected_generation"]}

    monkeypatch.setattr(query_api, "_create_plan", AsyncMock(side_effect=plan_probe))
    rejected = client.post(
        "/api/v1/queries/plan",
        headers={
            **headers,
            mcp_context.EVAL_MODE_HEADER: "structured",
            mcp_context.EVAL_HEADER: "unverified-test-marker",
        },
        json={"sql": "SELECT 1"},
    )
    assert rejected.status_code == 403, rejected.text
    assert observations == []
    response = client.post(
        "/api/v1/queries/plan",
        headers={
            **headers,
            mcp_context.EVAL_MODE_HEADER: "structured",
            mcp_context.EVAL_HEADER: bound,
        },
        json={"sql": "SELECT 1"},
    )
    assert response.status_code == 200, response.text
    assert observations.pop() == ("evaluation", GEN, GEN, True)
    assert _state()[CATEGORY]["state"] == "adopted"

    with project_context.bind_generation(PROJECT, "other_generation"):
        assert project_context.read_purpose(PROJECT) == "runtime"
        assert project_context.read_generation(PROJECT, GEN) == "other_generation"
        assert (
            lifecycle.read_policy(project_context.current_project(), CATEGORY).mode
            == "unavailable"
        )
        assert _state()[CATEGORY]["state"] == "adopted"
    with project_context.bind_generation(PROJECT, GEN):
        assert project_context.read_purpose(PROJECT) == "runtime"
        observe()
    purpose, generation, read, evidence = observations.pop()
    assert (purpose, generation, read) == ("runtime", GEN, GEN)
    assert evidence
    assert _state()[CATEGORY]["state"] == "degraded"
