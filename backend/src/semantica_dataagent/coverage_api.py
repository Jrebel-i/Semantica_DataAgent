"""Read-only project coverage endpoint."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from . import coverage, project_context
from .project_api import project_permission_query_scope
from .storage_errors import StorageUnavailable

router = APIRouter()
_coverage_scope = project_permission_query_scope("discovery.manage", allow_frozen=True)


@router.get("/api/v1/coverage", response_model=coverage.CoverageReport)
def get_coverage(
    scope: Annotated[project_context.ProjectContext, Depends(_coverage_scope)],
    category: str | None = None,
    generation: str | None = None,
):
    if generation is not None and generation != scope.generation:
        if not project_context.generation_is_readable(scope.project_id, generation):
            raise HTTPException(
                status_code=404, detail="Knowledge generation not found"
            )
        with project_context.bind_generation(scope.project_id, generation):
            scope = project_context.current_project(scope.project_id)
    if not project_context.generation_is_readable(scope.project_id, scope.generation):
        raise HTTPException(status_code=409, detail="No readable knowledge generation")
    try:
        return coverage.read_report(scope, category)
    except StorageUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
