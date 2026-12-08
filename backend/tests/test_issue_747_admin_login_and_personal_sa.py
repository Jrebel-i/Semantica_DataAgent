"""Tests for Issue #747: admin password login, CLI password setup, 1:1 personal SA, and migration 0082."""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime

import pytest
from alembic import command
from cryptography.fernet import Fernet
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient


@pytest.fixture
def env_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("DATAAGENT_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("DINGTALK_CLIENT_ID", raising=False)
    monkeypatch.delenv("DINGTALK_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("DINGTALK_REDIRECT_URI", raising=False)
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    admin_token = initialize()
    with TestClient(app) as client:
        yield client, admin_token


def test_password_hashing_uses_scrypt_salt_and_constant_time():
    from semantica_dataagent.auth import hash_password, verify_password

    h1 = hash_password("CorrectHorse1!")
    h2 = hash_password("CorrectHorse1!")
    assert h1.startswith("scrypt$")
    assert h1 != h2  # random 16-byte salt per hash
    assert "CorrectHorse1!" not in h1
    assert verify_password("CorrectHorse1!", h1)
    assert verify_password("CorrectHorse1!", h2)
    assert not verify_password("WrongPassword", h1)
    assert not verify_password("CorrectHorse1!", "invalid-hash-format")
    assert not verify_password("CorrectHorse1!", "")


def test_cli_init_and_set_admin_password_and_login_flow(
    tmp_path, monkeypatch, caplog
):
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize, main
    from semantica_dataagent.db import User, sessions

    db_path = tmp_path / "cli-init.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(db_path))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_ADMIN_PASSWORD", "InitSecret#2026")

    with caplog.at_level(logging.DEBUG):
        admin_token = initialize()
        assert admin_token

    with sessions()() as db:
        admin_user = db.query(User).filter(User.username == "admin").one()
        assert admin_user.role == "admin"
        assert admin_user.password_hash is not None
        assert "InitSecret#2026" not in admin_user.password_hash

    with TestClient(app) as client:
        status = client.get("/api/v1/auth/status")
        assert status.status_code == 200
        assert status.json()["admin_password_configured"] is True

        # Wrong password & unknown user return uniform 401.
        r_bad_pw = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "admin", "password": "wrong-password"},
        )
        r_bad_user = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "no-such-user", "password": "wrong-password"},
        )
        assert r_bad_pw.status_code == 401
        assert r_bad_user.status_code == 401
        assert r_bad_pw.json()["detail"] == r_bad_user.json()["detail"]

        # Valid login issues cookie + Bearer session token.
        r_ok = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "admin", "password": "InitSecret#2026"},
        )
        assert r_ok.status_code == 200, r_ok.text
        body = r_ok.json()
        assert body["token"].startswith("sda_sess_")
        assert body["role"] == "admin"
        assert r_ok.cookies.get("sda_session") == body["token"]

        me = client.get(
            "/api/v1/me", headers={"Authorization": f"Bearer {body['token']}"}
        )
        assert me.status_code == 200
        assert me.json()["role"] == "admin"
        assert me.json()["auth_method"] == "session"

    # CLI set-admin-password resets password via --password and env var.
    assert main(["set-admin-password", "--password", "short"]) == 1
    assert main(["set-admin-password", "--password", "CliReset#2026"]) == 0
    monkeypatch.setenv("DATAAGENT_ADMIN_PASSWORD", "EnvReset#2026")
    assert main(["set-admin-password"]) == 0

    with TestClient(app) as client:
        assert (
            client.post(
                "/api/v1/auth/admin/login",
                json={"username": "admin", "password": "InitSecret#2026"},
            ).status_code
            == 401
        )
        r_new = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "admin", "password": "EnvReset#2026"},
        )
        assert r_new.status_code == 200

    # Ensure plaintext passwords never leaked to logs.
    for secret in ("InitSecret#2026", "CliReset#2026", "EnvReset#2026"):
        assert secret not in caplog.text


def test_admin_change_password_endpoint_and_rbac(env_client):
    from semantica_dataagent.cli import main

    client, admin_token = env_client
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    # Before password is set, status reports false and change returns 400.
    assert client.get("/api/v1/auth/status").json()["admin_password_configured"] is False
    r_unset = client.put(
        "/api/v1/auth/admin/password",
        headers=admin_headers,
        json={"old_password": "anything", "new_password": "NewPassword1!"},
    )
    assert r_unset.status_code == 400

    assert main(["set-admin-password", "--password", "FirstPass1!"]) == 0
    assert client.get("/api/v1/auth/status").json()["admin_password_configured"] is True

    # Non-admin user is rejected with 403.
    created_user = client.post(
        "/api/v1/admin/users",
        headers=admin_headers,
        json={"name": "alice"},
    )
    assert created_user.status_code == 201
    user_token = created_user.json()["token"]
    r_forbidden = client.put(
        "/api/v1/auth/admin/password",
        headers={"Authorization": f"Bearer {user_token}"},
        json={"old_password": "FirstPass1!", "new_password": "SecondPass2!"},
    )
    assert r_forbidden.status_code == 403

    # Wrong old password -> 400; short new password -> 422.
    assert (
        client.put(
            "/api/v1/auth/admin/password",
            headers=admin_headers,
            json={"old_password": "WrongOld1!", "new_password": "SecondPass2!"},
        ).status_code
        == 400
    )
    assert (
        client.put(
            "/api/v1/auth/admin/password",
            headers=admin_headers,
            json={"old_password": "FirstPass1!", "new_password": "short"},
        ).status_code
        == 422
    )

    # Valid password change succeeds; old password rejected, new password works.
    r_changed = client.put(
        "/api/v1/auth/admin/password",
        headers=admin_headers,
        json={"old_password": "FirstPass1!", "new_password": "SecondPass2!"},
    )
    assert r_changed.status_code == 204
    assert (
        client.post(
            "/api/v1/auth/admin/login",
            json={"username": "admin", "password": "FirstPass1!"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/auth/admin/login",
            json={"username": "admin", "password": "SecondPass2!"},
        ).status_code
        == 200
    )


def test_personal_sa_1_to_1_lifecycle_and_mcp_auth(env_client, caplog):
    from semantica_dataagent.auth import authenticate_mcp
    from semantica_dataagent.db import McpServiceAccount, sessions

    client, admin_token = env_client
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    user_resp = client.post(
        "/api/v1/admin/users",
        headers=admin_headers,
        json={"name": "bob"},
    )
    assert user_resp.status_code == 201
    bob_id = user_resp.json()["id"]
    bob_headers = {"Authorization": f"Bearer {user_resp.json()['token']}"}

    # Initially unconfigured.
    r_get_0 = client.get("/api/v1/me/sa", headers=bob_headers)
    assert r_get_0.status_code == 200
    assert r_get_0.json()["configured"] is False

    # Generate personal SA.
    with caplog.at_level(logging.DEBUG):
        r_post_1 = client.post("/api/v1/me/sa", headers=bob_headers)
    assert r_post_1.status_code == 201
    sa_1 = r_post_1.json()
    token_1 = sa_1["token"]
    assert token_1.startswith("sda_sa_")
    assert sa_1["configured"] is True
    assert "..." in sa_1["masked_preview"]
    assert token_1 not in caplog.text

    # GET returns masked metadata without plaintext token.
    r_get_1 = client.get("/api/v1/me/sa", headers=bob_headers)
    assert r_get_1.status_code == 200
    get_1_data = r_get_1.json()
    assert get_1_data["configured"] is True
    assert get_1_data["id"] == sa_1["id"]
    assert get_1_data["masked_preview"] == sa_1["masked_preview"]
    assert "token" not in get_1_data

    # SA token works on authenticate_mcp and /mcp HTTP endpoint.
    req = authenticate_mcp(
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token_1),
        None,
        None,
    )
    assert req.id == bob_id
    assert req.credential_type == "mcp_sa"
    mcp_resp = client.get(
        "/mcp",
        headers={"Authorization": f"Bearer {token_1}"},
        follow_redirects=False,
    )
    assert mcp_resp.status_code == 307

    # Rotate personal SA -> old SA is atomically revoked and returns 401 immediately.
    r_post_2 = client.post("/api/v1/me/sa", headers=bob_headers)
    assert r_post_2.status_code == 201
    sa_2 = r_post_2.json()
    token_2 = sa_2["token"]
    assert sa_2["id"] != sa_1["id"]
    assert token_2 != token_1

    with sessions()() as db:
        active_count = (
            db.query(McpServiceAccount)
            .filter(
                McpServiceAccount.user_id == bob_id,
                McpServiceAccount.status == "active",
            )
            .count()
        )
        assert active_count == 1

    assert (
        client.get(
            "/mcp",
            headers={"Authorization": f"Bearer {token_1}"},
            follow_redirects=False,
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/mcp",
            headers={"Authorization": f"Bearer {token_2}"},
            follow_redirects=False,
        ).status_code
        == 307
    )

    # Revoke personal SA -> returns 204, GET reports unconfigured, SA returns 401.
    assert client.delete("/api/v1/me/sa", headers=bob_headers).status_code == 204
    assert client.get("/api/v1/me/sa", headers=bob_headers).json()["configured"] is False
    assert (
        client.get(
            "/mcp",
            headers={"Authorization": f"Bearer {token_2}"},
            follow_redirects=False,
        ).status_code
        == 401
    )


def test_migration_0082_upgrade_downgrade_roundtrip(tmp_path, monkeypatch):
    from semantica_dataagent.cli import _migration_config

    db_path = tmp_path / "mig0082.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(db_path))
    cfg = _migration_config()

    command.upgrade(cfg, "0081")
    now = datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO mcp_service_accounts (id, user_id, name, token_digest, token_prefix, status, created_at)
            VALUES
              ('sa-old', 'u1', 'old', 'dig-old', 'sda_sa_old', 'active', ?),
              ('sa-new', 'u1', 'new', 'dig-new', 'sda_sa_new', 'active', ?)
            """,
            (now, now),
        )
        conn.commit()

    # Upgrade to 0082 deduplicates active SAs to 1 per user and adds columns.
    command.upgrade(cfg, "0082")
    with sqlite3.connect(db_path) as conn:
        user_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        assert {"username", "password_hash"}.issubset(user_cols)
        sa_cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(mcp_service_accounts)").fetchall()
        }
        assert "masked_preview" in sa_cols
        active_rows = conn.execute(
            "SELECT id FROM mcp_service_accounts WHERE user_id = 'u1' AND status = 'active'"
        ).fetchall()
        assert len(active_rows) == 1

    # Downgrade to 0081 and re-upgrade to 0082 cleanly.
    command.downgrade(cfg, "0081")
    with sqlite3.connect(db_path) as conn:
        user_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        assert "username" not in user_cols
        assert "password_hash" not in user_cols
    command.upgrade(cfg, "0082")
