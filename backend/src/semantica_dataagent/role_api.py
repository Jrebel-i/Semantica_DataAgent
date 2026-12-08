"""Role catalog for platform administrators (``/api/v1/admin/roles``)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import text

from .api_time import UtcDatetime
from .audit_log import record_audit_event
from .auth import Requester, admin_requester
from .db import PlatformRoleBinding, ProjectRoleBinding, Role, Setting, User, sessions
from .permissions import (
    MCP_TOOL_PERMISSIONS,
    PERMISSION_POINTS,
    delegatable_permissions,
    ensure_explicit_project_managers_remain,
    is_active_platform_admin,
    registered_mcp_tools,
    role_mcp_tools,
    role_permissions,
    validate_role_mcp_tools,
    validate_role_permissions,
)

router = APIRouter()


class PermissionPointView(BaseModel):
    id: str
    label: str
    scope: Literal["platform", "project"]
    write: bool
    project_types: list[str] | None


class McpToolView(BaseModel):
    name: str
    description: str
    permission: str | None
    project_types: list[str] | None


class RoleView(BaseModel):
    id: str
    name: str
    scope: Literal["platform", "project"]
    preset: bool
    delegatable: bool
    permissions: list[str]
    mcp_tools: list[str]
    created_at: UtcDatetime
    updated_at: UtcDatetime


class RoleCatalog(BaseModel):
    roles: list[RoleView]
    permissions: list[PermissionPointView]
    mcp_tools: list[McpToolView]


class RoleCreate(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=100, pattern=r"\S")
    scope: Literal["platform", "project"] = "project"
    delegatable: bool = False
    permissions: list[str]
    mcp_tools: list[str] | None = None


class RoleUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    name: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"\S")
    delegatable: bool | None = None
    permissions: list[str] | None = None
    mcp_tools: list[str] | None = None


def role_view(row: Role) -> RoleView:
    return RoleView(
        id=row.id,
        name=row.name,
        scope=row.scope,
        preset=row.preset,
        delegatable=row.delegatable,
        permissions=sorted(role_permissions(row)),
        mcp_tools=sorted(role_mcp_tools(row)),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def delegation_conflicts(db, role: Role, new_permissions: set[str]) -> list[dict]:
    """Existing project delegations that the expanded role would push out of bounds.

    A delegation is a project binding of ``role`` granted by a non-admin user.
    Delegation capability is evaluated only in the binding's own project.
    """
    if role.scope != "project":
        return []
    old = set(role_permissions(role))
    expanded = new_permissions - old
    if not expanded:
        return []
    conflicts: list[dict] = []
    bindings = (
        db.query(ProjectRoleBinding)
        .filter(
            ProjectRoleBinding.role_id == role.id,
            ProjectRoleBinding.granted_by.is_not(None),
        )
        .all()
    )
    for binding in bindings:
        if is_active_platform_admin(db, binding.granted_by):
            continue
        allowed = delegatable_permissions(db, binding.granted_by, binding.project_id)
        excess = sorted(expanded - allowed)
        if excess:
            conflicts.append(
                {
                    "project_id": binding.project_id,
                    "user_id": binding.user_id,
                    "granted_by": binding.granted_by,
                    "excess_permissions": excess,
                }
            )
    return conflicts


@router.get("/api/v1/admin/roles", response_model=RoleCatalog)
def list_roles(_: Annotated[Requester, Depends(admin_requester)]):
    tools = registered_mcp_tools()
    with sessions()() as db:
        rows = db.query(Role).order_by(Role.preset.desc(), Role.name, Role.id).all()
        return RoleCatalog(
            roles=[role_view(row) for row in rows],
            permissions=[
                PermissionPointView(
                    id=point.id,
                    label=point.label,
                    scope=point.scope,
                    write=point.write,
                    project_types=sorted(point.project_types)
                    if point.project_types
                    else None,
                )
                for point in PERMISSION_POINTS
            ],
            mcp_tools=[
                McpToolView(
                    name=tool.name,
                    description=tool.description,
                    permission=tool.permission,
                    project_types=sorted(tool.project_types)
                    if tool.project_types
                    else None,
                )
                for tool in sorted(tools.values(), key=lambda item: item.name)
            ],
        )


@router.get("/api/v1/admin/roles/{role_id}", response_model=RoleView)
def get_role(role_id: str, _: Annotated[Requester, Depends(admin_requester)]):
    with sessions()() as db:
        row = db.get(Role, role_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Role not found")
        return role_view(row)


def _reverify_platform_admin_actor(db, actor: Requester) -> None:
    caller = db.get(User, actor.id)
    if caller is None or caller.status != "active":
        raise HTTPException(status_code=401, detail="Invalid token")
    if not is_active_platform_admin(db, caller.id):
        raise HTTPException(status_code=403, detail="Admin required")


@router.post("/api/v1/admin/roles", response_model=RoleView, status_code=201)
def create_role(
    body: RoleCreate, actor: Annotated[Requester, Depends(admin_requester)]
):
    permissions = validate_role_permissions(body.scope, body.permissions)
    if body.mcp_tools is None:
        perm_set = set(permissions)
        mcp_tools = sorted(
            name for name, perm in MCP_TOOL_PERMISSIONS.items() if perm in perm_set
        )
    else:
        mcp_tools = validate_role_mcp_tools(body.mcp_tools)
    now = datetime.now(UTC)
    with sessions()() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        try:
            _reverify_platform_admin_actor(db, actor)
            if db.query(Role).filter(Role.name == body.name).first() is not None:
                raise HTTPException(status_code=409, detail="Role name already exists")
            row = Role(
                id=f"custom_{uuid.uuid4().hex}",
                name=body.name,
                scope=body.scope,
                preset=False,
                delegatable=body.delegatable if body.scope == "project" else False,
                permissions=json.dumps(permissions),
                mcp_tools=json.dumps(mcp_tools),
                created_at=now,
                updated_at=now,
            )
            db.add(row)
            db.flush()
            view = role_view(row)
            db.commit()
        except Exception:
            db.rollback()
            raise
    record_audit_event(
        actor=actor, action="role.create", target_type="role", target_id=view.id
    )
    return view


@router.patch("/api/v1/admin/roles/{role_id}", response_model=RoleView)
def update_role(
    role_id: str,
    body: RoleUpdate,
    actor: Annotated[Requester, Depends(admin_requester)],
):
    with sessions()() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        try:
            _reverify_platform_admin_actor(db, actor)
            row = db.get(Role, role_id)
            if row is None:
                raise HTTPException(status_code=404, detail="Role not found")
            if row.preset:
                raise HTTPException(
                    status_code=409, detail="Preset roles are maintained by the system"
                )
            if body.name is not None and body.name != row.name:
                if db.query(Role).filter(Role.name == body.name).first() is not None:
                    raise HTTPException(
                        status_code=409, detail="Role name already exists"
                    )
                row.name = body.name
            if body.delegatable is not None and row.scope == "project":
                row.delegatable = body.delegatable
            if body.permissions is not None:
                permissions = validate_role_permissions(row.scope, body.permissions)
                new_perm_set = frozenset(permissions)
                old_perm_set = role_permissions(row)
                if row.scope == "project" and (
                    (
                        "member.manage" in old_perm_set
                        and "member.manage" not in new_perm_set
                    )
                    or (
                        "project.read" in old_perm_set
                        and "project.read" not in new_perm_set
                    )
                ):
                    bound_projects = [
                        item[0]
                        for item in db.query(ProjectRoleBinding.project_id)
                        .filter(ProjectRoleBinding.role_id == row.id)
                        .distinct()
                        .all()
                    ]
                    if bound_projects:
                        ensure_explicit_project_managers_remain(
                            db,
                            bound_projects,
                            role_permissions_override={row.id: new_perm_set},
                        )
                elif (
                    row.scope == "platform"
                    and "project.read" in old_perm_set
                    and "project.read" not in new_perm_set
                ):
                    bound_users = [
                        item[0]
                        for item in db.query(PlatformRoleBinding.user_id)
                        .filter(PlatformRoleBinding.role_id == row.id)
                        .distinct()
                        .all()
                    ]
                    if bound_users:
                        bound_projects = [
                            item[0]
                            for item in db.query(ProjectRoleBinding.project_id)
                            .filter(ProjectRoleBinding.user_id.in_(bound_users))
                            .distinct()
                            .all()
                        ]
                        if bound_projects:
                            ensure_explicit_project_managers_remain(
                                db,
                                bound_projects,
                                role_permissions_override={row.id: new_perm_set},
                            )
                conflicts = delegation_conflicts(db, row, set(permissions))
                if conflicts:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "message": "Expanding this role exceeds existing delegations",
                            "conflicts": conflicts,
                        },
                    )
                row.permissions = json.dumps(permissions)
            if body.mcp_tools is not None:
                validated_tools = validate_role_mcp_tools(
                    body.mcp_tools, existing=role_mcp_tools(row)
                )
                row.mcp_tools = json.dumps(validated_tools)
            row.updated_at = datetime.now(UTC)
            db.flush()
            view = role_view(row)
            db.commit()
        except Exception:
            db.rollback()
            raise
    record_audit_event(
        actor=actor, action="role.update", target_type="role", target_id=view.id
    )
    return view


@router.delete("/api/v1/admin/roles/{role_id}", status_code=204)
def delete_role(
    role_id: str,
    actor: Annotated[Requester, Depends(admin_requester)],
) -> Response:
    with sessions()() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        try:
            _reverify_platform_admin_actor(db, actor)
            row = db.get(Role, role_id)
            if row is None:
                raise HTTPException(status_code=404, detail="Role not found")
            if row.preset:
                raise HTTPException(status_code=409, detail="系统内置角色不可删除")
            platform_users = {
                uid
                for (uid,) in db.query(PlatformRoleBinding.user_id)
                .filter(PlatformRoleBinding.role_id == role_id)
                .all()
            }
            project_users = {
                uid
                for (uid,) in db.query(ProjectRoleBinding.user_id)
                .filter(ProjectRoleBinding.role_id == role_id)
                .all()
            }
            affected_users = len(platform_users | project_users)
            if affected_users > 0:
                raise HTTPException(
                    status_code=409,
                    detail=f"该角色仍有 {affected_users} 名绑定用户，请先解除绑定后再删除",
                )
            default_setting = db.get(Setting, "dingtalk_default_role_id")
            if default_setting is not None and default_setting.value == role_id:
                db.delete(default_setting)
            role_name = row.name
            db.delete(row)
            db.commit()
        except Exception:
            db.rollback()
            raise
    record_audit_event(
        actor=actor,
        action="role.delete",
        target_type="role",
        target_id=role_id,
        details={"name": role_name},
    )
    return Response(status_code=204)
