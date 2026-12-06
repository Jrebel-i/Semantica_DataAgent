"""Spec B-3: tiered impact disposition, stale recovery and acknowledgement."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from semantica_dataagent import (
    change_impact_service as impact,
)
from semantica_dataagent import (
    corrections,
    knowledge,
    knowledge_synthesizer,
    project_context,
    query_api,
)
from semantica_dataagent import (
    db as models,
)
from semantica_dataagent.db import (
    Build,
    ChangeImpactRun,
    EntityHealthStaleReason,
    EntityHealthStatus,
    sessions,
)
from semantica_dataagent.knowledge_synthesizer import (
    LLMUnavailableError,
    SynthesizedProposal,
)
from semantica_dataagent.plugins import PullArtifact
from semantica_dataagent.scheduler import instance_pull_scheduler

pytest_plugins = ("test_pull_lifecycle",)

TABLE = "table:lake.sales.orders"
FIELD = "field:lake.sales.orders.total"
METRIC = "metric:revenue"
CONCEPT = "concept:revenue"
TASK = "task:orders%3Aload"
DEPENDENCIES = [
    {
        "concept_ref": CONCEPT,
        "target_refs": [TABLE, FIELD],
        "metric_refs": [METRIC],
    }
]
IMPACT_ACKNOWLEDGE = "impact.acknowledge"
ACKNOWLEDGE_ROLES = (
    "platform_admin",
    "knowledge_maintainer",
    "project_manager",
    "legacy_project_admin_capabilities",
)


def _artifact(fields, sql):
    rendered = "\n".join(
        f"      - name: {name}\n"
        f"        expression: {{sql: {name}}}\n"
        f"        datatype: {datatype}"
        for name, datatype in fields
    )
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
{rendered}
""".encode()
        },
        tasks=[{"name": "orders:load", "sql": sql}],
        table_count=1,
    )


def _migration_config(db_path: Path) -> Config:
    config = Config()
    config.set_main_option(
        "script_location", str(Path(models.__file__).parent / "migrations")
    )
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return config


def _role_permissions(db_path: Path) -> dict[str, list[str]]:
    with sqlite3.connect(db_path) as conn:
        return {
            role_id: json.loads(permissions)
            for role_id, permissions in conn.execute(
                "SELECT id, permissions FROM roles"
            )
        }


def _insert_role(db_path: Path, role_id: str, permissions: list[str]) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO roles "
            "(id, name, scope, preset, delegatable, permissions, created_at, updated_at) "
            "VALUES (?, ?, 'project', 0, 0, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (role_id, role_id, json.dumps(permissions)),
        )


class _Graph:
    def execute_query(self, _query, parameters):
        records = DEPENDENCIES if "ossie_prefix" in parameters else []
        return {"success": True, "records": records}


@pytest.fixture
def warehouse(env, monkeypatch):
    client, _token, state, _tmp_path = env
    instance_pull_scheduler.stop()
    project = client.post(
        "/api/v1/projects", json={"name": "Disposition", "type": "warehouse"}
    ).json()["id"]
    monkeypatch.setattr(knowledge, "read_graph", lambda _values: _Graph())
    monkeypatch.setattr(project_context, "generation_is_readable", lambda *_: True)
    response = client.post(
        f"/api/v1/projects/{project}/pull-instances",
        json={
            "id": "orders",
            "plugin_id": "mem_stub",
            "display_name": "Orders",
            "parameters": {"url": "https://stub.local", "token": "stub"},
            "catalog_prefix": "lake",
            "task_namespace": "orders",
            "drop_threshold": 0.5,
        },
    )
    assert response.status_code == 201, response.text

    def pull(fields, sql="INSERT INTO lake.sales.orders SELECT 1"):
        state["artifact"] = _artifact(fields, sql)
        response = client.post(f"/api/v1/projects/{project}/pull-instances/orders/pull")
        assert response.status_code == 200, response.text
        return response.json()["commit"]

    return client, project, pull, monkeypatch


def _pending_run(project):
    with sessions()() as db:
        return (
            db.query(ChangeImpactRun)
            .filter_by(project_id=project, status="pending")
            .order_by(ChangeImpactRun.id)
            .first()
        )


def _analyze_next(project):
    run = _pending_run(project)
    assert run is not None
    run_id = run.id
    assert impact.analyze_run(run_id)
    with sessions()() as db:
        return db.get(ChangeImpactRun, run_id)


def _health(project, entity_ref=METRIC):
    with sessions()() as db:
        return db.get(EntityHealthStatus, (project, entity_ref))


def _reason_types(project, entity_ref=METRIC):
    with sessions()() as db:
        return {
            reason.reason_type
            for reason in db.query(EntityHealthStaleReason).filter_by(
                project_id=project, entity_ref=entity_ref
            )
        }


def _complete_run(project, index, analysis_result=None):
    with sessions().begin() as db:
        run = ChangeImpactRun(
            project_id=project,
            instance_id="orders",
            base_commit=f"{index:040x}",
            head_commit=f"{index + 1000:040x}",
            status="completed",
            analysis_result=analysis_result,
        )
        db.add(run)
        db.flush()
        return run.id


def _seed_reasons(project, specs, entity_ref=METRIC):
    with sessions().begin() as db:
        if db.get(EntityHealthStatus, (project, entity_ref)) is None:
            impact._reconcile_health(db, project, entity_ref)
            db.flush()
        for run_id, reason_type, broken_ref in specs:
            db.add(
                EntityHealthStaleReason(
                    project_id=project,
                    entity_ref=entity_ref,
                    impact_run_id=run_id,
                    reason_type=reason_type,
                    broken_ref=broken_ref,
                )
            )
        db.flush()
        impact._reconcile_health(db, project, entity_ref)


def _acknowledge(client, project, entity_ref, run_id, reason_type):
    from urllib.parse import quote

    return client.post(
        f"/api/v1/impact/entities/{quote(entity_ref, safe='')}/acknowledge",
        params={"project": project},
        json={"impact_run_id": run_id, "reason_type": reason_type},
    )


def test_tier1_formatting_and_added_column_stay_silent(warehouse):
    _client, project, pull, _monkeypatch = warehouse
    pull([("total", "Integer")])
    pull([("total", "Integer")], "insert into lake.sales.orders\nselect 1")
    formatted = _analyze_next(project)
    assert [c["kind"] for c in formatted.analysis_result["changes"]] == [
        "formatting_only"
    ]
    assert formatted.analysis_result["tier_counts"] == {
        "tier1": 1,
        "tier2": 0,
        "tier3": 0,
    }
    assert _health(project).status == "active"

    pull(
        [("total", "Integer"), ("note", "String")],
        "INSERT INTO lake.sales.orders SELECT 1 /* unchanged */",
    )
    added = _analyze_next(project)
    assert {c["kind"] for c in added.analysis_result["changes"]} == {
        "field_added",
        "comment_only",
    }
    assert added.analysis_result["tier_counts"] == {
        "tier1": 2,
        "tier2": 0,
        "tier3": 0,
    }
    assert _health(project).status == "active"
    assert not _reason_types(project)


def test_tier2_field_delete_is_breaking_and_warns_queries(warehouse):
    _client, project, pull, _monkeypatch = warehouse
    pull([("total", "Integer")])
    pull([("amount", "Integer")])
    run = _analyze_next(project)

    assert run.analysis_result["tier_counts"]["tier2"] >= 1
    assert run.analysis_result["tier_counts"]["tier3"] >= 1
    row = _health(project)
    assert (row.status, row.severity, row.stale_reason) == (
        "stale",
        "breaking",
        "field_deleted",
    )
    assert {"field_deleted", "suspected_rename"} <= _reason_types(project)
    warnings = impact.stale_query_warnings(
        project, [TABLE], "select * from lake.sales.orders"
    )
    assert warnings and "stale" in warnings[0] and METRIC in warnings[0]


def test_low_confidence_breaking_impact_is_persisted_as_schema_drift(warehouse):
    _client, project, pull, monkeypatch = warehouse
    monkeypatch.setenv("DATAAGENT_IMPACT_LINEAGE_MAX_DEPTH", "1")
    pull([("total", "Integer")])
    pull([("amount", "String")])
    _analyze_next(project)

    row = _health(project)
    assert (row.status, row.severity) == ("stale", "semantic_drift")
    assert _reason_types(project) == {"schema_drift"}
    concept = _health(project, CONCEPT)
    assert (concept.status, concept.severity) == ("stale", "breaking")


def test_tier3_creates_one_trusted_evolution_proposal_per_candidate(
    warehouse, monkeypatch
):
    _client, project, pull, _monkeypatch = warehouse
    pull([("total", "Integer")])
    pull([("amount", "Integer")])
    run = _analyze_next(project)
    candidates = run.analysis_result["tier3_candidates"]
    assert candidates
    assert all(
        candidate["entity_ref"] != candidate["broken_ref"] for candidate in candidates
    )

    synthesized = []
    proposed = []

    def synthesize(**kwargs):
        synthesized.append(kwargs)
        return [
            SynthesizedProposal(
                target=kwargs["target"],
                target_kind="override",
                resolved_path="overrides/semantic_overrides.yaml",
                is_new_file=False,
                patch="",
                structured_patch={"version": 1},
                diff="",
                reason="修复疑似改名",
                gate_report={
                    "passed": True,
                    "checks": [{"name": "anti_duplication", "passed": True}],
                },
                used_llm=True,
            )
        ]

    def propose(project_id, **kwargs):
        assert project_id == project
        assert corrections._TRUSTED_EVOLUTION_SOURCE.get() is True
        proposed.append(kwargs)
        return {"id": f"repair-{len(proposed)}"}

    monkeypatch.setattr(knowledge_synthesizer, "synthesize_proposals", synthesize)
    monkeypatch.setattr(corrections, "propose_in_project", propose)
    assert impact.process_tier3_proposals() == 1

    with sessions()() as db:
        saved = db.get(ChangeImpactRun, run.id).analysis_result["tier3"]
    assert saved["status"] == "completed"
    assert len(saved["proposals"]) == len(candidates) == len(proposed)
    assert all(call["source"] == "evolution" for call in proposed)
    assert all("疑似重命名" in call["description"] for call in synthesized)
    assert all(call["evidence"]["impact_run_id"] == run.id for call in proposed)
    assert _health(project).repair_proposal_id is not None

    calls = len(proposed)
    assert impact.process_tier3_proposals() == 0
    assert len(proposed) == calls


def test_tier3_llm_failure_keeps_deterministic_stale_state(warehouse, monkeypatch):
    _client, project, pull, _monkeypatch = warehouse
    pull([("total", "Integer")])
    pull([("amount", "Integer")])
    run = _analyze_next(project)

    def unavailable(**_kwargs):
        raise LLMUnavailableError("offline")

    monkeypatch.setattr(knowledge_synthesizer, "synthesize_proposals", unavailable)
    assert impact.process_tier3_proposals() == 1
    with sessions()() as db:
        tier3 = db.get(ChangeImpactRun, run.id).analysis_result["tier3"]
    assert tier3["status"] == "failed"
    assert any(error.startswith("llm_unavailable:") for error in tier3["errors"])
    assert _health(project).status == "stale"
    assert "field_deleted" in _reason_types(project)


def test_tier3_retry_preserves_proposals_created_before_a_crash(warehouse, monkeypatch):
    _client, project, pull, _monkeypatch = warehouse
    pull([("total", "Integer")])
    pull([("amount", "Integer")])
    run = _analyze_next(project)
    assert run.analysis_result["tier3_candidates"]

    def synthesize(**kwargs):
        return [
            SynthesizedProposal(
                target=kwargs["target"],
                target_kind="override",
                resolved_path="overrides/semantic_overrides.yaml",
                is_new_file=False,
                patch="",
                structured_patch={"version": 1},
                diff="",
                reason="修复疑似改名",
                gate_report={
                    "passed": True,
                    "checks": [{"name": "anti_duplication", "passed": True}],
                },
                used_llm=True,
            )
        ]

    monkeypatch.setattr(knowledge_synthesizer, "synthesize_proposals", synthesize)
    monkeypatch.setattr(
        corrections, "propose_in_project", lambda *_args, **_kwargs: {"id": "repair-1"}
    )
    assert impact.process_tier3_proposals() == 1
    with sessions().begin() as db:
        saved = db.get(ChangeImpactRun, run.id)
        result = dict(saved.analysis_result)
        result["tier3"] = {
            **result["tier3"],
            "status": "running",
            "started_at": "2000-01-01T00:00:00+00:00",
        }
        saved.analysis_result = result

    def duplicate(**kwargs):
        return [
            SynthesizedProposal(
                target=kwargs["target"],
                target_kind="override",
                resolved_path="overrides/semantic_overrides.yaml",
                is_new_file=False,
                patch="",
                structured_patch={"version": 1},
                diff="",
                reason="修复疑似改名",
                gate_report={
                    "passed": True,
                    "checks": [{"name": "anti_duplication", "passed": True}],
                },
                used_llm=True,
                is_duplicate=True,
            )
        ]

    monkeypatch.setattr(knowledge_synthesizer, "synthesize_proposals", duplicate)
    assert impact.process_tier3_proposals() == 1
    with sessions()() as db:
        tier3 = db.get(ChangeImpactRun, run.id).analysis_result["tier3"]
    assert tier3["status"] == "completed"
    assert [item["proposal_id"] for item in tier3["proposals"]] == ["repair-1"]


def test_acknowledge_removes_only_the_addressed_reason_and_is_idempotent(env):
    client, _token, _state, _tmp_path = env
    project = client.post(
        "/api/v1/projects", json={"name": "Ack", "type": "warehouse"}
    ).json()["id"]
    run_id = _complete_run(project, 1)
    _seed_reasons(
        project,
        [
            (run_id, "schema_drift", "field:lake.sales.orders.missing"),
            (run_id, "task_logic_changed", TASK),
        ],
    )

    first = _acknowledge(client, project, METRIC, run_id, "schema_drift")
    assert first.status_code == 200, first.text
    assert first.json() == {
        "acknowledged": 1,
        "entity_ref": METRIC,
        "status": "stale",
        "severity": "semantic_drift",
        "stale_reason": "task_logic_changed",
        "remaining_reasons": 1,
    }
    second = _acknowledge(client, project, METRIC, run_id, "task_logic_changed")
    assert second.status_code == 200, second.text
    assert second.json()["status"] == "active"
    assert second.json()["remaining_reasons"] == 0
    again = _acknowledge(client, project, METRIC, run_id, "task_logic_changed")
    assert again.status_code == 200, again.text
    assert again.json()["acknowledged"] == 0
    assert again.json()["status"] == "active"


def test_acknowledge_rejects_destructive_and_malformed_requests(env):
    client, _token, _state, _tmp_path = env
    project = client.post(
        "/api/v1/projects", json={"name": "Ack bad", "type": "warehouse"}
    ).json()["id"]
    other = client.post(
        "/api/v1/projects", json={"name": "Ack other", "type": "warehouse"}
    ).json()["id"]
    run_id = _complete_run(project, 2)
    other_run = _complete_run(other, 3)
    _seed_reasons(project, [(run_id, "field_deleted", FIELD)])

    assert (
        _acknowledge(client, project, METRIC, run_id, "field_deleted").status_code
        == 422
    )
    missing = client.post(
        f"/api/v1/impact/entities/{METRIC}/acknowledge",
        params={"project": project},
        json={"reason_type": "schema_drift"},
    )
    assert missing.status_code == 422
    invalid = client.post(
        f"/api/v1/impact/entities/{METRIC}/acknowledge",
        params={"project": project},
        json={"impact_run_id": run_id, "reason_type": "made_up"},
    )
    assert invalid.status_code == 422
    cross = _acknowledge(client, project, METRIC, other_run, "schema_drift")
    assert cross.status_code == 404
    unknown = _acknowledge(client, project, "metric:missing", run_id, "schema_drift")
    assert unknown.status_code == 404


def test_old_acknowledgement_does_not_clear_a_newer_breaking_reason(env):
    client, _token, _state, _tmp_path = env
    project = client.post(
        "/api/v1/projects", json={"name": "Ack runs", "type": "warehouse"}
    ).json()["id"]
    old_run = _complete_run(project, 4)
    new_run = _complete_run(project, 5)
    _seed_reasons(
        project,
        [
            (old_run, "schema_drift", "field:lake.sales.orders.old"),
            (new_run, "field_deleted", FIELD),
        ],
    )

    response = _acknowledge(client, project, METRIC, old_run, "schema_drift")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "stale"
    assert response.json()["severity"] == "breaking"
    assert response.json()["remaining_reasons"] == 1
    assert _reason_types(project) == {"field_deleted"}


def test_restoring_a_deleted_field_returns_active_and_repeats_safely(warehouse):
    _client, project, pull, _monkeypatch = warehouse
    pull([("total", "Integer")])
    pull([("amount", "Integer")])
    _analyze_next(project)
    assert _health(project).status == "stale"

    pull([("total", "Integer"), ("amount", "Integer")])
    _analyze_next(project)
    row = _health(project)
    assert (row.status, row.severity, row.stale_reason) == ("active", None, None)
    assert not _reason_types(project)

    pull(
        [("total", "Integer"), ("amount", "Integer")],
        "INSERT INTO lake.sales.orders\nSELECT 1",
    )
    _analyze_next(project)
    assert _health(project).status == "active"
    assert not _reason_types(project)


def test_repair_recovery_waits_for_build_success_and_is_idempotent(env):
    client, _token, _state, _tmp_path = env
    project = client.post(
        "/api/v1/projects", json={"name": "Repair", "type": "warehouse"}
    ).json()["id"]
    run_id = _complete_run(project, 6)
    with sessions().begin() as db:
        db.get(ChangeImpactRun, run_id).analysis_result = {
            "tier3": {
                "status": "completed",
                "proposals": [
                    {
                        "proposal_id": "repair-queued",
                        "impact_run_id": run_id,
                        "entity_ref": METRIC,
                        "broken_ref": FIELD,
                    }
                ],
            }
        }
    _seed_reasons(project, [(run_id, "field_deleted", FIELD)])
    with sessions().begin() as db:
        db.get(
            EntityHealthStatus, (project, METRIC)
        ).repair_proposal_id = "repair-queued"
        db.add(
            Build(
                project_id=project,
                status="queued",
                started_at=datetime.now(UTC).isoformat(),
                counts="{}",
                correction_proposal_id="repair-queued",
            )
        )
    assert impact.recover_repaired_entities() == 0
    assert _health(project).status == "stale"

    with sessions().begin() as db:
        db.query(Build).filter_by(
            correction_proposal_id="repair-queued"
        ).one().status = "succeeded"
    assert impact.recover_repaired_entities() == 1
    row = _health(project)
    assert (row.status, row.repair_proposal_id) == ("active", None)
    assert not _reason_types(project)
    assert impact.recover_repaired_entities() == 0


def test_repair_recovery_advances_through_multiple_proposals(env):
    client, _token, _state, _tmp_path = env
    project = client.post(
        "/api/v1/projects", json={"name": "Repair chain", "type": "warehouse"}
    ).json()["id"]
    run_id = _complete_run(project, 9)
    second_field = "field:lake.sales.orders.amount"
    with sessions().begin() as db:
        db.get(ChangeImpactRun, run_id).analysis_result = {
            "tier3": {
                "status": "completed",
                "proposals": [
                    {
                        "proposal_id": "repair-a",
                        "impact_run_id": run_id,
                        "entity_ref": METRIC,
                        "broken_ref": FIELD,
                    },
                    {
                        "proposal_id": "repair-b",
                        "impact_run_id": run_id,
                        "entity_ref": METRIC,
                        "broken_ref": second_field,
                    },
                ],
            }
        }
    _seed_reasons(
        project,
        [(run_id, "field_deleted", FIELD), (run_id, "field_deleted", second_field)],
    )
    with sessions().begin() as db:
        db.get(EntityHealthStatus, (project, METRIC)).repair_proposal_id = "repair-a"
        db.add_all(
            [
                Build(
                    project_id=project,
                    status="succeeded",
                    started_at=datetime.now(UTC).isoformat(),
                    counts="{}",
                    correction_proposal_id="repair-a",
                ),
                Build(
                    project_id=project,
                    status="queued",
                    started_at=datetime.now(UTC).isoformat(),
                    counts="{}",
                    correction_proposal_id="repair-b",
                ),
            ]
        )

    assert impact.recover_repaired_entities() == 0
    row = _health(project)
    assert (row.status, row.repair_proposal_id) == ("stale", "repair-b")

    with sessions().begin() as db:
        db.query(Build).filter_by(
            correction_proposal_id="repair-b"
        ).one().status = "succeeded"
    assert impact.recover_repaired_entities() == 1
    row = _health(project)
    assert (row.status, row.repair_proposal_id) == ("active", None)
    assert not _reason_types(project)


def test_query_plan_and_execution_attach_stale_warning(env, monkeypatch):
    client, _token, _state, _tmp_path = env
    project = client.post(
        "/api/v1/projects", json={"name": "Warnings", "type": "warehouse"}
    ).json()["id"]
    run_id = _complete_run(project, 7)
    _seed_reasons(project, [(run_id, "field_deleted", FIELD)])
    monkeypatch.setattr(
        knowledge,
        "describe",
        lambda **_kwargs: [
            {
                "database": "sales",
                "name": "orders",
                "fields": [{"name": "id", "partition": False}],
            }
        ],
    )

    class Executor:
        async def estimate(self, _sql):
            return {"partitions": None, "rows": None}

        async def submit(self, _sql, _limit):
            return "query-key"

        async def wait(self, _key):
            return {"columns": ["v"], "data": [[1]]}

    class Plugin:
        def bind(self, _config, _token):
            return Executor()

    monkeypatch.setattr(query_api, "_config", lambda: (Plugin(), {"row_limit": 10}))
    plan = client.post(
        "/api/v1/queries/plan",
        params={"project": project},
        json={"semantic_mode": "manual", "sql": "SELECT * FROM sales.orders"},
    )
    assert plan.status_code == 200, plan.text
    assert plan.json()["warnings"] == [
        (
            "警告：以下知识实体因底层结构变更已标记为 stale："
            f"{METRIC}。检索与回答仍可用，自动取数前需先确认变更影响。"
        )
    ]

    assert (
        client.put(
            "/api/v1/me/dtb-token",
            json={"token": "fake-token"},
        ).status_code
        == 200
    )
    executed = client.post(
        f"/api/v1/queries/{plan.json()['id']}/execute", json={"limit": 1}
    )
    assert executed.status_code == 200, executed.text
    assert executed.json()["warnings"] == plan.json()["warnings"]


def test_0067_grants_acknowledge_on_empty_upgrade_to_single_head(tmp_path):
    db_path = tmp_path / "empty.db"
    config = _migration_config(db_path)

    command.upgrade(config, "head")

    head = ScriptDirectory.from_config(config).get_current_head()
    assert head is not None
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (head,)
        ]
    assert ScriptDirectory.from_config(config).get_heads() == [head]
    roles = _role_permissions(db_path)
    for role_id in ACKNOWLEDGE_ROLES[:-1]:
        assert roles[role_id].count(IMPACT_ACKNOWLEDGE) == 1
    assert IMPACT_ACKNOWLEDGE not in roles["platform_user"]


def test_0067_grants_legacy_admin_and_skips_existing_permission(tmp_path):
    db_path = tmp_path / "legacy.db"
    config = _migration_config(db_path)
    command.upgrade(config, "0066")
    roles = _role_permissions(db_path)
    roles["knowledge_maintainer"].append(IMPACT_ACKNOWLEDGE)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE roles SET permissions = ? WHERE id = 'knowledge_maintainer'",
            (json.dumps(roles["knowledge_maintainer"]),),
        )
    _insert_role(db_path, "legacy_member_capabilities", ["sql.execute"])
    _insert_role(db_path, "legacy_project_admin_capabilities", ["build.run"])

    command.upgrade(config, "head")

    roles = _role_permissions(db_path)
    assert roles["knowledge_maintainer"].count(IMPACT_ACKNOWLEDGE) == 1
    assert roles["legacy_project_admin_capabilities"].count(IMPACT_ACKNOWLEDGE) == 1
    assert IMPACT_ACKNOWLEDGE not in roles["legacy_member_capabilities"]


def test_0067_downgrade_removes_acknowledge_and_reupgrade_is_idempotent(tmp_path):
    db_path = tmp_path / "downgrade.db"
    config = _migration_config(db_path)
    command.upgrade(config, "0066")
    _insert_role(db_path, "legacy_project_admin_capabilities", ["build.run"])
    command.upgrade(config, "head")

    for role_id in ACKNOWLEDGE_ROLES:
        assert _role_permissions(db_path)[role_id].count(IMPACT_ACKNOWLEDGE) == 1

    command.downgrade(config, "0066")

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("0066",)
        ]
    for role_id in ACKNOWLEDGE_ROLES:
        assert IMPACT_ACKNOWLEDGE not in _role_permissions(db_path)[role_id]

    command.upgrade(config, "0067")
    for role_id in ACKNOWLEDGE_ROLES:
        assert _role_permissions(db_path)[role_id].count(IMPACT_ACKNOWLEDGE) == 1


def test_field_restoration_scopes_reasons_and_preserves_new_pull_barrier(warehouse):
    _, project, pull, _ = warehouse
    total, amount = ("total", "Integer"), ("amount", "Integer")
    pull([total])
    pull([amount])
    deleted = _analyze_next(project)
    with sessions()() as db:
        earlier = (
            db.query(ChangeImpactRun.id)
            .filter_by(project_id=project)
            .order_by(ChangeImpactRun.id)
            .first()[0]
        )
    other = _complete_run(project, 101)
    with sessions().begin() as db:
        db.get(ChangeImpactRun, other).instance_id = "other"
    survivors = {
        (earlier, "field_deleted"),
        (deleted.id, "schema_drift"),
        (other, "field_deleted"),
    }
    _seed_reasons(project, [(run_id, kind, FIELD) for run_id, kind in survivors])
    pull([total, amount])
    restoring = _pending_run(project)
    pull([("amount", "Decimal")])
    with sessions()() as db:
        newer = (
            db.query(ChangeImpactRun)
            .filter_by(status="pending")
            .order_by(ChangeImpactRun.id.desc())
            .first()
        )
    assert impact.analyze_run(restoring.id)
    with sessions()() as db:
        remaining = db.query(EntityHealthStaleReason).filter_by(
            project_id=project, entity_ref=METRIC, broken_ref=FIELD
        )
        assert {
            (reason.impact_run_id, reason.reason_type) for reason in remaining
        } == survivors
    row = _health(project)
    assert (row.status, row.impact_run_id) == ("pending_analysis", newer.id)
    assert impact.analyze_run(newer.id)
    row = _health(project)
    assert (row.status, row.impact_run_id, row.stale_reason) == (
        "stale",
        newer.id,
        "field_deleted",
    )


def test_successful_repair_during_pending_pull_preserves_barrier(warehouse):
    _, project, pull, _ = warehouse
    pull([("total", "Integer")])
    pull([("amount", "Integer")])
    deleted = _analyze_next(project)
    _seed_reasons(project, [(deleted.id, "schema_drift", FIELD)])
    with sessions().begin() as db:
        run = db.get(ChangeImpactRun, deleted.id)
        run.analysis_result = run.analysis_result | {
            "tier3": {
                "proposals": [
                    {
                        "proposal_id": "repair-before-next-analysis",
                        "impact_run_id": run.id,
                        "entity_ref": METRIC,
                        "broken_ref": FIELD,
                    }
                ]
            }
        }
        db.get(
            EntityHealthStatus, (project, METRIC)
        ).repair_proposal_id = "repair-before-next-analysis"
        db.add(
            Build(
                project_id=project,
                status="succeeded",
                started_at=datetime.now(UTC).isoformat(),
                counts="{}",
                correction_proposal_id="repair-before-next-analysis",
            )
        )
    pull([("amount", "Integer")], "INSERT INTO lake.sales.orders SELECT 2")
    pending = _pending_run(project)
    assert impact.recover_repaired_entities() == 0
    row = _health(project)
    assert (row.status, row.impact_run_id) == ("pending_analysis", pending.id)
    assert _reason_types(project) == {"schema_drift"}
    assert impact.analyze_run(pending.id)
    assert (_health(project).status, _health(project).stale_reason) == (
        "stale",
        "task_logic_changed",
    )
