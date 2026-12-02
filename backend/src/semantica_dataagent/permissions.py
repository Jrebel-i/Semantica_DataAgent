"""Enumerable permission points, preset roles, and the unified evaluator.

The evaluator decides *operation* permission only.  Project type gates
(warehouse/document), archived-project freezing, and data-source credentials
remain independent checks; ``evaluate`` composes the first two so callers get a
single, consistent verdict while credentials stay with the executor plugins.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from fastapi import HTTPException

from .db import (
    PlatformRoleBinding,
    ProjectRoleBinding,
    Role,
    User,
)
from .project_context import ARCHIVED_DETAIL

Scope = Literal["platform", "project"]

WAREHOUSE = "warehouse"


@dataclass(frozen=True)
class PermissionPoint:
    id: str
    label: str
    # ``platform`` points only make sense for platform-wide roles; ``project``
    # points can be granted platform-wide (all projects) or per project.
    scope: Scope
    # Write points are rejected on archived/deleting projects.
    write: bool = False
    # Project types the point applies to; ``None`` means every type.
    project_types: frozenset[str] | None = None


_WAREHOUSE_ONLY = frozenset({WAREHOUSE})

PERMISSION_POINTS: tuple[PermissionPoint, ...] = (
    PermissionPoint("user.manage", "用户管理", "platform", write=True),
    PermissionPoint("platform.settings", "平台设置", "platform", write=True),
    PermissionPoint("role.manage", "角色授权管理", "platform", write=True),
    PermissionPoint("project.create", "新建项目", "platform", write=True),
    PermissionPoint(
        "project.lifecycle", "归档、恢复与删除项目", "platform", write=True
    ),
    PermissionPoint("project.read", "查看项目", "project"),
    PermissionPoint("knowledge.query", "知识问答与检索", "project"),
    PermissionPoint("knowledge.read", "读取知识", "project"),
    PermissionPoint("history.read_own", "查看本人历史", "project"),
    PermissionPoint("correction.submit", "提交纠错", "project", write=True),
    PermissionPoint(
        "sql.execute",
        "执行 SQL 取数",
        "project",
        write=True,
        project_types=_WAREHOUSE_ONLY,
    ),
    PermissionPoint(
        "result.download",
        "下载查询结果",
        "project",
        write=True,
        project_types=_WAREHOUSE_ONLY,
    ),
    PermissionPoint("conversation.share", "分享会话", "project", write=True),
    PermissionPoint("knowledge.edit", "编辑文档与元数据", "project", write=True),
    PermissionPoint("build.run", "发起构建", "project", write=True),
    PermissionPoint("knowledge.publish", "发布知识", "project", write=True),
    PermissionPoint("correction.review", "审核纠错", "project", write=True),
    PermissionPoint("member.manage", "管理项目成员", "project", write=True),
    PermissionPoint("project.rename", "修改项目名称", "project", write=True),
    PermissionPoint("project.settings", "常规项目设置", "project", write=True),
    PermissionPoint(
        "datasource.manage",
        "数据源与密钥",
        "project",
        write=True,
        project_types=_WAREHOUSE_ONLY,
    ),
    PermissionPoint(
        "executor.manage",
        "查询执行器",
        "project",
        write=True,
        project_types=_WAREHOUSE_ONLY,
    ),
    PermissionPoint(
        "discovery.manage",
        "知识发现",
        "project",
        write=True,
        project_types=_WAREHOUSE_ONLY,
    ),
    PermissionPoint("evolution.manage", "知识演进", "project", write=True),
)

POINTS: dict[str, PermissionPoint] = {point.id: point for point in PERMISSION_POINTS}
ALL_PERMISSIONS: frozenset[str] = frozenset(POINTS)
PROJECT_PERMISSIONS: frozenset[str] = frozenset(
    point.id for point in PERMISSION_POINTS if point.scope == "project"
)

_BASIC_MEMBER = (
    "project.read",
    "knowledge.query",
    "knowledge.read",
    "history.read_own",
    "correction.submit",
)


@dataclass(frozen=True)
class PresetRole:
    id: str
    name: str
    scope: Scope
    delegatable: bool
    permissions: tuple[str, ...]


PRESET_ROLES: tuple[PresetRole, ...] = (
    PresetRole(
        "platform_admin",
        "平台管理员",
        "platform",
        False,
        tuple(sorted(ALL_PERMISSIONS)),
    ),
    PresetRole(
        "knowledge_maintainer",
        "知识库维护者",
        "platform",
        False,
        tuple(
            sorted(
                {
                    *_BASIC_MEMBER,
                    "project.create",
                    "knowledge.edit",
                    "build.run",
                    "knowledge.publish",
                    "correction.review",
                }
            )
        ),
    ),
    PresetRole(
        "project_manager",
        "项目管理者",
        "project",
        True,
        tuple(
            sorted(
                {*_BASIC_MEMBER, "member.manage", "project.rename", "project.settings"}
            )
        ),
    ),
    PresetRole(
        "platform_user",
        "平台用户",
        "project",
        True,
        tuple(sorted(_BASIC_MEMBER)),
    ),
)
PRESET_IDS = frozenset(role.id for role in PRESET_ROLES)


def validate_role_permissions(scope: str, permissions: list[str]) -> list[str]:
    """Return a sorted, de-duplicated list or raise 422 for invalid points."""
    unknown = sorted(set(permissions) - ALL_PERMISSIONS)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown permissions: {unknown}")
    if scope == "project":
        platform_only = sorted(set(permissions) - PROJECT_PERMISSIONS)
        if platform_only:
            raise HTTPException(
                status_code=422,
                detail=f"Platform-only permissions in project role: {platform_only}",
            )
    return sorted(set(permissions))


def role_permissions(role: Role) -> frozenset[str]:
    import json

    return frozenset(json.loads(role.permissions)) & ALL_PERMISSIONS


def platform_permissions(db, user_id: str) -> frozenset[str]:
    """Union of permissions from the user's platform bindings (active users only)."""
    user = db.get(User, user_id)
    if user is None or user.status != "active":
        return frozenset()
    granted: set[str] = set()
    rows = (
        db.query(Role)
        .join(PlatformRoleBinding, PlatformRoleBinding.role_id == Role.id)
        .filter(PlatformRoleBinding.user_id == user_id)
        .all()
    )
    for role in rows:
        granted |= role_permissions(role)
    return frozenset(granted)


def effective_permissions(
    db, user_id: str, project_id: str | None = None
) -> frozenset[str]:
    """Union of platform bindings and the target project's bindings."""
    granted = set(platform_permissions(db, user_id))
    if project_id is None:
        return frozenset(granted)
    user = db.get(User, user_id)
    if user is None or user.status != "active":
        return frozenset()
    rows = (
        db.query(Role)
        .join(ProjectRoleBinding, ProjectRoleBinding.role_id == Role.id)
        .filter(
            ProjectRoleBinding.user_id == user_id,
            ProjectRoleBinding.project_id == project_id,
        )
        .all()
    )
    for role in rows:
        granted |= role_permissions(role)
    return frozenset(granted)


def delegatable_permissions(db, user_id: str, project_id: str) -> frozenset[str]:
    """Permissions the user may hand to others in the target project only."""
    perms = effective_permissions(db, user_id, project_id)
    if "member.manage" not in perms:
        return frozenset()
    return perms & PROJECT_PERMISSIONS


@dataclass(frozen=True)
class Decision:
    allowed: bool
    status_code: int = 200
    reason: str = ""


def evaluate(
    db,
    user_id: str,
    permission: str,
    project_id: str | None = None,
    *,
    project_type: str | None = None,
    project_frozen: bool = False,
) -> Decision:
    """Decide one operation: grants, then type gate, then frozen-project rule."""
    point = POINTS.get(permission)
    if point is None:
        return Decision(False, 403, "Unknown permission")
    if point.scope == "platform" and project_id is not None:
        project_id = None
    if permission not in effective_permissions(db, user_id, project_id):
        return Decision(False, 403, "Permission required")
    if point.scope == "project" and project_id is not None:
        if (
            point.project_types is not None
            and project_type is not None
            and project_type not in point.project_types
        ):
            return Decision(False, 422, "该项目类型不支持此操作")
        if point.write and project_frozen:
            return Decision(False, 409, ARCHIVED_DETAIL)
    return Decision(True)


def require_permission(*args, **kwargs) -> None:
    decision = evaluate(*args, **kwargs)
    if not decision.allowed:
        raise HTTPException(status_code=decision.status_code, detail=decision.reason)


def active_explicit_project_managers(
    db,
    project_id: str,
    *,
    excluding_user_id: str | None = None,
    role_permissions_override: dict[str, frozenset[str]] | None = None,
) -> set[str]:
    """Return active users holding an explicit project-scoped ``member.manage`` grant."""
    rows = (
        db.query(ProjectRoleBinding.user_id, Role)
        .join(Role, Role.id == ProjectRoleBinding.role_id)
        .join(User, User.id == ProjectRoleBinding.user_id)
        .filter(
            ProjectRoleBinding.project_id == project_id,
            User.status == "active",
        )
        .all()
    )
    managers: set[str] = set()
    for user_id, role in rows:
        if excluding_user_id is not None and user_id == excluding_user_id:
            continue
        perms = (
            role_permissions_override[role.id]
            if role_permissions_override is not None
            and role.id in role_permissions_override
            else role_permissions(role)
        )
        if "member.manage" in perms:
            managers.add(user_id)
    return managers


def ensure_explicit_project_managers_remain(
    db,
    project_ids: list[str] | set[str],
    *,
    excluding_user_id: str | None = None,
    role_permissions_override: dict[str, frozenset[str]] | None = None,
    detail: str = "Cannot remove or demote the last project administrator",
) -> None:
    """Reject mutations that drop any protected project from >=1 explicit manager to 0.

    Callers MUST hold a SQLite ``BEGIN IMMEDIATE`` write lock before invoking.
    Projects that already have 0 explicit project managers are unaffected.
    """
    for project_id in sorted(set(project_ids)):
        before = active_explicit_project_managers(db, project_id)
        if not before:
            continue
        after = active_explicit_project_managers(
            db,
            project_id,
            excluding_user_id=excluding_user_id,
            role_permissions_override=role_permissions_override,
        )
        if not after:
            raise HTTPException(status_code=409, detail=detail)


def sync_preset_roles(db) -> None:
    """Idempotently make preset rows match the code-maintained catalog."""
    import json
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    for preset in PRESET_ROLES:
        row = db.get(Role, preset.id)
        payload = json.dumps(list(preset.permissions))
        if row is None:
            db.add(
                Role(
                    id=preset.id,
                    name=preset.name,
                    scope=preset.scope,
                    preset=True,
                    delegatable=preset.delegatable,
                    permissions=payload,
                    created_at=now,
                    updated_at=now,
                )
            )
        elif (
            row.name,
            row.scope,
            row.preset,
            row.delegatable,
            row.permissions,
        ) != (preset.name, preset.scope, True, preset.delegatable, payload):
            row.name = preset.name
            row.scope = preset.scope
            row.preset = True
            row.delegatable = preset.delegatable
            row.permissions = payload
            row.updated_at = now
