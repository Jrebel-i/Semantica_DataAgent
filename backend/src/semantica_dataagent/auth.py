import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import update

from .db import (
    AgentCredential,
    Conversation,
    Project,
    Token,
    Turn,
    User,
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
) -> Requester:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=401,
            detail="Invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token_digest = digest(credentials.credentials)
    with sessions().begin() as db:
        user = db.query(User).filter(User.credential_digest == token_digest).first()
        if user is None or user.status != "active":
            raise HTTPException(
                status_code=401,
                detail="Invalid token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        now = datetime.now(UTC).replace(tzinfo=None)
        if user.last_used_at is None or user.last_used_at < now - timedelta(minutes=1):
            user.last_used_at = now
            db.execute(
                update(Token).where(Token.id == user.id).values(last_used_at=now)
            )
        return Requester(id=user.id, role=user.role, token=credentials.credentials)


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
    with sessions()() as db:
        scoped = db.get(AgentCredential, digest(credentials.credentials))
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
