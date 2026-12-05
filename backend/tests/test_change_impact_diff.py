"""Impact analysis through committed pull artifacts and the persisted run queue."""

import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from test_change_impact_model import pulls as pull_fixture  # noqa: F401

from semantica_dataagent import change_impact_diff as diff
from semantica_dataagent import change_impact_service as impact
from semantica_dataagent import project_context
from semantica_dataagent.db import (
    ChangeImpactRun,
    EntityHealthStaleReason,
    EntityHealthStatus,
    sessions,
)
from semantica_dataagent.plugins import PullArtifact
from semantica_dataagent.scheduler import PullInstanceScheduler

pytest_plugins = ("test_pull_lifecycle",)

TABLE = "table:lake.sales.orders"
FIELD = "field:lake.sales.orders.total"
TASK = "task:orders%3Aload"
METRIC = "metric:revenue"
CONCEPT = "concept:revenue"


def test_schema_diff_keeps_all_rename_candidates_at_jaccard_boundary():
    common = {f"c{i}": ("int", False) for i in range(7)}
    old = diff.Snapshot(
        tables={
            ("lake", "sales", "old"): common,
            ("lake", "sales", "orders"): {
                "a": ("int", False),
                "b": ("string", False),
                "c": ("int", False),
            },
        }
    )
    new = diff.Snapshot(
        tables={
            ("lake", "sales", "new_a"): common | dict.fromkeys("xyz", ("int", False)),
            ("lake", "sales", "new_b"): common | dict.fromkeys("klm", ("int", False)),
            ("lake", "sales", "new_c"): {
                **{f"c{i}": ("int", False) for i in range(6)},
                **dict.fromkeys("xyz", ("int", False)),
            },
            ("other", "sales", "old"): common,
            ("lake", "sales", "orders"): {
                "a": ("bigint", False),
                "b": ("decimal", False),
                "d": ("int", False),
            },
        }
    )
    changes = {(c.kind, c.ref): c for c in diff.diff_snapshots(old, new)}
    assert changes["table_deleted", "table:lake.sales.old"].candidates == (
        "table:lake.sales.new_a",
        "table:lake.sales.new_b",
    )
    assert ("table_added", "table:other.sales.old") in changes
    assert ("compatible_widening", "field:lake.sales.orders.a") in changes
    assert ("incompatible_change", "field:lake.sales.orders.b") in changes
    assert changes["field_deleted", "field:lake.sales.orders.c"].candidates == (
        "field:lake.sales.orders.d",
    )


def test_partition_toggle_is_an_incompatible_breaking_change():
    old = diff.Snapshot(tables={("lake", "sales", "orders"): {"dt": ("string", False)}})
    new = diff.Snapshot(tables={("lake", "sales", "orders"): {"dt": ("string", True)}})
    [change] = diff.diff_snapshots(old, new)
    assert (change.kind, change.before, change.after) == (
        "partition_changed",
        False,
        True,
    )


def test_task_deleted_carries_outputs_from_the_pre_change_snapshot(monkeypatch):
    monkeypatch.setattr(
        diff,
        "_fingerprint",
        lambda _task: {
            "ast": "removed",
            "dialect": "hive",
            "outputs": [("lake", "sales", "orders")],
        },
    )
    old = diff.Snapshot(
        tables={("lake", "sales", "orders"): {"id": ("int", False)}},
        tasks={TASK: {"sql": "INSERT INTO lake.sales.orders SELECT 1"}},
    )
    new = diff.Snapshot(
        tables={("lake", "sales", "orders"): {"id": ("int", False)}}, tasks={}
    )
    [change] = diff.diff_snapshots(old, new)
    assert (change.kind, change.ref, change.outputs) == (
        "task_deleted",
        TASK,
        (TABLE,),
    )


def test_unsupported_statement_falls_back_to_unconfirmed_sql():
    changes = diff.diff_snapshots(
        diff.Snapshot(tasks={TASK: {"sql": "VACUUM"}}),
        diff.Snapshot(tasks={TASK: {"sql": "VACUUM ANALYZE"}}),
    )
    [change] = changes
    assert (change.kind, change.reason) == (
        "task_sql_unconfirmed",
        "unsupported_statement",
    )
    assert change.before != change.after


@pytest.mark.parametrize(
    ("old", "new", "kind"),
    [
        ("SELECT a FROM t", "select  a\nfrom t ;", "formatting_only"),
        ("SELECT a FROM t", "SELECT a /* currency */ FROM t", "comment_only"),
        ("SELECT '--' FROM t", "select  '--' from t", "formatting_only"),
        ("SELECT a FROM t", "SELECT a/100 FROM t", "task_logic_changed"),
        ("SELECT a FROM t", "SELECT ( FROM", "task_sql_unconfirmed"),
    ],
)
def test_sql_diff(old, new, kind):
    changes = diff.diff_snapshots(
        diff.Snapshot(tasks={TASK: {"sql": old}}),
        diff.Snapshot(tasks={TASK: {"sql": new}}),
    )
    assert [c.kind for c in changes] == ([kind] if kind else [])
    if kind == "task_sql_unconfirmed":
        assert changes[0].reason == "ParseError"
        assert changes[0].before != changes[0].after


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (subprocess.TimeoutExpired("sqlglot", 1), "timeout"),
        (IndexError(), "IndexError"),
    ],
)
def test_sql_parser_timeout_and_internal_error_fall_back(monkeypatch, error, reason):
    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(diff.subprocess, "run", fail)
    [change] = diff.diff_snapshots(
        diff.Snapshot(tasks={TASK: {"sql": "select 1"}}),
        diff.Snapshot(tasks={TASK: {"sql": "select 2"}}),
    )
    assert (change.kind, change.reason) == ("task_sql_unconfirmed", reason)
    assert change.before != change.after


def test_paths_preserve_field_mapping_task_output_and_depth():
    rows = [{"concept_ref": CONCEPT, "target_refs": [FIELD], "metric_refs": [METRIC]}]
    changes = [
        diff.Change("field_deleted", FIELD, table_ref=TABLE),
        diff.Change("task_logic_changed", TASK, outputs=(TABLE,)),
    ]
    impacts = impact.trace_impacts(changes, rows, {FIELD: TABLE}, depth=2)
    assert {(i.path, i.confidence) for i in impacts if i.entity_ref == METRIC} == {
        ((FIELD, CONCEPT, METRIC), "high"),
        ((TASK, TABLE, METRIC), "high"),
    }
    assert any(i.path == (FIELD, CONCEPT) for i in impacts)
    truncated = impact.trace_impacts(changes, rows, {FIELD: TABLE}, depth=1)
    assert {i.confidence for i in truncated if i.entity_ref == METRIC} == {"low"}
    assert any(i.entity_ref == CONCEPT and i.confidence == "high" for i in truncated)


def test_direct_metric_dependency_wins_over_depth_limited_concept_path():
    rows = [{"concept_ref": CONCEPT, "target_refs": [FIELD], "metric_refs": [METRIC]}]
    changes = [diff.Change("field_deleted", FIELD, table_ref=TABLE)]
    impacts = impact.trace_impacts(
        changes,
        rows,
        {FIELD: TABLE},
        depth=1,
        direct_metrics={FIELD: {METRIC}},
    )
    assert {(i.path, i.confidence) for i in impacts if i.entity_ref == METRIC} == {
        ((FIELD, METRIC), "high")
    }


def _artifact(field, sql):
    return PullArtifact(
        ossie_models={
            "orders.yaml": f"""
version: "0.3.0.dev0"
name: orders
datasets:
  - name: orders
    source: lake.sales.orders
    fields:
      - name: id
        expression: {{sql: id}}
        datatype: Integer
      - name: {field}
        expression: {{sql: {field}}}
        datatype: Integer
""".encode()
        },
        tasks=[{"name": "orders:load", "sql": sql}],
        table_count=1,
    )


@pytest.fixture
def committed_pulls(request, env, monkeypatch):
    from semantica_dataagent.scheduler import instance_pull_scheduler

    # Drive the production scheduler's public tick explicitly in these tests.
    instance_pull_scheduler.stop()
    client, _, state, _ = env
    project, _, _ = request.getfixturevalue("pull_fixture")
    monkeypatch.delenv("DATAAGENT_IMPACT_LINEAGE_MAX_DEPTH", raising=False)
    monkeypatch.setattr(project_context, "generation_is_readable", lambda *_: True)

    def pull(field, sql):
        state["artifact"] = _artifact(field, sql)
        response = client.post(f"/api/v1/projects/{project}/pull-instances/orders/pull")
        assert response.status_code == 200, response.text
        return response.json()["commit"]

    return project, pull


def test_scheduled_analysis_preserves_newer_barrier_replays_and_advances_watermark(
    committed_pulls,
):
    project, pull = committed_pulls
    baseline = pull("total", "INSERT INTO lake.sales.orders SELECT 1")
    second = pull("amount", "INSERT INTO lake.sales.orders SELECT 2")
    third = pull("amount", "INSERT INTO lake.sales.orders SELECT 3")
    with sessions()() as db:
        first_run, second_run, third_run = (
            db.query(ChangeImpactRun).order_by(ChangeImpactRun.id).all()
        )
        assert (first_run.head_commit, first_run.analysis_result) == (baseline, None)
        assert (second_run.base_commit, third_run.base_commit) == (baseline, baseline)
        with pytest.raises(ValueError, match="Invalid impact run transition"):
            third_run.transition_to("completed")
        second_id, third_id = second_run.id, third_run.id

    assert not impact.analyze_run(third_id)
    assert impact.analyze_run(second_id)
    with sessions()() as db:
        status = db.get(EntityHealthStatus, (project, METRIC))
        assert (status.status, status.impact_run_id) == ("pending_analysis", third_id)
        result = db.get(ChangeImpactRun, second_id).analysis_result
        assert any(c["kind"] == "field_deleted" for c in result["changes"])
        assert any(i["path"] == [TASK, TABLE, METRIC] for i in result["impacts"])
    assert not impact.analyze_run(second_id)
    PullInstanceScheduler().tick_once()
    with sessions()() as db:
        run = db.get(ChangeImpactRun, third_id)
        assert (
            run.status,
            run.head_commit,
            run.analysis_result["effective_base_commit"],
        ) == (
            "completed",
            third,
            second,
        )
        assert [c["kind"] for c in run.analysis_result["changes"]] == [
            "task_logic_changed"
        ]
        status = db.get(EntityHealthStatus, (project, METRIC))
        assert (status.status, status.severity) == ("stale", "breaking")


def test_format_only_run_waits_for_all_barriers_then_restores_active(committed_pulls):
    project, pull = committed_pulls
    pull("total", "INSERT INTO lake.sales.orders SELECT 1")
    pull("total", "insert into lake.sales.orders\nselect 1")
    pull("total", "INSERT INTO lake.sales.orders SELECT 1;")
    with sessions()() as db:
        first, last = (
            db.query(ChangeImpactRun)
            .filter_by(status="pending")
            .order_by(ChangeImpactRun.id)
            .all()
        )
        first_id, last_id = first.id, last.id
    assert impact.analyze_run(first_id)
    with sessions()() as db:
        status = db.get(EntityHealthStatus, (project, METRIC))
        assert (status.status, status.impact_run_id) == ("pending_analysis", last_id)
    assert impact.analyze_run(last_id)
    with sessions()() as db:
        status = db.get(EntityHealthStatus, (project, METRIC))
        assert (status.status, status.impact_run_id) == ("active", None)
        assert not db.query(EntityHealthStaleReason).count()


def test_missing_dependency_snapshot_reports_unknown_and_preserves_prior_reason(
    committed_pulls,
):
    project, pull = committed_pulls
    pull("total", "SELECT 1")
    second = pull("amount", "SELECT 1")
    with sessions().begin() as db:
        baseline, run = db.query(ChangeImpactRun).order_by(ChangeImpactRun.id).all()
        run.pre_change_dependencies = None
        run_id = run.id
        db.add(
            EntityHealthStaleReason(
                project_id=project,
                entity_ref=METRIC,
                impact_run_id=baseline.id,
                reason_type="field_deleted",
                broken_ref="field:lake.sales.orders.earlier",
            )
        )
    assert impact.analyze_run(run_id)
    with sessions()() as db:
        run = db.get(ChangeImpactRun, run_id)
        assert run.head_commit == second
        assert run.analysis_result["confidence"] == "low"
        assert "snapshot_unavailable" in run.analysis_result["warnings"]
        assert not any(
            c["kind"].endswith("_deleted") for c in run.analysis_result["changes"]
        )
        status = db.get(EntityHealthStatus, (project, METRIC))
        assert (status.status, status.severity) == ("stale", "breaking")
        assert {
            r.reason_type
            for r in db.query(EntityHealthStaleReason).filter_by(entity_ref=METRIC)
        } == {
            "field_deleted",
            "snapshot_unavailable",
        }


def test_analysis_db_failure_rolls_back_and_concurrent_replay_writes_once(
    committed_pulls, monkeypatch
):
    project, pull = committed_pulls
    pull("total", "SELECT 1")
    pull("amount", "SELECT 1")
    with sessions()() as db:
        run_id = db.query(ChangeImpactRun).filter_by(status="pending").one().id

    apply_health = impact._apply_health

    def fail_after_write(db, run, result):
        apply_health(db, run, result)
        db.flush()
        raise RuntimeError("injected before commit")

    with monkeypatch.context() as injected:
        injected.setattr(impact, "_apply_health", fail_after_write)
        assert not impact.analyze_run(run_id)
    with sessions()() as db:
        assert db.get(ChangeImpactRun, run_id).status == "failed"
        assert not db.query(EntityHealthStaleReason).count()
        assert (
            db.get(EntityHealthStatus, (project, METRIC)).status == "pending_analysis"
        )

    barrier = Barrier(2, timeout=10)
    analyze = impact._analyze

    def concurrently(*args):
        result = analyze(*args)
        barrier.wait()
        return result

    monkeypatch.setattr(impact, "_analyze", concurrently)
    with ThreadPoolExecutor(2) as workers:
        assert sorted(workers.map(impact.analyze_run, [run_id, run_id])) == [
            False,
            True,
        ]
    with sessions()() as db:
        run = db.get(ChangeImpactRun, run_id)
        assert run.status == "completed"
        assert run.pre_change_dependencies[0]["target_refs"] == [TABLE, FIELD]
        reasons = db.query(EntityHealthStaleReason).filter_by(entity_ref=METRIC).all()
        assert {reason.reason_type for reason in reasons} == {
            "field_deleted",
            "suspected_rename",
        }
        assert len(reasons) == 2


def test_lineage_depth_defaults_and_honors_configuration(monkeypatch):
    monkeypatch.delenv("DATAAGENT_IMPACT_LINEAGE_MAX_DEPTH", raising=False)
    monkeypatch.setattr(project_context, "generation_is_readable", lambda *_: True)
    assert project_context.impact_lineage_max_depth({}) == 2
    monkeypatch.setenv("DATAAGENT_IMPACT_LINEAGE_MAX_DEPTH", "1")
    assert project_context.impact_lineage_max_depth({}) == 1
    assert (
        project_context.impact_lineage_max_depth({"impact_lineage_max_depth": "4"}) == 4
    )


def test_pruned_generation_suppresses_deletions_and_keeps_known_base(
    committed_pulls, monkeypatch
):
    project, pull = committed_pulls
    baseline = pull("total", "SELECT 1")
    pull("amount", "SELECT 1")
    with sessions()() as db:
        run = db.query(ChangeImpactRun).filter_by(status="pending").one()
        assert run.pre_change_snapshot_ref and run.pre_change_dependencies
        run_id = run.id
    with monkeypatch.context() as pruned:
        pruned.setattr(project_context, "generation_is_readable", lambda *_: False)
        assert impact.analyze_run(run_id)
    with sessions()() as db:
        result = db.get(ChangeImpactRun, run_id).analysis_result
        assert result["snapshot_unavailable"]
        assert not any(c["kind"].endswith("_deleted") for c in result["changes"])
        assert (
            db.get(EntityHealthStatus, (project, METRIC)).stale_reason
            == "snapshot_unavailable"
        )

    pull("amount", "SELECT 2")
    with sessions()() as db:
        run = db.query(ChangeImpactRun).filter_by(status="pending").one()
        assert run.base_commit == baseline
        run_id = run.id
    assert impact.analyze_run(run_id)
    with sessions()() as db:
        result = db.get(ChangeImpactRun, run_id).analysis_result
        assert result["effective_base_commit"] == baseline
        assert any(c["kind"] == "field_deleted" for c in result["changes"])


def test_extended_snapshot_sets_barriers_and_drives_saved_lineage(
    committed_pulls, monkeypatch
):
    from semantica_dataagent import knowledge

    direct_metric = "metric:direct"
    output_metric = "metric:consumer"
    output_table = "table:lake.sales.output"
    rows = [
        {
            "concept_ref": None,
            "target_refs": [FIELD],
            "metric_refs": [],
            "metric_dependencies": [{"metric_ref": direct_metric, "role": "filter"}],
        },
        {
            "concept_ref": None,
            "target_refs": [output_table],
            "metric_refs": [],
            "metric_dependencies": [
                {"metric_ref": output_metric, "role": "expression"}
            ],
            "task_ref": TASK,
            "output_ref": output_table,
        },
    ]

    class Graph:
        def execute_query(self, query, params):
            return {
                "success": True,
                "records": rows if "ossie_prefix" in params else [],
            }

    monkeypatch.setattr(knowledge, "read_graph", lambda _: Graph())
    project, pull = committed_pulls
    pull("total", "SELECT 1")
    pull("amount", "SELECT 2")
    with sessions()() as db:
        run = db.query(ChangeImpactRun).filter_by(status="pending").one()
        run_id = run.id
        assert run.pre_change_dependencies == rows
        refs = {
            row.entity_ref
            for row in db.query(EntityHealthStatus).filter_by(
                project_id=project, status="pending_analysis", impact_run_id=run_id
            )
        }
        assert refs == {FIELD, direct_metric, TASK, output_table, output_metric}

    assert impact.analyze_run(run_id)
    with sessions()() as db:
        result = db.get(ChangeImpactRun, run_id).analysis_result
        assert {(i["entity_ref"], i["reason_type"]) for i in result["impacts"]} >= {
            (direct_metric, "field_deleted"),
            (output_metric, "task_logic_changed"),
        }


def test_graph_failure_during_pinned_lookup_suppresses_deletions(
    committed_pulls, monkeypatch
):
    from semantica_dataagent import knowledge

    project, pull = committed_pulls
    pull("total", "SELECT 1")
    pull("amount", "SELECT 1")
    with sessions()() as db:
        run_id = db.query(ChangeImpactRun.id).filter_by(status="pending").scalar()

    class UnavailableGraph:
        def execute_query(self, *_):
            return {"success": False}

    monkeypatch.setattr(knowledge, "read_graph", lambda _: UnavailableGraph())
    assert impact.analyze_run(run_id)
    with sessions()() as db:
        result = db.get(ChangeImpactRun, run_id).analysis_result
        assert result["snapshot_unavailable"]
        assert "pinned_lineage_unavailable" in result["warnings"]
        assert not any(c["kind"].endswith("_deleted") for c in result["changes"])
        assert (
            db.get(EntityHealthStatus, (project, METRIC)).stale_reason
            == "snapshot_unavailable"
        )
