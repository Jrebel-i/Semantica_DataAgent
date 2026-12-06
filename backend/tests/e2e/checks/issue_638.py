"""Exercise DTB arbitration using the REST server, source Git and real stores."""

import os
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from semantica_dataagent import change_impact_service as impact
from semantica_dataagent.db import (
    ChangeImpactRun,
    EntityHealthStatus,
    ProjectPullInstance,
    sessions,
)
from semantica_dataagent.plugins import PullArtifact
from semantica_dataagent.semantic_overrides import load_overrides_file
from semantica_dataagent.source_directory import git, repository

METRIC = "metric:sales__orders__count"
CONCEPT = "concept:sales__orders"


def _submit(ctx, target, structured_patch):
    return ctx.rest.post(
        "/api/v1/corrections",
        json={
            "target": target,
            "reason": "复核订单统计口径",
            "structured_patch": structured_patch,
        },
    )


def _approve(ctx, proposal):
    response = ctx.rest.post(f"/api/v1/corrections/{proposal['id']}/approve")
    response.raise_for_status()
    assert response.json()["status"] == "approved", response.text
    return response.json()


def _get(ctx, link):
    response = ctx.rest.get(link)
    response.raise_for_status()
    return response.json()


def _pull(ctx, source_bytes, *, first=False):
    # Follow the application entry point before importing the pull router stack.
    import semantica_dataagent.app  # noqa: F401
    from semantica_dataagent import pull_service

    server = ctx.runtime.server
    assert server is not None
    env = dict(
        entry.split(b"=", 1)
        for entry in Path(f"/proc/{server.pid}/environ").read_bytes().split(b"\0")
        if b"=" in entry
    )
    upstream = SimpleNamespace(
        pull=lambda _: PullArtifact(
            ossie_models={"sales.yaml": source_bytes}, table_count=2
        )
    )
    with (
        patch.dict(
            os.environ,
            {
                "DATAAGENT_DB_PATH": str(ctx.runtime.db_path),
                "DATAAGENT_ENCRYPTION_KEY": os.fsdecode(
                    env[b"DATAAGENT_ENCRYPTION_KEY"]
                ),
            },
        ),
        patch.object(
            pull_service, "discover", return_value={("puller", "dtb"): upstream}
        ),
    ):
        if first:
            with sessions().begin() as db:
                db.add(
                    ProjectPullInstance(
                        project_id="default",
                        id="orders",
                        plugin_id="dtb",
                        display_name="Orders",
                        enabled=False,
                    )
                )
        pull = pull_service.run_instance_pull("default", "orders")
        assert pull.status == "succeeded" and pull.commit, pull.error
        if first:
            return
        impact.analyze_pending_runs()
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            with sessions()() as db:
                run = db.query(ChangeImpactRun).filter_by(head_commit=pull.commit).one()
                health = db.get(EntityHealthStatus, ("default", METRIC))
                if health is not None and health.repair_proposal_id:
                    assert run.status == "completed" and health.status == "stale"
                    return health.repair_proposal_id
            time.sleep(0.2)
        raise AssertionError(f"Impact did not generate a repair for {pull.commit}")


def _metric(ctx):
    return next(
        metric
        for metric in _get(ctx, f"/api/v1/concepts/{CONCEPT}")["metrics"]
        if metric["ref"] == METRIC
    )


def check_dtb_arbitration(ctx):
    from checks.issue_423 import _build

    source_path = ctx.source_dir / "ossie" / "orders" / "sales.yaml"
    source = source_path.read_bytes().replace(b"synonyms: [", b"synonyms: [orders, ")
    _pull(ctx, source, first=True)
    _build(ctx, "incremental")
    initial = _metric(ctx)
    assert initial["origin"] == "dtb" and initial["class"] == 2
    assert not initial["verified_by_human"]
    slug = METRIC.removeprefix("metric:")
    candidate = _submit(
        ctx,
        METRIC,
        {
            "metrics": {
                slug: {
                    "name": initial["name"],
                    "expression": "COUNT(id)",
                    "dialect": "spark",
                    "concept_ref": CONCEPT.removeprefix("concept:"),
                }
            }
        },
    )
    candidate.raise_for_status()
    assert candidate.json()["status"] == "pending"
    assert _metric(ctx)["expression"] == "COUNT(*)"
    _approve(ctx, candidate.json())
    approved = load_overrides_file(ctx.source_dir)[0]["metrics"][slug]
    assert len(approved["dtb_baseline_hash"]) == 64
    assert approved["verified_by_human"] and approved["origin"] == "human"
    _build(ctx, "incremental")
    effective = _metric(ctx)
    assert effective["expression"] == "COUNT(id)" and effective["verified_by_human"]

    obsolete = _submit(
        ctx,
        METRIC,
        {
            "metrics": {
                slug: {
                    "name": initial["name"],
                    "expression": "MAX(id)",
                    "dialect": "spark",
                    "concept_ref": CONCEPT.removeprefix("concept:"),
                }
            }
        },
    )
    obsolete.raise_for_status()
    repair_id = _pull(ctx, source.replace(b"sql: COUNT(*)", b"sql: COUNT(DISTINCT id)"))
    outdated = ctx.rest.post(f"/api/v1/corrections/{obsolete.json()['id']}/approve")
    outdated.raise_for_status()
    assert outdated.json()["status"] == "needs_review"
    assert "DTB" in outdated.json()["gate_report"]["approval_conflict"]
    repair = _get(ctx, f"/api/v1/corrections/{repair_id}")
    assert repair["target"] == METRIC and repair["status"] == "pending"
    _build(ctx, "incremental")
    effective = _metric(ctx)
    assert (
        effective["expression"] == "COUNT(DISTINCT id)" and effective["origin"] == "dtb"
    )

    renewed = _approve(ctx, repair)
    assert (
        renewed["structured_patch"]["metrics"][slug]["dtb_baseline_hash"]
        != approved["dtb_baseline_hash"]
    )
    _build(ctx, "incremental")
    assert _metric(ctx)["expression"] == "COUNT(id)"
    deadline = time.monotonic() + 30
    uri = ctx.runtime.db_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        while time.monotonic() < deadline:
            health = db.execute(
                "SELECT status FROM entity_health_status WHERE project_id = ? AND entity_ref = ?",
                ("default", METRIC),
            ).fetchone()
            if health == ("active",):
                break
            time.sleep(0.2)
        else:
            raise AssertionError(
                "Successful repair build did not restore metric health"
            )

    denied = _submit(
        ctx,
        "table:retail.dw.orders",
        {
            "tables": {
                "orders": {
                    "catalog": "retail",
                    "database": "dw",
                    "name": "orders",
                    "primary_key": ["id"],
                }
            }
        },
    )
    assert denied.status_code == 422
    assert "Class 1" in denied.json()["gate_report"]["errors"][0]
    assert "primary_key" in denied.json()["gate_report"]["errors"][0]

    manual = _submit(
        ctx,
        "relationship:order_events",
        {
            "relationships": {
                "order_events": {
                    "name": "order_events",
                    "from_catalog": "retail",
                    "from_database": "dw",
                    "from_table": "orders",
                    "from_columns": ["id"],
                    "to_catalog": "retail",
                    "to_database": "dw",
                    "to_table": "order_events",
                    "to_columns": ["amount"],
                }
            },
            "tables": {
                "orders": {
                    "catalog": "retail",
                    "database": "dw",
                    "name": "orders",
                    "display_name": "销售订单",
                    "comment": "来源为销售明细",
                }
            },
        },
    )
    manual.raise_for_status()
    _approve(ctx, manual.json())

    changed = _submit(
        ctx,
        CONCEPT,
        {
            "concepts": {
                CONCEPT.removeprefix("concept:"): {
                    "name": "审核后订单",
                    "synonyms": ["销售单"],
                    "description": "以订单明细为准",
                }
            }
        },
    )
    changed.raise_for_status()
    _approve(ctx, changed.json())
    _build(ctx, "incremental")
    concept = _get(ctx, f"/api/v1/concepts/{CONCEPT}")
    assert concept["name"] == "审核后订单" and concept["synonyms"] == ["销售单"]
    assert concept["description"] == "以订单明细为准" and concept["class"] == 3
    assert concept["verified_by_human"] and concept["origin"] == "human"
    table = _get(ctx, "/api/v1/tables/dw/orders?catalog=retail")
    assert table["display_name"] == "销售订单" and table["class"] == 1
    assert table["fields"][0]["origin"] == "dtb"
    assert any(
        relation["name"] == "order_events" and relation["verified_by_human"]
        for relation in table["relationships"]
    )


def test_issue_638_real_storage(tmp_path, monkeypatch):
    if not os.environ.get("ISSUE_638_NEO4J_PASSWORD"):
        import pytest

        pytest.skip("requires the dedicated Neo4j/Milvus e2e test stores")
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    import harness

    source = tmp_path / "source"
    shutil.copytree(Path(__file__).parents[1] / "fixtures" / "issue_638", source)
    with repository(source) as root:
        git(root, "add", "--", "ossie")
        git(root, "commit", "--quiet", "-m", "Initial DTB snapshot", author="DTB test")
    assert (
        harness.main(
            [
                "--source-dir",
                str(source),
                "--scratch",
                str(tmp_path / "scratch"),
                "--source",
                "ossie",
                "--no-builtin-checks",
                "--neo4j-password-env",
                "ISSUE_638_NEO4J_PASSWORD",
                "--checks",
                str(Path(__file__).resolve()),
                "--generation-prefix",
                "e2e_638_",
            ]
        )
        == 0
    )
