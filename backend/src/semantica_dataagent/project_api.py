"""Project listing, membership, audit, and system-admin metadata updates."""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import exists, func, or_, select, text

from . import migration_category_state, project_context, retrieval_history
from .api_time import UtcDatetime
from .auth import Requester, admin, current_requester
from .db import (
    GenerationPointer,
    KnowledgeGeneration,
    PlatformRoleBinding,
    Project,
    ProjectAudit,
    ProjectDeletion,
    ProjectMember,
    ProjectRoleBinding,
    ProjectSetting,
    Role,
    User,
    sessions,
)
from .permissions import (
    delegatable_permissions,
    delegatable_project_roles,
    effective_permissions,
    ensure_explicit_project_managers_remain,
    evaluate,
    is_active_platform_admin,
    platform_permissions,
    project_ids_with_permission,
    project_permissions,
    require_permission,
    role_permissions,
)
from .project_audit import actor_name, record_project_audit
from .project_context import (
    ARCHIVED_DETAIL,
    DEFAULT_PROJECT_ID,
    FROZEN_STATUSES,
    GENERATION_PREFIX_KEY,
    SCHEDULE_INTERVAL_KEY,
    SOURCE_DIRECTORY_KEY,
    ProjectContext,
    ProjectNotFound,
    current_project,
    project_source_directory,
    projects_root,
)
from .role_api import RoleView, role_view

router = APIRouter()

ProjectType = Literal["warehouse", "document"]
ProjectStatus = Literal["active", "archived", "deleting"]
ProjectRole = Literal["admin", "member"]
TokenRole = Literal["user", "admin"]


class ProjectUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value):
        return value.strip() if isinstance(value, str) else value


class ProjectCreate(ProjectUpdate):
    type: ProjectType


class ProjectView(BaseModel):
    id: str
    name: str
    type: ProjectType
    status: ProjectStatus
    created_at: UtcDatetime
    my_role: ProjectRole
    permissions: list[str] = Field(default_factory=list)


class ProjectMemberView(BaseModel):
    id: str
    user_id: str
    token_id: str
    name: str
    role: ProjectRole
    role_ids: list[str] = Field(default_factory=list)


class ProjectDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)


class ProjectMemberUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: ProjectRole | None = None
    role_ids: list[str] | None = None


class ProjectUserView(BaseModel):
    id: str
    name: str
    role: TokenRole


class ProjectAuditView(BaseModel):
    id: int
    project_id: str
    actor_id: str
    actor_name: str
    action: str
    detail: dict
    created_at: UtcDatetime


def ensure_default_project_member(db, token: User) -> None:
    """Add a new regular user token to the default project.

    System administrators are implicit administrators of every project and do
    not need a membership row.
    """
    if token.role != "user":
        return
    key = (DEFAULT_PROJECT_ID, token.id)
    if db.get(ProjectMember, key) is None:
        db.add(
            ProjectMember(
                project_id=DEFAULT_PROJECT_ID,
                token_id=token.id,
                role="member",
            )
        )


def _view(
    project: Project,
    my_role: ProjectRole,
    permissions: list[str] | None = None,
) -> ProjectView:
    return ProjectView(
        id=project.id,
        name=project.name,
        type=project.type,
        status=project.status,
        created_at=project.created_at,
        my_role=my_role,
        permissions=permissions or [],
    )


def _view_for_user(db, project: Project, requester: Requester) -> ProjectView:
    perms = sorted(effective_permissions(db, requester.id, project.id))
    my_role: ProjectRole = (
        "admin" if requester.role == "admin" or "member.manage" in perms else "member"
    )
    return _view(project, my_role, perms)


def _reverify_project_write_auth(
    db, caller_id: str, project_id: str, permission: str
) -> Project:
    """Re-verify live caller status, project permissions, and freeze state inside a write lock."""
    caller = db.get(User, caller_id)
    if caller is None or caller.status != "active":
        raise HTTPException(status_code=401, detail="Invalid token")
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    perms = effective_permissions(db, caller_id, project_id)
    if "project.read" not in perms:
        raise HTTPException(status_code=404, detail="Project not found")
    if permission not in perms:
        raise HTTPException(status_code=403, detail="Permission required")
    if project.status in FROZEN_STATUSES:
        raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)
    return project


def _has_platform_project_read(db, requester: Requester) -> bool:
    return is_active_platform_admin(
        db, requester.id
    ) or "project.read" in platform_permissions(db, requester.id)


class ProjectNameTaken(ValueError):
    """A project with the requested display name already exists."""


def _accessible_projects_query(db, requester: Requester):
    allowed = project_ids_with_permission(db, requester.id, "project.read")
    query = db.query(Project)
    if allowed is not None:
        if not allowed:
            return query.filter(False)
        query = query.filter(Project.id.in_(allowed))
    return query.order_by(Project.created_at, Project.id)


def accessible_projects(requester: Requester) -> list[Project]:
    """Return the projects this caller may read, in stable creation order."""
    with sessions()() as db:
        return list(_accessible_projects_query(db, requester))


def _accessible_project_ids(db, requester: Requester) -> list[str]:
    return [row.id for row in _accessible_projects_query(db, requester)]


def require_query_project_access(
    db,
    project_id: str,
    requester: Requester,
    *,
    permission: str | None = None,
    allow_archived: bool = False,
    not_found_detail: str = "查询不存在",
) -> Project:
    """Recheck a query's project against the caller's live user status and permissions.

    The project id comes from the query plan (or explicit request target).
    Access requires an active ``User``, an existing project, and live
    ``project.read`` permission in that project evaluated through
    ``permissions.py``.  When ``permission`` is given, the evaluator checks the
    operation grant along with frozen-project and project-type rules.  Kept
    here so REST, conversation, MCP, sampling and download entries share one
    rule.
    """
    user = db.get(User, requester.id)
    project = db.get(Project, project_id)
    if user is None or user.status != "active" or project is None:
        raise HTTPException(status_code=404, detail=not_found_detail)
    perms = effective_permissions(db, user.id, project_id)
    if "project.read" not in perms:
        raise HTTPException(status_code=404, detail=not_found_detail)
    if allow_archived and project.status == "deleting":
        raise HTTPException(status_code=404, detail=not_found_detail)
    frozen = project.status in FROZEN_STATUSES
    if permission is not None:
        grant = evaluate(db, user.id, permission, project_id)
        if not grant.allowed:
            raise HTTPException(status_code=grant.status_code, detail=grant.reason)
        if not allow_archived and frozen:
            frozen_decision = evaluate(
                db, user.id, permission, project_id, project_frozen=True
            )
            if not frozen_decision.allowed:
                raise HTTPException(
                    status_code=frozen_decision.status_code,
                    detail=frozen_decision.reason,
                )
        decision = evaluate(
            db,
            user.id,
            permission,
            project_id,
            project_type=project.type,
            project_frozen=False if allow_archived else frozen,
        )
        if not decision.allowed:
            if decision.status_code == 422 and project.type == "document":
                raise HTTPException(
                    status_code=422,
                    detail="文档型项目不支持查询执行器，仅支持知识问答",
                )
            raise HTTPException(
                status_code=decision.status_code, detail=decision.reason
            )
    elif not allow_archived and frozen:
        raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)
    return project


def _role_has_permission_sql(permission: str):
    je = func.json_each(Role.permissions).table_valued("value")
    return exists(select(1).select_from(je).where(je.c.value == permission))


def _authorized_project_token(requester: Requester, project_id: str):
    platform_grant = exists(
        select(1)
        .select_from(PlatformRoleBinding)
        .join(Role, Role.id == PlatformRoleBinding.role_id)
        .where(
            PlatformRoleBinding.user_id == User.id,
            _role_has_permission_sql("project.read"),
        )
        .correlate(User)
    )
    project_grant = exists(
        select(1)
        .select_from(ProjectRoleBinding)
        .join(Role, Role.id == ProjectRoleBinding.role_id)
        .where(
            ProjectRoleBinding.user_id == User.id,
            ProjectRoleBinding.project_id == project_id,
            _role_has_permission_sql("project.read"),
        )
        .correlate(User)
    )
    return exists(
        select(1)
        .select_from(User)
        .where(
            User.id == requester.id,
            User.status == "active",
            or_(platform_grant, project_grant),
        )
    )


def require_skill_project(db, requester: Requester, project_id: str) -> str:
    """Read current Skill project authorization in one database statement."""
    if requester.project_id is not None and requester.project_id != project_id:
        raise HTTPException(404, "Project not found")
    project = db.execute(
        select(Project.type, Project.status).where(
            Project.id == project_id, _authorized_project_token(requester, project_id)
        )
    ).one_or_none()
    if project is None:
        raise HTTPException(404, "Project not found")
    if project.status in FROZEN_STATUSES:
        raise HTTPException(409, ARCHIVED_DETAIL)
    return project.type


def active_skill_project(requester: Requester, project_id: str, project_type: str):
    """SQL predicate for coupling authorization with a Skill snapshot query."""
    return exists(
        select(1)
        .select_from(Project)
        .where(
            Project.id == project_id,
            Project.type == project_type,
            Project.status == "active",
            _authorized_project_token(requester, project_id),
        )
    )


def _resolve_project_context(
    project_id: str | None, requester: Requester, *, allow_frozen: bool = False
) -> ProjectContext:
    with sessions()() as db:
        if project_id is not None:
            project = db.get(Project, project_id)
            if project is None:
                raise HTTPException(status_code=404, detail="Project not found")
            if "project.read" not in effective_permissions(
                db, requester.id, project_id
            ):
                raise HTTPException(status_code=404, detail="Project not found")
            resolved = project_id
        else:
            accessible = _accessible_project_ids(db, requester)
            if DEFAULT_PROJECT_ID in accessible:
                resolved = DEFAULT_PROJECT_ID
            elif len(accessible) == 1:
                resolved = accessible[0]
            elif accessible:
                raise HTTPException(status_code=422, detail="请指定项目")
            else:
                raise HTTPException(status_code=422, detail="请指定项目")
            project = db.get(Project, resolved)
        if (
            not allow_frozen
            and project is not None
            and project.status in FROZEN_STATUSES
        ):
            raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)
    try:
        return current_project(resolved)
    except ProjectNotFound as exc:
        raise HTTPException(status_code=404, detail="Project not found") from exc


def resolve_project_scope(
    project_id: str, requester: Requester, *, allow_frozen: bool = False
) -> ProjectContext:
    """Public entry to the single access rule used by REST and MCP."""
    return _resolve_project_context(project_id, requester, allow_frozen=allow_frozen)


def is_project_admin(scope: ProjectContext, requester: Requester) -> bool:
    """Return True when the caller is a system admin or an admin of this project."""
    if requester.role == "admin":
        return True
    with sessions()() as db:
        if "member.manage" in effective_permissions(db, requester.id, scope.project_id):
            return True
        member = db.get(ProjectMember, (scope.project_id, requester.id))
        return member is not None and member.role == "admin"


def project_permission_path_scope(
    permission: str,
    *,
    allow_frozen: bool = True,
):
    """FastAPI dependency requiring ``permission`` on path ``{project_id}``."""

    def dependency(
        project_id: str,
        requester: Annotated[Requester, Depends(current_requester)],
    ) -> ProjectContext:
        scope = _resolve_project_context(
            project_id, requester, allow_frozen=allow_frozen
        )
        with sessions()() as db:
            require_permission(
                db,
                requester.id,
                permission,
                scope.project_id,
                project_frozen=scope.status in FROZEN_STATUSES and not allow_frozen,
            )
        return scope

    return dependency


def project_permission_query_scope(
    permission: str,
    *,
    allow_frozen: bool = False,
):
    """FastAPI dependency requiring ``permission`` on query ``?project=``."""

    def dependency(
        requester: Annotated[Requester, Depends(current_requester)],
        project: Annotated[str | None, Query()] = None,
    ) -> ProjectContext:
        scope = _resolve_project_context(project, requester, allow_frozen=allow_frozen)
        with sessions()() as db:
            require_permission(
                db,
                requester.id,
                permission,
                scope.project_id,
                project_frozen=scope.status in FROZEN_STATUSES and not allow_frozen,
            )
        return scope

    return dependency


def _require_project_admin(
    scope: ProjectContext, requester: Requester
) -> ProjectContext:
    if is_project_admin(scope, requester):
        return scope
    raise HTTPException(status_code=403, detail="Project admin required")


def project_scope(
    requester: Annotated[Requester, Depends(current_requester)],
    project: Annotated[str | None, Query()] = None,
) -> ProjectContext:
    """Resolve the requested project and apply the membership read rule.

    An explicit ``project`` must exist and the caller must be a system
    administrator or a member of it.  Without an explicit project the default
    project is used when accessible; otherwise a caller with exactly one
    accessible project gets that project, and everyone else must specify one.
    """
    return _resolve_project_context(project, requester)


def admin_project_scope(
    scope: Annotated[ProjectContext, Depends(project_scope)],
    requester: Annotated[Requester, Depends(current_requester)],
) -> ProjectContext:
    """Require a system administrator or a project administrator."""
    return _require_project_admin(scope, requester)


def project_path_scope(
    project_id: str,
    requester: Annotated[Requester, Depends(current_requester)],
) -> ProjectContext:
    return _resolve_project_context(project_id, requester, allow_frozen=True)


def admin_project_path_scope(
    scope: Annotated[ProjectContext, Depends(project_path_scope)],
    requester: Annotated[Requester, Depends(current_requester)],
) -> ProjectContext:
    return _require_project_admin(scope, requester)


def admin_project_path_write_scope(
    project_id: str,
    requester: Annotated[Requester, Depends(current_requester)],
) -> ProjectContext:
    scope = _resolve_project_context(project_id, requester)
    return _require_project_admin(scope, requester)


def require_project_permission(
    scope: ProjectContext,
    requester: Requester,
    permission: str,
    *,
    allow_frozen: bool = False,
) -> ProjectContext:
    with sessions()() as db:
        decision = evaluate(
            db,
            requester.id,
            permission,
            scope.project_id,
            project_type=scope.project_type,
            project_frozen=False if allow_frozen else scope.status in FROZEN_STATUSES,
        )
    if not decision.allowed:
        raise HTTPException(status_code=decision.status_code, detail=decision.reason)
    if not allow_frozen and scope.status in FROZEN_STATUSES:
        raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)
    return scope


def project_permission_scope(
    permission: str,
    *,
    allow_frozen: bool = False,
):
    def _dependency(
        requester: Annotated[Requester, Depends(current_requester)],
        project: Annotated[str | None, Query()] = None,
    ) -> ProjectContext:
        scope = _resolve_project_context(project, requester, allow_frozen=True)
        return require_project_permission(
            scope, requester, permission, allow_frozen=allow_frozen
        )

    return _dependency


def project_path_permission_scope(
    permission: str,
    *,
    allow_frozen: bool = True,
):
    def _dependency(
        project_id: str,
        requester: Annotated[Requester, Depends(current_requester)],
    ) -> ProjectContext:
        scope = _resolve_project_context(project_id, requester, allow_frozen=True)
        return require_project_permission(
            scope, requester, permission, allow_frozen=allow_frozen
        )

    return _dependency


ProjectSourceState = Literal[
    "pending", "building", "effective", "candidate_ready", "failed", "unknown"
]


class AutoBuildUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class AutoBuildView(BaseModel):
    enabled: bool


class ProjectSourceStatus(BaseModel):
    state: ProjectSourceState
    due_in_seconds: int | None
    last_build_id: int | None
    source_commit: str | None
    serving_commit: str | None
    candidate_commit: str | None
    candidate_pending: bool
    auto_build: bool
    error: str | None


class ProjectScheduleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interval_seconds: int | None = Field(default=None, ge=0, le=604800)
    enabled: bool | None = None
    schedule_cron: str | None = None
    timezone: str | None = None


class ProjectScheduleView(BaseModel):
    interval_seconds: int = 0
    enabled: bool = False
    schedule_cron: str | None = None
    timezone: str = "Asia/Shanghai"
    next_run_at: UtcDatetime | None = None
    legacy_interval: bool = False


class ProjectAdapterUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    enabled: bool
    parameters: dict = Field(default_factory=dict)


class ProjectAdaptersUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    adapters: list[ProjectAdapterUpdate]


class ProjectAdapterView(BaseModel):
    id: str
    name: str
    project_types: list[str]
    enabled: bool
    parameters: dict
    parameters_schema: dict
    compatible: bool
    reason: str | None


def _schedule_view(state: project_context.BuildScheduleState) -> ProjectScheduleView:
    return ProjectScheduleView(
        interval_seconds=state.interval_seconds,
        enabled=state.enabled,
        schedule_cron=state.schedule_cron,
        timezone=state.timezone,
        next_run_at=state.next_run_at,
        legacy_interval=state.legacy_interval,
    )


@router.get(
    "/api/v1/projects/{project_id}/retrieval",
    response_model=retrieval_history.RetrievalSettingsView,
)
def get_retrieval_settings(
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("project.settings", allow_frozen=True)),
    ],
):
    return retrieval_history.view(scope)


@router.put(
    "/api/v1/projects/{project_id}/retrieval",
    response_model=retrieval_history.RetrievalSettingsView,
)
def put_retrieval_settings(
    values: dict[str, str | None],
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("project.settings", allow_frozen=False)),
    ],
    requester: Annotated[Requester, Depends(current_requester)],
):
    if values.keys() - project_context.RETRIEVAL_SETTING_KEYS:
        raise HTTPException(status_code=422, detail="Unknown retrieval setting")
    try:
        project_context.validate_retrieval_settings(values)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    change = retrieval_history.prepare(scope, values)
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        record_retrieval_change(db, scope.project_id, change, requester, values)
        for key, value in values.items():
            project_context.write_project_setting_value(
                db, scope.project_id, key, value or None
            )
    return change.view or retrieval_history.view(scope)


def record_retrieval_change(db, project_id, change, requester, updates):
    _reverify_project_write_auth(db, requester.id, project_id, "project.settings")
    try:
        migration_category_state.check_structured_categories(db, project_id, updates)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if change is not None:
        try:
            retrieval_history.record(db, change, requester)
        except retrieval_history.RetrievalSettingsConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None


@router.get(
    "/api/v1/projects/{project_id}/retrieval/history",
    response_model=list[retrieval_history.RetrievalVersion],
)
def list_retrieval_history(
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("project.settings", allow_frozen=True)),
    ],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    with sessions()() as db:
        return retrieval_history.history(db, scope.project_id, limit, offset)


@router.get(
    "/api/v1/projects/{project_id}/schedule", response_model=ProjectScheduleView
)
def get_project_schedule(
    project_id: str,
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("project.settings", allow_frozen=True)),
    ],
):
    with sessions()() as db:
        state = project_context.read_build_schedule(db, scope.project_id)
        return _schedule_view(state)


@router.put(
    "/api/v1/projects/{project_id}/schedule", response_model=ProjectScheduleView
)
def set_project_schedule(
    project_id: str,
    body: ProjectScheduleUpdate,
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("project.settings", allow_frozen=False)),
    ],
    requester: Annotated[Requester, Depends(current_requester)],
):
    from .scheduler import build_cron_scheduler, scheduler

    cron_fields = body.model_fields_set & {"enabled", "schedule_cron", "timezone"}
    if not cron_fields:
        if body.interval_seconds is None:
            raise HTTPException(status_code=422, detail="必须提供调度配置参数")
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            _reverify_project_write_auth(
                db, requester.id, scope.project_id, "project.settings"
            )
            project_context.write_project_setting_value(
                db, scope.project_id, SCHEDULE_INTERVAL_KEY, str(body.interval_seconds)
            )
            state = project_context.read_build_schedule(db, scope.project_id)
        scheduler.configure(body.interval_seconds, project_id=scope.project_id)
        return _schedule_view(state)

    try:
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            _reverify_project_write_auth(
                db, requester.id, scope.project_id, "project.settings"
            )
            state = project_context.save_build_schedule(
                db,
                scope.project_id,
                enabled=body.enabled,
                schedule_cron=body.schedule_cron,
                cron_provided="schedule_cron" in body.model_fields_set,
                timezone=body.timezone,
                tz_provided="timezone" in body.model_fields_set,
            )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    scheduler.configure(0, project_id=scope.project_id)
    build_cron_scheduler.wake()
    return _schedule_view(state)


@router.get("/api/v1/projects/{project_id}/auto-build", response_model=AutoBuildView)
def get_project_auto_build(
    project_id: str,
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("project.settings", allow_frozen=True)),
    ],
):
    from . import auto_build

    return AutoBuildView(enabled=auto_build.auto_build_enabled(scope.project_id))


@router.put("/api/v1/projects/{project_id}/auto-build", response_model=AutoBuildView)
def set_project_auto_build(
    project_id: str,
    body: AutoBuildUpdate,
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("project.settings", allow_frozen=False)),
    ],
    requester: Annotated[Requester, Depends(current_requester)],
):
    from . import auto_build

    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        _reverify_project_write_auth(
            db, requester.id, scope.project_id, "project.settings"
        )
        row = db.get(ProjectSetting, (scope.project_id, auto_build.AUTO_BUILD_KEY))
        value = "true" if body.enabled else "false"
        if row is None:
            db.add(
                ProjectSetting(
                    project_id=scope.project_id,
                    key=auto_build.AUTO_BUILD_KEY,
                    value=value,
                )
            )
        else:
            row.value = value
        if not body.enabled:
            auto_build.discard_pending_builds(scope.project_id, db)
    return AutoBuildView(enabled=body.enabled)


class EvolutionPolicyView(BaseModel):
    correction_require_review: bool


class EvolutionPolicyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    correction_require_review: bool | None = None


@router.get(
    "/api/v1/projects/{project_id}/evolution-policy",
    response_model=EvolutionPolicyView,
)
def get_project_evolution_policy(
    project_id: str,
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("evolution.manage", allow_frozen=True)),
    ],
):
    policy = project_context.evolution_policy(scope.project_id)
    return EvolutionPolicyView(
        correction_require_review=policy["correction_require_review"],
    )


@router.put(
    "/api/v1/projects/{project_id}/evolution-policy",
    response_model=EvolutionPolicyView,
)
def set_project_evolution_policy(
    project_id: str,
    body: EvolutionPolicyUpdate,
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("evolution.manage", allow_frozen=True)),
    ],
    requester: Annotated[Requester, Depends(current_requester)],
):
    if scope.status in FROZEN_STATUSES:
        raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)
    with sessions().begin() as db:
        if "correction_require_review" in body.model_fields_set:
            value = body.correction_require_review
            row = db.get(
                ProjectSetting,
                (scope.project_id, project_context.CORRECTION_REQUIRE_REVIEW_KEY),
            )
            if value is None:
                if row is not None:
                    db.delete(row)
            else:
                stored = "true" if value else "false"
                if row is None:
                    db.add(
                        ProjectSetting(
                            project_id=scope.project_id,
                            key=project_context.CORRECTION_REQUIRE_REVIEW_KEY,
                            value=stored,
                        )
                    )
                else:
                    row.value = stored
        db.flush()
        policy = project_context.evolution_policy(scope.project_id, db)
        view_payload = {
            "correction_require_review": policy["correction_require_review"],
        }
        record_project_audit(
            db,
            project_id=scope.project_id,
            actor_id=requester.id,
            actor_name=actor_name(db, requester),
            action="project.evolution_policy",
            detail=view_payload,
        )
        return EvolutionPolicyView(**view_payload)


ADAPTER_DEFAULT_ENABLED = frozenset({"canonical", "markdown"})
PROJECT_TYPE_LABELS = {"warehouse": "数仓型", "document": "文档型"}


def _adapter_reason(project_type: str, supported: tuple[str, ...]) -> str:
    labels = "、".join(PROJECT_TYPE_LABELS.get(item, item) for item in supported)
    return f"该适配器仅支持{labels}项目，不能用于{PROJECT_TYPE_LABELS.get(project_type, project_type)}项目"


def _project_adapters(scope: ProjectContext) -> list[ProjectAdapterView]:
    from .plugins import discover
    from .project_types import source_project_types, supports_project_type

    discovered = discover()
    saved = project_context.plugin_configs(scope.project_id)
    rows = []
    for (category, plugin_id), plugin in sorted(
        discovered.items(), key=lambda item: item[1].id
    ):
        if category != "source":
            continue
        supported = source_project_types(plugin)
        compatible = supports_project_type(plugin, scope.project_type)
        enabled, parameters = saved.get(
            (category, plugin_id),
            (plugin_id in ADAPTER_DEFAULT_ENABLED, {}),
        )
        if not compatible:
            enabled = False
        rows.append(
            ProjectAdapterView(
                id=plugin_id,
                name=plugin.display_name,
                project_types=list(supported),
                enabled=enabled,
                parameters=parameters,
                parameters_schema=plugin.parameters_schema,
                compatible=compatible,
                reason=None
                if compatible
                else _adapter_reason(scope.project_type, supported),
            )
        )
    return rows


@router.get(
    "/api/v1/projects/{project_id}/adapters",
    response_model=list[ProjectAdapterView],
)
def list_project_adapters(
    project_id: str,
    scope: Annotated[ProjectContext, Depends(project_path_scope)],
):
    return _project_adapters(scope)


@router.put(
    "/api/v1/projects/{project_id}/adapters",
    response_model=list[ProjectAdapterView],
)
def put_project_adapters(
    project_id: str,
    body: ProjectAdaptersUpdate,
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("project.settings", allow_frozen=False)),
    ],
):
    from jsonschema import Draft202012Validator

    from .plugins import discover
    from .project_types import source_project_types, supports_project_type

    discovered = discover()
    seen = set()
    for update in body.adapters:
        if update.id in seen:
            raise HTTPException(status_code=422, detail=f"适配器重复：{update.id}")
        seen.add(update.id)
        plugin = discovered.get(("source", update.id))
        if plugin is None:
            raise HTTPException(status_code=422, detail=f"未知源适配器：{update.id}")
        errors = sorted(
            Draft202012Validator(plugin.parameters_schema).iter_errors(
                update.parameters
            ),
            key=lambda error: list(map(str, error.absolute_path)),
        )
        if errors:
            raise HTTPException(
                status_code=422,
                detail=[
                    {"path": list(error.absolute_path), "message": error.message}
                    for error in errors
                ],
            )
        compatible = supports_project_type(plugin, scope.project_type)
        if update.enabled and not compatible:
            raise HTTPException(
                status_code=422,
                detail=_adapter_reason(
                    scope.project_type, source_project_types(plugin)
                ),
            )

    with sessions().begin() as db:
        for update in body.adapters:
            project_context.upsert_plugin_config(
                db,
                "source",
                update.id,
                update.enabled,
                update.parameters,
                scope.project_id,
            )
    return _project_adapters(scope)


@router.get(
    "/api/v1/projects/{project_id}/source-status",
    response_model=ProjectSourceStatus,
)
def get_project_source_status(
    project_id: str,
    scope: Annotated[ProjectContext, Depends(project_path_scope)],
):
    from . import auto_build

    return ProjectSourceStatus(**auto_build.source_status(scope.project_id))


@router.get(
    "/api/v1/projects/{project_id}/export/ossie",
    response_class=Response,
    responses={
        200: {
            "description": "Current knowledge generation exported as an Apache Ossie model",
            "content": {
                "application/yaml": {"schema": {"type": "string"}},
                "application/json": {"schema": {"type": "string"}},
            },
        },
        401: {"description": "Not authenticated"},
        404: {"description": "Project not found"},
        409: {"description": "Project state does not allow export"},
        503: {"description": "Service unavailable"},
    },
)
def export_project_ossie(
    project_id: str,
    requester: Annotated[Requester, Depends(current_requester)],
    format: Literal["yaml", "json"] = "yaml",
    database: str | None = None,
):
    from .ossie_export import (
        EmptyKnowledgeGenerationError,
        OssieExportError,
        UnsupportedProjectTypeError,
        export_ossie,
    )
    from .storage_errors import StorageUnavailable

    scope = resolve_project_scope(project_id, requester, allow_frozen=False)
    try:
        content = export_ossie(
            project_id=scope.project_id,
            format=format,
            database=database,
            project_type=scope.project_type,
        )
    except UnsupportedProjectTypeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except EmptyKnowledgeGenerationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OssieExportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except StorageUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    media_type = (
        "application/json; charset=utf-8"
        if format == "json"
        else "application/yaml; charset=utf-8"
    )
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": (
                f'attachment; filename="{scope.project_id}.ossie.{format}"'
            )
        },
    )


def project_id_candidate(name: str) -> str:
    """Build a storage-safe id from an ASCII view of the project name."""
    base = re.sub(r"[^a-z0-9]+", "", name.lower())[:24]
    if not base:
        base = "project"
    if not base[0].isalpha():
        base = ("p" + base)[:24]
    return base


def _unique_project_id(db, name: str) -> str:
    base = project_id_candidate(name)
    candidate = base
    suffix = 2
    while candidate == DEFAULT_PROJECT_ID or db.get(Project, candidate) is not None:
        tail = str(suffix)
        candidate = base[: 24 - len(tail)] + tail
        suffix += 1
    return candidate


def _remove_empty_root(root) -> None:
    try:
        root.rmdir()
    except OSError:
        pass


def create_project_record(
    name: str,
    project_type: ProjectType,
    *,
    actor_id: str | None = None,
    actor_name: str | None = None,
) -> Project:
    """Create a project, its settings, initial generation and source directory."""
    name = name.strip()
    if not name:
        raise ValueError("Project name is required")
    root = projects_root()
    staging = root / f".creating-{uuid.uuid4().hex}"
    with sessions().begin() as db:
        if (
            db.query(Project).filter(func.lower(Project.name) == name.lower()).first()
            is not None
        ):
            raise ProjectNameTaken(name)
        project_id = _unique_project_id(db, name)
        db.query(ProjectDeletion).filter(
            ProjectDeletion.project_id == project_id,
            ProjectDeletion.status == "completed",
        ).delete(synchronize_session=False)
        final_source = project_source_directory(project_id)
        root.mkdir(parents=True, exist_ok=True)
        try:
            (staging / "source").mkdir(parents=True, exist_ok=False)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            _remove_empty_root(root)
            raise
        try:
            project = Project(
                id=project_id,
                name=name,
                type=project_type,
                status="active",
            )
            db.add(project)
            db.flush()
            db.add_all(
                [
                    ProjectSetting(
                        project_id=project_id,
                        key=SOURCE_DIRECTORY_KEY,
                        value=str(final_source),
                    ),
                    ProjectSetting(
                        project_id=project_id,
                        key=GENERATION_PREFIX_KEY,
                        value=project_id + "_",
                    ),
                ]
            )
            project_context.write_discovery_preset(
                db, project_id, project_context.DTB_AUDIT_DISCOVERY_PRESET
            )
            generation = project_id + "_initial"
            db.add(KnowledgeGeneration(name=generation, project_id=project_id))
            db.add(GenerationPointer(project_id=project_id, generation=generation))
            if actor_id is not None:
                record_project_audit(
                    db,
                    project_id=project_id,
                    actor_id=actor_id,
                    actor_name=actor_name or actor_id,
                    action="project.create",
                    detail={"name": name, "type": project_type},
                )
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            _remove_empty_root(root)
            raise
    try:
        os.rename(staging, final_source.parent)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        with sessions().begin() as db:
            db.query(ProjectAudit).filter(
                ProjectAudit.project_id == project_id
            ).delete()
            db.query(ProjectSetting).filter(
                ProjectSetting.project_id == project_id
            ).delete()
            db.query(KnowledgeGeneration).filter(
                KnowledgeGeneration.project_id == project_id
            ).delete()
            db.query(GenerationPointer).filter(
                GenerationPointer.project_id == project_id
            ).delete()
            db.query(Project).filter(Project.id == project_id).delete()
        _remove_empty_root(root)
        raise
    with sessions()() as db:
        return db.get(Project, project_id)


@router.post("/api/v1/projects/{project_id}/archive", response_model=ProjectView)
def archive_project_route(
    project_id: str,
    requester: Annotated[Requester, Depends(current_requester)],
    _: Annotated[str, Depends(admin)],
):
    from .project_deletion import archive_project

    with sessions()() as db:
        name = actor_name(db, requester)
    archive_project(project_id, requester.id, name)
    with sessions()() as db:
        project = db.get(Project, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")
        return _view_for_user(db, project, requester)


@router.post("/api/v1/projects/{project_id}/restore", response_model=ProjectView)
def restore_project_route(
    project_id: str,
    requester: Annotated[Requester, Depends(current_requester)],
    _: Annotated[str, Depends(admin)],
):
    from .project_deletion import restore_project

    with sessions()() as db:
        name = actor_name(db, requester)
    restore_project(project_id, requester.id, name)
    with sessions()() as db:
        project = db.get(Project, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")
        return _view_for_user(db, project, requester)


@router.post("/api/v1/projects/{project_id}/delete", status_code=204)
def delete_project_route(
    project_id: str,
    body: ProjectDeleteRequest,
    requester: Annotated[Requester, Depends(current_requester)],
    _: Annotated[str, Depends(admin)],
):
    from .project_deletion import prepare_deletion, run_deletion

    with sessions()() as db:
        name = actor_name(db, requester)
    state = prepare_deletion(project_id, body.name, requester.id, name)
    if state == "completed":
        return Response(status_code=204)
    try:
        run_deletion(project_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail="项目删除失败，可重试") from exc
    return Response(status_code=204)


@router.get("/api/v1/projects", response_model=list[ProjectView])
def list_projects(
    requester: Annotated[Requester, Depends(current_requester)],
):
    with sessions()() as db:
        rows = list(_accessible_projects_query(db, requester))
        return [_view_for_user(db, project, requester) for project in rows]


@router.post("/api/v1/projects", response_model=ProjectView, status_code=201)
def create_project(
    body: ProjectCreate,
    requester: Annotated[Requester, Depends(current_requester)],
):
    with sessions()() as db:
        require_permission(db, requester.id, "project.create")
        name = actor_name(db, requester)
    try:
        project = create_project_record(
            body.name,
            body.type,
            actor_id=requester.id,
            actor_name=name,
        )
    except ProjectNameTaken as exc:
        raise HTTPException(
            status_code=409, detail="Project name already exists"
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    from .scheduler import scheduler

    scheduler.configure(0, project_id=project.id)
    with sessions()() as db:
        return _view_for_user(db, project, requester)


@router.patch("/api/v1/projects/{project_id}", response_model=ProjectView)
def rename_project(
    project_id: str,
    body: ProjectUpdate,
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("project.rename", allow_frozen=False)),
    ],
    requester: Annotated[Requester, Depends(current_requester)],
):
    with sessions().begin() as db:
        project = db.get(Project, scope.project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")
        if project.status in FROZEN_STATUSES:
            raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)
        previous = project.name
        project.name = body.name
        db.flush()
        if body.name != previous:
            record_project_audit(
                db,
                project_id=scope.project_id,
                actor_id=requester.id,
                actor_name=actor_name(db, requester),
                action="project.rename",
                detail={"from": previous, "to": body.name},
            )
        return _view_for_user(db, project, requester)


def _member_role_ids(db, project_id: str, user_id: str) -> list[str]:
    rows = (
        db.query(ProjectRoleBinding.role_id)
        .filter(
            ProjectRoleBinding.project_id == project_id,
            ProjectRoleBinding.user_id == user_id,
        )
        .all()
    )
    if rows:
        return sorted({row[0] for row in rows})
    legacy = db.get(ProjectMember, (project_id, user_id))
    if legacy is None:
        return []
    return ["project_manager" if legacy.role == "admin" else "platform_user"]


def _member_compat_role(db, role_ids: list[str]) -> ProjectRole:
    for role_id in role_ids:
        role = db.get(Role, role_id)
        if role is not None and "member.manage" in role_permissions(role):
            return "admin"
    return "member"


@router.get(
    "/api/v1/projects/{project_id}/members",
    response_model=list[ProjectMemberView],
)
def list_project_members(
    project_id: str,
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("member.manage", allow_frozen=True)),
    ],
):
    with sessions()() as db:
        member_ids = {
            row[0]
            for row in db.query(ProjectMember.token_id)
            .filter(ProjectMember.project_id == scope.project_id)
            .all()
        } | {
            row[0]
            for row in db.query(ProjectRoleBinding.user_id)
            .filter(ProjectRoleBinding.project_id == scope.project_id)
            .all()
        }
        if not member_ids:
            return []
        users = (
            db.query(User)
            .filter(User.id.in_(member_ids), User.status == "active")
            .order_by(User.name, User.id)
            .all()
        )
        result = []
        for user in users:
            role_ids = _member_role_ids(db, scope.project_id, user.id)
            compat_role = _member_compat_role(db, role_ids)
            result.append(
                ProjectMemberView(
                    id=user.id,
                    user_id=user.id,
                    token_id=user.id,
                    name=user.name,
                    role=compat_role,
                    role_ids=role_ids,
                )
            )
        return result


def _resolve_target_role_ids(body: ProjectMemberUpdate) -> list[str]:
    if body.role_ids is not None:
        cleaned = sorted(set(body.role_ids))
        if not cleaned:
            raise HTTPException(
                status_code=422, detail="At least one role_id is required"
            )
        return cleaned
    if body.role is not None:
        return ["project_manager" if body.role == "admin" else "platform_user"]
    raise HTTPException(status_code=422, detail="role or role_ids is required")


@router.get(
    "/api/v1/projects/{project_id}/delegatable-roles",
    response_model=list[RoleView],
)
def list_project_delegatable_roles(
    project_id: str,
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("member.manage", allow_frozen=True)),
    ],
    requester: Annotated[Requester, Depends(current_requester)],
):
    with sessions()() as db:
        return [
            role_view(role)
            for role in delegatable_project_roles(db, requester.id, scope.project_id)
        ]


@router.put(
    "/api/v1/projects/{project_id}/members/{token_id}",
    response_model=ProjectMemberView,
)
def put_project_member(
    project_id: str,
    token_id: str,
    body: ProjectMemberUpdate,
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("member.manage", allow_frozen=False)),
    ],
    requester: Annotated[Requester, Depends(current_requester)],
):
    if body.role_ids is None and body.role is None:
        raise HTTPException(status_code=422, detail="role or role_ids is required")
    if body.role_ids is not None and not sorted(set(body.role_ids)):
        raise HTTPException(status_code=422, detail="At least one role_id is required")

    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        _reverify_project_write_auth(
            db, requester.id, scope.project_id, "member.manage"
        )
        target = (
            db.query(User).filter(User.id == token_id, User.status == "active").first()
        )
        if target is None:
            raise HTTPException(status_code=404, detail="Token not found")
        if is_active_platform_admin(db, target.id):
            raise HTTPException(
                status_code=422,
                detail="System administrator tokens cannot be project members",
            )

        prev_role_ids = _member_role_ids(db, scope.project_id, token_id)
        prev_compat_role = (
            _member_compat_role(db, prev_role_ids) if prev_role_ids else None
        )
        preserving_compat = (
            body.role_ids is None
            and bool(prev_role_ids)
            and body.role == prev_compat_role
        )
        if preserving_compat:
            target_role_ids = list(prev_role_ids)
        else:
            target_role_ids = _resolve_target_role_ids(body)

        target_roles: list[Role] = []
        for role_id in target_role_ids:
            role = db.get(Role, role_id)
            if role is None:
                raise HTTPException(status_code=422, detail=f"Unknown role: {role_id}")
            if role.scope != "project":
                raise HTTPException(
                    status_code=422,
                    detail="Only project-scoped roles can be assigned to project members",
                )
            if not preserving_compat and not role_permissions(role):
                raise HTTPException(
                    status_code=422,
                    detail=f"Role has no permissions: {role.id}",
                )
            target_roles.append(role)

        is_admin_caller = is_active_platform_admin(db, requester.id)
        if not is_admin_caller and not preserving_compat:
            allowed = delegatable_permissions(db, requester.id, scope.project_id)
            for role in target_roles:
                if not role.delegatable:
                    raise HTTPException(
                        status_code=403,
                        detail=f"Role is not delegatable: {role.id}",
                    )
                if not role_permissions(role) <= allowed:
                    raise HTTPException(
                        status_code=403,
                        detail="Cannot delegate permissions beyond your own in this project",
                    )

        new_compat_role = _member_compat_role(db, target_role_ids)

        ensure_explicit_project_managers_remain(
            db,
            [scope.project_id],
            project_role_ids_override={token_id: frozenset(target_role_ids)},
        )

        prior_grantors = dict(
            db.query(ProjectRoleBinding.role_id, ProjectRoleBinding.granted_by)
            .filter_by(project_id=scope.project_id, user_id=token_id)
            .all()
        )

        member = db.get(ProjectMember, (scope.project_id, token_id))
        if member is None:
            member = ProjectMember(
                project_id=scope.project_id,
                token_id=token_id,
                role=new_compat_role,
            )
            db.add(member)
            action = "member.add"
        else:
            member.role = new_compat_role
            action = "member.update"
        db.flush()

        # Compatibility triggers can change bindings while the member row is flushed.
        bindings = {
            binding.role_id: binding
            for binding in db.query(ProjectRoleBinding)
            .filter_by(project_id=scope.project_id, user_id=token_id)
            .all()
        }
        for role_id in bindings.keys() - set(target_role_ids):
            db.delete(bindings[role_id])
        for role_id in target_role_ids:
            grantor = prior_grantors.get(role_id, requester.id)
            if role_id in bindings:
                bindings[role_id].granted_by = grantor
            else:
                db.add(
                    ProjectRoleBinding(
                        project_id=scope.project_id,
                        user_id=token_id,
                        role_id=role_id,
                        granted_by=grantor,
                    )
                )
        db.flush()

        record_project_audit(
            db,
            project_id=scope.project_id,
            actor_id=requester.id,
            actor_name=actor_name(db, requester),
            action=action,
            detail={
                "token_id": token_id,
                "user_id": token_id,
                "token_name": target.name,
                "from": prev_compat_role,
                "to": new_compat_role,
                "role_ids": target_role_ids,
            },
        )
        return ProjectMemberView(
            id=target.id,
            user_id=target.id,
            token_id=target.id,
            name=target.name,
            role=new_compat_role,
            role_ids=target_role_ids,
        )


@router.delete(
    "/api/v1/projects/{project_id}/members/{token_id}",
    status_code=204,
)
def delete_project_member(
    project_id: str,
    token_id: str,
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("member.manage", allow_frozen=False)),
    ],
    requester: Annotated[Requester, Depends(current_requester)],
):
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        _reverify_project_write_auth(
            db, requester.id, scope.project_id, "member.manage"
        )
        target = (
            db.query(User).filter(User.id == token_id, User.status == "active").first()
        )
        if target is None:
            raise HTTPException(status_code=404, detail="Token not found")
        prev_role_ids = _member_role_ids(db, scope.project_id, token_id)
        member = db.get(ProjectMember, (scope.project_id, token_id))
        if member is None and not prev_role_ids:
            raise HTTPException(status_code=404, detail="Membership not found")
        prev_compat_role = _member_compat_role(db, prev_role_ids)
        ensure_explicit_project_managers_remain(
            db,
            [scope.project_id],
            excluding_user_id=token_id,
        )
        db.query(ProjectRoleBinding).filter(
            ProjectRoleBinding.project_id == scope.project_id,
            ProjectRoleBinding.user_id == token_id,
        ).delete(synchronize_session=False)
        if member is not None:
            db.delete(member)
        db.flush()
        record_project_audit(
            db,
            project_id=scope.project_id,
            actor_id=requester.id,
            actor_name=actor_name(db, requester),
            action="member.remove",
            detail={
                "token_id": token_id,
                "user_id": token_id,
                "token_name": target.name,
                "from": prev_compat_role,
                "to": None,
            },
        )


@router.get("/api/v1/users", response_model=list[ProjectUserView])
def list_users(
    requester: Annotated[Requester, Depends(current_requester)],
    project: Annotated[str | None, Query()] = None,
):
    with sessions()() as db:
        is_admin_caller = is_active_platform_admin(db, requester.id)
        if is_admin_caller:
            if project is not None:
                _resolve_project_context(project, requester, allow_frozen=True)
                platform_admin_ids = {
                    row[0]
                    for row in db.query(PlatformRoleBinding.user_id)
                    .filter(PlatformRoleBinding.role_id == "platform_admin")
                    .all()
                }
                candidates = (
                    db.query(User)
                    .filter(User.status == "active", User.role != "admin")
                    .order_by(User.name, User.id)
                    .all()
                )
                return [
                    ProjectUserView(id=row.id, name=row.name, role=row.role)
                    for row in candidates
                    if row.id not in platform_admin_ids
                ]
            candidates = (
                db.query(User)
                .filter(User.status == "active")
                .order_by(User.name, User.id)
                .all()
            )
            return [
                ProjectUserView(id=row.id, name=row.name, role=row.role)
                for row in candidates
            ]

        if project is not None:
            scope = _resolve_project_context(project, requester, allow_frozen=True)
            require_permission(db, requester.id, "member.manage", scope.project_id)
            target_project_id = scope.project_id
        else:
            project_ids = [row[0] for row in db.query(Project.id).all()]
            managed = [
                pid
                for pid in project_ids
                if {"project.read", "member.manage"}
                <= effective_permissions(db, requester.id, pid)
            ]
            if not managed:
                raise HTTPException(status_code=403, detail="Project admin required")
            if len(managed) > 1:
                raise HTTPException(status_code=422, detail="请指定项目")
            target_project_id = managed[0]

        if not delegatable_project_roles(db, requester.id, target_project_id):
            return []
        caller_delegatable = delegatable_permissions(
            db, requester.id, target_project_id
        )
        platform_admin_ids = {
            row[0]
            for row in db.query(PlatformRoleBinding.user_id)
            .filter(PlatformRoleBinding.role_id == "platform_admin")
            .all()
        }
        candidates = (
            db.query(User)
            .filter(User.status == "active", User.role != "admin")
            .order_by(User.name, User.id)
            .all()
        )
        return [
            ProjectUserView(id=row.id, name=row.name, role=row.role)
            for row in candidates
            if row.id not in platform_admin_ids
            and project_permissions(db, row.id, target_project_id) <= caller_delegatable
        ]


@router.get(
    "/api/v1/projects/{project_id}/audit",
    response_model=list[ProjectAuditView],
)
def list_project_audit(
    project_id: str,
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_path_scope("member.manage", allow_frozen=True)),
    ],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    with sessions()() as db:
        rows = (
            db.query(ProjectAudit)
            .filter(ProjectAudit.project_id == scope.project_id)
            .order_by(ProjectAudit.created_at.desc(), ProjectAudit.id.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )
        result = []
        for row in rows:
            try:
                detail = json.loads(row.detail)
            except (TypeError, json.JSONDecodeError):
                detail = {}
            result.append(
                ProjectAuditView(
                    id=row.id,
                    project_id=row.project_id,
                    actor_id=row.actor_id,
                    actor_name=row.actor_name,
                    action=row.action,
                    detail=detail if isinstance(detail, dict) else {},
                    created_at=row.created_at,
                )
            )
        return result
