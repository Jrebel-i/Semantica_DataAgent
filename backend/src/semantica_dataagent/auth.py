import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .db import (
    AgentCredential,
    Conversation,
    McpServiceAccount,
    Project,
    Turn,
    User,
    UserSession,
    digest,
    sessions,
)
from .project_context import ARCHIVED_DETAIL, project_is_frozen

bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Requester:
    id: str
    role: str
    token: str
    project_id: str | None = None
    credential_type: str = "user"
    allowed_tools: frozenset[str] | None = None
    generation: str | None = None


def _authenticated(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    *,
    track_usage: bool = True,
) -> Requester:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=401,
            detail="Invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token_digest = digest(credentials.credentials)
    now = datetime.now(UTC).replace(tzinfo=None)
    with sessions().begin() as db:
        user = db.query(User).filter(User.credential_digest == token_digest).first()
        if user is not None:
            if user.status != "active":
                raise HTTPException(
                    status_code=401,
                    detail="Invalid token",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if track_usage and (
                user.last_used_at is None
                or user.last_used_at < now - timedelta(minutes=1)
            ):
                user.last_used_at = now
            return Requester(
                id=user.id,
                role=user.role,
                token=credentials.credentials,
                credential_type="user",
            )
        session = (
            db.query(UserSession)
            .filter(UserSession.token_digest == token_digest)
            .first()
        )
        if (
            session is None
            or session.revoked_at is not None
            or session.expires_at <= now
        ):
            raise HTTPException(
                status_code=401,
                detail="Invalid token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        user = db.get(User, session.user_id)
        if user is None or user.status != "active":
            raise HTTPException(
                status_code=401,
                detail="Invalid token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if track_usage and (
            session.last_used_at is None
            or session.last_used_at < now - timedelta(minutes=1)
        ):
            session.last_used_at = now
        if track_usage and (
            user.last_used_at is None or user.last_used_at < now - timedelta(minutes=1)
        ):
            user.last_used_at = now
        return Requester(
            id=user.id,
            role=user.role,
            token=credentials.credentials,
            credential_type="session",
        )


def verify_active_user_credential(db, requester: Requester) -> User | None:
    """Re-verify that requester's active credential still matches an active user."""
    user = db.get(User, requester.id)
    if user is None or user.status != "active":
        return None
    token_digest = digest(requester.token)
    if user.credential_digest == token_digest:
        return user
    now = datetime.now(UTC).replace(tzinfo=None)
    session = (
        db.query(UserSession)
        .filter(
            UserSession.token_digest == token_digest,
            UserSession.user_id == user.id,
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > now,
        )
        .first()
    )
    if session is not None:
        return user
    if requester.credential_type == "mcp_sa":
        sa = (
            db.query(McpServiceAccount)
            .filter(
                McpServiceAccount.token_digest == token_digest,
                McpServiceAccount.user_id == user.id,
                McpServiceAccount.status == "active",
            )
            .first()
        )
        if sa is not None:
            return user
    return None


def issue_agent_credential(
    owner_id: str,
    conversation_id: str,
    turn_id: int,
    project_id: str = "default",
) -> str:
    if project_is_frozen(project_id):
        raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)
    token = secrets.token_urlsafe(32)
    with sessions().begin() as db:
        owner = db.get(User, owner_id)
        if owner is None or owner.status != "active":
            raise HTTPException(status_code=401, detail="Invalid token")
        conversation = db.get(Conversation, conversation_id)
        turn = db.get(Turn, turn_id)
        if (
            conversation is None
            or conversation.owner_id != owner_id
            or turn is None
            or turn.conversation_id != conversation_id
            or turn.status != "running"
        ):
            raise HTTPException(409, "Agent turn is not running")
        db.query(AgentCredential).filter_by(turn_id=turn_id).delete()
        db.add(
            AgentCredential(
                digest=digest(token),
                owner_id=owner_id,
                conversation_id=conversation_id,
                turn_id=turn_id,
                project_id=project_id,
                credential_version=owner.credential_version,
            )
        )
    return token


def authenticate_mcp(credentials, conversation_id, turn_id) -> Requester:
    try:
        return _authenticated(credentials)
    except HTTPException:
        pass
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(401, "Invalid token")
    token_digest = digest(credentials.credentials)
    now = datetime.now(UTC).replace(tzinfo=None)
    with sessions().begin() as db:
        sa = (
            db.query(McpServiceAccount)
            .filter(
                McpServiceAccount.token_digest == token_digest,
                McpServiceAccount.status == "active",
            )
            .first()
        )
        if sa is not None:
            owner = db.get(User, sa.user_id)
            if owner is None or owner.status != "active":
                raise HTTPException(401, "Invalid token")
            if sa.last_used_at is None or sa.last_used_at < now - timedelta(minutes=1):
                sa.last_used_at = now
            if owner.last_used_at is None or owner.last_used_at < now - timedelta(
                minutes=1
            ):
                owner.last_used_at = now
            return Requester(
                id=owner.id,
                role=owner.role,
                token=credentials.credentials,
                credential_type="mcp_sa",
            )
        scoped = db.get(AgentCredential, token_digest)
        if scoped is not None:
            if (
                scoped.conversation_id != conversation_id
                or str(scoped.turn_id) != turn_id
            ):
                raise HTTPException(401, "Invalid token")
            turn = db.get(Turn, scoped.turn_id)
            owner = db.get(User, scoped.owner_id)
            if project_is_frozen(scoped.project_id):
                raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)
            if (
                turn is None
                or turn.status != "running"
                or turn.conversation_id != conversation_id
                or owner is None
                or owner.status != "active"
                or owner.credential_version != scoped.credential_version
            ):
                raise HTTPException(401, "Invalid token")
            return Requester(
                id=owner.id,
                role=owner.role,
                token=credentials.credentials,
                project_id=scoped.project_id,
                credential_type="agent",
            )
        from .mcp_context import resolve_eval_credential

        eval_cred = resolve_eval_credential(credentials.credentials)
        if eval_cred is not None:
            if db.get(Project, eval_cred.project_id) is None:
                raise HTTPException(401, "Invalid token")
            if project_is_frozen(eval_cred.project_id):
                raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)
            return Requester(
                id=eval_cred.id,
                role="eval",
                token=credentials.credentials,
                project_id=eval_cred.project_id,
                credential_type="eval",
                allowed_tools=eval_cred.allowed_tools,
                generation=eval_cred.generation,
            )
        raise HTTPException(401, "Invalid token")


def current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> str:
    return _authenticated(credentials).role


def current_requester(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Requester:
    return _authenticated(credentials)


def read_only_requester(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Requester:
    return _authenticated(credentials, track_usage=False)


def admin(requester: Annotated[Requester, Depends(current_requester)]) -> str:
    from .permissions import is_active_platform_admin

    with sessions()() as db:
        if not is_active_platform_admin(db, requester.id):
            raise HTTPException(status_code=403, detail="Admin required")
    return requester.role


def admin_requester(
    requester: Annotated[Requester, Depends(current_requester)],
) -> Requester:
    from .permissions import is_active_platform_admin

    with sessions()() as db:
        if not is_active_platform_admin(db, requester.id):
            raise HTTPException(status_code=403, detail="Admin required")
    return requester


_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_SALT_BYTES = 16


def hash_password(password: str) -> str:
    """Hash a password with scrypt and a random 16-byte salt."""
    salt = secrets.token_bytes(_SCRYPT_SALT_BYTES)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against a stored scrypt hash in constant time."""
    if not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    if n <= 1 or r <= 0 or p <= 0 or len(salt) < 16 or not expected:
        return False
    try:
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
        )
    except (ValueError, MemoryError):
        return False
    return hmac.compare_digest(actual, expected)
