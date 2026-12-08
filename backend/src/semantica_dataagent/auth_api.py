"""DingTalk OAuth 2.0 login, web session logout, and user self-service MCP SA APIs."""

from __future__ import annotations

import json
import logging
import os
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import text

from .api_time import UtcDatetime
from .auth import Requester, current_requester
from .db import (
    McpServiceAccount,
    OAuthState,
    PlatformRoleBinding,
    Project,
    ProjectRoleBinding,
    Role,
    Setting,
    User,
    UserAudit,
    UserSession,
    digest,
    sessions,
)
from .permissions import is_allowed_dingtalk_default_role
from .project_context import DEFAULT_PROJECT_ID

logger = logging.getLogger(__name__)

router = APIRouter()

DEFAULT_DINGTALK_SCOPE = "openid corpid"
DEFAULT_DINGTALK_PROMPT = "consent"
DEFAULT_DINGTALK_AUTHORIZE_URL = "https://login.dingtalk.com/oauth2/auth"
DEFAULT_DINGTALK_API_BASE_URL = "https://api.dingtalk.com"
DEFAULT_SESSION_TTL_SECONDS = 604800  # 7 days
OAUTH_STATE_TTL_SECONDS = 600  # 10 minutes
DINGTALK_HTTP_TIMEOUT_SECONDS = 15.0


class DingtalkConfig(BaseModel):
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    scope: str = DEFAULT_DINGTALK_SCOPE
    prompt: str = DEFAULT_DINGTALK_PROMPT
    authorize_url: str = DEFAULT_DINGTALK_AUTHORIZE_URL
    api_base_url: str = DEFAULT_DINGTALK_API_BASE_URL
    allowed_corp_ids: tuple[str, ...] = ()
    session_ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS

    @property
    def enabled(self) -> bool:
        return bool(self.client_id and self.client_secret and self.redirect_uri)


def load_dingtalk_config() -> DingtalkConfig:
    raw_corps = os.environ.get("DINGTALK_ALLOWED_CORP_IDS", "")
    allowed_corps = tuple(item.strip() for item in raw_corps.split(",") if item.strip())
    raw_ttl = os.environ.get("DINGTALK_SESSION_TTL_SECONDS", "").strip()
    ttl = DEFAULT_SESSION_TTL_SECONDS
    if raw_ttl:
        try:
            parsed = int(raw_ttl)
            if parsed > 0:
                ttl = parsed
        except ValueError:
            pass
    return DingtalkConfig(
        client_id=os.environ.get("DINGTALK_CLIENT_ID", "").strip(),
        client_secret=os.environ.get("DINGTALK_CLIENT_SECRET", "").strip(),
        redirect_uri=os.environ.get("DINGTALK_REDIRECT_URI", "").strip(),
        scope=os.environ.get("DINGTALK_SCOPE", DEFAULT_DINGTALK_SCOPE).strip()
        or DEFAULT_DINGTALK_SCOPE,
        prompt=os.environ.get("DINGTALK_PROMPT", DEFAULT_DINGTALK_PROMPT).strip()
        or DEFAULT_DINGTALK_PROMPT,
        authorize_url=os.environ.get(
            "DINGTALK_AUTHORIZE_URL", DEFAULT_DINGTALK_AUTHORIZE_URL
        )
        .strip()
        .rstrip("/")
        or DEFAULT_DINGTALK_AUTHORIZE_URL,
        api_base_url=os.environ.get(
            "DINGTALK_API_BASE_URL", DEFAULT_DINGTALK_API_BASE_URL
        )
        .strip()
        .rstrip("/")
        or DEFAULT_DINGTALK_API_BASE_URL,
        allowed_corp_ids=allowed_corps,
        session_ttl_seconds=ttl,
    )


class AuthStatusView(BaseModel):
    dingtalk_enabled: bool


class DingtalkStartView(BaseModel):
    authorize_url: str
    state: str


class DingtalkCallbackRequest(BaseModel):
    model_config = {"extra": "forbid"}

    auth_code: str = Field(min_length=1, max_length=512, pattern=r"\S")
    state: str = Field(min_length=1, max_length=256, pattern=r"\S")


class DingtalkLoginView(BaseModel):
    token: str
    user_id: str
    name: str
    role: Literal["user", "admin"]
    avatar_url: str | None = None
    expires_at: UtcDatetime


class McpServiceAccountCreate(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=100, pattern=r"\S")


class McpServiceAccountView(BaseModel):
    id: str
    name: str
    token_prefix: str
    status: Literal["active", "revoked"]
    created_at: UtcDatetime
    last_used_at: UtcDatetime | None = None
    revoked_at: UtcDatetime | None = None


class McpServiceAccountCreated(McpServiceAccountView):
    token: str


def _exchange_dingtalk_access_token(config: DingtalkConfig, auth_code: str) -> str:
    url = f"{config.api_base_url}/v1.0/oauth2/userAccessToken"
    payload = {
        "clientId": config.client_id,
        "clientSecret": config.client_secret,
        "code": auth_code,
        "grantType": "authorization_code",
    }
    try:
        with httpx.Client(timeout=DINGTALK_HTTP_TIMEOUT_SECONDS) as client:
            response = client.post(url, json=payload)
            response.raise_for_status()
            data = response.json()
    except Exception as exc:
        logger.warning("DingTalk userAccessToken exchange failed: %s", exc)
        raise HTTPException(status_code=502, detail="钉钉认证失败") from exc
    access_token = data.get("accessToken") if isinstance(data, dict) else None
    if not isinstance(access_token, str) or not access_token.strip():
        logger.warning("DingTalk userAccessToken response missing accessToken")
        raise HTTPException(status_code=502, detail="钉钉认证失败")
    return access_token


def _fetch_dingtalk_profile(config: DingtalkConfig, access_token: str) -> dict:
    url = f"{config.api_base_url}/v1.0/contact/users/me"
    headers = {"x-acs-dingtalk-access-token": access_token}
    try:
        with httpx.Client(timeout=DINGTALK_HTTP_TIMEOUT_SECONDS) as client:
            response = client.get(url, headers=headers)
            response.raise_for_status()
            data = response.json()
    except Exception as exc:
        logger.warning("DingTalk user profile fetch failed: %s", exc)
        raise HTTPException(status_code=502, detail="钉钉认证失败") from exc
    if not isinstance(data, dict) or not isinstance(data.get("unionId"), str):
        logger.warning("DingTalk user profile missing unionId")
        raise HTTPException(status_code=502, detail="钉钉认证失败")
    return data


def _sa_view(row: McpServiceAccount) -> McpServiceAccountView:
    return McpServiceAccountView(
        id=row.id,
        name=row.name,
        token_prefix=row.token_prefix,
        status="active" if row.status == "active" else "revoked",
        created_at=row.created_at,
        last_used_at=row.last_used_at,
        revoked_at=row.revoked_at,
    )


@router.get("/api/v1/auth/status", response_model=AuthStatusView)
def get_auth_status() -> AuthStatusView:
    return AuthStatusView(dingtalk_enabled=load_dingtalk_config().enabled)


@router.get("/api/v1/auth/dingtalk/start", response_model=DingtalkStartView)
def start_dingtalk_login() -> DingtalkStartView:
    config = load_dingtalk_config()
    if not config.enabled:
        raise HTTPException(status_code=503, detail="钉钉登录未配置")
    state = secrets.token_urlsafe(24)
    now = datetime.now(UTC).replace(tzinfo=None)
    expires_at = now + timedelta(seconds=OAUTH_STATE_TTL_SECONDS)
    with sessions().begin() as db:
        db.query(OAuthState).filter(OAuthState.expires_at <= now).delete()
        db.add(
            OAuthState(
                state=state,
                provider="dingtalk",
                created_at=now,
                expires_at=expires_at,
            )
        )
    query = urlencode(
        {
            "redirect_uri": config.redirect_uri,
            "response_type": "code",
            "client_id": config.client_id,
            "scope": config.scope,
            "prompt": config.prompt,
            "state": state,
        }
    )
    return DingtalkStartView(
        authorize_url=f"{config.authorize_url}?{query}",
        state=state,
    )


@router.post("/api/v1/auth/dingtalk/callback", response_model=DingtalkLoginView)
def dingtalk_callback(body: DingtalkCallbackRequest) -> DingtalkLoginView:
    config = load_dingtalk_config()
    if not config.enabled:
        raise HTTPException(status_code=503, detail="钉钉登录未配置")

    now = datetime.now(UTC).replace(tzinfo=None)
    with sessions().begin() as db:
        state_row = db.get(OAuthState, body.state)
        if state_row is None or state_row.expires_at <= now:
            if state_row is not None:
                db.delete(state_row)
            raise HTTPException(
                status_code=400, detail="无效或已过期的登录状态，请重新登录"
            )
        db.delete(state_row)

    access_token = _exchange_dingtalk_access_token(config, body.auth_code.strip())
    profile = _fetch_dingtalk_profile(config, access_token)

    union_id = str(profile.get("unionId") or "").strip()
    if not union_id:
        raise HTTPException(status_code=502, detail="钉钉认证失败")
    open_id = (
        str(profile["openId"]).strip()
        if isinstance(profile.get("openId"), str) and profile["openId"].strip()
        else None
    )
    nick = (
        str(profile["nick"]).strip()
        if isinstance(profile.get("nick"), str) and profile["nick"].strip()
        else None
    )
    avatar_url = (
        str(profile["avatarUrl"]).strip()
        if isinstance(profile.get("avatarUrl"), str) and profile["avatarUrl"].strip()
        else None
    )
    email = (
        str(profile["email"]).strip()
        if isinstance(profile.get("email"), str) and profile["email"].strip()
        else None
    )
    corp_id = (
        str(profile["corpId"]).strip()
        if isinstance(profile.get("corpId"), str) and profile["corpId"].strip()
        else None
    )

    if config.allowed_corp_ids and corp_id not in config.allowed_corp_ids:
        raise HTTPException(status_code=403, detail="当前企业未授权登录")

    session_token = f"sda_sess_{secrets.token_urlsafe(32)}"
    expires_at = now + timedelta(seconds=config.session_ttl_seconds)

    with sessions()() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        try:
            user = db.query(User).filter(User.dingtalk_union_id == union_id).first()
            if user is None:
                # New DingTalk users start with no roles; admins bind roles in /users.
                user = User(
                    credential_digest=digest(secrets.token_urlsafe(32)),
                    name=nick or "钉钉用户",
                    role="user",
                    status="active",
                    credential_version=1,
                    issued_at=now,
                    last_used_at=now,
                    created_at=now,
                    dingtalk_union_id=union_id,
                    dingtalk_open_id=open_id,
                    dingtalk_corp_id=corp_id,
                    email=email,
                    avatar_url=avatar_url,
                )
                db.add(user)
                db.flush()
                assigned_default_role_id: str | None = None
                default_role_setting = db.get(Setting, "dingtalk_default_role_id")
                if default_role_setting is not None and default_role_setting.value:
                    candidate_role_id = default_role_setting.value.strip()
                    default_role = db.get(Role, candidate_role_id)
                    if default_role is not None and is_allowed_dingtalk_default_role(
                        default_role
                    ):
                        if default_role.scope == "platform":
                            db.add(
                                PlatformRoleBinding(
                                    user_id=user.id,
                                    role_id=default_role.id,
                                    granted_by=None,
                                    created_at=now,
                                )
                            )
                            assigned_default_role_id = default_role.id
                        elif (
                            default_role.scope == "project"
                            and db.get(Project, DEFAULT_PROJECT_ID) is not None
                        ):
                            db.add(
                                ProjectRoleBinding(
                                    project_id=DEFAULT_PROJECT_ID,
                                    user_id=user.id,
                                    role_id=default_role.id,
                                    granted_by=None,
                                    created_at=now,
                                )
                            )
                            assigned_default_role_id = default_role.id
                db.add(
                    UserAudit(
                        actor_id=user.id,
                        target_user_id=user.id,
                        action="user.dingtalk_register",
                        detail=json.dumps(
                            {
                                "name": user.name,
                                "corp_id": corp_id,
                                "email": email,
                                "default_role_id": assigned_default_role_id,
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                        created_at=now,
                    )
                )
            else:
                if nick:
                    user.name = nick
                if open_id:
                    user.dingtalk_open_id = open_id
                if corp_id:
                    user.dingtalk_corp_id = corp_id
                if email:
                    user.email = email
                if avatar_url:
                    user.avatar_url = avatar_url
                if user.status != "active":
                    db.rollback()
                    raise HTTPException(status_code=403, detail="用户已被停用")
                user.last_used_at = now

            db.add(
                UserSession(
                    user_id=user.id,
                    token_digest=digest(session_token),
                    credential_version=user.credential_version,
                    auth_method="dingtalk",
                    created_at=now,
                    expires_at=expires_at,
                    last_used_at=now,
                )
            )
            result = DingtalkLoginView(
                token=session_token,
                user_id=user.id,
                name=user.name,
                role="admin" if user.role == "admin" else "user",
                avatar_url=user.avatar_url,
                expires_at=expires_at,
            )
            db.commit()
            return result
        except HTTPException:
            if db.in_transaction():
                db.rollback()
            raise
        except Exception:
            if db.in_transaction():
                db.rollback()
            raise


@router.post("/api/v1/auth/logout", status_code=204)
def logout_session(
    requester: Annotated[Requester, Depends(current_requester)],
) -> Response:
    if requester.credential_type == "session":
        now = datetime.now(UTC).replace(tzinfo=None)
        token_digest = digest(requester.token)
        with sessions().begin() as db:
            session = (
                db.query(UserSession)
                .filter(
                    UserSession.token_digest == token_digest,
                    UserSession.user_id == requester.id,
                    UserSession.revoked_at.is_(None),
                )
                .first()
            )
            if session is not None:
                session.revoked_at = now
    return Response(status_code=204)


@router.get("/api/v1/me/mcp-sa", response_model=list[McpServiceAccountView])
def list_my_mcp_service_accounts(
    requester: Annotated[Requester, Depends(current_requester)],
) -> list[McpServiceAccountView]:
    with sessions()() as db:
        rows = (
            db.query(McpServiceAccount)
            .filter(McpServiceAccount.user_id == requester.id)
            .order_by(McpServiceAccount.created_at.desc())
            .all()
        )
        return [_sa_view(row) for row in rows]


@router.post(
    "/api/v1/me/mcp-sa",
    response_model=McpServiceAccountCreated,
    status_code=201,
)
def create_my_mcp_service_account(
    body: McpServiceAccountCreate,
    requester: Annotated[Requester, Depends(current_requester)],
) -> McpServiceAccountCreated:
    plaintext = f"sda_sa_{secrets.token_urlsafe(32)}"
    now = datetime.now(UTC).replace(tzinfo=None)
    clean_name = body.name.strip()
    with sessions().begin() as db:
        row = McpServiceAccount(
            user_id=requester.id,
            name=clean_name,
            token_digest=digest(plaintext),
            token_prefix=plaintext[:14],
            status="active",
            created_at=now,
        )
        db.add(row)
        db.flush()
        view = _sa_view(row)
        return McpServiceAccountCreated(**view.model_dump(), token=plaintext)


@router.delete("/api/v1/me/mcp-sa/{sa_id}", status_code=204)
def revoke_my_mcp_service_account(
    sa_id: str,
    requester: Annotated[Requester, Depends(current_requester)],
) -> Response:
    now = datetime.now(UTC).replace(tzinfo=None)
    with sessions().begin() as db:
        row = (
            db.query(McpServiceAccount)
            .filter(
                McpServiceAccount.id == sa_id,
                McpServiceAccount.user_id == requester.id,
            )
            .first()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="MCP SA not found")
        if row.status != "revoked":
            row.status = "revoked"
            row.revoked_at = now
    return Response(status_code=204)
