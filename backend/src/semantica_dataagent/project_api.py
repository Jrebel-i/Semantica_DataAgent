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

from . import auto_build, project_context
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
    Token,
    User,
    sessions,
)
from .permissions import (
    effective_permissions,
    evaluate,
    project_ids_with_permission,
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


class ProjectMemberView(BaseModel):
    id: str
    name: str
    role: ProjectRole


class ProjectDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)


class ProjectMemberUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: ProjectRole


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


def ensure_default_project_member(db, token: Token) -> None:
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


def _view(project: Project, my_role: ProjectRole) -> ProjectView:
    return ProjectView(
        id=project.id,
        name=project.name,
        type=project.type,
        status=project.status,
        created_at=project.created_at,
        my_role=my_role,
    )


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
    not_found_detail: str = "查询不存在",
) -> Project:
    """Recheck a saved query's project against the caller's current authority.

    The project id comes from the query plan itself.  Access requires an
    existing project, a non-revoked token, and either the system administrator
    role or a current membership row.  Archived and deleting projects are
    frozen.  Kept here so REST, conversation, MCP and download entries share
    one rule.
    """
    token = db.query(Token).filter(Token.id == requester.id).one_or_none()
    project = db.get(Project, project_id)
    if token is None or token.revoked or project is None:
        raise HTTPException(status_code=404, detail=not_found_detail)
    if token.role != "admin" and db.get(ProjectMember, (project_id, token.id)) is None:
        raise HTTPException(status_code=404, detail=not_found_detail)
    if project.status in FROZEN_STATUSES:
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
        member = db.get(ProjectMember, (scope.project_id, requester.id))
        return member is not None and member.role == "admin"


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


ProjectSourceState = Literal["pending", "building", "effective", "failed", "unknown"]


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
    "/api/v1/projects/{project_id}/schedule", response_model=ProjectScheduleView
)
def get_project_schedule(
    project_id: str,
    scope: Annotated[ProjectContext, Depends(admin_project_path_scope)],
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
    scope: Annotated[ProjectContext, Depends(admin_project_path_scope)],
):
    from .scheduler import build_cron_scheduler, scheduler

    cron_fields = body.model_fields_set & {"enabled", "schedule_cron", "timezone"}
    if not cron_fields:
        if body.interval_seconds is None:
            raise HTTPException(status_code=422, detail="必须提供调度配置参数")
        with sessions().begin() as db:
            project_context.write_project_setting_value(
                db, scope.project_id, SCHEDULE_INTERVAL_KEY, str(body.interval_seconds)
            )
            state = project_context.read_build_schedule(db, scope.project_id)
        scheduler.configure(body.interval_seconds, project_id=scope.project_id)
        return _schedule_view(state)

    try:
        with sessions().begin() as db:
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
    scope: Annotated[ProjectContext, Depends(admin_project_path_scope)],
):
    return AutoBuildView(enabled=auto_build.auto_build_enabled(scope.project_id))


@router.put("/api/v1/projects/{project_id}/auto-build", response_model=AutoBuildView)
def set_project_auto_build(
    project_id: str,
    body: AutoBuildUpdate,
    scope: Annotated[ProjectContext, Depends(admin_project_path_scope)],
):
    with sessions().begin() as db:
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
    scope: Annotated[ProjectContext, Depends(admin_project_path_scope)],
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
    scope: Annotated[ProjectContext, Depends(admin_project_path_scope)],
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
    scope: Annotated[ProjectContext, Depends(admin_project_path_write_scope)],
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
        return _view(project, "admin")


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
        return _view(project, "admin")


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
        projects = _accessible_projects_query(db, requester).all()
        if not projects:
            return []
        result: list[ProjectView] = []
        for project in projects:
            perms = effective_permissions(db, requester.id, project.id)
            my_role: ProjectRole = (
                "admin"
                if requester.role == "admin" or "member.manage" in perms
                else "member"
            )
            result.append(_view(project, my_role))
        return result


@router.post("/api/v1/projects", response_model=ProjectView, status_code=201)
def create_project(
    body: ProjectCreate,
    requester: Annotated[Requester, Depends(current_requester)],
    _: Annotated[str, Depends(admin)],
):
    try:
        with sessions()() as db:
            name = actor_name(db, requester)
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
    return _view(project, "admin")


@router.patch("/api/v1/projects/{project_id}", response_model=ProjectView)
def rename_project(
    project_id: str,
    body: ProjectUpdate,
    requester: Annotated[Requester, Depends(current_requester)],
    _: Annotated[str, Depends(admin)],
):
    with sessions().begin() as db:
        project = db.get(Project, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")
        previous = project.name
        project.name = body.name
        db.flush()
        if body.name != previous:
            record_project_audit(
                db,
                project_id=project_id,
                actor_id=requester.id,
                actor_name=actor_name(db, requester),
                action="project.rename",
                detail={"from": previous, "to": body.name},
            )
        return _view(project, "admin")


def _member_admin_count(db, project_id: str) -> int:
    return (
        db.query(ProjectMember)
        .join(Token, Token.id == ProjectMember.token_id)
        .filter(
            ProjectMember.project_id == project_id,
            ProjectMember.role == "admin",
            Token.revoked.is_(False),
        )
        .count()
    )


@router.get(
    "/api/v1/projects/{project_id}/members",
    response_model=list[ProjectMemberView],
)
def list_project_members(
    project_id: str,
    scope: Annotated[ProjectContext, Depends(admin_project_path_scope)],
):
    with sessions()() as db:
        rows = (
            db.query(Token)
            .join(ProjectMember, ProjectMember.token_id == Token.id)
            .filter(
                ProjectMember.project_id == scope.project_id,
                Token.revoked.is_(False),
            )
            .order_by(Token.name, Token.id)
            .all()
        )
        roles = {
            member.token_id: member.role
            for member in db.query(ProjectMember)
            .filter(ProjectMember.project_id == scope.project_id)
            .all()
        }
        return [
            ProjectMemberView(id=row.id, name=row.name, role=roles[row.id])
            for row in rows
        ]


@router.put(
    "/api/v1/projects/{project_id}/members/{token_id}",
    response_model=ProjectMemberView,
)
def put_project_member(
    project_id: str,
    token_id: str,
    body: ProjectMemberUpdate,
    scope: Annotated[ProjectContext, Depends(admin_project_path_scope)],
    requester: Annotated[Requester, Depends(current_requester)],
):
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        token = (
            db.query(Token)
            .filter(Token.id == token_id, Token.revoked.is_(False))
            .first()
        )
        if token is None:
            raise HTTPException(status_code=404, detail="Token not found")
        if token.role == "admin":
            raise HTTPException(
                status_code=422,
                detail="System administrator tokens cannot be project members",
            )
        member = db.get(ProjectMember, (scope.project_id, token_id))
        previous = member.role if member is not None else None
        if (
            previous == "admin"
            and body.role != "admin"
            and _member_admin_count(db, scope.project_id) <= 1
        ):
            raise HTTPException(
                status_code=409,
                detail="Cannot remove or demote the last project administrator",
            )
        if member is None:
            member = ProjectMember(
                project_id=scope.project_id, token_id=token_id, role=body.role
            )
            db.add(member)
            action = "member.add"
        else:
            member.role = body.role
            action = "member.update"
        db.flush()
        record_project_audit(
            db,
            project_id=scope.project_id,
            actor_id=requester.id,
            actor_name=actor_name(db, requester),
            action=action,
            detail={
                "token_id": token_id,
                "token_name": token.name,
                "from": previous,
                "to": body.role,
            },
        )
        return ProjectMemberView(id=token.id, name=token.name, role=body.role)


@router.delete(
    "/api/v1/projects/{project_id}/members/{token_id}",
    status_code=204,
)
def delete_project_member(
    project_id: str,
    token_id: str,
    scope: Annotated[ProjectContext, Depends(admin_project_path_scope)],
    requester: Annotated[Requester, Depends(current_requester)],
):
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        token = (
            db.query(Token)
            .filter(Token.id == token_id, Token.revoked.is_(False))
            .first()
        )
        if token is None:
            raise HTTPException(status_code=404, detail="Token not found")
        member = db.get(ProjectMember, (scope.project_id, token_id))
        if member is None:
            raise HTTPException(status_code=404, detail="Membership not found")
        if member.role == "admin" and _member_admin_count(db, scope.project_id) <= 1:
            raise HTTPException(
                status_code=409,
                detail="Cannot remove or demote the last project administrator",
            )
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
                "token_name": token.name,
                "from": member.role,
                "to": None,
            },
        )


@router.get("/api/v1/users", response_model=list[ProjectUserView])
def list_users(requester: Annotated[Requester, Depends(current_requester)]):
    with sessions()() as db:
        if requester.role != "admin":
            manages = (
                db.query(ProjectMember)
                .filter(
                    ProjectMember.token_id == requester.id,
                    ProjectMember.role == "admin",
                )
                .first()
            )
            if manages is None:
                raise HTTPException(status_code=403, detail="Project admin required")
        return [
            ProjectUserView(id=row.id, name=row.name, role=row.role)
            for row in db.query(Token)
            .filter(Token.revoked.is_(False))
            .order_by(Token.name, Token.id)
            .all()
        ]


@router.get(
    "/api/v1/projects/{project_id}/audit",
    response_model=list[ProjectAuditView],
)
def list_project_audit(
    project_id: str,
    scope: Annotated[ProjectContext, Depends(admin_project_path_scope)],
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
