"""Adjudications bind live snapshots and retain their history."""

import pytest
from semantica_dataagent.db import (
    MigrationAdjudication,
    MigrationObligation,
    ProjectAudit,
    sessions,
)
from semantica_dataagent.migration_obligations import obligation_key
from sqlalchemy import select
from test_migration_scan_pages import (
    DOC,
    STATEMENT,
    _add_chunk,
    _freeze,
    _obligations,
    scan_api,  # noqa: F401
)


def test_creation_reopen_and_replacement_bind_all_active_snapshots(scan_api):
    client, headers, chunks, _, _ = scan_api
    unit = _add_chunk(chunks, "chunk:1", STATEMENT)
    first, _ = _freeze("scan_generation", unit)
    second, _ = _freeze("other_generation", unit)
    key = obligation_key(DOC, STATEMENT)
    with sessions().begin() as db:
        for snapshot in (first, second):
            db.add(
                MigrationObligation(
                    project_id="default",
                    snapshot_id=snapshot,
                    doc_ref=DOC,
                    obligation_key=key,
                    origin_snapshot=first,
                    status="unsettled",
                )
            )
    path = f"/api/v1/migrations/{first}/adjudications"
    data = {
        "kind": "merged",
        "category": "sales",
        "doc_ref": DOC,
        "obligation_key": key,
        "reason": "合并",
    }
    response = client.post(path, headers=headers, json=data)
    assert response.status_code == 201, response.text
    old = response.json()["id"]
    assert all(
        _obligations(s)[key][:2] == ("adjudicated", old) for s in (first, second)
    )
    assert client.post(path, headers=headers, json=data).status_code == 409
    assert (
        client.post(
            f"/api/v1/migrations/{first}/adjudications/{old}/reopen",
            headers=headers,
            json={"reason": "纠正"},
        ).status_code
        == 200
    )
    assert all(_obligations(s)[key][1] == old for s in (first, second))
    historic = client.get(path, headers=headers).json()
    assert historic[0]["active"] is False and historic[0]["effective"] is True
    response = client.post(path, headers=headers, json=data)
    assert response.status_code == 201, response.text
    new = response.json()["id"]
    assert all(_obligations(s)[key][1] == new for s in (first, second))
    with sessions()() as db:
        assert db.get(MigrationAdjudication, old).active is False
        assert (
            len(
                db.scalars(
                    select(ProjectAudit).where(
                        ProjectAudit.action.like("migration_adjudication%")
                    )
                ).all()
            )
            >= 3
        )


def test_first_discovery_and_reopen_refreeze(scan_api):
    client, headers, chunks, _, _ = scan_api
    unit = _add_chunk(chunks, "chunk:1", STATEMENT)
    snapshot, run = _freeze("scan_generation", unit)
    key = obligation_key(DOC, STATEMENT)
    path = f"/api/v1/migrations/{snapshot}"
    data = {
        "kind": "revoked",
        "category": "sales",
        "doc_ref": DOC,
        "obligation_key": key,
        "reason": "撤回",
    }
    response = client.post(path + "/adjudications", headers=headers, json=data)
    assert response.status_code == 201, response.text
    ruling = response.json()["id"]
    assert _obligations(snapshot) == {}
    response = client.post(path + "/scan", headers=headers, json={"run_id": run})
    assert response.status_code == 200, response.text
    assert _obligations(snapshot)[key][:2] == ("adjudicated", ruling)
    response = client.post(
        path + f"/adjudications/{ruling}/reopen",
        headers=headers,
        json={"reason": "纠正"},
    )
    assert response.status_code == 200
    assert _obligations(snapshot)[key][1] == ruling
    newer, _ = _freeze("scan_generation", unit)
    assert _obligations(newer)[key][:2] == ("unsettled", None)


def test_snapshot_ruling_expires_when_refrozen(scan_api):
    client, headers, _, _, _ = scan_api
    snapshot, _ = _freeze("scan_generation")
    path = f"/api/v1/migrations/{snapshot}/adjudications"
    response = client.post(
        path,
        headers=headers,
        json={"kind": "empty_category", "category": "sales", "reason": "为空"},
    )
    assert response.status_code == 201, response.text
    assert client.get(path, headers=headers).json()[0]["effective"] is True
    newer, _ = _freeze("scan_generation")
    assert client.get(path, headers=headers).json()[0]["effective"] is False
    assert (
        client.get(f"/api/v1/migrations/{newer}/adjudications", headers=headers).json()
        == []
    )


@pytest.mark.parametrize("index,first_writer", [(0, "scan"), (1, "adjudication")])
def test_scan_and_adjudication_serialize_in_both_orders(
    scan_api, monkeypatch, index, first_writer
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from semantica_dataagent import coverage, migration_api
    from sqlalchemy import event

    client, headers, chunks, _, _ = scan_api
    content = f"{STATEMENT} {index}"
    unit = _add_chunk(chunks, f"chunk:race{index}", content)
    snapshot, run = _freeze("scan_generation", unit)
    path = f"/api/v1/migrations/{snapshot}"
    key = obligation_key(DOC, content)
    payload = {
        "kind": "merged",
        "category": "sales",
        "doc_ref": DOC,
        "obligation_key": key,
        "reason": "合并",
    }
    entered, release = Event(), Event()
    with monkeypatch.context() as patch:
        if first_writer == "scan":
            original = coverage.record_unit

            def pause(*args, **kwargs):
                result = original(*args, **kwargs)
                entered.set()
                assert release.wait(10)
                return result

            patch.setattr(coverage, "record_unit", pause)
        else:
            original = migration_api._audit

            def pause(*args, **kwargs):
                original(*args, **kwargs)
                entered.set()
                assert release.wait(10)

            patch.setattr(migration_api, "_audit", pause)

        def scan():
            return client.post(path + "/scan", headers=headers, json={"run_id": run})

        def adjudicate():
            return client.post(path + "/adjudications", headers=headers, json=payload)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(scan if first_writer == "scan" else adjudicate)
            engine = sessions().kw["bind"]
            waiting = Event()

            def before_sql(conn, cursor, statement, parameters, context, executemany):
                if statement == "BEGIN IMMEDIATE":
                    waiting.set()

            try:
                assert entered.wait(10)
                event.listen(engine, "before_cursor_execute", before_sql)
                second = pool.submit(adjudicate if first_writer == "scan" else scan)
                assert waiting.wait(10)
                assert not second.done()
            finally:
                release.set()
                event.remove(engine, "before_cursor_execute", before_sql)
            one, two = first.result(timeout=20), second.result(timeout=20)
        assert {one.status_code, two.status_code} == {200, 201}, (
            one.text,
            two.text,
        )
        ruling = (two if first_writer == "scan" else one).json()["id"]
        assert _obligations(snapshot)[key][:2] == ("adjudicated", ruling)


def test_busy_creation_returns_retryable_conflict_without_writes(scan_api):
    import sqlite3

    from sqlalchemy import event

    client, headers, _, _, _ = scan_api
    snapshot, _ = _freeze("scan_generation")
    path = f"/api/v1/migrations/{snapshot}/adjudications"
    data = {
        "kind": "revoked",
        "category": "sales",
        "doc_ref": DOC,
        "obligation_key": obligation_key(DOC, STATEMENT),
        "reason": "撤回",
    }
    assert client.get(path, headers=headers).status_code == 200
    engine = sessions().kw["bind"]

    def shorten_timeout(conn, cursor, statement, parameters, context, executemany):
        if statement == "BEGIN IMMEDIATE":
            cursor.execute("PRAGMA busy_timeout=50")

    event.listen(engine, "before_cursor_execute", shorten_timeout)
    lock = sqlite3.connect(engine.url.database)
    try:
        lock.execute("BEGIN IMMEDIATE")
        response = client.post(path, headers=headers, json=data)
        assert response.status_code == 409, response.text
    finally:
        lock.rollback()
        lock.close()
        event.remove(engine, "before_cursor_execute", shorten_timeout)
    assert client.get(path, headers=headers).json() == []
    from semantica_dataagent.db import User

    with sessions().begin() as db:
        for user in db.scalars(select(User)):
            user.last_used_at = None

    def shorten_all(conn, cursor, statement, parameters, context, executemany):
        cursor.execute("PRAGMA busy_timeout=50")

    event.listen(engine, "before_cursor_execute", shorten_all)
    lock = sqlite3.connect(engine.url.database)
    try:
        lock.execute("BEGIN IMMEDIATE")
        assert client.post(path, headers=headers, json=data).status_code == 409
    finally:
        lock.rollback()
        lock.close()
        event.remove(engine, "before_cursor_execute", shorten_all)
    assert client.get(path, headers=headers).json() == []
    assert client.post(path, headers=headers, json=data).status_code == 201


@pytest.mark.parametrize("kind", ["revoked", "merged", "non_semantic"])
def test_project_ruling_survives_refreeze(scan_api, kind):
    client, headers, _, _, _ = scan_api
    snapshot, _ = _freeze("scan_generation")
    key = obligation_key(DOC, STATEMENT)
    path = f"/api/v1/migrations/{snapshot}/adjudications"
    result = client.post(
        path,
        headers=headers,
        json={
            "kind": kind,
            "category": "sales",
            "doc_ref": DOC,
            "obligation_key": key,
            "reason": "裁定",
        },
    )
    assert result.status_code == 201
    ruling = result.json()["id"]
    with sessions().begin() as db:
        db.add(
            MigrationObligation(
                project_id="default",
                snapshot_id=snapshot,
                doc_ref=DOC,
                obligation_key=key,
                origin_snapshot=snapshot,
                status="adjudicated",
                resolved_by=ruling,
            )
        )
    newer, _ = _freeze("scan_generation")
    assert _obligations(newer)[key][:2] == ("adjudicated", ruling)


def test_hash_waiver_expires_with_snapshot(scan_api):
    client, headers, chunks, _, _ = scan_api
    unit = _add_chunk(chunks, "chunk:waiver", STATEMENT)
    snapshot, _ = _freeze("scan_generation", unit)
    path = f"/api/v1/migrations/{snapshot}"
    result = client.post(
        path + "/adjudications",
        headers=headers,
        json={
            "kind": "hash_semantic",
            "category": "sales",
            "doc_ref": DOC,
            "unit_ref": "chunk:waiver",
            "reason": "仅哈希变化",
        },
    )
    assert result.status_code == 201
    assert client.get(path + "/status", headers=headers).json()["next_page"] is None
    newer, _ = _freeze("scan_generation", unit)
    assert (
        client.get(path + "/adjudications", headers=headers).json()[0]["effective"]
        is False
    )
    assert client.get(path + "/status", headers=headers).json()["next_page"] == 0
    assert (
        client.get(f"/api/v1/migrations/{newer}/status", headers=headers).json()[
            "next_page"
        ]
        == 0
    )
