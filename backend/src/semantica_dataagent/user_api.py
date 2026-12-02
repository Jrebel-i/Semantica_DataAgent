"""Platform user management and strict 1:1 login credential lifecycle."""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text

from .api_time import UtcDatetime
from .audit_log import record_audit_event
from .auth import Requester, admin_requester
from .db import (
    PlatformRoleBinding,
    Project,
    ProjectMember,
    ProjectRoleBinding,
    RevokedCredentialDigest,
    Role,
    Token,
    User,
    UserAudit,
    digest,
    sessions,
)
from .permissions import (
    ensure_explicit_project_managers_remain,
    is_active_platform_admin,
    role_permissions,
)
from .project_api import ensure_default_project_member

router = APIRouter()


class AdminUserProjectInput(BaseModel):
    model_config = {"extra": "forbid"}

    project_id: str
    role: Literal["admin", "member"]


class AdminUserProjectView(BaseModel):
    project_id: str
    role: Literal["admin", "member"]


class AdminUserProjectBindingView(BaseModel):
    project_id: str
    role_ids: list[str]
    compat_role: Literal["admin", "member"]


class AdminUserCreate(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=200, pattern=r"\S")
    role: Literal["user", "admin"] = "user"
    projects: list[AdminUserProjectInput] | None = None


class AdminUserView(BaseModel):
    id: str
    name: str
    role: Literal["user", "admin"]
    status: Literal["active", "disabled"]
    credential_version: int
    issued_at: UtcDatetime
    last_used_at: UtcDatetime | None
    created_at: UtcDatetime
    projects: list[AdminUserProjectView]
    platform_role_ids: list[str]
    project_bindings: list[AdminUserProjectBindingView]


class AdminUserIssued(AdminUserView):
    token: str


class CredentialVersionRequest(BaseModel):
    model_config = {"extra": "forbid"}

    expected_credential_version: int = Field(ge=1)


class UserPlatformRolesUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    role_ids: list[str]


def _sync_compat_token(db, user: User) -> None:
    """Keep the legacy ``tokens`` mirror aligned with the authoritative ``users`` row."""
    db.query(Token).filter_by(id=user.id).delete()
    db.add(
        Token(
            id=user.id,
            digest=user.credential_digest,
            name=user.name,
            role=user.role,
            created_at=user.created_at,
            last_used_at=user.last_used_at,
            revoked=user.status != "active",
        )
    )


def _actor_id(actor: Requester | str) -> str:
    return actor.id if isinstance(actor, Requester) else str(actor)


def _record_user_audit_in_tx(
    db,
    *,
    actor: Requester | str,
    target_user_id: str,
    action: str,
    detail: dict,
    created_at: datetime | None = None,
) -> dict:
    """Persist a user audit event in the active write transaction and return its committed payload."""
    ts = created_at or datetime.now(UTC)
    payload = dict(detail)
    row = UserAudit(
        actor_id=_actor_id(actor),
        target_user_id=target_user_id,
        action=action,
        detail=json.dumps(payload, ensure_ascii=False, sort_keys=True),
        created_at=ts,
    )
    db.add(row)
    db.flush()
    return {
        "audit_id": row.id,
        "action": action,
        "target_user_id": target_user_id,
        "detail": payload,
    }


def _reverify_platform_admin_actor(db, actor: Requester | str) -> None:
    """Re-verify live platform admin authorization inside a ``BEGIN IMMEDIATE`` transaction."""
    if not isinstance(actor, Requester):
        return
    caller = db.get(User, actor.id)
    if caller is None or caller.status != "active":
        raise HTTPException(status_code=401, detail="Invalid token")
    if not is_active_platform_admin(db, caller.id):
        raise HTTPException(status_code=403, detail="Admin required")


def ensure_active_admin_remains(
    db,
    *,
    excluding_user_id: str,
    detail: str = "Cannot disable the last active admin user",
) -> None:
    """Enforce that at least one active platform admin remains after a mutation.

    Callers MUST hold a SQLite ``BEGIN IMMEDIATE`` write lock before calling
    this helper so concurrent disable/revoke/role-change transactions serialize.
    """
    remaining = (
        db.query(User.id)
        .join(PlatformRoleBinding, PlatformRoleBinding.user_id == User.id)
        .filter(
            PlatformRoleBinding.role_id == "platform_admin",
            User.status == "active",
            User.id != excluding_user_id,
        )
        .count()
    )
    if remaining < 1:
        raise HTTPException(status_code=409, detail=detail)


def user_view(db, row: User) -> AdminUserView:
    projects = [
        AdminUserProjectView(project_id=member.project_id, role=member.role)
        for member in db.query(ProjectMember)
        .filter(ProjectMember.token_id == row.id)
        .order_by(ProjectMember.project_id)
        .all()
    ]
    platform_role_ids = sorted(
        item[0]
        for item in db.query(PlatformRoleBinding.role_id)
        .filter(PlatformRoleBinding.user_id == row.id)
        .all()
    )
    by_project: dict[str, list[str]] = {}
    for project_id, role_id in (
        db.query(ProjectRoleBinding.project_id, ProjectRoleBinding.role_id)
        .filter(ProjectRoleBinding.user_id == row.id)
        .order_by(ProjectRoleBinding.project_id, ProjectRoleBinding.role_id)
        .all()
    ):
        by_project.setdefault(project_id, []).append(role_id)
    role_ids_needed = {rid for rids in by_project.values() for rid in rids}
    roles_by_id = (
        {r.id: r for r in db.query(Role).filter(Role.id.in_(role_ids_needed)).all()}
        if role_ids_needed
        else {}
    )
    project_bindings = []
    for project_id in sorted(by_project):
        rids = sorted(set(by_project[project_id]))
        compat: Literal["admin", "member"] = (
            "admin"
            if any(
                rid in roles_by_id
                and "member.manage" in role_permissions(roles_by_id[rid])
                for rid in rids
            )
            else "member"
        )
        project_bindings.append(
            AdminUserProjectBindingView(
                project_id=project_id,
                role_ids=rids,
                compat_role=compat,
            )
        )
    return AdminUserView(
        id=row.id,
        name=row.name,
        role=row.role,
        status=row.status,
        credential_version=row.credential_version,
        issued_at=row.issued_at,
        last_used_at=row.last_used_at,
        created_at=row.created_at,
        projects=projects,
        platform_role_ids=platform_role_ids,
        project_bindings=project_bindings,
    )


def create_user_tx(
    *,
    name: str,
    role: Literal["user", "admin"],
    projects: list[AdminUserProjectInput] | None,
    actor: Requester | str,
) -> AdminUserIssued:
    plaintext = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    with sessions()() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        try:
            _reverify_platform_admin_actor(db, actor)
            row = User(
                credential_digest=digest(plaintext),
                name=name,
                role=role,
                status="active",
                credential_version=1,
                issued_at=now,
                last_used_at=None,
                created_at=now,
            )
            db.add(row)
            db.flush()
            if role == "user":
                if projects is None:
                    ensure_default_project_member(db, row)
                else:
                    requested: set[str] = set()
                    for item in projects:
                        if item.project_id in requested:
                            raise HTTPException(
                                status_code=422,
                                detail="Duplicate project in token membership",
                            )
                        requested.add(item.project_id)
                        if db.get(Project, item.project_id) is None:
                            raise HTTPException(
                                status_code=422,
                                detail=f"Project not found: {item.project_id}",
                            )
                        db.add(
                            ProjectMember(
                                project_id=item.project_id,
                                token_id=row.id,
                                role=item.role,
                            )
                        )
            _sync_compat_token(db, row)
            view = user_view(db, row)
            audit_event = _record_user_audit_in_tx(
                db,
                actor=actor,
                target_user_id=view.id,
                action="user.create",
                detail={
                    "role": view.role,
                    "status": view.status,
                    "credential_version": view.credential_version,
                },
                created_at=now,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
    record_audit_event(
        actor=actor,
        action=audit_event["action"],
        target_type="user",
        target_id=audit_event["target_user_id"],
        details={**audit_event["detail"], "audit_id": audit_event["audit_id"]},
    )
    return AdminUserIssued(**view.model_dump(), token=plaintext)


def reset_user_token_tx(
    *,
    user_id: str,
    expected_credential_version: int,
    actor: Requester | str,
) -> AdminUserIssued:
    plaintext = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    with sessions()() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        try:
            _reverify_platform_admin_actor(db, actor)
            row = db.get(User, user_id)
            if row is None:
                raise HTTPException(status_code=404, detail="User not found")
            if row.status != "active":
                raise HTTPException(
                    status_code=409,
                    detail="User is disabled; restore the user to issue a new token",
                )
            if row.credential_version != expected_credential_version:
                raise HTTPException(
                    status_code=409,
                    detail="Credential version conflict",
                )
            old_digest = row.credential_digest
            old_version = row.credential_version
            db.add(
                RevokedCredentialDigest(
                    digest=old_digest,
                    user_id=row.id,
                    credential_version=old_version,
                    revoked_at=now,
                )
            )
            row.credential_digest = digest(plaintext)
            row.credential_version = old_version + 1
            row.issued_at = now
            db.flush()
            _sync_compat_token(db, row)
            view = user_view(db, row)
            audit_event = _record_user_audit_in_tx(
                db,
                actor=actor,
                target_user_id=view.id,
                action="user.reset_token",
                detail={"credential_version": view.credential_version},
                created_at=now,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
    record_audit_event(
        actor=actor,
        action=audit_event["action"],
        target_type="user",
        target_id=audit_event["target_user_id"],
        details={**audit_event["detail"], "audit_id": audit_event["audit_id"]},
    )
    return AdminUserIssued(**view.model_dump(), token=plaintext)


def disable_user_tx(
    *,
    user_id: str,
    actor: Requester | str,
    not_found_detail: str = "User not found",
    last_admin_detail: str = "Cannot disable the last active admin user",
) -> AdminUserView:
    with sessions()() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        try:
            _reverify_platform_admin_actor(db, actor)
            row = db.get(User, user_id)
            if row is None:
                raise HTTPException(status_code=404, detail=not_found_detail)
            if is_active_platform_admin(db, row.id):
                ensure_active_admin_remains(
                    db,
                    excluding_user_id=row.id,
                    detail=last_admin_detail,
                )
            if row.status == "active":
                bound_projects = [
                    item[0]
                    for item in db.query(ProjectRoleBinding.project_id)
                    .filter(ProjectRoleBinding.user_id == row.id)
                    .distinct()
                    .all()
                ]
                if bound_projects:
                    ensure_explicit_project_managers_remain(
                        db,
                        bound_projects,
                        excluding_user_id=row.id,
                    )
            row.status = "disabled"
            db.flush()
            _sync_compat_token(db, row)
            view = user_view(db, row)
            audit_event = _record_user_audit_in_tx(
                db,
                actor=actor,
                target_user_id=view.id,
                action="user.disable",
                detail={
                    "status": view.status,
                    "credential_version": view.credential_version,
                },
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
    record_audit_event(
        actor=actor,
        action=audit_event["action"],
        target_type="user",
        target_id=audit_event["target_user_id"],
        details={**audit_event["detail"], "audit_id": audit_event["audit_id"]},
    )
    return view


def restore_user_tx(
    *,
    user_id: str,
    expected_credential_version: int,
    actor: Requester | str,
) -> AdminUserIssued:
    plaintext = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    with sessions()() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        try:
            _reverify_platform_admin_actor(db, actor)
            row = db.get(User, user_id)
            if row is None:
                raise HTTPException(status_code=404, detail="User not found")
            if row.status != "disabled":
                raise HTTPException(status_code=409, detail="User is already active")
            if row.credential_version != expected_credential_version:
                raise HTTPException(
                    status_code=409,
                    detail="Credential version conflict",
                )
            old_digest = row.credential_digest
            old_version = row.credential_version
            db.add(
                RevokedCredentialDigest(
                    digest=old_digest,
                    user_id=row.id,
                    credential_version=old_version,
                    revoked_at=now,
                )
            )
            row.status = "active"
            row.credential_digest = digest(plaintext)
            row.credential_version = old_version + 1
            row.issued_at = now
            db.flush()
            _sync_compat_token(db, row)
            view = user_view(db, row)
            audit_event = _record_user_audit_in_tx(
                db,
                actor=actor,
                target_user_id=view.id,
                action="user.restore",
                detail={
                    "status": view.status,
                    "credential_version": view.credential_version,
                },
                created_at=now,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
    record_audit_event(
        actor=actor,
        action=audit_event["action"],
        target_type="user",
        target_id=audit_event["target_user_id"],
        details={**audit_event["detail"], "audit_id": audit_event["audit_id"]},
    )
    return AdminUserIssued(**view.model_dump(), token=plaintext)


@router.get("/api/v1/admin/users", response_model=list[AdminUserView])
def list_admin_users(_: Annotated[Requester, Depends(admin_requester)]):
    with sessions()() as db:
        return [
            user_view(db, row)
            for row in db.query(User).order_by(User.created_at, User.id).all()
        ]


@router.get("/api/v1/admin/users/{user_id}", response_model=AdminUserView)
def get_admin_user(
    user_id: str,
    _: Annotated[Requester, Depends(admin_requester)],
):
    with sessions()() as db:
        row = db.get(User, user_id)
        if row is None:
            raise HTTPException(status_code=404, detail="User not found")
        return user_view(db, row)


@router.post("/api/v1/admin/users", response_model=AdminUserIssued, status_code=201)
def create_admin_user(
    body: AdminUserCreate,
    actor: Annotated[Requester, Depends(admin_requester)],
):
    return create_user_tx(
        name=body.name,
        role=body.role,
        projects=body.projects,
        actor=actor,
    )


@router.post(
    "/api/v1/admin/users/{user_id}/reset-token",
    response_model=AdminUserIssued,
)
def reset_admin_user_token(
    user_id: str,
    body: CredentialVersionRequest,
    actor: Annotated[Requester, Depends(admin_requester)],
):
    return reset_user_token_tx(
        user_id=user_id,
        expected_credential_version=body.expected_credential_version,
        actor=actor,
    )


@router.post(
    "/api/v1/admin/users/{user_id}/disable",
    response_model=AdminUserView,
)
def disable_admin_user(
    user_id: str,
    actor: Annotated[Requester, Depends(admin_requester)],
):
    return disable_user_tx(user_id=user_id, actor=actor)


@router.post(
    "/api/v1/admin/users/{user_id}/restore",
    response_model=AdminUserIssued,
)
def restore_admin_user(
    user_id: str,
    body: CredentialVersionRequest,
    actor: Annotated[Requester, Depends(admin_requester)],
):
    return restore_user_tx(
        user_id=user_id,
        expected_credential_version=body.expected_credential_version,
        actor=actor,
    )


@router.put(
    "/api/v1/admin/users/{user_id}/roles",
    response_model=AdminUserView,
)
def set_admin_user_platform_roles(
    user_id: str,
    body: UserPlatformRolesUpdate,
    actor: Annotated[Requester, Depends(admin_requester)],
):
    target_role_ids = sorted(set(body.role_ids))
    with sessions()() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        try:
            _reverify_platform_admin_actor(db, actor)
            row = db.get(User, user_id)
            if row is None:
                raise HTTPException(status_code=404, detail="User not found")
            for role_id in target_role_ids:
                role = db.get(Role, role_id)
                if role is None:
                    raise HTTPException(
                        status_code=422, detail=f"Unknown role: {role_id}"
                    )
                if role.scope != "platform":
                    raise HTTPException(
                        status_code=422,
                        detail="Only platform-scoped roles can be bound at platform level",
                    )
            has_admin_now = "platform_admin" in target_role_ids
            if is_active_platform_admin(db, row.id) and not has_admin_now:
                ensure_active_admin_remains(
                    db,
                    excluding_user_id=row.id,
                    detail="Cannot remove the last active platform admin role",
                )
            if row.status == "active":
                bound_projects = [
                    item[0]
                    for item in db.query(ProjectRoleBinding.project_id)
                    .filter(ProjectRoleBinding.user_id == row.id)
                    .distinct()
                    .all()
                ]
                if bound_projects:
                    ensure_explicit_project_managers_remain(
                        db,
                        bound_projects,
                        platform_role_ids_override={row.id: frozenset(target_role_ids)},
                    )
            row.role = "admin" if has_admin_now else "user"
            db.flush()
            db.query(PlatformRoleBinding).filter(
                PlatformRoleBinding.user_id == row.id
            ).delete(synchronize_session=False)
            for role_id in target_role_ids:
                db.add(
                    PlatformRoleBinding(
                        user_id=row.id,
                        role_id=role_id,
                        granted_by=actor.id,
                    )
                )
            _sync_compat_token(db, row)
            view = user_view(db, row)
            audit_event = _record_user_audit_in_tx(
                db,
                actor=actor,
                target_user_id=view.id,
                action="user.roles_update",
                detail={"role_ids": target_role_ids},
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
    record_audit_event(
        actor=actor,
        action=audit_event["action"],
        target_type="user",
        target_id=audit_event["target_user_id"],
        details={**audit_event["detail"], "audit_id": audit_event["audit_id"]},
    )
    return view
