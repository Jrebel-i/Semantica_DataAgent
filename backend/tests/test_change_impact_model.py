"""SQLite migration and pull publication coverage for the impact barrier."""

import json
import signal
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

# Initialize the app import order before importing pull routes and services.
from semantica_dataagent import (
    app,  # noqa: F401
    knowledge,
    project_context,
    pull_service,
)
from semantica_dataagent import db as models
from semantica_dataagent.db import (
    Build,
    Project,
    ProjectPullInstance,
    PullRecord,
    sessions,
)
from semantica_dataagent.plugins import PullArtifact

pytest_plugins = ("test_pull_lifecycle",)

DEPENDENCIES = [
    {
        "concept_ref": "concept:revenue",
        "target_refs": ["table:lake.sales.orders", "field:lake.sales.orders.total"],
        "metric_refs": ["metric:revenue"],
    },
]


def test_empty_database_upgrades_through_one_impact_head(tmp_path):
    url = f"sqlite:///{tmp_path / 'empty.db'}"
    config = Config()
    config.set_main_option(
        "script_location", str(Path(models.__file__).parent / "migrations")
    )
    config.set_main_option("sqlalchemy.url", url)

    command.upgrade(config, "head")

    engine = create_engine(url)
    try:
        head = ScriptDirectory.from_config(config).get_current_head()
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == head
            )
        schema = inspect(engine)
        assert {
            "change_impact_runs",
            "entity_health_status",
            "entity_health_stale_reasons",
        } <= set(schema.get_table_names())
        assert "analysis_result" in {
            column["name"] for column in schema.get_columns("change_impact_runs")
        }
        assert schema.get_pk_constraint("entity_health_status")[
            "constrained_columns"
        ] == ["project_id", "entity_ref"]
        assert ["project_id", "instance_id", "base_commit", "head_commit"] in [
            item["column_names"]
            for item in schema.get_unique_constraints("change_impact_runs")
        ]
        with engine.begin() as connection:
            connection.execute(
                text("""
                INSERT INTO change_impact_runs
                    (id, project_id, instance_id, base_commit, head_commit, created_at,
                     pre_change_dependencies, analysis_result)
                VALUES (41, 'default', 'legacy', 'base', 'head', CURRENT_TIMESTAMP,
                        '[]', '{"changes":[]}')
                """)
            )
        command.downgrade(config, "0063")
        assert "analysis_result" not in {
            column["name"]
            for column in inspect(engine).get_columns("change_impact_runs")
        }
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text(
                        "SELECT pre_change_dependencies FROM change_impact_runs WHERE id = 41"
                    )
                ).scalar_one()
                == "[]"
            )
            assert (
                connection.execute(
                    text(
                        "SELECT name FROM sqlite_master WHERE name = 'delete_project_change_impact'"
                    )
                ).scalar_one()
                == "delete_project_change_impact"
            )
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT analysis_result FROM change_impact_runs WHERE id = 41")
                ).scalar_one()
                is None
            )
        command.downgrade(config, "0060")
        assert "impact_snapshot" not in {
            column["name"] for column in inspect(engine).get_columns("pull_records")
        }
        with engine.begin() as connection:
            connection.execute(
                text("""
                INSERT INTO pull_records
                    (id, project_id, instance_id, status, started_at, tables, tasks, "commit")
                VALUES (42, 'default', 'legacy', 'succeeded', '2026-01-01 00:00:00', 10, 2, 'old-head')
            """)
            )
            previous = connection.execute(
                text("SELECT * FROM pull_records WHERE id = 42")
            ).one()
        command.upgrade(config, "head")
        with engine.connect() as connection:
            restored = connection.execute(
                text("SELECT * FROM pull_records WHERE id = 42")
            ).one()
            assert tuple(restored) == (*previous, None)
    finally:
        engine.dispose()


@pytest.fixture
def pulls(env, monkeypatch):
    client, _, state, _ = env
    project = client.post(
        "/api/v1/projects", json={"name": "Impact Warehouse", "type": "warehouse"}
    ).json()["id"]
    instances_url = f"/api/v1/projects/{project}/pull-instances"
    assert (
        client.post(
            instances_url,
            json={
                "id": "orders",
                "plugin_id": "mem_stub",
                "display_name": "Orders",
                "parameters": {"url": "https://stub.local", "token": "stub"},
                "catalog_prefix": "lake",
                "task_namespace": "orders",
                "drop_threshold": 0.5,
            },
        ).status_code
        == 201
    )
    graph_calls = []

    class Graph:
        def execute_query(self, query, params):
            graph_calls.append(params)
            return {
                "success": True,
                "records": DEPENDENCIES if "ossie_prefix" in params else [],
            }

    monkeypatch.setattr(knowledge, "read_graph", lambda _values: Graph())

    def pull(version, tables=10):
        state["artifact"] = PullArtifact(
            ossie_models={"orders.yaml": f"name: {version}\n".encode()},
            table_count=tables,
        )
        response = client.post(f"{instances_url}/orders/pull")
        assert response.status_code == 200, response.text
        return response.json()

    return project, pull, graph_calls


def _runs(db):
    return db.execute(
        text(
            "SELECT id, base_commit, head_commit, status, pre_change_snapshot_ref "
            "FROM change_impact_runs ORDER BY id"
        )
    ).all()


def _health(db):
    return dict(
        db.execute(text("SELECT entity_ref, status FROM entity_health_status")).all()
    )


def test_baseline_then_changed_pull_sets_barrier_before_waking_build(
    pulls, monkeypatch
):
    project, pull, graph_calls = pulls
    first = pull("v1")
    assert first["status"] == "succeeded"
    with sessions()() as db:
        [(baseline, base, head, status, _)] = _runs(db)
        assert (base, head, status) == (first["commit"], first["commit"], "completed")
        assert _health(db) == {}
    assert graph_calls == []

    observed = []

    def wake():
        with sessions()() as db:
            row = (
                db.query(PullRecord)
                .filter_by(project_id=project)
                .order_by(PullRecord.id.desc())
                .first()
            )
            observed.append(
                (row.status, db.get(Build, row.build_id).status, _runs(db), _health(db))
            )

    monkeypatch.setattr(project_context, "wake_build_queue", wake)
    second = pull("v2")
    assert second["status"] == "succeeded"
    third = pull("v3")
    assert third["status"] == "succeeded"

    assert len(observed) == 2
    for (pull_status, build_status, runs, health), result in zip(
        observed, (second, third), strict=True
    ):
        assert (pull_status, build_status) == ("succeeded", "queued")
        run_id, base, head, status, snapshot = runs[-1]
        assert run_id != baseline
        assert (base, head, status) == (first["commit"], result["commit"], "pending")
        assert snapshot
        assert health == dict.fromkeys(
            [
                "concept:revenue",
                "table:lake.sales.orders",
                "field:lake.sales.orders.total",
                "metric:revenue",
            ],
            "pending_analysis",
        )
    assert all(call["ossie_prefix"] == "ossie/orders/" for call in graph_calls)


@pytest.mark.parametrize(
    ("version", "tables", "status", "skipped_reason"),
    [
        ("v1", 10, "succeeded", "no_changes"),
        ("zero", 0, "blocked", None),
        ("drop", 4, "blocked", None),
    ],
)
def test_uncommitted_pull_leaves_barrier_empty(
    pulls, version, tables, status, skipped_reason
):
    _, pull, _ = pulls
    assert pull("v1")["status"] == "succeeded"
    outcome = pull(version, tables)
    assert (outcome["status"], outcome["skipped_reason"]) == (status, skipped_reason)
    assert outcome["commit"] is None
    with sessions()() as db:
        assert len(_runs(db)) == 1
        assert _health(db) == {}


def test_completed_analysis_advances_base_and_keeps_multiple_stale_reasons(pulls):
    project, pull, _ = pulls
    assert pull("v1")["status"] == "succeeded"
    analyzed = pull("v2")
    assert analyzed["status"] == "succeeded"
    entity = "metric:revenue"
    with sessions().begin() as db:
        impact = (
            db.query(models.ChangeImpactRun)
            .filter_by(head_commit=analyzed["commit"])
            .one()
        )
        with pytest.raises(ValueError, match="Invalid impact run transition"):
            impact.transition_to("completed")
        for status in (
            "diffing",
            "failed",
            "pending",
            "diffing",
            "analyzing",
            "proposing",
            "completed",
        ):
            impact.transition_to(status)
        assert impact.finished_at is not None
        health = db.get(models.EntityHealthStatus, (project, entity))
        health.status = "stale"
        health.severity = "breaking"
        health.stale_reason = "field_removed"
        for broken_ref in (
            "field:lake.sales.orders.total",
            "field:lake.sales.orders.tax",
        ):
            db.add(
                models.EntityHealthStaleReason(
                    project_id=project,
                    entity_ref=entity,
                    impact_run_id=impact.id,
                    reason_type="field_removed",
                    broken_ref=broken_ref,
                )
            )

    changed = pull("v3")
    assert changed["status"] == "succeeded"
    with sessions()() as db:
        assert _runs(db)[-1][1:4] == (analyzed["commit"], changed["commit"], "pending")
        health = db.get(models.EntityHealthStatus, (project, entity))
        assert (health.status, health.severity, health.stale_reason) == (
            "pending_analysis",
            "breaking",
            "field_removed",
        )
        assert (
            db.query(models.EntityHealthStaleReason)
            .filter_by(project_id=project, entity_ref=entity)
            .count()
            == 2
        )


def test_git_commit_recovery_rolls_back_entire_sql_write_and_retries_once(
    pulls, monkeypatch
):
    project, pull, _ = pulls
    assert pull("v1")["status"] == "succeeded"
    script = """
import json, os, signal, sys
from types import SimpleNamespace
from semantica_dataagent import app, knowledge, pull_service
from semantica_dataagent.plugins import PullArtifact

project, dependencies = sys.argv[1:]
puller = SimpleNamespace(pull=lambda _context: PullArtifact(
    ossie_models={"orders.yaml": b"name: v2\\n"}, table_count=10
))
pull_service.discover = lambda: {("puller", "mem_stub"): puller}
knowledge.read_graph = lambda _values: SimpleNamespace(execute_query=lambda *_: {
    "success": True, "records": json.loads(dependencies)
})
add_build = pull_service.add_queued_build

def interrupt_after_queued_build(*args, **kwargs):
    add_build(*args, **kwargs)
    os.kill(os.getpid(), signal.SIGKILL)

pull_service.add_queued_build = interrupt_after_queued_build
pull_service.run_instance_pull(project, "orders")
"""
    child = subprocess.run(
        [sys.executable, "-c", script, project, json.dumps(DEPENDENCIES)],
        check=False,
        timeout=30,
    )
    assert child.returncode == -signal.SIGKILL

    with sessions()() as db:
        row = db.query(PullRecord).filter_by(project_id=project, status="running").one()
        record_id = row.id
        assert db.query(Build).filter_by(project_id=project).count() == 1
        assert len(_runs(db)) == 1
        assert _health(db) == {}

    monkeypatch.setattr(
        knowledge,
        "read_graph",
        lambda _values: pytest.fail("must use the journaled snapshot"),
    )

    def unreadable_log(*args, **kwargs):
        raise ValueError("Source git operation failed")

    with monkeypatch.context() as patch:
        patch.setattr(pull_service, "git", unreadable_log)
        with pytest.raises(ValueError, match="Source git operation failed"):
            pull_service.recover_pulls(record_id)
    with sessions()() as db:
        assert db.get(PullRecord, record_id).status == "running"

    pull_service.recover_pulls()
    pull_service.recover_pulls(record_id)

    with sessions().begin() as db:
        row = db.get(PullRecord, record_id)
        assert row.status == "succeeded"
        head = row.commit
        runs = _runs(db)
        assert len(runs) == 2
        assert runs[-1][2:4] == (head, "pending")
        saved = db.execute(
            text(
                "SELECT pre_change_dependencies FROM change_impact_runs "
                "WHERE id = :run_id"
            ),
            {"run_id": runs[-1][0]},
        ).scalar_one()
        assert json.loads(saved) == DEPENDENCIES
        assert _health(db)["metric:revenue"] == "pending_analysis"
        # Re-register the same head through a second pending pull row.
        duplicate = PullRecord(
            project_id=project,
            instance_id="orders",
            source_directory=row.source_directory,
            operation_id=row.operation_id,
            status="running",
            started_at=datetime.now(UTC),
        )
        db.add(duplicate)

    pull_service.recover_pulls()
    with sessions()() as db:
        assert _runs(db) == runs
        assert _health(db)["metric:revenue"] == "pending_analysis"


def test_recreated_instance_starts_at_its_own_baseline(pulls):
    project, pull, graph_calls = pulls
    assert pull("v1")["status"] == "succeeded"
    with sessions().begin() as db:
        old_instance = db.get(ProjectPullInstance, (project, "orders"))
        db.delete(old_instance)
        db.flush()
        db.add(
            ProjectPullInstance(
                project_id=project,
                id="orders",
                plugin_id="mem_stub",
                display_name="Recreated Orders",
            )
        )
    recreated = pull("v2")
    assert recreated["status"] == "succeeded"
    with sessions()() as db:
        assert _runs(db)[-1][1:4] == (
            recreated["commit"],
            recreated["commit"],
            "completed",
        )
        assert _health(db) == {}
    assert graph_calls == []


def test_archived_post_commit_pull_finishes_before_next_pull(pulls, monkeypatch):
    project, pull, _ = pulls
    first = pull("v1")
    assert first["status"] == "succeeded"
    publish = pull_service.publish_pull_instance

    def archive_after_commit(*args, **kwargs):
        result = publish(*args, **kwargs)
        with sessions().begin() as db:
            db.get(Project, project).status = "archived"
        return result

    with monkeypatch.context() as patch:
        patch.setattr(pull_service, "publish_pull_instance", archive_after_commit)
        interrupted = pull("v2")
    assert interrupted["status"] == "running"
    pull_service.recover_pulls()
    with sessions().begin() as db:
        assert len(_runs(db)) == 1
        assert _health(db) == {}
        db.get(Project, project).status = "active"

    assert pull("v2")["skipped_reason"] == "no_changes"
    with sessions()() as db:
        row = db.get(PullRecord, interrupted["id"])
        assert row.status == "succeeded"
        assert _runs(db)[-1][1:4] == (first["commit"], row.commit, "pending")
        assert _health(db)["metric:revenue"] == "pending_analysis"
