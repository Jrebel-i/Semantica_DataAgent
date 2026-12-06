from semantica_dataagent import coverage


def test_coverage_counts_statements_and_excludes_unscanned_documents():
    report = coverage.summarize(
        {
            "document:metrics/orders.md": ("metrics", ["orders"]),
            "document:metrics/index.md": ("metrics", ["index"]),
            "document:guides/quiet.md": ("guides", ["quiet"]),
        },
        {
            ("document:metrics/orders.md", "orders"): [
                ("id", "expressed"),
                ("timezone", "conflict"),
                ("currency", "deferred"),
            ],
            ("document:metrics/index.md", "index"): [
                ("returns", "no_slot"),
                ("policy", "kept_in_doc"),
            ],
        },
    )
    assert report["metrics"].counts.model_dump() == dict.fromkeys(
        ("expressed", "conflict", "deferred", "no_slot", "kept_in_doc"), 1
    )
    assert report["metrics"].denominator == 5
    assert report["metrics"].reconciled_statement_ratio == 1 / 5
    assert report["guides"].health.unscanned_documents == 1
    assert report["guides"].reconciled_statement_ratio is None


def test_one_chapter_with_three_distinct_statements_has_one_third_coverage():
    ref = "document:metrics/orders.md"
    report = coverage.summarize(
        {ref: ("metrics", ["orders"])},
        {
            (ref, "orders"): [
                ("id", "expressed"),
                ("timezone", "conflict"),
                ("currency", "deferred"),
            ],
        },
    )
    assert report["metrics"].reconciled_statement_ratio == 1 / 3


def test_scheduler_claims_initial_and_periodic_scans_of_static_generation(
    tmp_path, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    from cryptography.fernet import Fernet
    from semantica_dataagent.cli import initialize
    from semantica_dataagent.db import (
        Build,
        DiscoveryRun,
        GenerationPointer,
        KnowledgeGeneration,
        ProjectDiscoveryConfig,
        ProjectSetting,
        generation_pointer,
        sessions,
    )
    from semantica_dataagent.discovery_scheduler import DiscoveryScheduler

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "coverage.db"))
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_COVERAGE_SWEEP_SECONDS", "90")
    initialize()
    with sessions().begin() as db:
        pg = generation_pointer(db, "default")
        if pg is None:
            db.add(GenerationPointer(project_id="default", generation="coverage_test"))
        else:
            pg.generation = "coverage_test"
        build = Build(
            project_id="default",
            status="succeeded",
            started_at="2026-01-01",
            counts="{}",
            generation="coverage_test",
        )
        db.add(build)
        db.flush()
        db.add(
            KnowledgeGeneration(
                name="coverage_test",
                project_id="default",
                build_id=build.id,
            )
        )
        db.add(ProjectDiscoveryConfig(project_id="default", enabled=True))
        db.add(
            ProjectSetting(
                project_id="default", key="discovery_doc_source_enabled", value="true"
            )
        )
        db.add(
            ProjectSetting(
                project_id="default",
                key="discovery_doc_source_categories",
                value='["metrics"]',
            )
        )
    scheduler = DiscoveryScheduler()
    now = datetime.now(UTC)
    (initial,) = scheduler.tick_once(now=now, dispatch=False)
    assert scheduler.tick_once(now=now, dispatch=False) == []
    with sessions().begin() as db:
        first = db.get(DiscoveryRun, initial)
        assert first.trigger_type == "scheduled"
        assert not first.mine_query_history
        first.status = "completed"
    assert scheduler.tick_once(now=now + timedelta(seconds=89), dispatch=False) == []
    (recurring,) = scheduler.tick_once(now=now + timedelta(seconds=91), dispatch=False)
    assert recurring != initial
