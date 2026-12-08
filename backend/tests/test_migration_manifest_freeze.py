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
