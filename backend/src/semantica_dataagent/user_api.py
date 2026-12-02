"""Platform user management and strict 1:1 login credential lifecycle."""

from __future__ import annotations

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
    digest,
    sessions,
)
from .permissions import ensure_explicit_project_managers_remain
from .project_api import ensure_default_project_member

router = APIRouter()


class AdminUserProjectInput(BaseModel):
    model_config = {"extra": "forbid"}

    project_id: str
    role: Literal["admin", "member"]


class AdminUserProjectView(BaseModel):
    project_id: str
    role: Literal["admin", "member"]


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
        db.query(User)
        .filter(
            User.role == "admin",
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
            db.commit()
        except Exception:
            db.rollback()
            raise
    record_audit_event(
        actor=actor,
        action="user.create",
        target_type="user",
        target_id=view.id,
        details={
            "role": view.role,
            "status": view.status,
            "credential_version": view.credential_version,
        },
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
            db.commit()
        except Exception:
            db.rollback()
            raise
    record_audit_event(
        actor=actor,
        action="user.reset_token",
        target_type="user",
        target_id=view.id,
        details={"credential_version": view.credential_version},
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
            row = db.get(User, user_id)
            if row is None:
                raise HTTPException(status_code=404, detail=not_found_detail)
            if row.status == "active" and row.role == "admin":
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
            db.commit()
        except Exception:
            db.rollback()
            raise
    record_audit_event(
        actor=actor,
        action="user.disable",
        target_type="user",
        target_id=view.id,
        details={
            "status": view.status,
            "credential_version": view.credential_version,
        },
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
            db.commit()
        except Exception:
            db.rollback()
            raise
    record_audit_event(
        actor=actor,
        action="user.restore",
        target_type="user",
        target_id=view.id,
        details={
            "status": view.status,
            "credential_version": view.credential_version,
        },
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
            if row.status == "active" and row.role == "admin" and not has_admin_now:
                ensure_active_admin_remains(
                    db,
                    excluding_user_id=row.id,
                    detail="Cannot remove the last active platform admin role",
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
            db.commit()
        except Exception:
            db.rollback()
            raise
    record_audit_event(
        actor=actor,
        action="user.platform_roles",
        target_type="user",
        target_id=view.id,
        details={"role_ids": target_role_ids},
    )
    return view
