"""Production decisions at the shared retrieval policy boundary."""

import pytest

from semantica_dataagent import coverage, project_context


@pytest.mark.parametrize(
    (
        "expressed",
        "kept",
        "denominator",
        "missing",
        "stale",
        "drifted",
        "unscanned",
        "reason",
    ),
    [
        (3, 1, 5, 0, 0, 0, 0, None),
        # Coverage ratio is an observation metric only: 40% no longer blocks.
        (2, 0, 5, 0, 0, 0, 0, None),
        # Narrative share is an observation metric only: 80% no longer blocks.
        (1, 4, 5, 0, 0, 0, 0, None),
        (4, 0, 5, 1, 0, 0, 0, "missing_evidence"),
        (4, 0, 5, 0, 1, 0, 0, "stale_overrides"),
        (4, 0, 5, 0, 0, 1, 0, "drifted_sections"),
        (4, 0, 5, 0, 0, 0, 1, "unscanned_or_incomplete"),
        (0, 0, 0, 0, 0, 0, 0, "empty_denominator"),
    ],
)
def test_category_admission(
    monkeypatch,
    expressed,
    kept,
    denominator,
    missing,
    stale,
    drifted,
    unscanned,
    reason,
):
    monkeypatch.setattr(project_context, "generation_is_readable", lambda *_: True)
    summary = coverage.CategoryCoverage(
        denominator=denominator,
        counts=coverage.Counts(expressed=expressed, kept_in_doc=kept),
        health=coverage.Health(
            missing_evidence=missing,
            stale_overrides=stale,
            drifted_sections=drifted,
            unscanned_documents=unscanned,
        ),
        narrative_ratio=(kept / denominator if denominator else None),
        narrative_limit_exceeded=(denominator > 0 and kept / denominator > 0.2),
    )
    monkeypatch.setattr(
        coverage,
        "read_report",
        lambda project, _: coverage.CoverageReport(
            project_id=project.project_id,
            generation=project.generation,
            categories={"orders": summary},
        ),
    )
    project = project_context.from_values(
        {
            "knowledge_generation": "test",
            "knowledge_mode_policy": "manual",
            "knowledge_retrieval_mode": "structured",
            "structured_categories": '["orders"]',
        }
    )
    assert project.resolve_retrieval_mode(category="orders") == (
        "hybrid" if reason else "structured"
    )
    assert project.retrieval_gate.categories["orders"].reasons == (
        [reason] if reason else []
    )


def test_production_cannot_select_experimental_structured():
    project = project_context.from_values({"knowledge_generation": "test"})
    assert project.resolve_retrieval_mode("structured", "orders") == "rag"


def test_coverage_read_failure_denies_admission(monkeypatch, caplog):
    def unavailable(*_args):
        raise RuntimeError("Coverage graph read failed")

    monkeypatch.setattr(project_context, "generation_is_readable", lambda *_: True)
    monkeypatch.setattr(coverage, "read_report", unavailable)
    project = project_context.from_values(
        {
            "knowledge_generation": "test",
            "knowledge_mode_policy": "manual",
            "knowledge_retrieval_mode": "structured",
            "structured_categories": '["orders"]',
        }
    )
    assert project.resolve_retrieval_mode() == "hybrid"
    assert project.retrieval_gate.categories["orders"].reasons == [
        "coverage_read_failed"
    ]
    assert "Coverage read failed" in caplog.text


def test_read_only_eval_mode_is_bound_to_its_project():
    from semantica_dataagent.auth import Requester
    from semantica_dataagent.mcp_context import bind_mcp_context

    requester = Requester(id="eval", role="eval", token="", credential_type="eval")
    default = project_context.from_values({})
    evaluation = project_context.from_values({}, "sandbox")
    with bind_mcp_context(requester, project_id="sandbox", evaluation_read_only=True):
        assert (
            evaluation.resolve_retrieval_mode("structured", "blocked") == "structured"
        )
        assert default.resolve_retrieval_mode("structured", "blocked") == "rag"
    assert evaluation.resolve_retrieval_mode("structured", "blocked") == "rag"


@pytest.fixture
def settings_client(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient

    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "retrieval.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    token = initialize()
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        yield client


def test_version_history_and_manual_restore(settings_client):
    client = settings_client
    settings = "/api/v1/settings"
    history = "/api/v1/projects/default/retrieval/history"
    initial = {
        "knowledge_mode_policy": "follow_migration",
        "knowledge_retrieval_mode": "rag",
        "structured_categories": '["orders"]',
        "structured_coverage_threshold": "0.85",
    }
    assert client.put(settings, json={"values": initial}).status_code == 200
    assert (
        client.put(
            settings,
            params={"project": "default"},
            json={"values": {"knowledge_retrieval_mode": "structured"}},
        ).status_code
        == 200
    )
    response = client.get(history)
    assert response.status_code == 200, response.text
    changed, verified = response.json()
    assert changed["assessment"]["categories"]["orders"]["reasons"] == [
        "generation_unreadable"
    ]
    assert changed["fingerprint"] != verified["fingerprint"]
    assert verified["verified"]
    assert (
        client.put(settings, json={"values": verified["settings"]}).status_code == 200
    )
    restored, _, _ = client.get(history).json()
    assert restored["settings"] == initial
    assert restored["fingerprint"] != verified["fingerprint"]

    created = client.post(
        "/api/v1/projects", json={"name": "Other", "type": "warehouse"}
    )
    assert created.status_code == 201, created.text
    other_id = created.json()["id"]
    assert client.get(f"/api/v1/projects/{other_id}/retrieval/history").json() == []


@pytest.mark.parametrize("mode", ["rag", "hybrid", "structured"])
@pytest.mark.parametrize("production", ["rag", "structured"])
def test_generation_bound_sampling_mode_overrides_only_read_only_project(
    mode, production, monkeypatch
):
    from semantica_dataagent.auth import Requester
    from semantica_dataagent.mcp_context import bind_mcp_context

    monkeypatch.setattr(project_context, "generation_is_readable", lambda *_: False)
    requester = Requester(
        id="sample", role="eval", token="test", credential_type="eval"
    )
    settings = {
        "knowledge_mode_policy": "manual",
        "knowledge_retrieval_mode": production,
        "knowledge_generation": "test",
    }
    project = project_context.from_values(settings, "sandbox")
    other = project_context.from_values(settings, "another-project")
    with bind_mcp_context(
        requester, project_id="sandbox", evaluation_read_only=True, evaluation_mode=mode
    ):
        assert project.search_mode_before_gate("rag") == mode
        assert project.resolve_retrieval_mode("hybrid", "operations") == mode
        assert project.retrieval_mode == mode
        assert other.search_mode_before_gate("structured") == production
    with bind_mcp_context(requester, project_id="sandbox", evaluation_mode=mode):
        assert project.search_mode_before_gate("structured") == production
    assert project.configured_retrieval_mode == production


@pytest.mark.parametrize("mode", ["rag", "hybrid", "structured"])
def test_exclusive_structured_project_ignores_read_only_evaluation_mode(mode):
    from semantica_dataagent.auth import Requester
    from semantica_dataagent.mcp_context import bind_mcp_context

    requester = Requester(id="eval", role="eval", token="test", credential_type="eval")
    project = project_context.from_values(
        {"knowledge_retrieval_mode": "structured", "_migration_exclusive": True},
        "sandbox",
    )
    with bind_mcp_context(
        requester, project_id="sandbox", evaluation_read_only=True, evaluation_mode=mode
    ):
        assert project.search_mode_before_gate(mode) == "hybrid"
        assert project.resolve_retrieval_mode(mode, "orders") == "hybrid"
        assert project.retrieval_mode == "hybrid"
    assert project.configured_retrieval_mode == "structured"
