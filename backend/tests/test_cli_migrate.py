import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from cryptography.fernet import Fernet
from semantica_dataagent import cli


def _config(path: Path) -> Config:
    config = Config()
    config.set_main_option(
        "script_location", str(Path(cli.__file__).parent / "migrations")
    )
    config.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    return config


def _schema_version(path: Path) -> str | None:
    with sqlite3.connect(path) as db:
        row = db.execute("SELECT version_num FROM alembic_version").fetchone()
    return row[0] if row else None


def _assert_single_alembic_head(cfg: Config) -> None:
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1, heads


def _current_alembic_head(cfg: Config) -> str:
    _assert_single_alembic_head(cfg)
    current_head = ScriptDirectory.from_config(cfg).get_current_head()
    assert current_head is not None
    return current_head


def _old_database(path: Path) -> None:
    command.upgrade(_config(path), "0016")
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            ("kept-setting", "kept value"),
        )


def _kept_rows(path: Path) -> tuple[str, ...]:
    with sqlite3.connect(path) as db:
        setting = db.execute(
            "SELECT value FROM settings WHERE key = 'kept-setting'"
        ).fetchone()
    return setting


def _backups(path: Path) -> list[Path]:
    return sorted(path.parent.glob(f"{path.name}.bak-*"))


def _offline_backups(path: Path) -> list[Path]:
    return sorted(path.parent.glob(f"{path.name}.offline-bak-*"))


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "app.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(path))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    return path


def test_migrate_upgrades_from_0016_and_keeps_data(database, capsys):
    _old_database(database)
    config = _config(database)
    current_head = _current_alembic_head(config)

    assert cli.main(["migrate"]) == 0

    output = capsys.readouterr().out
    assert "0016" in output and current_head in output
    assert _schema_version(database) == current_head
    assert _kept_rows(database) == ("kept value",)


def test_migrate_moves_plugin_config_to_the_default_project(database):
    command.upgrade(_config(database), "0034")
    rows = [
        ("source", "markdown", 1, '{"path": "legacy-knowledge"}'),
        ("source", "dtb", 1, '{"snapshot_path": "legacy-dtb"}'),
        ("puller", "dtb", 1, '{"url": "https://legacy.example"}'),
        ("source", "canonical", 0, "{}"),
    ]
    with sqlite3.connect(database) as db:
        db.executemany(
            "INSERT INTO plugin_config (category, plugin_id, enabled, parameters) "
            "VALUES (?, ?, ?, ?)",
            rows,
        )

    command.upgrade(_config(database), "0036")

    with sqlite3.connect(database) as db:
        migrated = db.execute(
            "SELECT project_id, category, plugin_id, enabled, parameters "
            "FROM plugin_config ORDER BY category, plugin_id"
        ).fetchall()
    assert migrated == [
        ("default", "puller", "dtb", 1, '{"url": "https://legacy.example"}'),
        ("default", "source", "canonical", 0, "{}"),
        ("default", "source", "dtb", 1, '{"snapshot_path": "legacy-dtb"}'),
        ("default", "source", "markdown", 1, '{"path": "legacy-knowledge"}'),
    ]

    command.downgrade(_config(database), "0034")
    with sqlite3.connect(database) as db:
        restored = db.execute(
            "SELECT category, plugin_id, enabled, parameters FROM plugin_config "
            "ORDER BY category, plugin_id"
        ).fetchall()
    assert restored == [
        ("puller", "dtb", 1, '{"url": "https://legacy.example"}'),
        ("source", "canonical", 0, "{}"),
        ("source", "dtb", 1, '{"snapshot_path": "legacy-dtb"}'),
        ("source", "markdown", 1, '{"path": "legacy-knowledge"}'),
    ]


def test_migrate_backfills_pull_record_project(database):
    command.upgrade(_config(database), "0036")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO pull_records (status, started_at, tables, tasks) "
            "VALUES ('running', '2026-01-01T00:00:00+00:00', 0, 0)"
        )

    command.upgrade(_config(database), "0037")

    with sqlite3.connect(database) as db:
        assert db.execute("SELECT project_id, status FROM pull_records").fetchone() == (
            "default",
            "running",
        )

    command.downgrade(_config(database), "0036")
    with sqlite3.connect(database) as db:
        columns = {
            row[1] for row in db.execute("PRAGMA table_info(pull_records)").fetchall()
        }
    assert "project_id" not in columns


def test_migrate_creates_pending_builds_table(database):
    assert cli.main(["migrate"]) == 0
    with sqlite3.connect(database) as db:
        columns = {
            row[1]
            for row in db.execute(
                "PRAGMA table_info(project_pending_builds)"
            ).fetchall()
        }
    assert columns == {
        "project_id",
        "due_at",
        "requested_by",
        "requested_at",
        "correction_batch_id",
        "upload_requested",
    }


def test_migrate_backs_up_before_upgrade_and_is_repeatable(database, capsys):
    _old_database(database)
    config = _config(database)
    current_head = _current_alembic_head(config)

    assert cli.main(["migrate"]) == 0
    backups = _backups(database)
    assert len(backups) == 1
    assert _schema_version(backups[0]) == "0016"
    assert _kept_rows(backups[0]) == _kept_rows(database)

    capsys.readouterr()
    assert cli.main(["migrate"]) == 0
    assert current_head in capsys.readouterr().out
    assert len(_backups(database)) == 1


def test_migrate_keeps_only_three_backups(database):
    _old_database(database)
    for index in range(4):
        name = f"{database.name}.bak-2026010{index}T000000.000000Z"
        (database.parent / name).touch()

    assert cli.main(["migrate"]) == 0

    backups = _backups(database)
    oldest = f"{database.name}.bak-20260100T000000.000000Z"
    assert len(backups) == 3
    assert all(backup.name != oldest for backup in backups)


def test_serve_migrates_before_starting(database, capsys, monkeypatch):
    _old_database(database)
    config = _config(database)
    current_head = _current_alembic_head(config)
    started = []
    monkeypatch.setattr(cli, "_serve", lambda: started.append(True))

    assert cli.main(["serve"]) == 0
    assert started == [True]
    assert _schema_version(database) == current_head
    assert _kept_rows(database) == ("kept value",)
    assert len(_backups(database)) == 1

    assert cli.main(["serve"]) == 0
    assert started == [True, True]
    assert len(_backups(database)) == 1
    assert current_head in capsys.readouterr().out


def test_serve_does_not_start_when_migration_fails(database, capsys, monkeypatch):
    database.write_bytes(b"not a sqlite database")
    started = []
    monkeypatch.setattr(cli, "_serve", lambda: started.append(True))

    assert cli.main(["serve"]) != 0

    assert started == []
    error = capsys.readouterr().err
    assert str(database) in error
    assert "unknown" in error.lower()
    assert "not a database" in error


def test_init_still_initializes_an_empty_database(database):
    config = _config(database)
    current_head = _current_alembic_head(config)
    token = cli.initialize()

    assert token
    assert _schema_version(database) == current_head
    with sqlite3.connect(database) as db:
        row = db.execute("SELECT name, role FROM users").fetchone()
    assert row == ("initial admin", "admin")


def test_serve_upgrades_0023_conversations_and_backs_up(database, monkeypatch):
    config = _config(database)
    current_head = _current_alembic_head(config)
    command.upgrade(config, "0023")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO conversations (id, owner_id, title, agent, provider_id, model, created_at, updated_at, resumable) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "old",
                "owner",
                "旧会话",
                "pi",
                "provider",
                "model",
                "2026-01-01",
                "2026-01-01",
                1,
            ),
        )
    monkeypatch.setattr(cli, "_serve", lambda: None)
    assert cli.main(["serve"]) == 0
    assert _schema_version(database) == current_head
    with sqlite3.connect(database) as db:
        assert db.execute(
            "SELECT title, pinned_at, archived_at FROM conversations WHERE id='old'"
        ).fetchone() == ("旧会话", None, None)
    backups = _backups(database)
    assert len(backups) == 1
    assert _schema_version(backups[0]) == "0023"
    command.downgrade(config, "0023")
    with sqlite3.connect(database) as db:
        assert db.execute(
            "SELECT title FROM conversations WHERE id='old'"
        ).fetchone() == ("旧会话",)


def test_turn_switch_columns_migrate_without_rewriting_history(database):
    command.upgrade(_config(database), "0024")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO conversations (id, owner_id, title, agent, provider_id, model, created_at, updated_at, resumable) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "old",
                "owner",
                "旧会话",
                "pi",
                "provider",
                "model-a",
                "2026-01-01",
                "2026-01-01",
                1,
            ),
        )
        db.execute(
            "INSERT INTO turns (conversation_id, sequence, question, status, answer, sql, citations, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("old", 1, "旧问题", "completed", "旧回答", "[]", "[]", "2026-01-01"),
        )
    command.upgrade(_config(database), "0025")
    with sqlite3.connect(database) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(turns)").fetchall()}
        assert {"provider_id", "model"} <= columns
        assert db.execute(
            "SELECT provider_id, model FROM turns WHERE conversation_id='old'"
        ).fetchone() == (None, None)
    command.downgrade(_config(database), "0024")
    with sqlite3.connect(database) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(turns)").fetchall()}
        assert "provider_id" not in columns and "model" not in columns


def test_migrate_adds_empty_model_capabilities_for_existing_providers(database):
    config = _config(database)
    current_head = _current_alembic_head(config)
    command.upgrade(config, "0025")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO providers "
            "(id, name, type, base_url, api_key, models, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "legacy",
                "Legacy",
                "anthropic-messages",
                "https://legacy.example.test",
                None,
                '["legacy-model"]',
                "2026-01-01",
                "2026-01-01",
            ),
        )

    assert cli.main(["migrate"]) == 0

    assert _schema_version(database) == current_head
    with sqlite3.connect(database) as db:
        columns = {
            row[1] for row in db.execute("PRAGMA table_info(providers)").fetchall()
        }
        assert "model_capabilities" in columns
        assert db.execute(
            "SELECT model_capabilities FROM providers WHERE id = 'legacy'"
        ).fetchone() == (None,)


OLD_TABLES = (
    "settings",
    "conversations",
    "turns",
    "correction_proposals",
    "builds",
    "knowledge_generations",
    "generation_pointer",
)


def _table_columns(path: Path, table: str) -> list[str]:
    with sqlite3.connect(path) as db:
        return [row[1] for row in db.execute(f"PRAGMA table_info({table})")]


def _table_rows(
    path: Path, table: str, columns: list[str] | None = None
) -> list[tuple]:
    with sqlite3.connect(path) as db:
        if columns is None:
            return sorted(db.execute(f"SELECT * FROM {table}").fetchall(), key=repr)
        names = ", ".join(columns)
        return sorted(db.execute(f"SELECT {names} FROM {table}").fetchall(), key=repr)


def _previous_release_database(path: Path) -> None:
    command.upgrade(_config(path), "0026")
    with sqlite3.connect(path) as db:
        db.executemany(
            "INSERT INTO tokens (digest, name, role, id, created_at, revoked) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("admin-digest", "Admin", "admin", "admin-1", "2026-01-01", 0),
                ("user-1-digest", "User one", "user", "user-1", "2026-01-02", 0),
                ("user-2-digest", "User two", "user", "user-2", "2026-01-03", 0),
                ("revoked-digest", "Revoked", "user", "user-3", "2026-01-04", 1),
            ],
        )
        db.execute("INSERT INTO settings (key, value) VALUES ('kept', 'value')")
        db.execute(
            "INSERT INTO conversations (id, owner_id, title, agent, provider_id, model, "
            "created_at, updated_at, resumable) VALUES "
            "('conversation', 'user-1', '旧会话', 'pi', 'provider', 'model', "
            "'2026-01-01', '2026-01-01', 1)"
        )
        db.execute(
            "INSERT INTO turns (conversation_id, sequence, question, status, answer, "
            "sql, citations, started_at) VALUES "
            "('conversation', 1, '旧问题', 'completed', '旧回答', '[]', '[]', "
            "'2026-01-01')"
        )
        db.execute(
            "INSERT INTO correction_proposals (id, owner_id, target, patch, original, "
            "diff, reason, status, created_at) VALUES "
            "('proposal', 'user-1', 'field:shop.orders.id', 'new', 'old', 'diff', "
            "'reason', 'approved', '2026-01-01')"
        )
        db.execute(
            "INSERT INTO builds (status, started_at, counts, generation) VALUES "
            "('succeeded', '2026-01-01', '{}', 'kept-generation')"
        )
        db.execute(
            "INSERT INTO knowledge_generations (name, created_at) VALUES "
            "('kept-generation', '2026-01-01')"
        )
        db.execute(
            "INSERT INTO generation_pointer (id, generation) VALUES (1, 'kept-generation')"
        )


def test_master_project_database_upgrades_to_audit_table(database, capsys):
    """The merged master schema (#175, 0029) upgrades without changing data."""
    config = _config(database)
    current_head = _current_alembic_head(config)
    command.upgrade(config, "0029")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO tokens (digest, name, role, id, created_at, revoked) "
            "VALUES ('kept-digest', 'Kept user', 'user', 'kept-id', '2026-01-01', 0)"
        )
        db.execute(
            "INSERT INTO project_members (project_id, token_id, role) "
            "VALUES ('default', 'kept-id', 'member')"
        )
        db.execute(
            "INSERT INTO builds (project_id, status, started_at, counts, generation) "
            "VALUES ('default', 'succeeded', '2026-01-01', '{}', 'kept-generation')"
        )
        db.execute(
            "INSERT INTO knowledge_generations (name, project_id, created_at) "
            "VALUES ('kept-generation', 'default', '2026-01-01')"
        )
        db.execute(
            "UPDATE generation_pointer SET generation = 'kept-generation' "
            "WHERE project_id = 'default'"
        )
    tables = (
        "project_members",
        "projects",
        "builds",
        "knowledge_generations",
        "generation_pointer",
    )
    old_columns = {table: _table_columns(database, table) for table in tables}
    before = {
        table: _table_rows(database, table, old_columns[table]) for table in tables
    }

    assert cli.main(["migrate"]) == 1
    assert cli.main(["migrate-offline", "--db", str(database)]) == 1
    assert "Pre-0055 databases are no longer supported" in capsys.readouterr().err
    assert not _offline_backups(database)
    command.upgrade(_config(database), "0058")
    assert cli.main(["migrate-offline", "--db", str(database)]) == 0

    assert _schema_version(database) == current_head
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT count(*) FROM project_audit").fetchone() == (0,)
        assert (
            db.execute("SELECT project_id, key, value FROM project_settings").fetchall()
            == []
        )
        assert {
            table: _table_rows(database, table, old_columns[table]) for table in before
        } == before
        assert db.execute("SELECT stale_overrides FROM builds").fetchall() == [("[]",)]
        assert (
            db.execute(
                "SELECT actor_name, action, detail FROM project_audit"
            ).fetchall()
            == []
        )
    backups = _offline_backups(database)
    assert len(backups) == 1
    assert _schema_version(backups[0]) == "0058"


def test_project_migration_preserves_existing_data(database, capsys):
    config = _config(database)
    current_head = _current_alembic_head(config)
    _previous_release_database(database)
    before = {table: _table_rows(database, table) for table in OLD_TABLES}
    old_columns = {table: _table_columns(database, table) for table in OLD_TABLES}

    assert cli.main(["migrate"]) == 1
    command.upgrade(config, "0054")
    assert cli.main(["migrate-offline", "--db", str(database)]) == 1
    assert "Pre-0055 databases are no longer supported" in capsys.readouterr().err
    assert not _offline_backups(database)
    command.upgrade(_config(database), "0058")
    assert cli.main(["migrate-offline", "--db", str(database)]) == 0

    assert _schema_version(database) == current_head
    after_tables = {
        table: _table_rows(database, table, old_columns[table]) for table in OLD_TABLES
    }
    after_tables["settings"] = [
        row
        for row in after_tables["settings"]
        if not str(row[0]).startswith("legacy_migration.")
    ]
    assert after_tables == before
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT id, name, type, status FROM projects").fetchall() == [
            ("default", "业务数据", "warehouse", "active")
        ]
        assert db.execute(
            "SELECT project_id, token_id, role FROM project_members ORDER BY token_id"
        ).fetchall() == [
            ("default", "user-1", "member"),
            ("default", "user-2", "member"),
        ]
        assert db.execute("SELECT DISTINCT project_id FROM builds").fetchall() == [
            ("default",)
        ]
        assert db.execute(
            "SELECT DISTINCT project_id FROM knowledge_generations"
        ).fetchall() == [("default",)]
        assert db.execute(
            "SELECT DISTINCT project_id FROM generation_pointer"
        ).fetchall() == [("default",)]
        assert (
            db.execute("SELECT project_id, key FROM project_settings").fetchall() == []
        )

    backups = _offline_backups(database)
    assert len(backups) == 1
    assert _schema_version(backups[0]) == "0058"


def test_project_migration_is_repeatable(database, capsys):
    _previous_release_database(database)
    assert cli.main(["migrate"]) == 1
    command.upgrade(_config(database), "0054")
    assert cli.main(["migrate-offline", "--db", str(database)]) == 1
    assert "Pre-0055 databases are no longer supported" in capsys.readouterr().err
    assert not _offline_backups(database)
    command.upgrade(_config(database), "0058")
    assert cli.main(["migrate-offline", "--db", str(database)]) == 0
    assert cli.main(["migrate"]) == 0

    assert len(_offline_backups(database)) == 1
    assert len(_backups(database)) == 0
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT count(*) FROM projects").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM project_members").fetchone() == (2,)


def test_empty_database_has_a_single_migration_head(database):
    config = _config(database)
    _assert_single_alembic_head(config)
    command.upgrade(config, "head")
    current_head = ScriptDirectory.from_config(config).get_current_head()
    assert current_head is not None
    assert _schema_version(database) == current_head
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT count(*) FROM projects").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM project_members").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM project_deletions").fetchone() == (0,)


def test_migrate_adds_null_effort_for_existing_turns(database):
    config = _config(database)
    current_head = _current_alembic_head(config)
    command.upgrade(config, "0026")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO conversations (id, owner_id, title, agent, provider_id, model, created_at, updated_at, resumable) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "legacy",
                "owner",
                "旧会话",
                "pi",
                "provider",
                "model-a",
                "2026-01-01",
                "2026-01-01",
                1,
            ),
        )
        db.execute(
            "INSERT INTO turns (conversation_id, sequence, question, status, answer, sql, citations, started_at, provider_id, model) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "legacy",
                1,
                "旧问题",
                "completed",
                "旧回答",
                "[]",
                "[]",
                "2026-01-01",
                "provider",
                "model-a",
            ),
        )

    assert cli.main(["migrate"]) == 0

    assert _schema_version(database) == current_head
    with sqlite3.connect(database) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(turns)").fetchall()}
        assert "effort" in columns
        assert db.execute(
            "SELECT effort FROM turns WHERE conversation_id='legacy'"
        ).fetchone() == (None,)


def test_migrate_backfills_agent_credential_project(database):
    config = _config(database)
    current_head = _current_alembic_head(config)
    command.upgrade(config, "0031")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO agent_credentials "
            "(digest, owner_id, conversation_id, turn_id) VALUES (?, ?, ?, ?)",
            ("credential-digest", "owner", "conversation", 1),
        )

    assert cli.main(["migrate"]) == 0

    with sqlite3.connect(database) as db:
        project = db.execute(
            "SELECT project_id FROM agent_credentials WHERE digest = ?",
            ("credential-digest",),
        ).fetchone()
    assert project == ("default",)
    assert _schema_version(database) == current_head


def test_migrated_builds_index_is_unique_per_project_and_status(database):
    assert cli.main(["migrate"]) == 0

    with sqlite3.connect(database) as db:
        index = db.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' "
            "AND name = 'one_running_build_per_project'"
        ).fetchone()
        assert index is not None, "one_running_build_per_project is missing"
        assert "WHERE status = 'running'" in index[0]
        insert = (
            "INSERT INTO builds "
            "(project_id, status, started_at, counts) VALUES (?, 'running', ?, '{}')"
        )
        db.execute(insert, ("default", "2026-01-01T00:00:00+00:00"))
        db.execute(insert, ("other", "2026-01-01T00:00:00+00:00"))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, ("default", "2026-01-01T00:00:01+00:00"))


def test_conversations_gain_the_default_project_when_upgrading(database):
    config = _config(database)
    current_head = _current_alembic_head(config)
    command.upgrade(_config(database), "0032")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO conversations (id, owner_id, title, agent, provider_id, model, created_at, updated_at, resumable) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "old",
                "owner",
                "旧会话",
                "pi",
                "provider",
                "model",
                "2026-01-01",
                "2026-01-01",
                1,
            ),
        )
        before = db.execute(
            "SELECT id, owner_id, title, agent, provider_id, model, resumable "
            "FROM conversations WHERE id='old'"
        ).fetchone()

    command.upgrade(_config(database), "head")

    with sqlite3.connect(database) as db:
        after = db.execute(
            "SELECT id, owner_id, title, agent, provider_id, model, resumable, project_id "
            "FROM conversations WHERE id='old'"
        ).fetchone()
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            current_head,
        )
    assert after == before + ("default",)


def test_migrate_0038_extends_correction_proposals_and_builds(database):
    command.upgrade(_config(database), "0037")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO correction_proposals "
            "(id, project_id, owner_id, target, patch, original, diff, reason, status, created_at) "
            "VALUES "
            "('doc-1', 'default', 'u1', 'document:metrics/sales.md', 'new', 'old', 'diff', 'r', 'pending', '2026-01-01'), "
            "('tbl-1', 'default', 'u1', 'table:shop.orders', 'new', 'old', 'diff', 'r', 'approved', '2026-01-01'), "
            "('oss-1', 'default', 'u1', 'ossie:ossie/model.yaml', 'new', 'old', 'diff', 'r', 'pending', '2026-01-01')"
        )
        db.execute(
            "INSERT INTO builds (project_id, status, started_at, counts) "
            "VALUES ('default', 'succeeded', '2026-01-01', '{}')"
        )

    command.upgrade(_config(database), "0038")

    with sqlite3.connect(database) as db:
        rows = db.execute(
            "SELECT id, source, target_kind, structured_patch, gate_report, reverted_at, revert_commit_sha "
            "FROM correction_proposals ORDER BY id"
        ).fetchall()
        assert rows == [
            ("doc-1", "manual", "document", None, None, None, None),
            ("oss-1", "manual", "ossie", None, None, None, None),
            ("tbl-1", "manual", "override", None, None, None, None),
        ]
        stale = db.execute("SELECT stale_overrides FROM builds").fetchone()
        assert stale == ("[]",)

    command.downgrade(_config(database), "0037")
    with sqlite3.connect(database) as db:
        cp_cols = {
            row[1]
            for row in db.execute("PRAGMA table_info(correction_proposals)").fetchall()
        }
        build_cols = {
            row[1] for row in db.execute("PRAGMA table_info(builds)").fetchall()
        }
        assert not (
            {
                "source",
                "target_kind",
                "structured_patch",
                "gate_report",
                "reverted_at",
                "revert_commit_sha",
            }
            & cp_cols
        )
        assert "stale_overrides" not in build_cols


def test_migrate_0043_pull_instances_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import json

    db_path = tmp_path / "migrate_0043.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(db_path))
    monkeypatch.delenv("DATAAGENT_ENCRYPTION_KEY", raising=False)

    cfg = _config(db_path)
    _assert_single_alembic_head(cfg)
    command.upgrade(cfg, "0042")

    legacy_cipher_default = "fernet-ciphertext-default-do-not-decrypt"
    legacy_cipher_wh = "fernet-ciphertext-wh-do-not-decrypt"
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO projects (id, name, type, status, created_at) "
            "VALUES ('wh2', 'Warehouse 2', 'warehouse', 'active', '2026-01-01')"
        )
        # Default project: both ossie (enabled) and dtb (disabled); should pick ossie
        db.execute(
            "INSERT INTO plugin_config (project_id, category, plugin_id, enabled, parameters) "
            "VALUES ('default', 'puller', 'dtb', 0, ?)",
            (json.dumps({"url": "https://old.example", "interval_seconds": 0}),),
        )
        db.execute(
            "INSERT INTO plugin_config (project_id, category, plugin_id, enabled, parameters) "
            "VALUES ('default', 'puller', 'ossie', 1, ?)",
            (
                json.dumps(
                    {
                        "url": "https://ossie.example",
                        "interval_seconds": 3600,
                        "layer": "dimensions",
                        "model_name": "m1",
                    }
                ),
            ),
        )
        db.execute(
            "INSERT INTO settings (key, value) VALUES ('puller.ossie.token', ?)",
            (legacy_cipher_default,),
        )
        # Second warehouse project: dtb enabled without interval -> manual only
        db.execute(
            "INSERT INTO plugin_config (project_id, category, plugin_id, enabled, parameters) "
            "VALUES ('wh2', 'puller', 'dtb', 1, ?)",
            (json.dumps({"url": "https://wh2.example", "interval_seconds": 0}),),
        )
        db.execute(
            "INSERT INTO project_settings (project_id, key, value) "
            "VALUES ('wh2', 'puller.dtb.token', ?)",
            (legacy_cipher_wh,),
        )

    # Run upgrade to 0043 WITHOUT DATAAGENT_ENCRYPTION_KEY set
    command.upgrade(cfg, "0043")

    with sqlite3.connect(db_path) as db:
        rows = db.execute(
            "SELECT project_id, id, plugin_id, enabled, parameters, encrypted_secrets, "
            "schedule_cron, timezone, drop_threshold "
            "FROM project_pull_instances ORDER BY project_id, id"
        ).fetchall()
    assert len(rows) == 2

    def_row, wh_row = rows
    assert def_row[0:4] == ("default", "dtb", "dtb", 1)
    assert json.loads(def_row[4]) == {
        "url": "https://ossie.example",
        "layer": "dimensions",
        "model_name": "m1",
    }
    assert json.loads(def_row[5]) == {"token": legacy_cipher_default}
    assert def_row[6:9] == ("0 2 * * *", "Asia/Shanghai", 0.5)

    assert wh_row[0:4] == ("wh2", "dtb", "dtb", 1)
    assert json.loads(wh_row[4]) == {"url": "https://wh2.example"}
    assert json.loads(wh_row[5]) == {"token": legacy_cipher_wh}
    assert wh_row[6:9] == (None, "Asia/Shanghai", 0.5)

    # Downgrade to 0042 and re-upgrade to 0043 succeeds cleanly
    command.downgrade(cfg, "0042")
    with sqlite3.connect(db_path) as db:
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "project_pull_instances" not in tables
        pull_cols = {
            row[1] for row in db.execute("PRAGMA table_info(pull_records)").fetchall()
        }
        build_cols = {
            row[1] for row in db.execute("PRAGMA table_info(builds)").fetchall()
        }
        assert not (
            {"instance_id", "plugin_id", "trigger_type", "skipped_reason", "warnings"}
            & pull_cols
        )
        assert not ({"entity_hashes", "fallback_reason"} & build_cols)

    command.upgrade(cfg, "0043")


def test_migrate_0044_unified_evolution_and_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = tmp_path / "migrate_0044.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(db_path))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())

    cfg = _config(db_path)
    _assert_single_alembic_head(cfg)
    command.upgrade(cfg, "0043")

    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO knowledge_generations (name, project_id, created_at, is_candidate) "
            "VALUES ('default_active', 'default', '2026-01-01', 0), "
            "('default_cand_1', 'default', '2026-01-02', 1)"
        )
        db.execute(
            "INSERT INTO interaction_trajectories "
            "(project_id, source_type, session_key, question, answer, last_activity_at, recorded_at, updated_at) "
            "VALUES ('default', 'online', 'sess-1', 'q', 'a', '2026-01-01', '2026-01-01', '2026-01-01')"
        )
        db.execute(
            "INSERT INTO project_settings (project_id, key, value) "
            "VALUES ('default', 'evolution_require_review', 'false'), "
            "('default', 'correction_require_review', 'true')"
        )

    command.upgrade(cfg, "0044")

    with sqlite3.connect(db_path) as db:
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "interaction_trajectories" not in tables
        assert "project_evolution_configs" in tables
        evo_cols = {
            row[1]
            for row in db.execute(
                "PRAGMA table_info(project_evolution_configs)"
            ).fetchall()
        }
        assert {
            "project_id",
            "enabled",
            "trace_source_plugin",
            "trace_source_parameters",
            "trace_source_encrypted_secrets",
            "schedule_cron",
            "timezone",
            "last_trace_timestamp",
        } <= evo_cols

        kg_cols = {
            row[1]
            for row in db.execute("PRAGMA table_info(knowledge_generations)").fetchall()
        }
        assert "is_candidate" not in kg_cols
        gens = db.execute("SELECT name FROM knowledge_generations").fetchall()
        assert gens == [("default_active",)]

        settings = db.execute(
            "SELECT key, value FROM project_settings WHERE project_id = 'default'"
        ).fetchall()
        assert settings == [("correction_require_review", "true")]

    # Downgrade to 0043 and re-upgrade to 0044 cleanly
    command.downgrade(cfg, "0043")
    with sqlite3.connect(db_path) as db:
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "interaction_trajectories" in tables
        assert "project_evolution_configs" not in tables
        kg_cols = {
            row[1]
            for row in db.execute("PRAGMA table_info(knowledge_generations)").fetchall()
        }
        assert "is_candidate" in kg_cols

    command.upgrade(cfg, "0044")
    assert _schema_version(db_path) == "0044"


def test_migrate_0045_preserves_existing_records_and_exposes_catalog(database, capsys):
    import io
    import zipfile

    from fastapi.testclient import TestClient
    from semantica_dataagent.app import app
    from semantica_dataagent.db import (
        GenerationPointer,
        KnowledgeGeneration,
        ProjectMember,
        digest,
        sessions,
    )

    config = _config(database)
    current_head = _current_alembic_head(config)
    token = "synthetic-migration-token"
    command.upgrade(config, "0044")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO tokens (digest, name, role, id, created_at) VALUES (?, ?, ?, ?, ?)",
            (digest(token), "kept", "admin", "kept-id", "2026-01-01"),
        )
        db.execute("INSERT INTO settings (key, value) VALUES (?, ?)", ("kept", "value"))
        db.execute(
            "INSERT INTO conversations "
            "(id, owner_id, project_id, title, agent, provider_id, model, created_at, updated_at, resumable) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "kept-conversation",
                "kept-id",
                "default",
                "question",
                "pi",
                "local",
                "test",
                "2026-01-01",
                "2026-01-01",
                1,
            ),
        )
        db.execute(
            "INSERT INTO builds "
            "(project_id, status, started_at, counts, parse_failures, stale_overrides) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("default", "succeeded", "2026-01-01T00:00:00Z", "{}", "[]", "[]"),
        )
        db.execute(
            "INSERT INTO correction_proposals "
            "(id, owner_id, target, patch, original, diff, reason, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "kept-proposal",
                "kept-id",
                "document:sample",
                "new",
                "old",
                "diff",
                "reason",
                "pending",
                "2026-01-01T00:00:00Z",
            ),
        )
    with sessions().begin() as db:
        db.add_all(
            [
                KnowledgeGeneration(name="kept-generation"),
                GenerationPointer(id=42, generation="kept-generation"),
                ProjectMember(project_id="default", token_id="kept-id", role="admin"),
            ]
        )
    tables = (
        "settings",
        "projects",
        "project_members",
        "conversations",
        "correction_proposals",
        "builds",
        "knowledge_generations",
        "generation_pointer",
    )
    old_columns = {table: _table_columns(database, table) for table in tables}
    before = {
        table: _table_rows(database, table, old_columns[table]) for table in tables
    }
    assert cli.main(["migrate"]) == 1
    assert cli.main(["migrate-offline", "--db", str(database)]) == 1
    assert "Pre-0055 databases are no longer supported" in capsys.readouterr().err
    assert not _offline_backups(database)
    command.upgrade(_config(database), "0058")
    assert cli.main(["migrate-offline", "--db", str(database)]) == 0
    assert _schema_version(database) == current_head
    assert _schema_version(_offline_backups(database)[0]) == "0058"
    after_rows = {
        table: _table_rows(database, table, old_columns[table]) for table in tables
    }
    after_rows["settings"] = [
        row
        for row in after_rows["settings"]
        if not str(row[0]).startswith("legacy_migration.")
    ]
    assert after_rows == before
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr(
            "sample/SKILL.md", "---\nname: sample\ndescription: Sample\n---\nBody\n"
        )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}
    assert (
        client.post(
            "/api/v1/skills", headers=headers, content=package.getvalue()
        ).status_code
        == 201
    )
    assert any(
        item["name"] == "sample"
        for item in client.get("/api/v1/skills", headers=headers).json()
    )


def test_migrate_0046_preserves_catalog_and_creates_empty_personal_secrets(database):
    config = _config(database)
    current_head = _current_alembic_head(config)
    command.upgrade(config, "0045")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO catalog_skills (name, description, metadata_json, archive, enabled) VALUES (?, ?, ?, ?, ?)",
            ("kept", "description", "{}", b"archive", 0),
        )
        before = db.execute(
            "SELECT name, description, metadata_json, archive, enabled FROM catalog_skills"
        ).fetchall()
    assert cli.main(["migrate"]) == 0
    assert _schema_version(database) == current_head
    assert _schema_version(_backups(database)[0]) == "0045"
    with sqlite3.connect(database) as db:
        assert (
            db.execute(
                "SELECT name, description, metadata_json, archive, enabled FROM catalog_skills"
            ).fetchall()
            == before
        )
        assert db.execute("SELECT count(*) FROM skill_secrets").fetchone() == (0,)


def test_migrate_0047_preserves_catalog_and_existing_secret(database):
    config = _config(database)
    current_head = _current_alembic_head(config)
    command.upgrade(config, "0046")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO catalog_skills VALUES (?, ?, ?, ?, ?)",
            ("kept", "description", "{}", b"archive", 0),
        )
        db.execute(
            "INSERT INTO skill_secrets VALUES (?, ?, ?, ?, ?)",
            ("owner", "default", "kept", "KEY", "synthetic-ciphertext"),
        )
    assert cli.main(["migrate"]) == 0
    assert _schema_version(database) == current_head
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT ciphertext FROM skill_secrets").fetchone() == (
            "synthetic-ciphertext",
        )
        generation = db.execute("SELECT generation FROM catalog_skills").fetchone()[0]
        assert len(generation) == 32


def test_migrate_0048_adds_null_skill_name_for_existing_turns(database):
    config = _config(database)
    current_head = _current_alembic_head(config)
    command.upgrade(config, "0047")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO conversations (id, owner_id, title, agent, provider_id, model, created_at, updated_at, resumable) "
            "VALUES ('legacy-conv', 'owner', '旧会话', 'pi', 'provider', 'model-a', '2026-01-01', '2026-01-01', 1)"
        )
        db.execute(
            "INSERT INTO turns (conversation_id, sequence, question, status, answer, sql, citations, started_at, provider_id, model) "
            "VALUES ('legacy-conv', 1, '旧问题', 'completed', '旧回答', '[]', '[]', '2026-01-01', 'provider', 'model-a')"
        )
    assert cli.main(["migrate"]) == 0
    assert _schema_version(database) == current_head
    with sqlite3.connect(database) as db:
        cols = {row[1] for row in db.execute("PRAGMA table_info(turns)").fetchall()}
        assert "skill_name" in cols
        assert db.execute(
            "SELECT skill_name FROM turns WHERE conversation_id='legacy-conv'"
        ).fetchone() == (None,)


def test_migrate_0049_switches_dtb_to_ai_gateway(database):
    import json

    config = _config(database)
    current_head = _current_alembic_head(config)
    command.upgrade(config, "0048")
    with sqlite3.connect(database) as db:
        db.executemany(
            "INSERT OR REPLACE INTO plugin_config (project_id, category, plugin_id, enabled, parameters) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (
                    "default",
                    "executor",
                    "dtb",
                    1,
                    '{"base_url": "https://dtb.pkfare.io", "row_limit": 1000}',
                ),
                (
                    "default",
                    "puller",
                    "dtb",
                    1,
                    '{"url": "https://dtb.pkfare.io", "interval_seconds": 0, "layer": "dimensions"}',
                ),
                ("default", "parser", "dtb", 1, "{}"),
            ],
        )
        db.execute(
            "INSERT INTO project_pull_instances "
            "(project_id, id, plugin_id, display_name, enabled, parameters, "
            "encrypted_secrets, timezone, drop_threshold, created_at, updated_at) "
            "VALUES ('default', 'dtb', 'dtb', 'DTB', 1, "
            '\'{"url": "https://dtb.pkfare.io", "interval_seconds": 60, "layer": "dimensions"}\', '
            "'{\"token\": \"enc-tok\"}', 'Asia/Shanghai', 0.5, '2026-01-01', '2026-01-01')"
        )

    assert cli.main(["migrate"]) == 0
    assert _schema_version(database) == current_head

    with sqlite3.connect(database) as db:
        configs = {
            (row[0], row[1]): (row[2], json.loads(row[3]))
            for row in db.execute(
                "SELECT category, plugin_id, enabled, parameters FROM plugin_config "
                "WHERE project_id = 'default'"
            ).fetchall()
        }
        assert ("executor", "dtb") not in configs
        assert ("puller", "dtb") not in configs
        assert configs[("parser", "dtb")] == (1, {})
        assert configs[("executor", "dtb_ai_gateway")] == (
            1,
            {
                "base_url": "https://ai-gov.pkfare.io/api/v1/gateway/call/ai-dtb",
                "row_limit": 1000,
            },
        )
        assert configs[("puller", "dtb_ai_gateway")] == (
            1,
            {
                "url": "https://ai-gov.pkfare.io/api/v1/gateway/call/ai-dtb",
                "layer": "dimensions",
            },
        )
        inst = db.execute(
            "SELECT plugin_id, display_name, parameters, encrypted_secrets "
            "FROM project_pull_instances WHERE project_id = 'default' AND id = 'dtb'"
        ).fetchone()
        assert inst[0] == "dtb_ai_gateway"
        assert inst[1] == "DTB (AI Gov 网关)"
        assert json.loads(inst[2]) == {
            "url": "https://ai-gov.pkfare.io/api/v1/gateway/call/ai-dtb",
            "layer": "dimensions",
        }
        assert json.loads(inst[3]) == {"token": "enc-tok"}

    command.downgrade(config, "0048")
    with sqlite3.connect(database) as db:
        configs = {
            (row[0], row[1]): json.loads(row[2])
            for row in db.execute(
                "SELECT category, plugin_id, parameters FROM plugin_config "
                "WHERE project_id = 'default'"
            ).fetchall()
        }
        assert ("executor", "dtb") in configs
        assert configs[("executor", "dtb")]["base_url"] == "https://dtb.pkfare.io"
        assert ("puller", "dtb") in configs
        assert configs[("puller", "dtb")]["url"] == "https://dtb.pkfare.io"
        inst = db.execute(
            "SELECT plugin_id, display_name, parameters FROM project_pull_instances "
            "WHERE project_id = 'default' AND id = 'dtb'"
        ).fetchone()
        assert inst[0] == "dtb"
        assert inst[1] == "DTB"
        assert json.loads(inst[2])["url"] == "https://dtb.pkfare.io"


def test_migrate_0050_agent_profiles_catalog_and_downgrade(database):
    import json

    cfg = _config(database)
    _assert_single_alembic_head(cfg)
    command.upgrade(cfg, "0049")

    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO providers "
            "(id, name, type, base_url, api_key, models, model_capabilities, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "prov-1",
                "Gateway 1",
                "anthropic-messages",
                "https://gw1.example",
                "enc-key-1",
                json.dumps(["m-claude-1", "m-claude-2"]),
                None,
                "2026-01-01",
                "2026-01-01",
            ),
        )
        db.execute(
            "INSERT INTO providers "
            "(id, name, type, base_url, api_key, models, model_capabilities, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "prov-2",
                "Gateway 2",
                "openai-responses",
                "https://gw2.example",
                None,
                json.dumps(["m-codex-1"]),
                None,
                "2026-01-01",
                "2026-01-01",
            ),
        )
        db.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            [
                ("assistant_agent", "claude"),
                ("assistant_provider_id", "prov-1"),
                ("assistant_model", "m-claude-1"),
                (
                    "assistant_agent_profiles",
                    json.dumps(
                        {
                            "claude": {
                                "providers": ["prov-1"],
                                "default_provider": "prov-1",
                                "default_model": "m-claude-2",
                            },
                            "codex": {
                                "providers": ["prov-2"],
                                "default_provider": "prov-2",
                                "default_model": "m-codex-1",
                            },
                        }
                    ),
                ),
            ],
        )
        db.execute(
            "INSERT INTO conversations "
            "(id, owner_id, project_id, title, agent, provider_id, model, created_at, updated_at, resumable) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "conv-claude",
                "u1",
                "default",
                "历史 Claude 对话",
                "claude",
                "prov-1",
                "m-claude-1",
                "2026-01-01",
                "2026-01-01",
                1,
            ),
        )
        db.execute(
            "INSERT INTO conversations "
            "(id, owner_id, project_id, title, agent, provider_id, model, created_at, updated_at, resumable) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "conv-custom",
                "u1",
                "default",
                "其他运行器对话",
                "custom-old",
                "prov-1",
                "m-claude-1",
                "2026-01-01",
                "2026-01-01",
                1,
            ),
        )

    assert cli.main(["migrate"]) == 0
    current_head = ScriptDirectory.from_config(cfg).get_current_head()
    assert current_head is not None
    assert _schema_version(database) == current_head

    with sqlite3.connect(database) as db:
        prov_cols = {
            row[1] for row in db.execute("PRAGMA table_info(providers)").fetchall()
        }
        assert {
            "catalog_models",
            "catalog_fetched_at",
            "catalog_status",
            "catalog_error",
        } <= prov_cols

        runners = {
            row[0]: row[1:]
            for row in db.execute(
                "SELECT id, display_name, npm_package, package_version, executable, adapter_id, builtin "
                "FROM agent_runners"
            ).fetchall()
        }
        assert runners == {
            "pi": (
                "pi",
                "@earendil-works/pi-coding-agent",
                "1.2.0",
                "pi",
                "pi",
                1,
            ),
            "claude": (
                "Claude",
                "@anthropic-ai/claude-code",
                "2.1.318",
                "claude",
                "claude",
                1,
            ),
            "codex": (
                "Codex",
                "@openai/codex",
                "0.166.0",
                "codex",
                "codex",
                1,
            ),
        }

        profiles = {
            row[0]: {
                "name": row[1],
                "runner_id": row[2],
                "enabled": row[3],
                "is_system_default": row[4],
                "default_provider_id": row[5],
                "default_model": row[6],
                "provider_models": json.loads(row[7]),
                "pending_verification_models": json.loads(row[8]),
                "version": row[9],
            }
            for row in db.execute(
                "SELECT id, name, runner_id, enabled, is_system_default, "
                "default_provider_id, default_model, provider_models, "
                "pending_verification_models, version FROM agent_profiles"
            ).fetchall()
        }
        assert set(profiles) == {"pi", "claude", "codex"}
        assert profiles["claude"]["is_system_default"] == 1
        assert profiles["claude"]["default_provider_id"] == "prov-1"
        assert profiles["claude"]["default_model"] == "m-claude-2"
        assert profiles["claude"]["provider_models"] == {
            "prov-1": ["m-claude-1", "m-claude-2"]
        }
        assert profiles["claude"]["pending_verification_models"] == {
            "prov-1": ["m-claude-1", "m-claude-2"]
        }
        assert profiles["codex"]["is_system_default"] == 0
        assert profiles["codex"]["provider_models"] == {"prov-2": ["m-codex-1"]}
        assert profiles["pi"]["is_system_default"] == 0
        assert profiles["pi"]["provider_models"] == {
            "prov-1": ["m-claude-1", "m-claude-2"],
            "prov-2": ["m-codex-1"],
        }

        conv_rows = dict(
            db.execute("SELECT id, agent_profile_id FROM conversations").fetchall()
        )
        assert conv_rows == {"conv-claude": "claude", "conv-custom": None}

        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "user_agent_defaults" in tables

    command.downgrade(cfg, "0049")
    assert _schema_version(database) == "0049"
    with sqlite3.connect(database) as db:
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert not ({"agent_profiles", "user_agent_defaults", "agent_runners"} & tables)
        prov_cols = {
            row[1] for row in db.execute("PRAGMA table_info(providers)").fetchall()
        }
        assert not (
            {
                "catalog_models",
                "catalog_fetched_at",
                "catalog_status",
                "catalog_error",
            }
            & prov_cols
        )
        conv_cols = {
            row[1] for row in db.execute("PRAGMA table_info(conversations)").fetchall()
        }
        assert "agent_profile_id" not in conv_cols


def test_migrate_0053_turn_attachments_and_conversation_shares(database):
    cfg = _config(database)
    _assert_single_alembic_head(cfg)
    command.upgrade(cfg, "0052")

    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO conversations "
            "(id, owner_id, project_id, title, agent, provider_id, model, created_at, updated_at, resumable) "
            "VALUES ('conv-53', 'owner-1', 'default', '附件与分享测试', 'pi', 'prov-1', 'model-1', "
            "'2026-01-01', '2026-01-01', 1)"
        )
        db.execute(
            "INSERT INTO turns "
            "(conversation_id, sequence, question, status, answer, sql, citations, started_at) "
            "VALUES ('conv-53', 1, '问题', 'completed', '回答', '[]', '[]', '2026-01-01')"
        )
        before_turns = db.execute(
            "SELECT id, conversation_id, sequence, question, status, answer, sql, citations, started_at "
            "FROM turns WHERE conversation_id = 'conv-53'"
        ).fetchall()

    command.upgrade(cfg, "0053")
    assert _schema_version(database) == "0053"

    with sqlite3.connect(database) as db:
        turn_cols = {
            row[1] for row in db.execute("PRAGMA table_info(turns)").fetchall()
        }
        assert "attachments" in turn_cols
        assert db.execute(
            "SELECT attachments FROM turns WHERE conversation_id = 'conv-53'"
        ).fetchone() == ("[]",)

        share_cols = {
            row[1]
            for row in db.execute("PRAGMA table_info(conversation_shares)").fetchall()
        }
        assert share_cols == {"id", "conversation_id", "owner_id", "created_at"}
        idx = db.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' "
            "AND name = 'ix_conversation_shares_conversation_id'"
        ).fetchone()
        assert idx is not None

        db.execute(
            "INSERT INTO conversation_shares (id, conversation_id, owner_id, created_at) "
            "VALUES ('share-1', 'conv-53', 'owner-1', '2026-01-01T00:00:00')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO conversation_shares (id, conversation_id, owner_id, created_at) "
                "VALUES ('share-2', 'conv-53', 'owner-1', '2026-01-01T00:00:01')"
            )

    command.downgrade(cfg, "0052")
    assert _schema_version(database) == "0052"

    with sqlite3.connect(database) as db:
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "conversation_shares" not in tables
        turn_cols = {
            row[1] for row in db.execute("PRAGMA table_info(turns)").fetchall()
        }
        assert "attachments" not in turn_cols
        after_turns = db.execute(
            "SELECT id, conversation_id, sequence, question, status, answer, sql, citations, started_at "
            "FROM turns WHERE conversation_id = 'conv-53'"
        ).fetchall()
        assert after_turns == before_turns

    command.upgrade(cfg, "0053")
    assert _schema_version(database) == "0053"


def test_discovery_plan_migration_round_trip(database):
    config = _config(database)
    _assert_single_alembic_head(config)
    revision = ScriptDirectory.from_config(config).get_revision("0073")
    assert revision is not None and isinstance(revision.down_revision, str)
    previous = revision.down_revision
    command.upgrade(config, previous)
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO settings (key, value) VALUES ('plan-test', 'kept')")
    for migrate, target, expected_columns in (
        (command.upgrade, revision.revision, True),
        (command.downgrade, previous, False),
        (command.upgrade, "head", True),
    ):
        migrate(config, target)
        with sqlite3.connect(database) as db:
            plans = db.execute("PRAGMA table_info(discovery_plans)").fetchall()
            decisions = db.execute(
                "PRAGMA table_info(discovery_plan_decisions)"
            ).fetchall()
            proposals = db.execute("PRAGMA table_info(correction_proposals)").fetchall()
            assert bool(plans) == bool(decisions) == expected_columns
            assert ("plan_id" in {row[1] for row in proposals}) == expected_columns
            assert db.execute(
                "SELECT value FROM settings WHERE key='plan-test'"
            ).fetchone() == ("kept",)


def test_coverage_migration_round_trip(database):
    config = _config(database)
    _assert_single_alembic_head(config)
    command.upgrade(config, "0073")
    with sqlite3.connect(database) as db:
        db.execute(
            "INSERT INTO settings (key, value) VALUES ('coverage-fixture', 'kept')"
        )
        db.execute(
            "INSERT INTO discovery_plans VALUES ('plan', 'default', 'event', 'gen', 'doc')"
        )
    for migrate, revision, exists in (
        (command.upgrade, "0074", True),
        (command.downgrade, "0073", False),
        (command.upgrade, "head", True),
    ):
        migrate(config, revision)
        with sqlite3.connect(database) as db:
            assert (
                bool(db.execute("PRAGMA table_info(coverage_scans)").fetchall())
                == exists
            )
            assert (
                bool(db.execute("PRAGMA table_info(coverage_statements)").fetchall())
                == exists
            )
            assert db.execute("SELECT id FROM discovery_plans").fetchall() == [
                ("plan",)
            ]
            assert db.execute(
                "SELECT value FROM settings WHERE key = 'coverage-fixture'"
            ).fetchone() == ("kept",)


def test_correction_digest_migration_round_trip(database):
    config = _config(database)
    command.upgrade(config, "0074")
    with sqlite3.connect(database) as db:
        db.execute(
            """INSERT INTO correction_proposals
               (id, owner_id, target, patch, original, diff, reason, status, created_at)
               VALUES ('old', 'owner', 'concept:old', 'patch', '', '', 'reason',
                       'pending', '2026-01-01')"""
        )
    command.upgrade(config, "0075")
    with sqlite3.connect(database) as db:
        assert db.execute(
            "SELECT status, expected_digest FROM correction_proposals WHERE id='old'"
        ).fetchone() == ("pending", None)
        db.execute(
            "UPDATE correction_proposals SET expected_digest='{}' WHERE id='old'"
        )
    command.downgrade(config, "0074")
    with sqlite3.connect(database) as db:
        assert "expected_digest" not in {
            row[1] for row in db.execute("PRAGMA table_info(correction_proposals)")
        }
        assert db.execute("SELECT status FROM correction_proposals").fetchone() == (
            "pending",
        )
    command.upgrade(config, "head")
    with sqlite3.connect(database) as db:
        assert db.execute(
            "SELECT expected_digest FROM correction_proposals"
        ).fetchone() == (None,)


def test_generated_origin_migration_round_trip(database):
    config = _config(database)
    _assert_single_alembic_head(config)
    command.upgrade(config, "0074")
    with sqlite3.connect(database) as db:
        db.execute(
            """INSERT INTO builds (id, status, started_at, counts, source_manifest)
               VALUES (643, 'succeeded', '2026-01-01', '{}', '{"manual.md": {}}')"""
        )

    for migrate, revision, new_column in (
        (command.upgrade, "0077", True),
        (command.downgrade, "0074", False),
        (command.upgrade, "head", True),
    ):
        migrate(config, revision)
        with sqlite3.connect(database) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(builds)")}
            assert ("generated_origin_manifest" in columns) is new_column
            assert db.execute(
                "SELECT status, source_manifest FROM builds WHERE id = 643"
            ).fetchone() == ("succeeded", '{"manual.md": {}}')
            if new_column:
                assert db.execute(
                    "SELECT generated_origin_manifest FROM builds WHERE id = 643"
                ).fetchone() == (None,)
