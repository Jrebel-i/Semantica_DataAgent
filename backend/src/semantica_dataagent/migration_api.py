"""Snapshot-scoped migration status and page execution."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from . import migration_scan
from .auth import Requester, current_requester
from .db import MigrationManifest, sessions
from .project_api import _resolve_project_context, require_project_permission
from .storage_errors import StorageUnavailable

router = APIRouter()


class CategoryStatus(BaseModel):
    category: str
    scope: str | None = None
    input: None = None
    obligations: None = None
    effective: None = None
    adjudications: None = None
    status: None = None
    blockers: list[str] = []


class ReadDecisionPlaceholder(BaseModel):
    generation: str
    mode: None = None
    source_doc_readable: None = None
    reason: None = None
    category_state: None = None


class MigrationStatus(BaseModel):
    snapshot_id: str
    generation: str
    snapshot_hash: str
    parent_snapshot: str | None
    run_id: str
    next_page: int | None
    overall: str
    categories: list[CategoryStatus]
    read_decision: ReadDecisionPlaceholder


def _authorize(snapshot, requester, *, allow_frozen):
    if snapshot is None:
        raise HTTPException(404, "Migration snapshot not found")
    try:
        scope = _resolve_project_context(
            snapshot.project_id, requester, allow_frozen=allow_frozen
        )
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        raise HTTPException(404, "Migration snapshot not found") from None
    require_project_permission(
        scope, requester, "discovery.manage", allow_frozen=allow_frozen
    )


@router.get("/api/v1/migrations/{snapshot_id}/status", response_model=MigrationStatus)
def migration_status(
    snapshot_id: str, requester: Annotated[Requester, Depends(current_requester)]
):
    with sessions()() as db, db.begin():
        db.execute(text("BEGIN"))
        snapshot = db.get(MigrationManifest, snapshot_id)
        _authorize(snapshot, requester, allow_frozen=True)
        progress = migration_scan.scan_progress(db, snapshot)
        return MigrationStatus(
            snapshot_id=snapshot.snapshot_id,
            generation=snapshot.generation,
            snapshot_hash=snapshot.snapshot_hash,
            parent_snapshot=snapshot.parent_snapshot,
            run_id=progress.run_id,
            next_page=progress.next_page,
            overall=snapshot.state,
            categories=[
                CategoryStatus(category=category) for category in snapshot.categories
            ],
            read_decision=ReadDecisionPlaceholder(generation=snapshot.generation),
        )


class ScanPageRequest(BaseModel):
    run_id: str = Field(min_length=1, description="Run ID from migration status")
    page: int = Field(default=0, ge=0, le=2_147_483_647, description="Zero-based page")
    restart: bool = Field(
        default=False, description="Start a new scan run on page zero"
    )


@router.post(
    "/api/v1/migrations/{snapshot_id}/scan",
    response_model=migration_scan.ScanProgress,
    responses={
        409: {
            "description": "Page, run or generation conflict; reload status before retrying"
        },
        503: {
            "description": "Page extraction failed; reload status to retry this page"
        },
    },
)
def execute_scan_page(
    snapshot_id: str,
    body: ScanPageRequest,
    requester: Annotated[Requester, Depends(current_requester)],
):
    """Execute the requested zero-based page in the current scan run."""
    with sessions()() as db:
        _authorize(
            db.get(MigrationManifest, snapshot_id), requester, allow_frozen=False
        )
    try:
        return migration_scan.scan_page(
            snapshot_id, body.run_id, body.page, requester, restart=body.restart
        )
    except migration_scan.ScanConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except OperationalError as exc:
        if migration_scan.is_sqlite_busy(exc):
            raise HTTPException(409, "Migration scan is busy; retry the page") from exc
        raise
    except StorageUnavailable as exc:
        raise HTTPException(
            503, "Migration scan page failed; reload status to retry"
        ) from exc
