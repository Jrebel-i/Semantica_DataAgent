"""Tests for Ticket #511: 1:1 user login credentials, concurrent reset/disable, and 401 attribution."""

from __future__ import annotations

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from alembic import command
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    token = initialize()
    with TestClient(app) as test_client:
        yield test_client, token


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _mcp_headers(token: str, **extra: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Host": "127.0.0.1:8000",
        **extra,
    }


def _mcp_capabilities_call() -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "get_capabilities", "arguments": {}},
    }


def _add_conversation(owner_id: str, title: str, project_id: str = "default") -> str:
    from semantica_dataagent.db import Conversation, sessions

    with sessions().begin() as db:
        conv = Conversation(
            owner_id=owner_id,
            project_id=project_id,
            title=title,
            agent="pi",
            provider_id="p1",
            model="m1",
        )
        db.add(conv)
        db.flush()
        return conv.id


def _add_running_turn(owner_id: str, project_id: str = "default") -> tuple[str, int]:
    from semantica_dataagent.db import Conversation, Turn, sessions

    with sessions().begin() as db:
        conv = Conversation(
            owner_id=owner_id,
            project_id=project_id,
            title="Agent turn",
            agent="pi",
            provider_id="p1",
            model="m1",
        )
        db.add(conv)
        db.flush()
        turn = Turn(
            conversation_id=conv.id,
            sequence=1,
            question="hi",
            status="running",
            answer="",
            sql="[]",
            citations="[]",
        )
        db.add(turn)
        db.flush()
        return conv.id, turn.id


def _audit_rows() -> list[dict[str, object]]:
    from semantica_dataagent.db import QueryAudit, sessions

    with sessions()() as db:
        return [
            {
                "owner_id": row.owner_id,
                "kind": row.kind,
                "status": row.status,
                "sql": row.sql,
            }
            for row in db.query(QueryAudit).order_by(QueryAudit.created_at).all()
        ]


def test_user_creation_db_constraints_and_multi_browser_shared_history(client):
    from semantica_dataagent.db import User, sessions

    c, admin_token = client
    admin_headers = _headers(admin_token)

    # Unauthenticated and non-admin access rejected
    assert c.get("/api/v1/admin/users").status_code == 401
    assert c.post("/api/v1/admin/users", json={"name": "A"}).status_code == 401

    created = c.post(
        "/api/v1/admin/users",
        headers=admin_headers,
        json={"name": "Alice", "role": "user"},
    )
    assert created.status_code == 201, created.text
    alice = created.json()
    alice_token = alice["token"]
    assert alice["name"] == "Alice"
    assert alice["role"] == "user"
    assert alice["status"] == "active"
    assert alice["credential_version"] == 1
    assert alice["issued_at"].endswith("Z")
    assert alice["created_at"].endswith("Z")
    assert alice["last_used_at"] is None
    assert alice["projects"] == [{"project_id": "default", "role": "member"}]

    # Plaintext never stored in DB or returned by GET endpoints
    db_bytes = Path(os.environ["DATAAGENT_DB_PATH"]).read_bytes().decode("latin1")
    assert alice_token not in db_bytes
    listing = c.get("/api/v1/admin/users", headers=admin_headers)
    assert listing.status_code == 200
    assert alice_token not in listing.text
    detail = c.get(f"/api/v1/admin/users/{alice['id']}", headers=admin_headers)
    assert detail.status_code == 200
    assert alice_token not in detail.text
    assert "token" not in detail.json()

    # Non-admin cannot access /api/v1/admin/users
    assert (
        c.get("/api/v1/admin/users", headers=_headers(alice_token)).status_code == 403
    )
    assert (
        c.post(
            "/api/v1/admin/users",
            headers=_headers(alice_token),
            json={"name": "Bob", "role": "user"},
        ).status_code
        == 403
    )

    # Same-name second user gets independent stable ID and isolated history
    created_second = c.post(
        "/api/v1/admin/users",
        headers=admin_headers,
        json={"name": "Alice", "role": "user"},
    )
    assert created_second.status_code == 201
    alice2 = created_second.json()
    assert alice2["id"] != alice["id"]
    assert alice2["token"] != alice_token

    conv1 = _add_conversation(alice["id"], "Alice-1 conversation")
    conv2 = _add_conversation(alice2["id"], "Alice-2 conversation")

    # Chrome and Edge using the same login token see the exact same history
    chrome_headers = {**_headers(alice_token), "User-Agent": "Chrome/130"}
    edge_headers = {**_headers(alice_token), "User-Agent": "Edg/130"}
    chrome_convs = c.get("/api/v1/conversations", headers=chrome_headers).json()
    edge_convs = c.get("/api/v1/conversations", headers=edge_headers).json()
    assert [item["id"] for item in chrome_convs] == [conv1]
    assert [item["id"] for item in edge_convs] == [conv1]

    # Second Alice only sees her own history
    alice2_convs = c.get(
        "/api/v1/conversations", headers=_headers(alice2["token"])
    ).json()
    assert [item["id"] for item in alice2_convs] == [conv2]

    # DB enforces NOT NULL UNIQUE credential_digest and valid status
    with sqlite3.connect(os.environ["DATAAGENT_DB_PATH"]) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO users (id, credential_digest, name, role, status, "
                "credential_version, issued_at, created_at) "
                "VALUES ('u-null', NULL, 'Bad', 'user', 'active', 1, '2026-01-01', '2026-01-01')"
            )
        with sessions()() as db:
            alice_digest = db.get(User, alice["id"]).credential_digest
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO users (id, credential_digest, name, role, status, "
                "credential_version, issued_at, created_at) "
                "VALUES ('u-dup', ?, 'Dup', 'user', 'active', 1, '2026-01-01', '2026-01-01')",
                (alice_digest,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO users (id, credential_digest, name, role, status, "
                "credential_version, issued_at, created_at) "
                "VALUES ('u-bad-status', 'unique-digest', 'BadStatus', 'user', 'suspended', 1, "
                "'2026-01-01', '2026-01-01')"
            )


def test_concurrent_reset_token_optimistic_lock_and_401_attribution(client):
    from semantica_dataagent.db import RevokedCredentialDigest, digest, sessions

    c, admin_token = client
    admin_headers = _headers(admin_token)

    user = c.post(
        "/api/v1/admin/users",
        headers=admin_headers,
        json={"name": "ResetTarget", "role": "user"},
    ).json()
    user_id = user["id"]
    old_token = user["token"]
    conv_id = _add_conversation(user_id, "Preserved history")

    # Concurrent reset with same expected_credential_version=1: exactly one wins, one gets 409
    barrier = Barrier(2)

    def _do_reset():
        barrier.wait(timeout=5)
        return c.post(
            f"/api/v1/admin/users/{user_id}/reset-token",
            headers=admin_headers,
            json={"expected_credential_version": 1},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_do_reset)
        f2 = pool.submit(_do_reset)
        responses = [f1.result(), f2.result()]

    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200, 409], [r.text for r in responses]
    winner = next(r.json() for r in responses if r.status_code == 200)
    new_token = winner["token"]
    assert winner["id"] == user_id
    assert winner["credential_version"] == 2
    assert new_token != old_token

    # Old token immediately returns 401 on REST and MCP
    assert c.get("/api/v1/me", headers=_headers(old_token)).status_code == 401
    mcp_old = c.post(
        "/mcp/",
        headers=_mcp_headers(old_token),
        json=_mcp_capabilities_call(),
    )
    assert mcp_old.status_code == 401

    # REST query endpoint 401 also attributes old replaced token to original user_id & version
    query_old = c.post(
        "/api/v1/queries/nonexistent/execute",
        headers=_headers(old_token),
        json={"confirmation_id": "c1"},
    )
    assert query_old.status_code == 401

    audits = _audit_rows()
    assert len(audits) == 2
    assert all(row["owner_id"] == user_id for row in audits)
    assert all(row["status"] == "rejected_401" for row in audits)
    assert all(json.loads(row["sql"])["credential_version"] == 1 for row in audits)
    assert all(old_token not in row["sql"] for row in audits)

    # Revoked digest recorded without plaintext
    with sessions()() as db:
        revoked_row = db.get(RevokedCredentialDigest, digest(old_token))
        assert revoked_row is not None
        assert revoked_row.user_id == user_id
        assert revoked_row.credential_version == 1

    # Winning token works and reads preserved history under same user ID
    assert c.get("/api/v1/me", headers=_headers(new_token)).status_code == 200
    convs = c.get("/api/v1/conversations", headers=_headers(new_token)).json()
    assert [item["id"] for item in convs] == [conv_id]

    # Lost response recovery: admin reads new credential_version and resets again
    current = c.get(f"/api/v1/admin/users/{user_id}", headers=admin_headers).json()
    assert current["credential_version"] == 2
    second_reset = c.post(
        f"/api/v1/admin/users/{user_id}/reset-token",
        headers=admin_headers,
        json={"expected_credential_version": current["credential_version"]},
    )
    assert second_reset.status_code == 200
    assert second_reset.json()["credential_version"] == 3


def test_revoked_credential_digests_cleaned_up_with_retention(client):
    from semantica_dataagent.conversation_api import cleanup_expired_sessions
    from semantica_dataagent.db import RevokedCredentialDigest, digest, sessions

    c, admin_token = client
    admin_headers = _headers(admin_token)

    user = c.post(
        "/api/v1/admin/users",
        headers=admin_headers,
        json={"name": "RetentionUser", "role": "user"},
    ).json()
    old_token_1 = user["token"]
    reset1 = c.post(
        f"/api/v1/admin/users/{user['id']}/reset-token",
        headers=admin_headers,
        json={"expected_credential_version": 1},
    ).json()
    old_token_2 = reset1["token"]
    c.post(
        f"/api/v1/admin/users/{user['id']}/reset-token",
        headers=admin_headers,
        json={"expected_credential_version": 2},
    )

    # Backdate the first revoked digest beyond retention (30 days default)
    with sessions().begin() as db:
        row1 = db.get(RevokedCredentialDigest, digest(old_token_1))
        assert row1 is not None
        row1.revoked_at = datetime.now(UTC) - timedelta(days=45)

    cleanup_expired_sessions()

    with sessions()() as db:
        assert db.get(RevokedCredentialDigest, digest(old_token_1)) is None
        assert db.get(RevokedCredentialDigest, digest(old_token_2)) is not None


def test_disable_restore_and_concurrent_last_admin_protection(client):
    c, admin1_token = client
    admin1_headers = _headers(admin1_token)

    users = c.get("/api/v1/admin/users", headers=admin1_headers).json()
    assert len(users) == 1
    admin1_id = users[0]["id"]

    # Last active admin cannot be disabled via new or legacy endpoint
    assert (
        c.post(
            f"/api/v1/admin/users/{admin1_id}/disable", headers=admin1_headers
        ).status_code
        == 409
    )
    assert (
        c.delete(f"/api/v1/tokens/{admin1_id}", headers=admin1_headers).status_code
        == 409
    )

    # Regular user disable & restore lifecycle
    member = c.post(
        "/api/v1/admin/users",
        headers=admin1_headers,
        json={"name": "Member", "role": "user"},
    ).json()
    member_id = member["id"]
    member_v1_token = member["token"]
    conv_id = _add_conversation(member_id, "Member history")

    disabled = c.post(
        f"/api/v1/admin/users/{member_id}/disable", headers=admin1_headers
    )
    assert disabled.status_code == 200
    assert disabled.json()["status"] == "disabled"
    assert c.get("/api/v1/me", headers=_headers(member_v1_token)).status_code == 401

    # Resetting a disabled user is rejected (must restore)
    assert (
        c.post(
            f"/api/v1/admin/users/{member_id}/reset-token",
            headers=admin1_headers,
            json={"expected_credential_version": 1},
        ).status_code
        == 409
    )

    # Restore with wrong version returns 409
    assert (
        c.post(
            f"/api/v1/admin/users/{member_id}/restore",
            headers=admin1_headers,
            json={"expected_credential_version": 99},
        ).status_code
        == 409
    )

    # Restore with expected version rotates credential and preserves history
    restored = c.post(
        f"/api/v1/admin/users/{member_id}/restore",
        headers=admin1_headers,
        json={"expected_credential_version": 1},
    )
    assert restored.status_code == 200
    restored_body = restored.json()
    assert restored_body["status"] == "active"
    assert restored_body["credential_version"] == 2
    assert restored_body["token"] != member_v1_token
    assert c.get("/api/v1/me", headers=_headers(member_v1_token)).status_code == 401
    assert (
        c.get("/api/v1/me", headers=_headers(restored_body["token"])).status_code == 200
    )
    assert [
        item["id"]
        for item in c.get(
            "/api/v1/conversations", headers=_headers(restored_body["token"])
        ).json()
    ] == [conv_id]

    # Restoring an already active user returns 409
    assert (
        c.post(
            f"/api/v1/admin/users/{member_id}/restore",
            headers=admin1_headers,
            json={"expected_credential_version": 2},
        ).status_code
        == 409
    )

    # Concurrent disable/revoke of the last two admins: only one succeeds, platform never locked out
    admin2 = c.post(
        "/api/v1/admin/users",
        headers=admin1_headers,
        json={"name": "Admin2", "role": "admin"},
    ).json()
    admin2_id = admin2["id"]
    admin2_headers = _headers(admin2["token"])

    barrier = Barrier(2)

    def _disable_admin1():
        barrier.wait(timeout=5)
        return c.post(
            f"/api/v1/admin/users/{admin1_id}/disable", headers=admin2_headers
        )

    def _revoke_admin2():
        barrier.wait(timeout=5)
        return c.delete(f"/api/v1/tokens/{admin2_id}", headers=admin1_headers)

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1 = pool.submit(_disable_admin1)
        r2 = pool.submit(_revoke_admin2)
        res1, res2 = r1.result(), r2.result()

    # One must succeed (200 or 204), the other must fail with 409 (last admin)
    # or 401 (caller was disabled by the winning transaction before acquiring the lock).
    success_count = sum(1 for r in (res1, res2) if r.status_code in (200, 204))
    rejected_count = sum(1 for r in (res1, res2) if r.status_code in (401, 409))
    assert success_count == 1 and rejected_count == 1, (
        res1.status_code,
        res2.status_code,
    )

    # At least one admin can still authenticate
    active_admin_tokens = [
        tok
        for tok in (admin1_token, admin2["token"])
        if c.get("/api/v1/me", headers=_headers(tok)).status_code == 200
    ]
    assert len(active_admin_tokens) == 1


def test_agent_credential_version_binding_mcp_recheck_and_attribution(client):
    from semantica_dataagent.auth import issue_agent_credential

    c, admin_token = client
    admin_headers = _headers(admin_token)

    member = c.post(
        "/api/v1/admin/users",
        headers=admin_headers,
        json={"name": "AgentUser", "role": "user"},
    ).json()
    member_id = member["id"]
    conv_id, turn_id = _add_running_turn(member_id, "default")
    agent_cred = issue_agent_credential(member_id, conv_id, turn_id, "default")

    # AgentCredential cannot log in to REST/workbench
    assert c.get("/api/v1/me", headers=_headers(agent_cred)).status_code == 401
    rest_query = c.post(
        "/api/v1/queries/q1/execute",
        headers=_headers(agent_cred),
        json={"confirmation_id": "c1"},
    )
    assert rest_query.status_code == 401
    rest_audits = _audit_rows()
    assert len(rest_audits) == 1
    assert rest_audits[0]["owner_id"] == member_id
    assert rest_audits[0]["status"] == "rejected_401"

    # Valid AgentCredential succeeds on MCP tool call
    mcp_ok = c.post(
        "/mcp/",
        headers=_mcp_headers(
            agent_cred,
            **{
                "X-Dataagent-Conversation-Id": conv_id,
                "X-Dataagent-Turn-Id": str(turn_id),
            },
        ),
        json=_mcp_capabilities_call(),
    )
    assert mcp_ok.status_code == 200, mcp_ok.text

    # Resetting user's login token immediately invalidates the bound AgentCredential (401 + attribution)
    reset = c.post(
        f"/api/v1/admin/users/{member_id}/reset-token",
        headers=admin_headers,
        json={"expected_credential_version": 1},
    )
    assert reset.status_code == 200
    mcp_after_reset = c.post(
        "/mcp/",
        headers=_mcp_headers(
            agent_cred,
            **{
                "X-Dataagent-Conversation-Id": conv_id,
                "X-Dataagent-Turn-Id": str(turn_id),
            },
        ),
        json=_mcp_capabilities_call(),
    )
    assert mcp_after_reset.status_code == 401
    audits = _audit_rows()
    assert len(audits) == 2
    assert audits[-1]["owner_id"] == member_id
    assert audits[-1]["kind"] == "mcp"
    assert audits[-1]["status"] == "rejected_401"
    assert json.loads(audits[-1]["sql"])["credential_version"] == 1

    # Issue a new AgentCredential bound to version 2, then disable user -> 401 + attribution
    agent_cred_v2 = issue_agent_credential(member_id, conv_id, turn_id, "default")
    assert (
        c.post(
            f"/api/v1/admin/users/{member_id}/disable", headers=admin_headers
        ).status_code
        == 200
    )
    mcp_after_disable = c.post(
        "/mcp/",
        headers=_mcp_headers(
            agent_cred_v2,
            **{
                "X-Dataagent-Conversation-Id": conv_id,
                "X-Dataagent-Turn-Id": str(turn_id),
            },
        ),
        json=_mcp_capabilities_call(),
    )
    assert mcp_after_disable.status_code == 401
    audits = _audit_rows()
    assert len(audits) == 3
    assert audits[-1]["owner_id"] == member_id
    assert audits[-1]["status"] == "rejected_401"

    # Restore user (now version 3), issue AgentCredential bound to v3, remove project membership -> rejected
    restored = c.post(
        f"/api/v1/admin/users/{member_id}/restore",
        headers=admin_headers,
        json={"expected_credential_version": 2},
    )
    assert restored.status_code == 200
    agent_cred_v3 = issue_agent_credential(member_id, conv_id, turn_id, "default")
    assert (
        c.delete(
            f"/api/v1/projects/default/members/{member_id}",
            headers=admin_headers,
        ).status_code
        == 204
    )
    mcp_after_removal = c.post(
        "/mcp/",
        headers=_mcp_headers(
            agent_cred_v3,
            **{
                "X-Dataagent-Conversation-Id": conv_id,
                "X-Dataagent-Turn-Id": str(turn_id),
            },
        ),
        json=_mcp_capabilities_call(),
    )
    assert mcp_after_removal.status_code == 200
    assert "项目不存在" in mcp_after_removal.text


def test_compat_tokens_api_creates_user_and_routes_revoke_through_disable(client):
    c, admin_token = client
    admin_headers = _headers(admin_token)

    # Compat /api/v1/tokens rejects unsupported roles
    bad = c.post(
        "/api/v1/tokens",
        headers=admin_headers,
        json={"name": "BadRole", "role": "maintainer"},
    )
    assert bad.status_code == 422

    # Compat create creates a real User visible in /api/v1/admin/users
    created = c.post(
        "/api/v1/tokens",
        headers=admin_headers,
        json={"name": "CompatUser", "role": "user"},
    )
    assert created.status_code == 201
    issued = created.json()
    admin_view = c.get(f"/api/v1/admin/users/{issued['id']}", headers=admin_headers)
    assert admin_view.status_code == 200
    assert admin_view.json()["status"] == "active"
    assert admin_view.json()["credential_version"] == 1

    # Compat revoke disables the user via unified disable transaction
    assert (
        c.delete(f"/api/v1/tokens/{issued['id']}", headers=admin_headers).status_code
        == 204
    )
    admin_view_after = c.get(
        f"/api/v1/admin/users/{issued['id']}", headers=admin_headers
    ).json()
    assert admin_view_after["status"] == "disabled"
    assert c.get("/api/v1/me", headers=_headers(issued["token"])).status_code == 401


def test_migration_0055_backfills_users_from_tokens(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(db_path))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())

    from semantica_dataagent.cli import _migration_config
    from semantica_dataagent.db import digest

    cfg = _migration_config()
    command.upgrade(cfg, "0054")

    active_digest = digest("legacy-active-token")
    revoked_digest = digest("legacy-revoked-token")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO tokens (digest, name, role, id, created_at, last_used_at, revoked) "
            "VALUES (?, 'LegacyAdmin', 'admin', 'u-active', '2026-01-01 00:00:00', NULL, 0)",
            (active_digest,),
        )
        conn.execute(
            "INSERT INTO tokens (digest, name, role, id, created_at, last_used_at, revoked) "
            "VALUES (?, 'LegacyAdmin', 'user', 'u-revoked', '2026-01-02 00:00:00', NULL, 1)",
            (revoked_digest,),
        )
        conn.commit()

    command.upgrade(cfg, "head")

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id, credential_digest, name, role, status, credential_version "
            "FROM users ORDER BY id"
        ).fetchall()
        assert rows == [
            ("u-active", active_digest, "LegacyAdmin", "admin", "active", 1),
            ("u-revoked", revoked_digest, "LegacyAdmin", "user", "disabled", 1),
        ]
        cols = [
            row[1]
            for row in conn.execute("PRAGMA table_info(agent_credentials)").fetchall()
        ]
        assert "credential_version" in cols
