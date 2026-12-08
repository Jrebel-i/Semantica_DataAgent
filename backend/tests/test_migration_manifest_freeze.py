"""Migration snapshot storage contracts."""

from sqlalchemy import create_engine, inspect

from semantica_dataagent.db import Base


def test_migration_storage_tables_exist(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    Base.metadata.create_all(engine)
    names = set(inspect(engine).get_table_names())
    assert {
        "migration_manifests",
        "migration_units",
        "migration_obligations",
        "migration_adjudications",
        "migration_generation_state",
    } <= names


def test_refreeze_creates_new_identity_with_same_hash(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    from semantica_dataagent.db import MigrationManifest, sessions
    from semantica_dataagent.migration_snapshots import freeze_snapshot

    Base.metadata.create_all(sessions().kw["bind"])
    with sessions().begin() as db:
        first = freeze_snapshot(db, "p", "g", ["sales"], [], [], "reviewer")
        first_id = first.snapshot_id
        first_hash = first.snapshot_hash
    with sessions().begin() as db:
        second = freeze_snapshot(db, "p", "g", ["sales"], [], [], "reviewer")
        assert second.snapshot_id != first_id
        assert second.snapshot_hash == first_hash
    with sessions()() as db:
        old = db.get(MigrationManifest, first_id)
        assert old.state == "superseded"
        assert old.superseded_at is not None


def test_obligation_survives_manifest_and_project_deletion(tmp_path):
    from sqlalchemy import event, select
    from sqlalchemy.orm import Session

    from semantica_dataagent.db import MigrationManifest, MigrationObligation, Project

    engine = create_engine(f"sqlite:///{tmp_path / 'retain.db'}")
    event.listen(
        engine,
        "connect",
        lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"),
    )
    Base.metadata.create_all(engine)
    with Session(engine) as db, db.begin():
        db.add(Project(id="p", name="p", type="warehouse"))
        db.add(
            MigrationManifest(
                snapshot_id="s",
                project_id="p",
                generation="g",
                snapshot_hash="h",
                snapshot_at_ns=1,
                categories=[],
                exclusions=[],
                run_id="r",
                created_by="u",
                state="frozen",
            )
        )
        db.add(
            MigrationObligation(
                project_id="p",
                snapshot_id="s",
                doc_ref="d",
                obligation_key="k",
                origin_snapshot="s",
                status="unsettled",
            )
        )
    with Session(engine) as db, db.begin():
        db.delete(db.get(MigrationManifest, "s"))
        db.delete(db.get(Project, "p"))
    with Session(engine) as db:
        assert db.scalar(select(MigrationObligation)).obligation_key == "k"


def test_database_rejects_two_active_snapshots(tmp_path):
    import pytest
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session

    from semantica_dataagent.db import MigrationManifest

    engine = create_engine(f"sqlite:///{tmp_path / 'active.db'}")
    Base.metadata.create_all(engine)

    def manifest(snapshot):
        return MigrationManifest(
            snapshot_id=snapshot,
            project_id="p",
            generation="g",
            snapshot_hash="h",
            snapshot_at_ns=1,
            categories=[],
            exclusions=[],
            run_id="r",
            created_by="u",
            state="frozen",
        )

    with Session(engine) as db, db.begin():
        db.add(manifest("s1"))
    with pytest.raises(IntegrityError), Session(engine) as db, db.begin():
        db.add(manifest("s2"))


def test_snapshot_status_returns_category_skeleton(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient

    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize
    from semantica_dataagent.db import sessions
    from semantica_dataagent.migration_snapshots import freeze_snapshot

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("DATAAGENT_AGENT_MODE", "local")
    token = initialize()
    with sessions().begin() as db:
        snapshot_id = freeze_snapshot(
            db, "default", "default", ["sales"], [], [], "u"
        ).snapshot_id
    with TestClient(app) as client:
        response = client.get(
            f"/api/v1/migrations/{snapshot_id}/status",
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["snapshot_id"] == snapshot_id
    assert [item["category"] for item in body["categories"]] == ["sales"]
    assert set(body["read_decision"]) == {
        "generation",
        "mode",
        "source_doc_readable",
        "reason",
        "category_state",
    }


def test_terminal_adjudication_requires_obligation_key(tmp_path):
    from datetime import UTC, datetime

    import pytest
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session

    from semantica_dataagent.db import MigrationAdjudication

    engine = create_engine(f"sqlite:///{tmp_path / 'adjudication.db'}")
    Base.metadata.create_all(engine)
    with pytest.raises(IntegrityError), Session(engine) as db, db.begin():
        db.add(
            MigrationAdjudication(
                id="a",
                project_id="p",
                category="sales",
                kind="revoked",
                doc_ref="d",
                reviewer_id="u",
                reason="reason",
                created_at=datetime.now(UTC),
                scope="project",
                active=True,
            )
        )


def test_freeze_endpoint_creates_first_manifest_without_history(
    freeze_env, monkeypatch  # noqa: F811
):
    from sqlalchemy import select
    from test_category_freeze import _freeze, _head, _upload

    from semantica_dataagent import migration_snapshots
    from semantica_dataagent.db import MigrationManifest, MigrationUnit, sessions

    client, headers, root = freeze_env
    monkeypatch.setattr(
        migration_snapshots,
        "read_generation_units",
        lambda *_: [
            {
                "category": "sales",
                "doc_ref": "document:sales/example.md",
                "unit_ref": "chunk:1",
                "kind": "chunk",
                "fingerprint": "abc",
                "observed_at_ns": None,
            }
        ],
    )
    response = _upload(client, headers, "knowledge/sales", {"example.md": "# Sales\n"})
    assert response.status_code == 200
    response = _freeze(client, headers, "sales", _head(root))
    assert response.status_code == 200
    with sessions()() as db:
        snapshot = db.scalar(select(MigrationManifest))
        assert snapshot is not None
        assert snapshot.categories == ["sales"]
        unit = db.scalar(select(MigrationUnit))
        assert unit.doc_ref == "document:sales/example.md"
        assert unit.scan_state == "pending"


from test_category_freeze import freeze_env  # noqa: F401


def test_failed_refreeze_rolls_back_and_can_retry(tmp_path, monkeypatch):
    import pytest

    from semantica_dataagent.db import MigrationManifest, sessions
    from semantica_dataagent.migration_snapshots import freeze_snapshot

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "retry.db"))
    Base.metadata.create_all(sessions().kw["bind"])
    with sessions().begin() as db:
        first_id = freeze_snapshot(db, "p", "g", ["sales"], [], [], "u").snapshot_id
    bad_unit = {
        "category": "sales",
        "doc_ref": "d",
        "unit_ref": "u",
        "kind": "chunk",
        "fingerprint": "h",
        "unknown": "bad",
    }
    with pytest.raises(TypeError), sessions().begin() as db:
        freeze_snapshot(db, "p", "g", ["sales"], [], [bad_unit], "u")
    with sessions()() as db:
        assert db.get(MigrationManifest, first_id).state == "frozen"
    with sessions().begin() as db:
        new = freeze_snapshot(db, "p", "g", ["sales"], [], [], "u")
        assert new.parent_snapshot == first_id


def test_unreadable_generation_is_not_an_empty_inventory(monkeypatch):
    import pytest

    from semantica_dataagent import migration_snapshots, project_context
    from semantica_dataagent.storage_errors import StorageUnavailable

    monkeypatch.setattr(project_context, "current_project", lambda *_: None)
    monkeypatch.setattr(project_context, "generation_is_readable", lambda *_: False)
    with pytest.raises(StorageUnavailable):
        migration_snapshots.read_generation_units("p", "missing")
