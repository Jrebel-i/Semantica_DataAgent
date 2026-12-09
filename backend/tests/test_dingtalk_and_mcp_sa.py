"""Tests for DingTalk OAuth 2.0 login, session lifecycle, role binding, and user MCP SAs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient


@pytest.fixture
def env_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("DINGTALK_CLIENT_ID", raising=False)
    monkeypatch.delenv("DINGTALK_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("DINGTALK_REDIRECT_URI", raising=False)
    monkeypatch.delenv("DINGTALK_ALLOWED_CORP_IDS", raising=False)
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    admin_token = initialize()
    with TestClient(app) as client:
        yield client, admin_token


def _configure_dingtalk(monkeypatch, *, allowed_corps: str = ""):
    monkeypatch.setenv("DINGTALK_CLIENT_ID", "ding-client-id")
    monkeypatch.setenv("DINGTALK_CLIENT_SECRET", "ding-client-secret")
    monkeypatch.setenv(
        "DINGTALK_REDIRECT_URI", "https://data.example.test/login/callback"
    )
    if allowed_corps:
        monkeypatch.setenv("DINGTALK_ALLOWED_CORP_IDS", allowed_corps)


def _mock_dingtalk_http(monkeypatch, profile: dict):
    from semantica_dataagent import auth_api

    monkeypatch.setattr(
        auth_api,
        "_exchange_dingtalk_access_token",
        lambda config, auth_code: f"dt-access-{auth_code}",
    )
    monkeypatch.setattr(
        auth_api,
        "_fetch_dingtalk_profile",
        lambda config, access_token: dict(profile),
    )


def test_dingtalk_status_and_start_disabled_vs_enabled(env_client, monkeypatch):
    client, _ = env_client
    r = client.get("/api/v1/auth/status")
    assert r.status_code == 200
    assert r.json() == {
        "dingtalk_enabled": False,
        "admin_password_configured": False,
    }

    assert client.get("/api/v1/auth/dingtalk/start").status_code == 503

    _configure_dingtalk(monkeypatch)
    r = client.get("/api/v1/auth/status")
    assert r.status_code == 200
    assert r.json() == {
        "dingtalk_enabled": True,
        "admin_password_configured": False,
    }

    start = client.get("/api/v1/auth/dingtalk/start")
    assert start.status_code == 200
    body = start.json()
    parsed = urlparse(body["authorize_url"])
    qs = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert qs["client_id"] == ["ding-client-id"]
    assert qs["redirect_uri"] == ["https://data.example.test/login/callback"]
    assert qs["response_type"] == ["code"]
    assert qs["state"] == [body["state"]]


def test_dingtalk_login_creates_roleless_user_admin_binds_role_and_user_creates_mcp_sa(
    env_client, monkeypatch
):
    from semantica_dataagent.auth import authenticate_mcp

    client, admin_token = env_client
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    _configure_dingtalk(monkeypatch, allowed_corps="corp-ok")
    _mock_dingtalk_http(
        monkeypatch,
        {
            "unionId": "union-alice",
            "openId": "open-alice",
            "nick": "Alice",
            "email": "alice@example.com",
            "avatarUrl": "https://img.example.test/alice.png",
            "corpId": "corp-ok",
        },
    )

    state = client.get("/api/v1/auth/dingtalk/start").json()["state"]
    cb = client.post(
        "/api/v1/auth/dingtalk/callback",
        json={"auth_code": "code-123", "state": state},
    )
    assert cb.status_code == 200, cb.text
    login_data = cb.json()
    session_token = login_data["token"]
    user_id = login_data["user_id"]
    assert session_token.startswith("sda_sess_")
    assert login_data["name"] == "Alice"
    assert login_data["role"] == "user"
    assert login_data["expires_at"].endswith("Z")

    # Replaying the same state is rejected (CSRF / one-time state).
    replay = client.post(
        "/api/v1/auth/dingtalk/callback",
        json={"auth_code": "code-123", "state": state},
    )
    assert replay.status_code == 400

    # New DingTalk user starts with NO platform permissions and NO project access.
    user_headers = {"Authorization": f"Bearer {session_token}"}
    me = client.get("/api/v1/me", headers=user_headers)
    assert me.status_code == 200
    assert me.json()["user_id"] == user_id
    assert me.json()["permissions"] == []
    assert me.json()["auth_method"] == "session"
    assert me.json()["avatar_url"] == "https://img.example.test/alice.png"

    projects_before = client.get("/api/v1/projects", headers=user_headers)
    assert projects_before.status_code == 200
    assert projects_before.json() == []

    # Admin sees DingTalk-registered user and binds a project role to them.
    admin_users = client.get("/api/v1/admin/users", headers=admin_headers)
    assert admin_users.status_code == 200
    alice_row = next(u for u in admin_users.json() if u["id"] == user_id)
    assert alice_row["dingtalk_bound"] is True
    assert alice_row["email"] == "alice@example.com"

    bind = client.put(
        f"/api/v1/projects/default/members/{user_id}",
        headers=admin_headers,
        json={"role": "member"},
    )
    assert bind.status_code == 200, bind.text

    projects_after = client.get("/api/v1/projects", headers=user_headers)
    assert projects_after.status_code == 200
    assert [p["id"] for p in projects_after.json()] == ["default"]

    # User generates their own MCP Service Account (SA).
    sa_create = client.post(
        "/api/v1/me/mcp-sa",
        headers=user_headers,
        json={"name": "Claude Code Laptop"},
    )
    assert sa_create.status_code == 201, sa_create.text
    sa_data = sa_create.json()
    sa_token = sa_data["token"]
    sa_id = sa_data["id"]
    assert sa_token.startswith("sda_sa_")
    assert sa_data["status"] == "active"

    # SA token works for MCP auth and inherits the user's identity.
    mcp_req = authenticate_mcp(
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=sa_token),
        None,
        None,
    )
    assert mcp_req.id == user_id
    assert mcp_req.credential_type == "mcp_sa"

    # SA token is least-privilege: cannot be used as a Web/REST session token.
    assert (
        client.get(
            "/api/v1/me", headers={"Authorization": f"Bearer {sa_token}"}
        ).status_code
        == 401
    )

    # Listing own SAs does not leak plaintext token and isolates by user.
    sa_list = client.get("/api/v1/me/mcp-sa", headers=user_headers)
    assert sa_list.status_code == 200
    assert len(sa_list.json()) == 1
    assert "token" not in sa_list.json()[0]
    assert sa_list.json()[0]["last_used_at"] is not None

    # Admin cannot revoke Alice's SA via /api/v1/me/mcp-sa/{id} (strictly self-scoped).
    assert (
        client.delete(f"/api/v1/me/mcp-sa/{sa_id}", headers=admin_headers).status_code
        == 404
    )

    # User revokes their SA -> MCP auth immediately fails.
    assert (
        client.delete(f"/api/v1/me/mcp-sa/{sa_id}", headers=user_headers).status_code
        == 204
    )
    with pytest.raises(Exception) as exc_info:
        authenticate_mcp(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=sa_token),
            None,
            None,
        )
    assert getattr(exc_info.value, "status_code", None) == 401

    # Logout revokes the web session token.
    assert client.post("/api/v1/auth/logout", headers=user_headers).status_code == 204
    assert client.get("/api/v1/me", headers=user_headers).status_code == 401


def test_dingtalk_corp_restriction_and_disabled_user(env_client, monkeypatch):
    from semantica_dataagent.auth import authenticate_mcp

    client, admin_token = env_client
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    _configure_dingtalk(monkeypatch, allowed_corps="corp-allowed")

    # Wrong corp is rejected.
    _mock_dingtalk_http(
        monkeypatch,
        {"unionId": "union-outsider", "nick": "Outsider", "corpId": "corp-other"},
    )
    state = client.get("/api/v1/auth/dingtalk/start").json()["state"]
    r = client.post(
        "/api/v1/auth/dingtalk/callback",
        json={"auth_code": "code-x", "state": state},
    )
    assert r.status_code == 403

    # Allowed corp succeeds, creates SA, then admin disables user -> both session & SA fail.
    _mock_dingtalk_http(
        monkeypatch,
        {"unionId": "union-bob", "nick": "Bob", "corpId": "corp-allowed"},
    )
    state2 = client.get("/api/v1/auth/dingtalk/start").json()["state"]
    cb = client.post(
        "/api/v1/auth/dingtalk/callback",
        json={"auth_code": "code-bob", "state": state2},
    )
    assert cb.status_code == 200
    bob_id = cb.json()["user_id"]
    bob_headers = {"Authorization": f"Bearer {cb.json()['token']}"}
    sa_token = client.post(
        "/api/v1/me/mcp-sa", headers=bob_headers, json={"name": "bob-sa"}
    ).json()["token"]

    disable = client.post(
        f"/api/v1/admin/users/{bob_id}/disable", headers=admin_headers
    )
    assert disable.status_code == 200

    assert client.get("/api/v1/me", headers=bob_headers).status_code == 401
    with pytest.raises(Exception) as exc_info:
        authenticate_mcp(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=sa_token),
            None,
            None,
        )
    assert getattr(exc_info.value, "status_code", None) == 401

    # Disabled user cannot log back in via DingTalk.
    state3 = client.get("/api/v1/auth/dingtalk/start").json()["state"]
    cb2 = client.post(
        "/api/v1/auth/dingtalk/callback",
        json={"auth_code": "code-bob-2", "state": state3},
    )
    assert cb2.status_code == 403


def test_expired_oauth_state_is_rejected(env_client, monkeypatch):
    from semantica_dataagent.db import OAuthState, sessions

    client, _ = env_client
    _configure_dingtalk(monkeypatch)
    now = datetime.now(UTC).replace(tzinfo=None)
    with sessions().begin() as db:
        db.add(
            OAuthState(
                state="expired-state",
                provider="dingtalk",
                created_at=now - timedelta(minutes=20),
                expires_at=now - timedelta(minutes=10),
            )
        )
    r = client.post(
        "/api/v1/auth/dingtalk/callback",
        json={"auth_code": "code-1", "state": "expired-state"},
    )
    assert r.status_code == 400


def test_dingtalk_http_retries_transient_dns_error_but_not_4xx(monkeypatch):
    import httpx
    from fastapi import HTTPException

    from semantica_dataagent import auth_api

    monkeypatch.setattr(auth_api, "DINGTALK_HTTP_RETRY_DELAYS", (0.0, 0.0))

    # 1. Transient DNS/connect error succeeds on retry.
    attempts = {"count": 0}

    class FlakyClient:
        def __init__(self, timeout):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def request(self, method, url, json=None, headers=None):
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise httpx.ConnectError(
                    "[Errno -3] Temporary failure in name resolution"
                )
            return httpx.Response(
                200,
                json={"accessToken": "tok-ok"},
                request=httpx.Request(method, url),
            )

    monkeypatch.setattr(auth_api.httpx, "Client", FlakyClient)
    data = auth_api._dingtalk_request_json(
        "POST",
        "https://api.dingtalk.com/v1.0/oauth2/userAccessToken",
        json_body={"code": "abc"},
        operation="userAccessToken exchange",
    )
    assert data == {"accessToken": "tok-ok"}
    assert attempts["count"] == 3

    # 2. HTTP 403 is not retried.
    forbidden_attempts = {"count": 0}

    class ForbiddenClient(FlakyClient):
        def request(self, method, url, json=None, headers=None):
            forbidden_attempts["count"] += 1
            return httpx.Response(
                403,
                json={"code": "Forbidden"},
                request=httpx.Request(method, url),
            )

    monkeypatch.setattr(auth_api.httpx, "Client", ForbiddenClient)
    with pytest.raises(HTTPException) as exc_info:
        auth_api._dingtalk_request_json(
            "GET",
            "https://api.dingtalk.com/v1.0/contact/users/me",
            operation="user profile fetch",
        )
    assert exc_info.value.status_code == 502
    assert forbidden_attempts["count"] == 1
