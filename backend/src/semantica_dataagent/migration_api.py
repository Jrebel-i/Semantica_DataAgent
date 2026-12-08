"""Snapshot-scoped migration status and page execution."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select, text
from sqlalchemy.exc import OperationalError

from . import migration_scan
from .auth import Requester, bearer, current_requester
from .db import MigrationAdjudication, MigrationManifest, MigrationObligation, sessions
from .migration_obligations import (
    active_terminal_adjudications,
    adjudication_effective,
    snapshot_adjudication_effective,
)
from .project_api import _resolve_project_context, require_project_permission
from .project_audit import actor_name, record_project_audit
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


class AdjudicationCreate(BaseModel):
    kind: Literal[
        "revoked", "merged", "non_semantic", "empty_category", "hash_semantic"
    ]
    category: str = Field(min_length=1)
    doc_ref: str = ""
    obligation_key: str | None = None
    unit_ref: str | None = None
    reason: str = Field(min_length=1)


class ReopenRequest(BaseModel):
    reason: str = Field(min_length=1)


class AdjudicationView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_id: str
    snapshot_id: str | None
    category: str
    kind: str
    doc_ref: str
    obligation_key: str | None
    unit_ref: str | None
    reviewer_id: str
    reason: str
    created_at: datetime
    scope: str
    active: bool
    effective: bool = True


def _audit(db, snapshot, requester, action, detail):
    record_project_audit(
        db,
        project_id=snapshot.project_id,
        actor_id=requester.id,
        actor_name=actor_name(db, requester),
        action=action,
        detail=detail,
    )


def _view(db, row, snapshot):
    if row.scope == "project":
        obligation = db.get(
            MigrationObligation,
            (row.project_id, snapshot.snapshot_id, row.doc_ref, row.obligation_key),
        )
        effective = (
            obligation is not None and adjudication_effective(obligation) == row.id
        )
    else:
        effective = snapshot_adjudication_effective(row, snapshot)
    return AdjudicationView.model_validate(row).model_copy(
        update={"effective": effective}
    )


def _busy(exc):
    if migration_scan.is_sqlite_busy(exc):
        raise HTTPException(409, "Migration is busy; retry") from exc
    raise exc


def _write_requester(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Requester:
    try:
        return current_requester(credentials)
    except OperationalError as exc:
        _busy(exc)


@router.post(
    "/api/v1/migrations/{snapshot_id}/adjudications",
    response_model=AdjudicationView,
    status_code=201,
)
def create_adjudication(
    snapshot_id: str,
    body: AdjudicationCreate,
    requester: Annotated[Requester, Depends(_write_requester)],
):
    terminal = body.kind in ("revoked", "merged", "non_semantic")
    if terminal and (not body.doc_ref or not body.obligation_key):
        raise HTTPException(
            422, "Terminal adjudication requires doc_ref and obligation_key"
        )
    if body.kind == "hash_semantic" and (not body.doc_ref or not body.unit_ref):
        raise HTTPException(422, "Hash waiver requires doc_ref and unit_ref")
    try:
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            snapshot = db.get(MigrationManifest, snapshot_id)
            _authorize(snapshot, requester, allow_frozen=False)
            if (
                snapshot.state in ("superseded", "abandoned")
                or body.category not in snapshot.categories
            ):
                raise HTTPException(409, "Snapshot or category is not active")
            if terminal and db.scalar(
                active_terminal_adjudications(snapshot.project_id).where(
                    MigrationAdjudication.doc_ref == body.doc_ref,
                    MigrationAdjudication.obligation_key == body.obligation_key,
                )
            ):
                raise HTTPException(409, "Active adjudication already exists")
            row = MigrationAdjudication(
                id=uuid4().hex,
                project_id=snapshot.project_id,
                snapshot_id=snapshot_id,
                category=body.category,
                kind=body.kind,
                doc_ref=body.doc_ref,
                obligation_key=body.obligation_key,
                unit_ref=body.unit_ref,
                reviewer_id=requester.id,
                reason=body.reason,
                created_at=datetime.now(UTC),
                scope="project" if terminal else "snapshot",
                active=True,
            )
            db.add(row)
            replaced = []
            if terminal:
                obligations = db.scalars(
                    select(MigrationObligation)
                    .join(
                        MigrationManifest,
                        MigrationManifest.snapshot_id
                        == MigrationObligation.snapshot_id,
                    )
                    .where(
                        MigrationObligation.project_id == snapshot.project_id,
                        MigrationObligation.doc_ref == body.doc_ref,
                        MigrationObligation.obligation_key == body.obligation_key,
                        MigrationManifest.state.not_in(("superseded", "abandoned")),
                    )
                ).all()
                for obligation in obligations:
                    if obligation.resolved_by:
                        replaced.append(
                            {
                                "snapshot_id": obligation.snapshot_id,
                                "resolved_by": obligation.resolved_by,
                            }
                        )
                    obligation.resolved_by = row.id
                    obligation.status = "adjudicated"
            _audit(
                db,
                snapshot,
                requester,
                "migration_adjudication_create",
                {
                    "id": row.id,
                    "snapshot_id": snapshot_id,
                    "reason": body.reason,
                    "replaced": replaced,
                },
            )
            db.flush()
            return _view(db, row, snapshot)
    except OperationalError as exc:
        _busy(exc)


@router.post(
    "/api/v1/migrations/{snapshot_id}/adjudications/{adjudication_id}/reopen",
    response_model=AdjudicationView,
)
def reopen_adjudication(
    snapshot_id: str,
    adjudication_id: str,
    body: ReopenRequest,
    requester: Annotated[Requester, Depends(_write_requester)],
):
    try:
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            snapshot = db.get(MigrationManifest, snapshot_id)
            _authorize(snapshot, requester, allow_frozen=False)
            row = db.get(MigrationAdjudication, adjudication_id)
            if row is None or row.project_id != snapshot.project_id:
                raise HTTPException(404, "Adjudication not found")
            if not row.active:
                raise HTTPException(409, "Adjudication already reopened")
            row.active = False
            _audit(
                db,
                snapshot,
                requester,
                "migration_adjudication_reopen",
                {"id": row.id, "snapshot_id": row.snapshot_id, "reason": body.reason},
            )
            db.flush()
            return _view(db, row, snapshot)
    except OperationalError as exc:
        _busy(exc)


@router.get(
    "/api/v1/migrations/{snapshot_id}/adjudications",
    response_model=list[AdjudicationView],
)
def list_adjudications(
    snapshot_id: str,
    requester: Annotated[Requester, Depends(current_requester)],
    category: str | None = None,
):
    with sessions()() as db:
        snapshot = db.get(MigrationManifest, snapshot_id)
        _authorize(snapshot, requester, allow_frozen=True)
        query = select(MigrationAdjudication).where(
            MigrationAdjudication.project_id == snapshot.project_id,
            or_(
                MigrationAdjudication.scope == "project",
                MigrationAdjudication.snapshot_id == snapshot_id,
            ),
        )
        if category is not None:
            query = query.where(MigrationAdjudication.category == category)
        bindings = {
            (item.doc_ref, item.obligation_key): adjudication_effective(item)
            for item in db.scalars(
                select(MigrationObligation).filter_by(
                    project_id=snapshot.project_id, snapshot_id=snapshot_id
                )
            )
        }
        return [
            AdjudicationView.model_validate(row).model_copy(
                update={
                    "effective": (
                        bindings.get((row.doc_ref, row.obligation_key)) == row.id
                        if row.scope == "project"
                        else snapshot_adjudication_effective(row, snapshot)
                    )
                }
            )
            for row in db.scalars(
                query.order_by(
                    MigrationAdjudication.created_at, MigrationAdjudication.id
                )
            )
        ]
