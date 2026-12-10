"""Enumerable permission points, preset roles, and the unified evaluator.

The evaluator decides *operation* permission only.  Project type gates
(warehouse/document), archived-project freezing, and data-source credentials
remain independent checks; ``evaluate`` composes the first two so callers get a
single, consistent verdict while credentials stay with the executor plugins.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from fastapi import HTTPException

from .auth import Requester
from .db import (
    PlatformRoleBinding,
    Project,
    ProjectDiscoveryConfig,
    ProjectEvolutionConfig,
    ProjectRoleBinding,
    Role,
    User,
)
from .project_context import ARCHIVED_DETAIL, FROZEN_STATUSES

Scope = Literal["platform", "project"]
SystemTask = Literal["scheduled_discovery", "scheduled_evolution"]

WAREHOUSE = "warehouse"
SCHEDULED_DISCOVERY_PRINCIPAL_ID = "discovery-scheduler"
SCHEDULED_EVOLUTION_PRINCIPAL_ID = "evolution-scheduler"

QUERY_PROVENANCE_PERMISSION = "history.read_own"
DOCUMENT_EXTRACTION_VIEW_PERMISSION = "knowledge.read"
DOCUMENT_EXTRACTION_RECOVER_PERMISSION = "knowledge.publish"
RELATIONSHIP_CARDINALITY_PERMISSION = "knowledge.publish"
MIGRATION_MANAGE_PERMISSION = "discovery.manage"

MCP_TOOL_PERMISSIONS: dict[str, str] = {
    "describe_tables": "knowledge.read",
    "search_knowledge": "knowledge.query",
    "lookup_dim_values": "knowledge.read",
    "list_categories": "knowledge.read",
    "list_documents": "knowledge.read",
    "read_category_index": "knowledge.read",
    "read_document": "knowledge.read",
    "read_concept": "knowledge.read",
    "read_metric": "knowledge.read",
    "get_lineage": "knowledge.read",
    "read_task_sql": "knowledge.read",
    "validate_sql": "knowledge.query",
    "find_join_path": "knowledge.query",
    "request_clarification": "knowledge.query",
    "report_knowledge_gap": "correction.submit",
    "propose_correction": "correction.submit",
    "ask_dataagent": "knowledge.query",
    "sample_table_data": "sql.execute",
    "propose_query": "sql.execute",
    "execute_query": "sql.execute",
    "get_capabilities": "project.read",
}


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
    PermissionPoint("impact.acknowledge", "确认变更影响", "project", write=True),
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
                    "impact.acknowledge",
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
                {
                    *_BASIC_MEMBER,
                    "member.manage",
                    "project.rename",
                    "project.settings",
                    "impact.acknowledge",
                }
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


_DINGTALK_DISALLOWED_PERMISSIONS = frozenset(
    {"user.manage", "role.manage", "platform.settings", "project.lifecycle"}
)


def is_allowed_dingtalk_default_role(role: Role) -> bool:
    """Return True iff ``role`` may be assigned as the DingTalk first-login default role."""
    if role.id == "platform_admin":
        return False
    return not (role_permissions(role) & _DINGTALK_DISALLOWED_PERMISSIONS)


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


@dataclass(frozen=True)
class McpToolInfo:
    name: str
    description: str
    permission: str | None = None
    project_types: tuple[str, ...] | None = None


# Replaced as one atomic snapshot when MCP tools are registered; readers never mutate it.
_registered_mcp_tools: dict[str, McpToolInfo] = {}


def register_mcp_tools(tools: Mapping[str, object]) -> None:
    """Record the MCP server's live registered tools for dynamic role authorization."""
    from .project_types import TOOL_PROJECT_TYPES

    snapshot: dict[str, McpToolInfo] = {}
    for key, tool in tools.items():
        name = getattr(tool, "name", None) or key
        if not isinstance(name, str) or not name:
            continue
        raw_desc = getattr(tool, "description", None) or ""
        first_line = (
            raw_desc.strip().splitlines()[0].strip() if raw_desc.strip() else ""
        )
        snapshot[name] = McpToolInfo(
            name=name,
            description=first_line,
            permission=MCP_TOOL_PERMISSIONS.get(name),
            project_types=TOOL_PROJECT_TYPES.get(name),
        )
    global _registered_mcp_tools
    _registered_mcp_tools = snapshot


def registered_mcp_tools() -> dict[str, McpToolInfo]:
    """Return the dynamically registered MCP tool catalog."""
    if not _registered_mcp_tools:
        from .app import create_mcp

        create_mcp()
    return _registered_mcp_tools


def role_mcp_tools(role: Role) -> frozenset[str]:
    """Return the MCP tools explicitly granted to ``role``."""
    import json

    if role.mcp_tools is None:
        if role.id == "platform_admin":
            return frozenset(registered_mcp_tools())
        perms = role_permissions(role)
        return frozenset(
            name for name, perm in MCP_TOOL_PERMISSIONS.items() if perm in perms
        )
    try:
        parsed = json.loads(role.mcp_tools)
    except (TypeError, ValueError):
        return frozenset()
    if not isinstance(parsed, list):
        return frozenset()
    return frozenset(item for item in parsed if isinstance(item, str) and item)


def validate_role_mcp_tools(
    mcp_tools: list[str], *, existing: frozenset[str] = frozenset()
) -> list[str]:
    """Return a sorted, de-duplicated MCP tool list or raise 422 for unknown tools."""
    known = set(registered_mcp_tools())
    requested = set(mcp_tools)
    unknown = sorted(requested - known - existing)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown MCP tools: {unknown}")
    return sorted(requested)


def effective_mcp_tools(
    db, user_id: str, project_id: str | None = None
) -> frozenset[str]:
    """Union of MCP tools granted by the user's roles and permitted by module permissions."""
    user = db.get(User, user_id)
    if user is None or user.status != "active":
        return frozenset()
    perms = effective_permissions(db, user_id, project_id)
    platform_roles = (
        db.query(Role)
        .join(PlatformRoleBinding, PlatformRoleBinding.role_id == Role.id)
        .filter(PlatformRoleBinding.user_id == user_id)
        .all()
    )
    project_roles = (
        db.query(Role)
        .join(ProjectRoleBinding, ProjectRoleBinding.role_id == Role.id)
        .filter(
            ProjectRoleBinding.user_id == user_id,
            ProjectRoleBinding.project_id == project_id,
        )
        .all()
        if project_id is not None
        else []
    )
    all_registered = set(registered_mcp_tools())
    granted: set[str] = set()
    for role in (*platform_roles, *project_roles):
        if role.id == "platform_admin":
            granted |= all_registered
            continue
        for tool_name in role_mcp_tools(role):
            if tool_name not in all_registered:
                continue
            required_perm = MCP_TOOL_PERMISSIONS.get(tool_name)
            if required_perm is None or required_perm in perms:
                granted.add(tool_name)
    return frozenset(granted)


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


def project_permissions(db, user_id: str, project_id: str) -> frozenset[str]:
    """Union of permissions granted by explicit project-scoped bindings in ``project_id``."""
    user = db.get(User, user_id)
    if user is None or user.status != "active":
        return frozenset()
    granted: set[str] = set()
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


def effective_permissions(
    db, user_id: str, project_id: str | None = None
) -> frozenset[str]:
    """Union of platform bindings and the target project's bindings."""
    granted = set(platform_permissions(db, user_id))
    if project_id is None:
        return frozenset(granted)
    return frozenset(granted | set(project_permissions(db, user_id, project_id)))


def is_active_platform_admin(db, user_id: str) -> bool:
    """Return True iff ``user_id`` is an active user holding ``platform_admin``."""
    user = db.get(User, user_id)
    if user is None or user.status != "active":
        return False
    return db.get(PlatformRoleBinding, (user_id, "platform_admin")) is not None


def delegatable_permissions(db, user_id: str, project_id: str) -> frozenset[str]:
    """Permissions the user may hand to others in the target project only."""
    perms = effective_permissions(db, user_id, project_id)
    if "member.manage" not in perms or "project.read" not in perms:
        return frozenset()
    return perms & PROJECT_PERMISSIONS


def delegatable_project_roles(db, user_id: str, project_id: str) -> list[Role]:
    """Return project-scoped roles ``user_id`` is authorized to assign in ``project_id``."""
    roles = (
        db.query(Role)
        .filter(Role.scope == "project")
        .order_by(Role.preset.desc(), Role.name, Role.id)
        .all()
    )
    if is_active_platform_admin(db, user_id):
        return roles
    allowed = delegatable_permissions(db, user_id, project_id)
    if not allowed:
        return []
    result: list[Role] = []
    for role in roles:
        if not role.delegatable:
            continue
        perms = role_permissions(role)
        if perms and perms <= allowed:
            result.append(role)
    return result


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
    project_role_ids_override: dict[str, frozenset[str]] | None = None,
    platform_role_ids_override: dict[str, frozenset[str]] | None = None,
) -> set[str]:
    """Return active users holding explicit project-scoped ``member.manage`` AND effective ``project.read``."""
    roles_by_id: dict[str, frozenset[str]] = {
        role.id: (
            role_permissions_override[role.id]
            if role_permissions_override is not None
            and role.id in role_permissions_override
            else role_permissions(role)
        )
        for role in db.query(Role).all()
    }
    rows = (
        db.query(ProjectRoleBinding.user_id, ProjectRoleBinding.role_id)
        .join(User, User.id == ProjectRoleBinding.user_id)
        .filter(
            ProjectRoleBinding.project_id == project_id,
            User.status == "active",
        )
        .all()
    )
    user_project_roles: dict[str, set[str]] = {}
    for user_id, role_id in rows:
        user_project_roles.setdefault(user_id, set()).add(role_id)
    if project_role_ids_override is not None:
        for uid, override_rids in project_role_ids_override.items():
            user = db.get(User, uid)
            if user is not None and user.status == "active":
                user_project_roles[uid] = set(override_rids)
            else:
                user_project_roles.pop(uid, None)
    if excluding_user_id is not None:
        user_project_roles.pop(excluding_user_id, None)

    candidates = [
        uid
        for uid, rids in user_project_roles.items()
        if any("member.manage" in roles_by_id.get(rid, frozenset()) for rid in rids)
    ]
    if not candidates:
        return set()

    platform_roles_by_user: dict[str, set[str]] = {}
    for uid, rid in (
        db.query(PlatformRoleBinding.user_id, PlatformRoleBinding.role_id)
        .filter(PlatformRoleBinding.user_id.in_(candidates))
        .all()
    ):
        platform_roles_by_user.setdefault(uid, set()).add(rid)
    if platform_role_ids_override is not None:
        for uid, override_rids in platform_role_ids_override.items():
            platform_roles_by_user[uid] = set(override_rids)

    managers: set[str] = set()
    for uid in candidates:
        proj_rids = user_project_roles[uid]
        if any(
            "project.read" in roles_by_id.get(rid, frozenset()) for rid in proj_rids
        ):
            managers.add(uid)
            continue
        plat_rids = platform_roles_by_user.get(uid, set())
        if any(
            "project.read" in roles_by_id.get(rid, frozenset()) for rid in plat_rids
        ):
            managers.add(uid)
    return managers


def ensure_explicit_project_managers_remain(
    db,
    project_ids: list[str] | set[str],
    *,
    excluding_user_id: str | None = None,
    role_permissions_override: dict[str, frozenset[str]] | None = None,
    project_role_ids_override: dict[str, frozenset[str]] | None = None,
    platform_role_ids_override: dict[str, frozenset[str]] | None = None,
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
            project_role_ids_override=project_role_ids_override,
            platform_role_ids_override=platform_role_ids_override,
        )
        if not after:
            raise HTTPException(status_code=409, detail=detail)


def project_ids_with_permission(
    db, user_id: str, permission: str = "project.read"
) -> set[str] | None:
    """Return ``None`` when the user has ``permission`` platform-wide, else allowed project IDs."""
    user = db.get(User, user_id)
    if user is None or user.status != "active":
        return set()
    if permission in platform_permissions(db, user_id):
        return None
    rows = (
        db.query(ProjectRoleBinding.project_id, Role)
        .join(Role, Role.id == ProjectRoleBinding.role_id)
        .filter(ProjectRoleBinding.user_id == user_id)
        .all()
    )
    return {
        project_id for project_id, role in rows if permission in role_permissions(role)
    }


class BackgroundAuthorizationError(PermissionError):
    """Raised when a background run loses initiator or scheduled-system authorization."""

    def __init__(self, reason: str, *, code: str = "authorization_revoked"):
        super().__init__(reason)
        self.reason = reason
        self.code = code


@dataclass(frozen=True)
class SystemPrincipal:
    """Dedicated non-login principal scoped strictly to one project and scheduled task."""

    id: str
    task: SystemTask
    project_id: str

    def as_requester(self) -> Requester:
        return Requester(
            id=self.id,
            role="system",
            token="",
            project_id=self.project_id,
        )


def authorize_system_principal(
    db,
    principal: SystemPrincipal,
    *,
    project_id: str,
    task: SystemTask,
) -> Decision:
    """Verify a scheduled system principal stays within its configured project and task."""
    if principal.task != task:
        return Decision(False, 403, f"系统主体无权执行任务：{task}")
    if principal.project_id != project_id:
        return Decision(False, 403, f"系统主体无权访问项目：{project_id}")
    project = db.get(Project, project_id)
    if project is None:
        return Decision(False, 404, "项目不存在")
    if project.status in FROZEN_STATUSES:
        return Decision(False, 409, ARCHIVED_DETAIL)
    if task == "scheduled_discovery":
        if project.type != WAREHOUSE:
            return Decision(False, 422, "文档型项目不支持知识发现运行")
        cfg = db.get(ProjectDiscoveryConfig, project_id)
        if cfg is None or not cfg.enabled:
            return Decision(False, 403, "该项目未启用定时知识发现任务")
    elif task == "scheduled_evolution":
        cfg = db.get(ProjectEvolutionConfig, project_id)
        if cfg is None or not cfg.enabled:
            return Decision(False, 403, "该项目未启用定时演化任务")
    else:
        return Decision(False, 403, f"未知系统任务：{task}")
    return Decision(True)


def authorize_scheduled_principal(
    db,
    principal: SystemPrincipal,
    *,
    project_id: str,
    task: SystemTask,
) -> Requester:
    decision = authorize_system_principal(
        db, principal, project_id=project_id, task=task
    )
    if not decision.allowed:
        code = (
            "project_frozen"
            if decision.status_code == 409
            else "system_principal_blocked"
        )
        raise BackgroundAuthorizationError(decision.reason, code=code)
    return principal.as_requester()


def authorize_background_initiator(
    db,
    *,
    user_id: str | None,
    permission: str,
    project_id: str,
) -> Requester:
    """Live-check initiator active status and project permission before a background stage."""
    if not user_id:
        raise BackgroundAuthorizationError(
            "人工触发的后台任务缺少发起者身份，已中止执行",
            code="initiator_missing",
        )
    user = db.get(User, user_id)
    if user is None:
        raise BackgroundAuthorizationError(
            "任务发起者不存在，已中止执行",
            code="initiator_missing",
        )
    if user.status != "active":
        raise BackgroundAuthorizationError(
            "任务发起者已被停用，已中止执行",
            code="initiator_disabled",
        )
    project = db.get(Project, project_id)
    if project is None:
        raise BackgroundAuthorizationError(
            "目标项目不存在，已中止执行",
            code="project_not_found",
        )
    if project.status in FROZEN_STATUSES:
        raise BackgroundAuthorizationError(
            f"{ARCHIVED_DETAIL}，已中止执行",
            code="project_frozen",
        )
    decision = evaluate(
        db,
        user.id,
        permission,
        project_id,
        project_type=project.type,
        project_frozen=False,
    )
    if not decision.allowed:
        code = (
            "unsupported_project_type"
            if decision.status_code == 422
            else "permission_revoked"
        )
        reason = (
            decision.reason
            if decision.status_code == 422
            else f"任务发起者已失去项目权限（{permission}），已中止执行"
        )
        raise BackgroundAuthorizationError(reason, code=code)
    return Requester(
        id=user.id,
        role=user.role,
        token="",
        project_id=project_id,
    )


def sync_preset_roles(db) -> None:
    """Idempotently make preset rows match the code-maintained catalog."""
    import json
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    for preset in PRESET_ROLES:
        row = db.get(Role, preset.id)
        payload = json.dumps(list(preset.permissions))
        if preset.id == "platform_admin":
            preset_tools = sorted(_registered_mcp_tools or MCP_TOOL_PERMISSIONS)
        else:
            preset_perms = set(preset.permissions)
            preset_tools = sorted(
                name
                for name, perm in MCP_TOOL_PERMISSIONS.items()
                if perm in preset_perms
            )
        tools_payload = json.dumps(preset_tools)
        if row is None:
            db.add(
                Role(
                    id=preset.id,
                    name=preset.name,
                    scope=preset.scope,
                    preset=True,
                    delegatable=preset.delegatable,
                    permissions=payload,
                    mcp_tools=tools_payload,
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
            row.mcp_tools,
        ) != (
            preset.name,
            preset.scope,
            True,
            preset.delegatable,
            payload,
            tools_payload,
        ):
            row.name = preset.name
            row.scope = preset.scope
            row.preset = True
            row.delegatable = preset.delegatable
            row.permissions = payload
            row.mcp_tools = tools_payload
            row.updated_at = now
