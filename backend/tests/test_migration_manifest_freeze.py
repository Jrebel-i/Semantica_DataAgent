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
