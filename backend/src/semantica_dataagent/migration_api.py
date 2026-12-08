"""Snapshot-scoped migration status."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .auth import Requester, current_requester
from .db import MigrationManifest, sessions
from .project_api import _resolve_project_context, require_project_permission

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
    overall: str
    categories: list[CategoryStatus]
    read_decision: ReadDecisionPlaceholder


@router.get("/api/v1/migrations/{snapshot_id}/status", response_model=MigrationStatus)
def migration_status(
    snapshot_id: str, requester: Annotated[Requester, Depends(current_requester)]
):
    with sessions()() as db:
        snapshot = db.get(MigrationManifest, snapshot_id)
        if snapshot is None:
            raise HTTPException(404, "Migration snapshot not found")
        try:
            scope = _resolve_project_context(
                snapshot.project_id, requester, allow_frozen=True
            )
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            raise HTTPException(404, "Migration snapshot not found") from None
        require_project_permission(
            scope, requester, "discovery.manage", allow_frozen=True
        )
        return MigrationStatus(
            snapshot_id=snapshot.snapshot_id,
            generation=snapshot.generation,
            snapshot_hash=snapshot.snapshot_hash,
            parent_snapshot=snapshot.parent_snapshot,
            overall=snapshot.state,
            categories=[
                CategoryStatus(category=category) for category in snapshot.categories
            ],
            read_decision=ReadDecisionPlaceholder(generation=snapshot.generation),
        )
