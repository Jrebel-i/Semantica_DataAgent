"""Migration snapshot storage contracts."""

from sqlalchemy import create_engine, inspect
from test_category_freeze import (
    _freeze,
    _head,
    _matrix,
    _upload,
    unbuilt_freeze_env,  # noqa: F401
)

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
            db,
            "default",
            "default",
            ["sales"],
            [],
            [
                {
                    "category": "sales",
                    "doc_ref": "document:empty",
                    "unit_ref": None,
                    "kind": "no_unit",
                    "fingerprint": "",
                }
            ],
            "u",
        ).snapshot_id
    with TestClient(app) as client:
        path = f"/api/v1/migrations/{snapshot_id}/status"
        admin_headers = {"Authorization": f"Bearer {token}"}
        response = client.get(path, headers=admin_headers)
        assert client.get(path).status_code == 401
        outsider = client.post(
            "/api/v1/tokens",
            headers=admin_headers,
            json={"name": "outsider", "role": "user", "projects": []},
        )
        assert outsider.status_code == 201, outsider.text
        outsider_headers = {"Authorization": f"Bearer {outsider.json()['token']}"}
        hidden = client.get(path, headers=outsider_headers)
        missing = client.get(
            "/api/v1/migrations/missing/status", headers=outsider_headers
        )
        assert hidden.status_code == missing.status_code == 404
        assert hidden.json() == missing.json()
        member = client.post(
            "/api/v1/tokens",
            headers=admin_headers,
            json={"name": "member", "role": "user"},
        )
        assert member.status_code == 201, member.text
        member_headers = {"Authorization": f"Bearer {member.json()['token']}"}
        assert client.get(path, headers=member_headers).status_code == 403
    assert response.status_code == 200
    body = response.json()
    assert body["snapshot_id"] == snapshot_id
    assert [item["category"] for item in body["categories"]] == ["sales"]
    assert body["categories"][0]["input"]["by_kind"] == {"no_unit": 1}
    assert body["categories"][0]["input"]["by_scan_state"] == {"pending": 1}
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
    unbuilt_freeze_env,  # noqa: F811
    monkeypatch,
):
    from hashlib import sha256

    from sqlalchemy import select

    from semantica_dataagent import knowledge
    from semantica_dataagent.db import (
        Build,
        GenerationPointer,
        KnowledgeGeneration,
        MigrationManifest,
        MigrationUnit,
        sessions,
    )

    client, headers, root = unbuilt_freeze_env
    content = "# Sales\n"
    generation = "default_built"
    response = _upload(client, headers, "knowledge/sales", {"example.md": content})
    assert response.status_code == 200
    head = _head(root)
    with sessions().begin() as db:
        build = Build(
            status="succeeded",
            started_at="2026-01-01T00:00:00Z",
            counts="{}",
            source_commit=head,
            generation=generation,
        )
        db.add(build)
        db.flush()
        db.add(KnowledgeGeneration(name=generation, build_id=build.id))
        db.add(GenerationPointer(generation=generation))

    class InventoryGraph:
        def execute_query(self, query, parameters):
            assert parameters["generation"] == generation
            return {
                "success": True,
                "records": [
                    {
                        "category": "sales",
                        "doc_ref": "document:sales/example.md",
                        "unit_ref": "chunk:1",
                        "chunk_content": content,
                        "section_input": False,
                    }
                ],
            }

    monkeypatch.setattr(knowledge, "_read_graph", lambda _: InventoryGraph())
    response = _freeze(client, headers, "sales", head)
    assert response.status_code == 200, response.text
    with sessions()() as db:
        snapshot = db.scalar(select(MigrationManifest))
        assert snapshot is not None
        assert snapshot.generation == generation
        assert snapshot.parent_snapshot is None
        assert snapshot.categories == ["sales"]
        unit = db.scalar(select(MigrationUnit))
        assert unit.doc_ref == "document:sales/example.md"
        assert unit.fingerprint == sha256(content.encode()).hexdigest()
        assert unit.scan_state == "pending"


def test_freeze_endpoint_rejects_project_without_build(unbuilt_freeze_env):  # noqa: F811
    from sqlalchemy import select

    from semantica_dataagent.db import MigrationManifest, sessions

    client, headers, root = unbuilt_freeze_env
    uploaded = _upload(client, headers, "knowledge/sales", {"example.md": "# Sales\n"})
    assert uploaded.status_code == 200, uploaded.text

    response = _freeze(client, headers, "sales", _head(root))

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == "Migration inventory unavailable"
    with sessions()() as db:
        assert db.scalar(select(MigrationManifest)) is None
    assert _matrix(client, headers)["frozen_categories"] == []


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


def test_generation_becoming_unreadable_is_not_an_empty_inventory(
    unbuilt_freeze_env,  # noqa: F811
    monkeypatch,
):
    import pytest

    from semantica_dataagent import migration_snapshots, project_context
    from semantica_dataagent.storage_errors import StorageUnavailable

    readable = iter((True, False))
    monkeypatch.setattr(
        project_context, "generation_is_readable", lambda *_: next(readable)
    )

    with pytest.raises(StorageUnavailable):
        migration_snapshots.read_generation_units("default", "default")


def test_no_unit_inventory_is_frozen_and_unique(tmp_path, monkeypatch):
    import pytest
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session

    from semantica_dataagent import knowledge, migration_snapshots, project_context
    from semantica_dataagent.db import MigrationUnit

    class Project:
        def __init__(self):
            self.values = {}

    monkeypatch.setattr(project_context, "current_project", lambda *_: Project())
    monkeypatch.setattr(project_context, "generation_is_readable", lambda *_: True)
    monkeypatch.setattr(project_context, "with_generation", lambda values, _: values)
    monkeypatch.setattr(knowledge, "published_generated_origins", lambda *_: {})
    monkeypatch.setattr(knowledge, "read_graph", lambda *_, **__: None)

    def execute(_graph, query, _params):
        assert "unit IS NOT NULL" not in query
        return [
            {
                "category": "sales",
                "doc_ref": "document:sales/empty.md",
                "unit_ref": None,
                "chunk_content": None,
                "document_content": "",
                "section_input": True,
                "line_start": None,
                "line_end": None,
            }
        ]

    monkeypatch.setattr(knowledge, "execute", execute)
    units = migration_snapshots.read_generation_units("p", "g")
    assert len(units) == 1
    assert units[0]["kind"] == "no_unit"
    assert units[0]["unit_ref"] is None
    engine = create_engine(f"sqlite:///{tmp_path / 'no-unit.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db, db.begin():
        snapshot = migration_snapshots.freeze_snapshot(
            db, "p", "g", ["sales"], [], units, "u"
        )
        snapshot_id = snapshot.snapshot_id
    with pytest.raises(IntegrityError), Session(engine) as db, db.begin():
        db.add(
            MigrationUnit(
                project_id="p",
                snapshot_id=snapshot_id,
                scan_state="pending",
                **units[0],
            )
        )
        db.flush()
    with Session(engine) as db:
        rows = db.scalars(select(MigrationUnit)).all()
        assert len(rows) == 1
        assert rows[0].scan_state == "pending"


def test_upgrade_deduplicates_no_unit_and_preserves_other_rows(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    import pytest
    from alembic import command

    from semantica_dataagent.cli import _migration_config

    path = tmp_path / "legacy.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(path))
    config = _migration_config()
    command.upgrade(config, "0086")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""INSERT INTO migration_manifests
            (snapshot_id, project_id, generation, snapshot_hash, snapshot_at_ns,
             categories, exclusions, run_id, created_by, state)
            VALUES ('s', 'p', 'g', 'h', 1, '[]', '[]', 'r', 'u', 'frozen')""")
        insert = """INSERT INTO migration_units
            (project_id, snapshot_id, category, doc_ref, unit_ref, kind, fingerprint, scan_state)
            VALUES (?, 's', ?, ?, ?, ?, ?, 'pending')"""
        db.executemany(
            insert,
            [
                ("p", "a", "d", None, "no_unit", "first"),
                ("p", "a", "d", None, "no_unit", "second"),
                ("p", "b", "d", None, "no_unit", "other category"),
                ("p", "a", "other", None, "no_unit", "other document"),
                ("p", "a", "d", None, "chunk", "other kind"),
                ("p", "a", "d", "u", "no_unit", "other ref"),
            ],
        )
    command.upgrade(config, "head")
    with closing(sqlite3.connect(path)) as db:
        assert [
            row[0]
            for row in db.execute("SELECT fingerprint FROM migration_units ORDER BY id")
        ] == ["first", "other category", "other document", "other kind", "other ref"]
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, ("p", "a", "d", None, "no_unit", "duplicate"))


def test_issue_772_no_unit_probe_on_migrated_database(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace

    import pytest
    from alembic import command
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session

    from semantica_dataagent.cli import _migration_config
    from semantica_dataagent.migration_snapshots import freeze_snapshot

    path = tmp_path / "probe.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(path))
    command.upgrade(_migration_config(), "head")
    engine = create_engine(f"sqlite:///{path}")
    unit = {
        "category": "A",
        "doc_ref": "document:A/empty.md",
        "unit_ref": None,
        "kind": "no_unit",
        "fingerprint": "",
    }
    with Session(engine) as db, db.begin():
        freeze_snapshot(db, "default", "i772_generation", ["A"], [], [unit], "u")
    with pytest.raises(IntegrityError), Session(engine) as db, db.begin():
        freeze_snapshot(db, "default", "other", ["A"], [], [unit, unit], "u")
    spec = importlib.util.spec_from_file_location(
        "issue_772", Path(__file__).parent / "e2e/checks/issue_772.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ctx = SimpleNamespace(
        config=SimpleNamespace(generation="i772_generation"),
        runtime=SimpleNamespace(db_path=path),
    )
    module.check_no_unit_uniqueness(ctx)
