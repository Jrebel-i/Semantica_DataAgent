"""Guard the removal of the legacy login credential mirror (#560)."""

import ast
import io
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from semantica_dataagent import cli
from semantica_dataagent.app import app
from semantica_dataagent.db import User, digest, sessions
from test_cli_migrate import _config


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "users.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(path))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    return path


def _assert_tokens_absent(db):
    assert (
        db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'tokens'"
        ).fetchone()
        is None
    ), "the legacy tokens table still exists"


def _assert_one_head(config):
    config.stdout = io.StringIO()
    command.heads(config)
    assert config.stdout.getvalue().splitlines() == ["0059 (head)"]


def test_empty_init_removes_tokens_and_has_one_head(database):
    admin = cli.initialize()
    with closing(sqlite3.connect(database)) as db:
        _assert_tokens_absent(db)
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("0059",)
        ]
        assert db.execute(
            "SELECT credential_digest, role, status FROM users"
        ).fetchall() == [(digest(admin), "admin", "active")]
    _assert_one_head(_config(database))


@pytest.mark.parametrize(
    ("revision", "subcommand"), [("0016", "migrate"), ("0023", "serve")]
)
def test_cli_upgrades_legacy_database_with_empty_tokens(
    database, monkeypatch, revision, subcommand
):
    command.upgrade(_config(database), revision)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT COUNT(*) FROM tokens").fetchone() == (0,)

    served = []
    monkeypatch.setattr(cli, "_serve", lambda: served.append(True))
    assert cli.main([subcommand]) == 0
    assert served == ([True] if subcommand == "serve" else [])
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("0059",)
        ]
        _assert_tokens_absent(db)


def test_existing_0058_upgrade_preserves_users_and_grants_and_downgrade_rebuilds_tokens(
    database,
):
    config = _config(database)
    command.upgrade(config, "0058")
    with sessions().begin() as db:
        db.add_all(
            [
                User(
                    id="admin",
                    name="Admin",
                    role="admin",
                    credential_digest=digest("admin-secret"),
                ),
                User(
                    id="member",
                    name="Member",
                    status="disabled",
                    credential_digest=digest("member-secret"),
                ),
            ]
        )
    tables = {
        "users": "id",
        "platform_role_bindings": "user_id, role_id",
        "project_role_bindings": "project_id, user_id, role_id",
        "project_members": "project_id, token_id",
    }

    def snapshot(db):
        return {
            table: db.execute(f"SELECT * FROM {table} ORDER BY {keys}").fetchall()
            for table, keys in tables.items()
        }

    with closing(sqlite3.connect(database)) as db:
        with db:
            db.execute(
                "UPDATE users SET last_used_at = '2026-01-02' WHERE id = 'admin'"
            )
            db.execute(
                "INSERT INTO project_role_bindings (project_id, user_id, role_id, created_at) "
                "VALUES ('default', 'member', 'project_manager', '2026-01-01')"
            )
            db.execute(
                "INSERT INTO project_members VALUES ('default', 'member', 'admin')"
            )
        before = snapshot(db)
        assert len(before["users"]) == 2
        for table in (
            "platform_role_bindings",
            "project_role_bindings",
            "project_members",
        ):
            assert before[table], table
        original_schema = db.execute("PRAGMA table_info(tokens)").fetchall()
        assert original_schema

    command.upgrade(config, "head")
    with closing(sqlite3.connect(database)) as db:
        _assert_tokens_absent(db)
        assert snapshot(db) == before

    command.downgrade(config, "0058")
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA table_info(tokens)").fetchall() == original_schema
        assert (
            "CONSTRAINT uq_tokens_id UNIQUE (id)"
            in db.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'tokens'"
            ).fetchone()[0]
        )
        assert (
            db.execute(
                "SELECT id, digest, name, role, created_at, last_used_at, revoked "
                "FROM tokens ORDER BY id"
            ).fetchall()
            == db.execute(
                "SELECT id, credential_digest, name, role, created_at, last_used_at, "
                "status != 'active' FROM users ORDER BY id"
            ).fetchall()
        )
    _assert_one_head(config)


# Historical migrations intentionally keep their references to the legacy table.
_BACKEND = Path(__file__).resolve().parents[1]
_SOURCE_MODULES = _BACKEND / "src" / "semantica_dataagent"


def test_source_does_not_reference_removed_orm_model():
    source = _SOURCE_MODULES
    offenders = []
    for path in sorted(source.rglob("*.py")):
        if path.relative_to(source).parts[0] == "migrations":
            continue
        nodes = list(ast.walk(ast.parse(path.read_text(encoding="utf-8"))))
        db_names = {"db", "semantica_dataagent.db"}
        for node in nodes:
            if isinstance(node, ast.ImportFrom):
                if node.module in {"db", "semantica_dataagent.db"} and any(
                    alias.name == "Token" for alias in node.names
                ):
                    offenders.append((path.relative_to(source), node.lineno))
                if node.module in {None, "semantica_dataagent"}:
                    db_names.update(
                        alias.asname or alias.name
                        for alias in node.names
                        if alias.name == "db"
                    )
            elif isinstance(node, ast.Import):
                db_names.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "semantica_dataagent.db"
                )
        offenders.extend(
            (path.relative_to(source), node.lineno)
            for node in nodes
            if isinstance(node, ast.Attribute)
            and node.attr == "Token"
            and ast.unparse(node.value) in db_names
        )
    assert not offenders, f"references to the removed db.Token model: {offenders}"


def test_source_does_not_query_removed_tokens_table():
    table_reference = re.compile(
        r"\b(?:FROM|INTO|UPDATE|TABLE|JOIN)\s+"
        r'(?:["`\[]?\w+["`\]]?\s*\.\s*)?["`\[]?tokens\b',
        re.IGNORECASE,
    )
    # These two exact lines let the pre-0055 gate distinguish empty tables
    # from databases with credentials that still require offline migration.
    allowed_lines = {
        (
            "src/semantica_dataagent/legacy_migration.py",
            'if _table_exists(conn, "users") or not _table_exists(conn, "tokens"):',
        ),
        (
            "src/semantica_dataagent/legacy_migration.py",
            'return conn.execute("SELECT COUNT(*) FROM tokens").fetchone()[0] > 0',
        ),
        # This query reads the pre-upgrade backup, where tokens still exists.
        (
            "tests/e2e/checks/issue_98.py",
            '"SELECT name FROM tokens WHERE id = ?", (kept["id"],)',
        ),
    }
    offenders = []
    e2e_checks = _BACKEND / "tests" / "e2e" / "checks"
    for path in sorted([*_SOURCE_MODULES.glob("*.py"), *e2e_checks.glob("*.py")]):
        filename = path.relative_to(_BACKEND).as_posix()
        source = path.read_text(encoding="utf-8")
        lines = source.splitlines()
        for node in ast.walk(ast.parse(source)):
            is_sql = (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and table_reference.search(node.value)
            )
            is_schema_probe = (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_table_exists"
                and len(node.args) == 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == "tokens"
            )
            if is_sql or is_schema_probe:
                line = lines[node.lineno - 1].strip()
                location = (filename, line)
                if location in allowed_lines:
                    allowed_lines.remove(location)
                else:
                    offenders.append(f"{filename}:{node.lineno}: {line}")
    assert not offenders, f"references to the removed tokens table: {offenders}"


def test_user_lifecycle_and_token_aliases_on_database_without_tokens(database):
    admin = cli.initialize()
    with closing(sqlite3.connect(database)) as db:
        _assert_tokens_absent(db)

    def headers(token):
        return {"Authorization": f"Bearer {token}"}

    admin_headers = headers(admin)
    with TestClient(app) as client:

        def login(token):
            return client.get("/api/v1/me", headers=headers(token))

        def post(path, body=None):
            return client.post(path, headers=admin_headers, json=body)

        def listed_token(user_id):
            response = client.get("/api/v1/tokens", headers=admin_headers)
            assert response.status_code == 200, response.text
            return next(row for row in response.json() if row["id"] == user_id)

        user = post("/api/v1/admin/users", {"name": "Member", "role": "user"})
        assert user.status_code == 201, user.text
        user = user.json()
        path = f"/api/v1/admin/users/{user['id']}"
        assert login(user["token"]).json()["user_id"] == user["id"]
        with sessions()() as db:
            assert db.get(User, user["id"]).last_used_at is not None

        reset = post(f"{path}/reset-token", {"expected_credential_version": 1})
        assert reset.status_code == 200, reset.text
        assert login(user["token"]).status_code == 401
        assert login(reset.json()["token"]).status_code == 200

        disabled = post(f"{path}/disable")
        assert disabled.status_code == 200, disabled.text
        assert login(reset.json()["token"]).status_code == 401
        restored = post(
            f"{path}/restore",
            {"expected_credential_version": disabled.json()["credential_version"]},
        )
        assert restored.status_code == 200, restored.text
        assert login(reset.json()["token"]).status_code == 401
        assert login(restored.json()["token"]).json()["user_id"] == user["id"]

        issued = post("/api/v1/tokens", {"name": "Alias user", "role": "user"})
        assert issued.status_code == 201, issued.text
        alias = issued.json()
        plaintext = alias.pop("token")
        assert listed_token(alias["id"]) == alias
        assert login(plaintext).json()["user_id"] == alias["id"]
        removed = client.delete(f"/api/v1/tokens/{alias['id']}", headers=admin_headers)
        assert removed.status_code == 204, removed.text
        alias = listed_token(alias["id"])
        assert alias["revoked"] and alias["last_used_at"]
        assert login(plaintext).status_code == 401

    with closing(sqlite3.connect(database)) as db:
        _assert_tokens_absent(db)
