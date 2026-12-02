"""REST endpoints for per-project rerank toggle with pre-enable verification."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from . import project_context
from .auth import Requester, current_requester
from .db import Project, Setting, sessions
from .project_api import ProjectType, admin_project_path_scope, project_path_scope
from .project_audit import actor_name, record_project_audit
from .project_context import (
    ARCHIVED_DETAIL,
    FROZEN_STATUSES,
    ProjectContext,
)
from .rerank_config import (
    RerankProbeError,
    probe_rerank_endpoint,
    rerank_config_from_values,
    resolve_rerank_api_key,
    validate_rerank_transport_security,
)

router = APIRouter()

DOCUMENT_RERANK_DETAIL = "仅数仓型项目支持重排"


class ProjectRerankView(BaseModel):
    project_id: str
    project_type: ProjectType
    enabled: bool
    supported: bool
    platform_configured: bool
    reason: str | None = None


class ProjectRerankUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


def _platform_values(db) -> dict[str, str]:
    return {row.key: row.value for row in db.query(Setting).all()}


def _platform_rerank_configured(db) -> bool:
    try:
        cfg = rerank_config_from_values(_platform_values(db), require_configured=True)
        if cfg.url is not None:
            validate_rerank_transport_security(
                cfg.url, secret=resolve_rerank_api_key() or ""
            )
        return True
    except ValueError:
        return False


def _rerank_view(db, scope: ProjectContext) -> ProjectRerankView:
    supported = scope.project_type == "warehouse"
    return ProjectRerankView(
        project_id=scope.project_id,
        project_type=scope.project_type,  # type: ignore[arg-type]
        enabled=project_context.read_rerank_enabled(db, scope.project_id),
        supported=supported,
        platform_configured=_platform_rerank_configured(db),
        reason=None if supported else DOCUMENT_RERANK_DETAIL,
    )


@router.get(
    "/api/v1/projects/{project_id}/rerank",
    response_model=ProjectRerankView,
)
def get_project_rerank(
    project_id: str,
    scope: Annotated[ProjectContext, Depends(project_path_scope)],
):
    with sessions()() as db:
        return _rerank_view(db, scope)


@router.put(
    "/api/v1/projects/{project_id}/rerank",
    response_model=ProjectRerankView,
    responses={
        401: {"description": "Not authenticated"},
        403: {"description": "Project admin required"},
        404: {"description": "Project not found"},
        409: {"description": "Project is archived or deleting"},
        422: {"description": "Project type or platform rerank configuration invalid"},
        502: {"description": "Rerank service protocol validation failed"},
        503: {"description": "Rerank service unavailable or timed out"},
    },
)
def put_project_rerank(
    project_id: str,
    body: ProjectRerankUpdate,
    scope: Annotated[ProjectContext, Depends(admin_project_path_scope)],
    requester: Annotated[Requester, Depends(current_requester)],
):
    if scope.status in FROZEN_STATUSES:
        raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)

    probed_config = None
    if body.enabled:
        if scope.project_type != "warehouse":
            raise HTTPException(status_code=422, detail=DOCUMENT_RERANK_DETAIL)
        with sessions()() as db:
            values = _platform_values(db)
        try:
            probed_config = rerank_config_from_values(values, require_configured=True)
            probe_rerank_endpoint(probed_config, project_id=scope.project_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except RerankProbeError as exc:
            raise HTTPException(
                status_code=exc.status_code, detail=exc.detail
            ) from None

    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        project = db.get(Project, scope.project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")
        if project.status in FROZEN_STATUSES:
            raise HTTPException(status_code=409, detail=ARCHIVED_DETAIL)
        if body.enabled and project.type != "warehouse":
            raise HTTPException(status_code=422, detail=DOCUMENT_RERANK_DETAIL)
        if probed_config is not None:
            try:
                current_config = rerank_config_from_values(
                    _platform_values(db), require_configured=True
                )
            except ValueError:
                current_config = None
            if current_config != probed_config:
                raise HTTPException(
                    status_code=409,
                    detail="平台重排配置已变更，请重新启用",
                )
        project_context.write_rerank_enabled(db, scope.project_id, body.enabled)
        db.flush()
        record_project_audit(
            db,
            project_id=scope.project_id,
            actor_id=requester.id,
            actor_name=actor_name(db, requester),
            action="project.rerank",
            detail={"enabled": body.enabled},
        )
        return _rerank_view(db, scope)
