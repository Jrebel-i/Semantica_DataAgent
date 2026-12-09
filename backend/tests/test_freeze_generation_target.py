"""Freezing an explicitly selected readable generation."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from test_category_freeze import _head, _upload, unbuilt_freeze_env  # noqa: F401


@pytest.mark.parametrize("state", ["readable", "deleting", "unreadable"])
def test_freeze_targets_generation_without_switching_pointer(
    unbuilt_freeze_env,  # noqa: F811
    monkeypatch,
    state,
):
    from semantica_dataagent import migration_snapshots
    from semantica_dataagent.db import (
        Build,
        KnowledgeGeneration,
        MigrationManifest,
        generation_pointer,
        sessions,
    )

    client, headers, root = unbuilt_freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "# Sales\n"}).status_code
        == 200
    )
    with sessions().begin() as db:
        pointer = generation_pointer(db, "default")
        before = pointer.generation if pointer else None
        build = Build(
            project_id="default",
            status="succeeded" if state != "unreadable" else "failed",
            started_at=datetime.now(UTC).isoformat(),
            counts="{}",
            generation="candidate",
        )
        db.add(build)
        db.flush()
        db.add(
            KnowledgeGeneration(
                name="candidate",
                project_id="default",
                build_id=build.id,
                deleting=state == "deleting",
            )
        )
    monkeypatch.setattr(migration_snapshots, "read_generation_units", lambda *_: [])
    response = client.post(
        "/api/v1/projects/default/category-freezes/sales/freeze",
        headers=headers,
        json={"source_commit": _head(root), "generation": "candidate"},
    )
    assert response.status_code == (200 if state == "readable" else 409), response.text
    with sessions()() as db:
        pointer = generation_pointer(db, "default")
        assert (pointer.generation if pointer else None) == before
        manifests = list(db.scalars(select(MigrationManifest)))
        assert [m.generation for m in manifests] == (
            ["candidate"] if state == "readable" else []
        )
        if state == "readable":
            assert response.json()["snapshot_id"] == manifests[0].snapshot_id
    if state == "readable":
        repeated = client.post(
            "/api/v1/projects/default/category-freezes/sales/freeze",
            headers=headers,
            json={"source_commit": _head(root), "generation": "candidate"},
        )
        assert repeated.status_code == 200, repeated.text
        assert repeated.json()["snapshot_id"] != response.json()["snapshot_id"]
        with sessions()() as db:
            assert (
                db.get(MigrationManifest, response.json()["snapshot_id"]).state
                == "superseded"
            )
