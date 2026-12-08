"""Retention protection and cleanup claims at the generation action boundary."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event, get_ident

import pytest
from semantica_dataagent import (
    coverage,
    knowledge,
    migration_category_state,
    project_context,
)
from semantica_dataagent.db import (
    Build,
    CorrectionProposal,
    DocumentExtractionJob,
    KnowledgeGeneration,
    Setting,
    generation_pointer,
    sessions,
)
from semantica_dataagent.knowledge import prune_generations
from semantica_dataagent.storage_errors import StorageUnavailable
from sqlalchemy import event, select
from test_candidate_readiness import (
    ADDED_PATH,
    DEMO,
    _commit,
    _proposal,
    _set_category,
    _submit_build,
    serving_build,  # noqa: F401
)
from test_category_state_and_purpose import (
    CATEGORY,
    GEN,
    _adopt,
    serving,  # noqa: F401
)
from test_go_live_and_actions import MANIFEST, _abandon, _generation, _switch
from test_migration_scan_pages import _freeze, scan_api  # noqa: F401


def _date_generation(name, day):
    with sessions().begin() as db:
        db.get(KnowledgeGeneration, name).created_at = datetime(
            2026, 11, day, tzinfo=UTC
        ).isoformat()


def _make_generation(name, day, *, d1=True, settled=False):
    build_id = _generation(name, MANIFEST, d1=d1, settled=settled)
    _date_generation(name, day)
    return build_id


def _retention(count):
    with sessions().begin() as db:
        db.merge(Setting(key="generation_retention", value=str(count)))


def _prune():
    knowledge.prune_generations(knowledge.settings())


def _remaining():
    with sessions()() as db:
        return set(db.scalars(select(KnowledgeGeneration.name)))


@pytest.fixture
def prune_project(serving, monkeypatch):  # noqa: F811
    _date_generation(GEN, 10)
    monkeypatch.setattr(knowledge, "delete_generation_data", lambda _: None)
    return serving


def test_retention_reserves_one_slot_for_the_older_pointer(prune_project):
    _retention(2)
    _make_generation("middle", 11, settled=True)
    _make_generation("newest", 12, settled=True)

    _prune()

    assert _remaining() == {GEN, "newest"}


def test_exclusive_retention_adds_one_candidate_and_one_admitted_rollback(
    prune_project, monkeypatch
):
    _adopt(prune_project)
    _retention(2)
    _make_generation("newest_settled", 15, settled=True)
    _make_generation("unmarked_candidate", 14, d1=False)
    _make_generation("candidate", 13)
    _make_generation("older_candidate", 12)
    _make_generation("not_admitted", 9, settled=True)
    _make_generation("rollback", 8, settled=True)
    _make_generation("older_rollback", 7, settled=True)
    monkeypatch.setattr(
        migration_category_state,
        "admitted_categories",
        lambda db, project, name, **kwargs: (
            frozenset({CATEGORY})
            if name in {"rollback", "older_rollback"}
            else frozenset()
        ),
    )

    _prune()

    assert _remaining() == {GEN, "newest_settled", "candidate", "rollback"}


def test_prune_leaves_rollback_in_place_if_admission_cannot_be_read(
    prune_project, monkeypatch
):
    _adopt(prune_project)
    _retention(1)
    _make_generation("rollback", 9, settled=True)
    _freeze("rollback")

    def unavailable(*args, **kwargs):
        raise StorageUnavailable("coverage temporarily unavailable")

    monkeypatch.setattr(coverage, "read_report_with_unscanned", unavailable)
    with pytest.raises(StorageUnavailable, match="admission for cleanup"):
        _prune()

    with sessions()() as db:
        assert not db.get(KnowledgeGeneration, "rollback").deleting
    assert _remaining() == {GEN, "rollback"}


def test_abandoned_candidates_fill_neither_retention_nor_candidate_slots(prune_project):
    _adopt(prune_project)
    _retention(2)
    _make_generation("abandoned", 13)
    _make_generation("retained_settled", 12, settled=True)
    _make_generation("candidate", 11)
    assert _abandon(prune_project, "abandoned").status_code == 204

    _prune()

    assert _remaining() == {GEN, "retained_settled", "candidate"}


def test_build_keeps_new_candidate_with_retention_one(
    serving_build,  # noqa: F811
    monkeypatch,
):
    source, current = serving_build
    _set_category("adopted", current)
    settings = knowledge.settings
    monkeypatch.setattr(
        knowledge,
        "settings",
        lambda project_id=None: {**settings(project_id), "generation_retention": "1"},
    )
    monkeypatch.setattr(knowledge, "prune_generations", prune_generations)
    (source / ADDED_PATH).write_bytes((DEMO / ADDED_PATH).read_bytes())
    _commit(source)
    build_id = _submit_build()

    knowledge.run_build(build_id)

    with sessions()() as db:
        build = db.get(Build, build_id)
        assert build.status == "succeeded", build.error
        assert generation_pointer(db).generation == current
        assert not build.go_live_settled
        assert _remaining() == {current, build.generation}


def test_claim_first_rejects_actions_and_recovers_interrupted_cleanup(
    prune_project, monkeypatch
):
    _retention(1)
    target = "expired_candidate"
    build_id = _make_generation(target, 11)
    snapshot, _ = _freeze(target)
    lock = {
        "revision_refs": [{"section": "metrics", "key": "sales", "rev": "unpublished"}],
        "commit": "source-commit",
        "candidate_builds": [build_id],
    }
    with sessions().begin() as db:
        db.add(
            _proposal(
                "auto",
                status="auto_applied",
                approval_tier="auto",
                gate_report=json.dumps({"unpublished_lock": lock}),
            )
        )
        db.add(
            DocumentExtractionJob(
                project_id="default",
                build_id=build_id,
                event_key="expired",
                doc_path=next(iter(MANIFEST)),
                document_sha256=next(iter(MANIFEST.values()))["sha256"],
                status="pending",
                requester_id="test",
                generation=target,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    claimed, finish = Event(), Event()

    def fail_cleanup(values):
        assert project_context.from_values(values).generation == target
        claimed.set()
        assert finish.wait(10)
        raise RuntimeError("storage interrupted")

    monkeypatch.setattr(knowledge, "delete_generation_data", fail_cleanup)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(_prune)
        try:
            assert claimed.wait(10)
            assert _switch(prune_project, target).status_code == 409
            assert _abandon(prune_project, target).status_code == 409
            client, headers, _ = prune_project
            _adopt((client, headers, f"/api/v1/migrations/{snapshot}"), expected=409)
            with sessions()() as db:
                assert generation_pointer(db).generation == GEN
                assert db.get(KnowledgeGeneration, target).deleting
                job = db.scalar(
                    select(DocumentExtractionJob).filter_by(build_id=build_id)
                )
                assert (job.status, job.message) == ("skipped", "not_published")
                report = json.loads(db.get(CorrectionProposal, "auto").gate_report)
                assert report["unpublished_lock"] == {**lock, "candidate_builds": []}
        finally:
            finish.set()
        with pytest.raises(RuntimeError, match="storage interrupted"):
            result.result(timeout=10)

    retried = []
    monkeypatch.setattr(
        knowledge,
        "delete_generation_data",
        lambda values: retried.append(project_context.from_values(values).generation),
    )
    knowledge.cleanup_interrupted_generations()
    knowledge.cleanup_interrupted_generations()
    assert retried == [target]
    assert _remaining() == {GEN}


def test_switch_first_pruning_recomputes_retention_from_new_pointer(
    prune_project, monkeypatch
):
    _retention(1)
    target = "next_serving"
    _make_generation(target, 11)
    values = knowledge.settings()
    switch_staged, release_switch, switch_finished = Event(), Event(), Event()
    go_live = knowledge.go_live

    def pause_after_switch(*args, **kwargs):
        go_live(*args, **kwargs)
        switch_staged.set()
        assert release_switch.wait(10)

    def switch():
        try:
            return _switch(prune_project, target)
        finally:
            switch_finished.set()

    monkeypatch.setattr(knowledge, "go_live", pause_after_switch)
    engine = sessions().kw["bind"]
    prune_thread = get_ident()

    def before_prune_sql(conn, cursor, statement, *_):
        if get_ident() == prune_thread and statement == "BEGIN IMMEDIATE":
            release_switch.set()

    def after_prune_sql(conn, cursor, statement, *_):
        # A pointer read without the writer lock can see the old pointer.
        if get_ident() == prune_thread and "FROM generation_pointer" in statement:
            release_switch.set()
            assert switch_finished.wait(10)

    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(switch)
        try:
            assert switch_staged.wait(10)
            event.listen(engine, "before_cursor_execute", before_prune_sql)
            event.listen(engine, "after_cursor_execute", after_prune_sql)
            try:
                knowledge.prune_generations(values)
            finally:
                event.remove(engine, "after_cursor_execute", after_prune_sql)
                event.remove(engine, "before_cursor_execute", before_prune_sql)
        finally:
            release_switch.set()
        assert result.result(timeout=10).status_code == 200
    with sessions()() as db:
        assert generation_pointer(db).generation == target
    assert _remaining() == {target}
