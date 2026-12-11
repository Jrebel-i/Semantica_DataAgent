"""Snapshot-scoped migration status and page execution."""

import json
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select, text
from sqlalchemy.exc import OperationalError

from . import (
    adoption_preview,
    conflict_records,
    document_migration,
    knowledge,
    migration_category_state,
    migration_scan,
    project_context,
    retrieval_gate,
    source_freeze,
)
from .api_time import UtcDatetime
from .auth import Requester, bearer, current_requester, read_only_requester
from .db import (
    DOCUMENT_MIGRATION_SOURCE,
    DiscoveryRun,
    DocumentMigrationRun,
    KnowledgeGeneration,
    MigrationAdjudication,
    MigrationGenerationState,
    MigrationManifest,
    MigrationObligation,
    MigrationUnit,
    User,
    generation_pointer,
    sessions,
)
from .document_migration_results import (
    BatchDocuments,
    DocumentOutcome,
    document_batches,
    run_query,
)
from .migration_obligations import (
    active_terminal_adjudications,
    adjudication_effective,
    latest_observations,
    observation_is_expressed,
    snapshot_adjudication_effective,
)
from .permissions import MIGRATION_MANAGE_PERMISSION
from .project_api import (
    _resolve_project_context,
    _reverify_project_write_auth,
    project_path_permission_scope,
    project_permission_scope,
    require_project_permission,
)
from .project_audit import actor_name, record_project_audit
from .storage_errors import StorageUnavailable

router = APIRouter()


class ConflictRecordView(BaseModel):
    id: str
    project_id: str
    target_key: str
    category: str | None = None
    doc_ref: str
    section_ref: str | None = None
    content_version: str | None = None
    statement: str
    source_quote: str
    status: Literal["open", "adjudicated", "superseded"]
    adjudicated_by: str | None = None
    adjudication_note: str | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime


class ConflictAdjudication(BaseModel):
    status: Literal["adjudicated", "superseded"]
    note: str = ""


@router.get(
    "/api/v1/projects/{project_id}/conflict-records",
    response_model=list[ConflictRecordView],
)
def conflict_record_list(
    project_id: str,
    scope: Annotated[
        project_context.ProjectContext,
        Depends(project_path_permission_scope("knowledge.read")),
    ],
    category: str | None = None,
    status: Literal["open", "adjudicated", "superseded"] | None = None,
    target_key: str | None = None,
):
    with sessions()() as db:
        rows = conflict_records.list_records(
            db,
            project_id=scope.project_id,
            category=category,
            status=status,
            target_key=target_key,
        )
        return [
            ConflictRecordView.model_validate(row, from_attributes=True) for row in rows
        ]


@router.post(
    "/api/v1/projects/{project_id}/conflict-records/{record_id}/adjudicate",
    response_model=ConflictRecordView,
)
def conflict_record_adjudicate(
    project_id: str,
    record_id: str,
    body: ConflictAdjudication,
    scope: Annotated[
        project_context.ProjectContext,
        Depends(project_path_permission_scope("correction.review", allow_frozen=False)),
    ],
    requester: Annotated[Requester, Depends(current_requester)],
):
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = conflict_records.adjudicate(
            db,
            project_id=scope.project_id,
            record_id=record_id,
            status=body.status,
            reviewer_id=requester.id,
            note=body.note,
        )
        if row is None:
            raise HTTPException(404, "Conflict record not found")
        db.flush()
        return ConflictRecordView.model_validate(row, from_attributes=True)


class CategoryInput(BaseModel):
    total: int
    by_kind: dict[str, int]
    by_scan_state: dict[str, int]
    missing_units: list[tuple[str, str | None]]
    unscanned_reasons: list[str]


class CategoryObligations(BaseModel):
    total: int
    settled: int
    unsettled: int


class EffectiveObligations(BaseModel):
    total: int
    expressed: int
    unexpressed: int


class CategoryAdjudications(BaseModel):
    terminal: int
    empty_category: int
    hash_semantic: int


class CompletionStatus(BaseModel):
    scan_complete: bool
    all_expressed: bool
    empty_category: bool
    all_settled: bool
    freeze_state: source_freeze.FreezeState | None
    admitted: bool


class CategoryStatus(BaseModel):
    category: str
    scope: Literal["snapshot"] = "snapshot"
    input: CategoryInput
    obligations: CategoryObligations
    effective: EffectiveObligations
    adjudications: CategoryAdjudications
    status: CompletionStatus
    blockers: list[str]


def _category_status(
    category: str, detail: retrieval_gate.AdmissionDetail
) -> CategoryStatus:
    settled = detail.expressed + detail.adjudications["terminal"]
    return CategoryStatus(
        category=category,
        input=CategoryInput(
            total=len(detail.units),
            by_kind=dict(Counter(unit.kind for unit in detail.units)),
            by_scan_state=dict(Counter(unit.scan_state for unit in detail.units)),
            missing_units=sorted(
                detail.missing_units, key=lambda key: (key[0], key[1] or "")
            ),
            unscanned_reasons=sorted(detail.unscanned_reasons),
        ),
        obligations=CategoryObligations(
            total=len(detail.obligations),
            settled=settled,
            unsettled=len(detail.obligations) - settled,
        ),
        effective=EffectiveObligations(
            total=detail.denominator,
            expressed=detail.expressed,
            unexpressed=detail.denominator - detail.expressed,
        ),
        adjudications=CategoryAdjudications(**detail.adjudications),
        status=CompletionStatus(
            **detail.criteria,
            freeze_state=detail.freeze_state,
            admitted=detail.admitted,
        ),
        blockers=detail.blockers,
    )


class ReadDecisionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    generation: str | None
    mode: project_context.RetrievalMode | Literal["unavailable"]
    source_doc_readable: bool
    reason: str
    category_state: migration_category_state.CategoryState | None


class MigrationStatus(BaseModel):
    snapshot_id: str
    generation: str
    snapshot_hash: str
    parent_snapshot: str | None
    run_id: str
    next_page: int | None
    snapshot_rescan_required: bool
    overall: Literal[
        "frozen", "scanning", "scanned", "admitted", "abandoned", "superseded"
    ]
    categories: list[CategoryStatus]
    read_decision: ReadDecisionView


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
        scope, requester, MIGRATION_MANAGE_PERMISSION, allow_frozen=allow_frozen
    )


class ActiveSnapshot(BaseModel):
    snapshot_id: str | None


@router.get(
    "/api/v1/projects/{project_id}/migration-snapshot", response_model=ActiveSnapshot
)
def active_snapshot(
    project_id: str,
    requester: Annotated[Requester, Depends(current_requester)],
    generation: str | None = None,
):
    scope = _resolve_project_context(project_id, requester, allow_frozen=True)
    require_project_permission(
        scope, requester, MIGRATION_MANAGE_PERMISSION, allow_frozen=True
    )
    with sessions()() as db, db.begin():
        db.execute(text("BEGIN"))
        if generation is None:
            pointer = generation_pointer(db, scope.project_id)
            generation = (
                pointer.generation if pointer else project_context.DEFAULT_PROJECT_ID
            )
        elif not project_context._generation_is_readable(
            db, scope.project_id, generation, allow_candidate=True, allow_legacy=True
        ):
            raise HTTPException(409, "Knowledge generation is not readable")
        return ActiveSnapshot(
            snapshot_id=db.scalar(
                select(MigrationManifest.snapshot_id)
                .filter_by(project_id=scope.project_id, generation=generation)
                .where(
                    MigrationManifest.source_type.is_(None),
                    MigrationManifest.state.not_in(("superseded", "abandoned")),
                )
            )
        )


@router.get("/api/v1/migrations/{snapshot_id}/status", response_model=MigrationStatus)
def migration_status(
    snapshot_id: str,
    requester: Annotated[Requester, Depends(current_requester)],
    category: str | None = None,
):
    with sessions()() as db, db.begin():
        db.execute(text("BEGIN"))
        snapshot = db.get(MigrationManifest, snapshot_id)
        _authorize(snapshot, requester, allow_frozen=True)
        if snapshot.source_type == DOCUMENT_MIGRATION_SOURCE:
            raise HTTPException(409, "Use the document migration task status")
        progress = migration_scan.scan_progress(db, snapshot)
        with project_context.bind_generation(snapshot.project_id, snapshot.generation):
            project = project_context.current_project(snapshot.project_id)
        details = retrieval_gate.admission_detail(db, snapshot, project)
        overall = (
            "admitted"
            if details and all(detail.admitted for detail in details.values())
            else snapshot.state
        )
        return MigrationStatus(
            snapshot_id=snapshot.snapshot_id,
            generation=snapshot.generation,
            snapshot_hash=snapshot.snapshot_hash,
            parent_snapshot=snapshot.parent_snapshot,
            run_id=progress.run_id,
            next_page=progress.next_page,
            snapshot_rescan_required=snapshot.observation_watermarks is None,
            overall=overall,
            categories=[
                _category_status(category, detail)
                for category, detail in details.items()
            ],
            read_decision=ReadDecisionView.model_validate(
                migration_category_state.read_policy(project, category, persist=False)
            ),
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
    if row.scope == "project" and row.kind != "empty_category":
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


class AdoptCategory(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    category: str = Field(min_length=1)


class AdoptedCategory(BaseModel):
    category: str
    generation: str
    state: Literal["adopted"] = "adopted"


@router.get(
    "/api/v1/migrations/{snapshot_id}/preview-adopt",
    response_model=adoption_preview.AdoptionPreview,
    responses={
        401: {"description": "Authentication required"},
        403: {"description": "Migration management permission required"},
        404: {"description": "Migration snapshot not found"},
        409: {"description": "Category state, generation or admission conflict"},
        503: {"description": "Storage or project evaluation questions unavailable"},
    },
)
def preview_adopt(
    snapshot_id: str,
    requester: Annotated[Requester, Depends(read_only_requester)],
    category: Annotated[str, Query(min_length=1, pattern=r"\S")],
):
    """Compare current and proposed retrieval on the snapshot's generation."""
    category = category.strip()
    try:
        with sessions().begin() as db:
            db.execute(text("BEGIN"))
            snapshot = db.get(MigrationManifest, snapshot_id)
            _authorize(snapshot, requester, allow_frozen=True)
            project_id, generation = snapshot.project_id, snapshot.generation
            states = migration_category_state.category_states(db, project_id)
            if states.get(category, {}).get("state", "pending") != "pending":
                raise HTTPException(409, "Preview requires a pending category")
            if (
                snapshot.source_type is not None
                or snapshot.state
                in (
                    "superseded",
                    "abandoned",
                )
                or not migration_category_state.eligible(
                    db, project_id, generation, exclusive=True
                )
            ):
                raise HTTPException(
                    409, "Preview requires an eligible D1-marked generation"
                )
            values = project_context.normalize_values(
                project_context._read_settings(db, project_id)
            )
            project = project_context.from_values(
                project_context.with_generation(values, generation), project_id
            )
            admitted = migration_category_state.admitted_categories(
                db, project, generation
            )
            if category not in admitted:
                raise HTTPException(409, "Category is not admitted for this generation")
            decision = migration_category_state.decision_for_states(
                project, None, None, generation, states, admitted, readable=True
            )
        result = adoption_preview.compare(project, category, decision)
        if not project_context.generation_is_readable(project_id, generation):
            raise StorageUnavailable("Knowledge generation is not readable")
        return result
    except StorageUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except OperationalError as exc:
        _busy(exc)


@router.post(
    "/api/v1/migrations/{snapshot_id}/adopt",
    response_model=AdoptedCategory,
    responses={
        401: {"description": "Authentication required"},
        403: {"description": "Knowledge publish permission required"},
        404: {"description": "Migration snapshot not found"},
        409: {"description": "Generation, admission or settings conflict"},
        503: {"description": "Storage unavailable"},
    },
)
def adopt_category(
    snapshot_id: str,
    body: AdoptCategory,
    requester: Annotated[Requester, Depends(_write_requester)],
):
    """Publish an admitted category from an eligible migration snapshot."""
    try:
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            snapshot = db.get(MigrationManifest, snapshot_id)
            if snapshot is None:
                raise HTTPException(404, "Migration snapshot not found")
            project_id = snapshot.project_id
            try:
                _reverify_project_write_auth(
                    db, requester.id, project_id, "knowledge.publish"
                )
            except HTTPException as exc:
                if exc.status_code == 404:
                    raise HTTPException(404, "Migration snapshot not found") from None
                raise
            generation = snapshot.generation
            category = body.category
            states = migration_category_state.category_states(db, project_id)
            managed = migration_category_state.managed_categories(states)
            if (
                snapshot.source_type is not None
                or snapshot.state
                in (
                    "superseded",
                    "abandoned",
                )
                or not migration_category_state.eligible(
                    db, project_id, generation, exclusive=True
                )
            ):
                raise HTTPException(
                    409, "Adopt requires an eligible D1-marked generation"
                )
            key = project_context.STRUCTURED_CATEGORIES_KEY
            prior = project_context.parse_structured_categories(
                project_context.read_project_setting_value(db, project_id, key)
            )
            if not managed and prior - {category}:
                raise HTTPException(
                    409,
                    "First adopt requires an empty list or only the adopted category",
                )
            if managed and prior != managed:
                raise HTTPException(
                    409, "Structured categories do not match managed categories"
                )
            values = project_context.normalize_values(
                project_context._read_settings(db, project_id)
            )
            project = project_context.from_values(values, project_id)
            admitted = migration_category_state.admitted_categories(
                db, project, generation
            )
            if category not in admitted:
                raise HTTPException(409, "Category is not admitted for this generation")
            if not migration_category_state.all_admitted(
                db, project, generation, states, admitted=admitted
            ):
                raise HTTPException(
                    409, "An adopted category is not admitted for this generation"
                )
            row = db.get(KnowledgeGeneration, generation)
            build = project_context.successful_generation_build(db, row)
            if build is None:
                raise HTTPException(409, "Generation has no successful build")
            configured = sorted(managed | {category})
            migration_category_state.update_category(
                db,
                project_id,
                states,
                category,
                state="adopted",
                generation=generation,
                reason="admitted",
                actor=requester.id,
            )
            project_context.write_project_setting_value(
                db, project_id, key, json.dumps(configured, ensure_ascii=False)
            )
            knowledge.go_live(db, project_id, build, actor_id=requester.id)
            _audit(
                db,
                snapshot,
                requester,
                "migration_category_adopted",
                {
                    "snapshot_id": snapshot_id,
                    "category": category,
                    "generation": generation,
                    "previous_structured_categories": sorted(prior),
                    "structured_categories": configured,
                },
            )
            return AdoptedCategory(category=category, generation=generation)
    except StorageUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except OperationalError as exc:
        _busy(exc)


class ReleasedCategory(BaseModel):
    category: str
    state: Literal["pending"] = "pending"


@router.post(
    "/api/v1/migrations/categories/{category}/release",
    response_model=ReleasedCategory,
    responses={
        401: {"description": "Authentication required"},
        403: {"description": "Knowledge publish permission required"},
        409: {"description": "Category is not adopted or degraded"},
    },
)
def release_category(
    category: str,
    scope: Annotated[
        project_context.ProjectContext,
        Depends(project_permission_scope("knowledge.publish")),
    ],
    requester: Annotated[Requester, Depends(_write_requester)],
):
    """Release the category in the project selected by the optional project query."""
    project_id = scope.project_id
    try:
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            _reverify_project_write_auth(
                db, requester.id, project_id, "knowledge.publish"
            )
            states = migration_category_state.category_states(db, project_id)
            managed = migration_category_state.managed_categories(states)
            if category not in managed:
                raise HTTPException(409, "Category is not adopted or degraded")
            migration_category_state.update_category(
                db,
                project_id,
                states,
                category,
                state="pending",
                generation=None,
                reason="released",
                actor=requester.id,
            )
            configured = sorted(managed - {category})
            project_context.write_project_setting_value(
                db,
                project_id,
                project_context.STRUCTURED_CATEGORIES_KEY,
                json.dumps(configured, ensure_ascii=False),
            )
            record_project_audit(
                db,
                project_id=project_id,
                actor_id=requester.id,
                actor_name=actor_name(db, requester),
                action="migration_category_released",
                detail={"category": category, "structured_categories": configured},
            )
            return ReleasedCategory(category=category)
    except OperationalError as exc:
        _busy(exc)


class ReviewEvidence(BaseModel):
    conclusion: Literal["confirmed", "rejected", "withdrawn"]
    evidence: str = Field(min_length=1, max_length=4000)


class ReviewRequest(ReviewEvidence):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    doc_ref: str = Field(min_length=1)
    obligation_key: str = Field(min_length=1)


class ObligationView(BaseModel):
    category: str | None
    doc_ref: str
    obligation_key: str
    status: Literal["unsettled", "expressed", "adjudicated"]
    resolved_by: str | None
    statement: str | None
    unit_ref: str | None
    can_confirm: bool
    review: ReviewEvidence | None


def _obligation_view(row, observed):
    unit, observation = observed if observed else (None, None)
    binding = adjudication_effective(row)
    status = "unsettled"
    if binding is not None:
        status = "adjudicated"
    elif observation and observation_is_expressed(observation):
        status = "expressed"
    return ObligationView(
        category=row.category,
        doc_ref=row.doc_ref,
        obligation_key=row.obligation_key,
        status=status,
        resolved_by=binding,
        statement=observation["evidence"]["statement"] if observation else None,
        unit_ref=unit.unit_ref if unit is not None else None,
        can_confirm=binding is None
        and observation is not None
        and observation["disposition"] == "expressed",
        review=observation["evidence"].get("migration_review") if observation else None,
    )


@router.get(
    "/api/v1/migrations/{snapshot_id}/obligations", response_model=list[ObligationView]
)
def list_obligations(
    snapshot_id: str, requester: Annotated[Requester, Depends(current_requester)]
):
    with sessions()() as db, db.begin():
        db.execute(text("BEGIN"))
        snapshot = db.get(MigrationManifest, snapshot_id)
        _authorize(snapshot, requester, allow_frozen=True)
        scope = {"project_id": snapshot.project_id, "snapshot_id": snapshot_id}
        observations = latest_observations(
            db.scalars(select(MigrationUnit).filter_by(**scope)),
            snapshot.observation_watermarks or {},
        )
        return [
            _obligation_view(
                row, observations.get((row.category, row.doc_ref, row.obligation_key))
            )
            for row in db.scalars(
                select(MigrationObligation)
                .filter_by(**scope)
                .order_by(
                    MigrationObligation.doc_ref, MigrationObligation.obligation_key
                )
            )
        ]


@router.post("/api/v1/migrations/{snapshot_id}/reviews", response_model=ObligationView)
def review_obligation(
    snapshot_id: str,
    body: ReviewRequest,
    requester: Annotated[Requester, Depends(_write_requester)],
):
    try:
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            snapshot = db.get(MigrationManifest, snapshot_id)
            _authorize(snapshot, requester, allow_frozen=False)
            generation_state = db.get(
                MigrationGenerationState, (snapshot.project_id, snapshot.generation)
            )
            if (
                snapshot.state in ("superseded", "abandoned")
                or (generation_state is not None and generation_state.abandoned_at)
                or not project_context._generation_is_readable(
                    db, snapshot.project_id, snapshot.generation, allow_candidate=False
                )
            ):
                raise HTTPException(
                    409, "Review requires a published target generation"
                )
            if snapshot.observation_watermarks is None:
                raise HTTPException(409, "Migration snapshot requires a rescan")
            row = db.get(
                MigrationObligation,
                (snapshot.project_id, snapshot_id, body.doc_ref, body.obligation_key),
            )
            if row is None:
                raise HTTPException(404, "Migration obligation not found")
            if adjudication_effective(row) is not None:
                raise HTTPException(409, "Obligation is settled by adjudication")

            observed = latest_observations(
                db.scalars(
                    select(MigrationUnit).filter_by(
                        project_id=snapshot.project_id,
                        snapshot_id=snapshot_id,
                        category=row.category,
                        doc_ref=row.doc_ref,
                    )
                ),
                snapshot.observation_watermarks,
            ).get((row.category, row.doc_ref, row.obligation_key))
            if body.conclusion == "confirmed" and (
                observed is None or observed[1]["disposition"] != "expressed"
            ):
                raise HTTPException(
                    409, "Confirmation requires a valid target-generation noop"
                )

            review = {"conclusion": body.conclusion, "evidence": body.evidence}
            if observed is not None:
                unit, previous = observed
                observation = {
                    **previous,
                    "evidence": {**previous["evidence"], "migration_review": review},
                }
                unit.observations = [
                    observation if item is previous else item
                    for item in unit.observations
                ]
                observed = (unit, observation)
            view = _obligation_view(row, observed)
            row.status = view.status
            _audit(
                db,
                snapshot,
                requester,
                "migration_obligation_review",
                {
                    "snapshot_id": snapshot_id,
                    "generation": snapshot.generation,
                    "doc_ref": row.doc_ref,
                    "obligation_key": row.obligation_key,
                    **review,
                },
            )
            return view.model_copy(update={"review": ReviewEvidence(**review)})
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
                scope="project"
                if terminal
                or (
                    body.kind == "empty_category"
                    and snapshot.source_type == DOCUMENT_MIGRATION_SOURCE
                )
                else "snapshot",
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
            if snapshot.source_type == DOCUMENT_MIGRATION_SOURCE and (
                row.snapshot_id != snapshot_id
            ):
                raise HTTPException(
                    409, "Ruling is outside the document migration snapshot"
                )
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
                        if row.scope == "project" and row.kind != "empty_category"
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


class DocumentMigrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_refs: list[Annotated[str, Field(pattern=r"^document:[^/\s]+/[^\s]+$")]] = (
        Field(min_length=1)
    )


class DocumentMigrationResponse(BaseModel):
    task_id: str
    accepted: list[str]
    skipped: list[str]


class DocumentMigrationError(BaseModel):
    code: Literal[
        "selection_too_many",
        "closure_too_many",
        "document_too_large",
        "no_readable_generation",
        "storage_unavailable",
        "permission_denied",
    ]
    detail: str = Field(description="Document reference for document_too_large")
    counts: dict[str, int] = Field(
        description="Closure counts newly discovered references, excluding selected roots."
    )


class DocumentMigrationValidationError(BaseModel):
    detail: str | list[dict[str, object]]


class DocumentMigrationPreview(BaseModel):
    selected: list[str]
    closure: list[str]
    excluded_frozen: list[str]
    skipped: list[str]
    estimated_obligations: int | None
    truncated: bool


def _document_migration_categories(db, project_id: str):
    unavailable = document_migration.unavailable_categories(db, project_id)
    frozen = set(source_freeze.admission_freeze_states(db, project_id))
    return unavailable | frozen, frozen


class _DocumentMigrationSelectionError(HTTPException):
    def __init__(self, status, code, detail, counts=None, *, preview_detail=None):
        super().__init__(status, preview_detail or detail)
        self.error = DocumentMigrationError(
            code=code, detail=detail, counts=counts or {}
        )


@dataclass
class _DocumentMigrationSelection:
    generation: str
    roots: dict[str, dict]
    docs: list[dict]
    accepted: list[str]
    skipped: list[str]
    skipped_context: list[str]
    targets: list[str]
    frozen: set[str]
    truncated: bool


def _resolve_document_migration_selection(
    scope: project_context.ProjectContext, document_refs: list[str]
) -> _DocumentMigrationSelection:
    refs = list(dict.fromkeys(document_refs))
    limit = scope.migration_max_documents
    if len(refs) > limit:
        raise _DocumentMigrationSelectionError(
            422,
            "selection_too_many",
            "Document selection exceeds the limit",
            {"roots": len(refs), "limit": limit},
        )
    try:
        with sessions()() as db:
            pointer = generation_pointer(db, scope.project_id)
            if pointer is None:
                raise migration_category_state.NoReadableGeneration()
            generation = pointer.generation
            unavailable, frozen = _document_migration_categories(db, scope.project_id)
        with project_context.bind_generation(scope.project_id, generation):
            roots = document_migration.read_roots(refs, scope.project_id, unavailable)
            accepted, skipped = document_migration.partition_documents(
                roots.values(), unavailable
            )
            docs, truncated = document_migration.resolve_closure(
                accepted, scope.project_id, roots=roots, limit=limit
            )
    except document_migration.ClosureTooMany as exc:
        raise _DocumentMigrationSelectionError(
            422,
            "closure_too_many",
            str(exc),
            {"roots": len(refs), "closure": exc.total - len(refs), "limit": limit},
        ) from exc
    except document_migration.DocumentTooLarge as exc:
        raise _DocumentMigrationSelectionError(
            422, "document_too_large", exc.ref, preview_detail=str(exc)
        ) from exc
    except migration_category_state.NoReadableGeneration as exc:
        raise _DocumentMigrationSelectionError(
            422, "no_readable_generation", str(exc)
        ) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (StorageUnavailable, source_freeze.CategoryFreezeRecordError) as exc:
        raise _DocumentMigrationSelectionError(
            503, "storage_unavailable", "Document migration source is unavailable"
        ) from exc

    targets, skipped_context = document_migration.partition_documents(docs, unavailable)
    return _DocumentMigrationSelection(
        generation,
        roots,
        docs,
        accepted,
        skipped,
        skipped_context,
        targets,
        frozen,
        truncated,
    )


@router.post(
    "/api/v1/projects/{project_id}/migrate-documents/preview",
    response_model=DocumentMigrationPreview,
)
def preview_document_migration(
    project_id: str,
    body: DocumentMigrationRequest,
    requester: Annotated[Requester, Depends(read_only_requester)],
):
    """Resolve the submission closure and identify frozen documents before confirmation."""
    scope = _resolve_project_context(project_id, requester)
    require_project_permission(scope, requester, MIGRATION_MANAGE_PERMISSION)
    selection = _resolve_document_migration_selection(scope, body.document_refs)
    excluded = {
        doc["ref"]
        for doc in [*selection.roots.values(), *selection.docs]
        if doc["category"] in selection.frozen
    }
    return DocumentMigrationPreview(
        selected=selection.accepted,
        closure=[ref for ref in selection.targets if ref not in selection.roots],
        excluded_frozen=sorted(excluded),
        skipped=sorted(
            (set(selection.skipped) | set(selection.skipped_context)) - excluded
        ),
        estimated_obligations=None,
        truncated=selection.truncated,
    )


@router.post(
    "/api/v1/projects/{project_id}/migrate-documents",
    response_model=DocumentMigrationResponse,
    responses={
        403: {
            "model": DocumentMigrationError,
            "description": "Migration permission required",
        },
        422: {
            "model": DocumentMigrationError | DocumentMigrationValidationError,
            "description": "Invalid migration submission or no readable generation",
        },
        503: {"model": DocumentMigrationError, "description": "Storage unavailable"},
    },
)
def migrate_documents(
    project_id: str,
    body: DocumentMigrationRequest,
    background_tasks: BackgroundTasks,
    requester: Annotated[Requester, Depends(_write_requester)],
):
    def failure(status, code, detail, counts=None):
        error = DocumentMigrationError(code=code, detail=detail, counts=counts or {})
        return JSONResponse(status_code=status, content=error.model_dump())

    scope = _resolve_project_context(project_id, requester)
    try:
        require_project_permission(scope, requester, MIGRATION_MANAGE_PERMISSION)
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        return failure(403, "permission_denied", str(exc.detail))
    try:
        selection = _resolve_document_migration_selection(scope, body.document_refs)
    except _DocumentMigrationSelectionError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.error.model_dump())
    refs = list(selection.roots)
    limit = scope.migration_max_documents
    generation = selection.generation
    docs = selection.docs
    targets = selection.targets
    truncated = selection.truncated
    task_id = uuid4().hex
    with sessions().begin() as db:
        db.add(
            DiscoveryRun(
                id=task_id,
                project_id=scope.project_id,
                status="running",
                mine_query_history=False,
                probe_relationships=False,
                seed_eval_drafts=False,
                trigger_type=DOCUMENT_MIGRATION_SOURCE,
                created_by=requester.id,
                candidates_recalled=len(targets),
                config_snapshot=json.dumps(
                    {"targets": targets, "truncated": truncated}
                ),
            )
        )
        now_ns = time.time_ns()
        db.add(
            DocumentMigrationRun(
                task_id=task_id,
                project_id=scope.project_id,
                generation=generation,
                status="queued",
                created_at_ns=now_ns,
                updated_at_ns=now_ns,
                roots_json=json.dumps(refs),
                closure_json=json.dumps([doc["ref"] for doc in docs]),
                total=len(targets),
                processed=0,
                failed_json="[]",
                config_snapshot_json=json.dumps(
                    {"limit": limit, "truncated": truncated}
                ),
            )
        )
    background_tasks.add_task(
        document_migration.execute_task, task_id, docs, generation
    )
    return DocumentMigrationResponse(
        task_id=task_id, accepted=selection.accepted, skipped=selection.skipped
    )


@router.post("/api/v1/projects/{project_id}/migrate-documents/{task_id}/retry")
def retry_document_migration(
    project_id: str,
    task_id: str,
    background_tasks: BackgroundTasks,
    requester: Annotated[Requester, Depends(_write_requester)],
):
    scope = _resolve_project_context(project_id, requester)
    require_project_permission(scope, requester, MIGRATION_MANAGE_PERMISSION)
    with sessions()() as db:
        old = db.get(DocumentMigrationRun, task_id)
        if old is None or old.project_id != scope.project_id:
            raise HTTPException(404, "Document migration task not found")
        if old.status in ("queued", "running"):
            raise HTTPException(409, "Document migration task is still running")
        refs = list(
            dict.fromkeys(
                item["doc_ref"]
                for item in json.loads(old.failed_json)
                if item.get("doc_ref")
            )
        )
        if not refs:
            raise HTTPException(409, "No failed documents to retry")
        generation = old.generation
        config_json = old.config_snapshot_json
        config = json.loads(config_json)
        unavailable, _ = _document_migration_categories(db, scope.project_id)
    limit = config.get("limit", scope.migration_max_documents)
    try:
        with project_context.bind_generation(scope.project_id, generation):
            roots = document_migration.read_roots(refs, scope.project_id, unavailable)
            accepted, _ = document_migration.partition_documents(
                roots.values(), unavailable
            )
            docs, truncated = document_migration.resolve_closure(
                accepted, scope.project_id, roots=roots, limit=limit
            )
    except document_migration.ClosureTooMany as exc:
        return JSONResponse(
            status_code=409,
            content=DocumentMigrationError(
                code="closure_too_many",
                detail=str(exc),
                counts={
                    "roots": len(refs),
                    "closure": exc.total - len(refs),
                    "limit": limit,
                },
            ).model_dump(),
        )
    except document_migration.DocumentTooLarge as exc:
        return JSONResponse(
            status_code=422,
            content=DocumentMigrationError(
                code="document_too_large", detail=exc.ref, counts={}
            ).model_dump(),
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (StorageUnavailable, source_freeze.CategoryFreezeRecordError):
        return JSONResponse(
            status_code=503,
            content=DocumentMigrationError(
                code="storage_unavailable",
                detail="Document migration source is unavailable",
                counts={},
            ).model_dump(),
        )
    eligible, _ = document_migration.partition_documents(docs, unavailable)
    targets = [ref for ref in eligible if ref in refs]
    if not targets:
        raise HTTPException(409, "No failed documents to retry")
    new_id = uuid4().hex
    now_ns = time.time_ns()
    with sessions().begin() as db:
        db.add(
            DiscoveryRun(
                id=new_id,
                project_id=scope.project_id,
                status="running",
                mine_query_history=False,
                probe_relationships=False,
                seed_eval_drafts=False,
                trigger_type=DOCUMENT_MIGRATION_SOURCE,
                created_by=requester.id,
                candidates_recalled=len(targets),
                config_snapshot=json.dumps(
                    {"targets": targets, "truncated": truncated}
                ),
            )
        )
        db.add(
            DocumentMigrationRun(
                task_id=new_id,
                project_id=scope.project_id,
                generation=generation,
                status="queued",
                created_at_ns=now_ns,
                updated_at_ns=now_ns,
                roots_json=json.dumps(refs),
                closure_json=json.dumps([doc["ref"] for doc in docs]),
                total=len(targets),
                processed=0,
                failed_json="[]",
                config_snapshot_json=config_json,
            )
        )
    background_tasks.add_task(document_migration.execute_task, new_id, docs, generation)
    return {"task_id": new_id}


class DocumentMigrationProgress(BaseModel):
    processed: int
    total: int


class DocumentMigrationBatch(BaseModel):
    task_id: str
    snapshot_id: str | None
    created_at: UtcDatetime
    requester: str | None = Field(description="Stable ID of the requesting user.")
    requester_name: str | None = None
    root_count: int | None = None
    closure_count: int | None = None
    succeeded_count: int
    failed_count: int = 0
    skipped_count: int | None = None
    obligations_created: int


class DocumentMigrationTask(DocumentMigrationBatch):
    status: Literal[
        "queued",
        "running",
        "completed",
        "completed_with_errors",
        "failed",
        "incomplete",
    ]
    counts: dict[str, int] = {}
    failed: list[dict[str, str]] = []
    progress: DocumentMigrationProgress
    truncated: bool
    error: str | None
    started_at: UtcDatetime
    finished_at: UtcDatetime | None


class DocumentMigrationListItem(DocumentMigrationBatch):
    status: str
    total: int
    processed: int
    created_at_ns: int


class DocumentMigrationList(BaseModel):
    items: list[DocumentMigrationListItem]
    next_cursor: str | None


def _document_batch_fields(run, task, snapshot_id, requester_name):
    members = BatchDocuments.read(run, task) if run else None
    terminal_failure = run is not None and run.status in ("failed", "incomplete")
    failed_count = len(members.failures) if members else 0
    return {
        "task_id": task.id,
        "snapshot_id": snapshot_id,
        "created_at": task.created_at,
        "requester": task.created_by,
        "requester_name": requester_name,
        "root_count": len(members.roots) if members else None,
        "closure_count": len(members.closure - members.roots) if members else None,
        "succeeded_count": 0 if terminal_failure else task.candidates_passed,
        "failed_count": run.total if terminal_failure else failed_count,
        "skipped_count": len((members.roots | members.closure) - members.targets)
        if members
        else None,
        "obligations_created": task.proposals_created,
    }


@router.get(
    "/api/v1/projects/{project_id}/migrate-documents",
    response_model=DocumentMigrationList,
)
def list_document_migration_tasks(
    project_id: str,
    actor: Annotated[Requester, Depends(read_only_requester)],
    limit: int = Query(20, ge=1, le=100),
    cursor: str | None = None,
    status: Literal[
        "queued",
        "running",
        "completed",
        "completed_with_errors",
        "failed",
        "incomplete",
    ]
    | None = None,
    requester: Annotated[
        str | None, Query(description="Requesting user's stable ID")
    ] = None,
    since: Annotated[
        UtcDatetime | None,
        Query(description="Inclusive batch creation time lower bound"),
    ] = None,
    until: Annotated[
        UtcDatetime | None,
        Query(description="Inclusive batch creation time upper bound"),
    ] = None,
):
    scope = _resolve_project_context(project_id, actor, allow_frozen=True)
    require_project_permission(
        scope, actor, MIGRATION_MANAGE_PERMISSION, allow_frozen=True
    )
    query = (
        run_query(scope.project_id)
        .add_columns(MigrationManifest.snapshot_id, User.name)
        .outerjoin(
            MigrationManifest,
            (MigrationManifest.snapshot_id == DocumentMigrationRun.task_id)
            & (MigrationManifest.project_id == DocumentMigrationRun.project_id),
        )
        .outerjoin(User, User.id == DiscoveryRun.created_by)
    )
    if since is not None and until is not None and since > until:
        raise HTTPException(422, "since must not be later than until")
    if status is not None:
        query = query.where(DocumentMigrationRun.status == status)
    if requester is not None:
        query = query.where(DiscoveryRun.created_by == requester)
    if since is not None:
        query = query.where(DiscoveryRun.created_at >= since)
    if until is not None:
        query = query.where(DiscoveryRun.created_at <= until)
    if cursor:
        try:
            timestamp, task_id = cursor.split(":", 1)
            timestamp = int(timestamp)
            if not task_id or not 0 <= timestamp < 2**63:
                raise ValueError()
        except ValueError as exc:
            raise HTTPException(422, "Invalid cursor") from exc
        query = query.where(
            or_(
                DocumentMigrationRun.created_at_ns < timestamp,
                (DocumentMigrationRun.created_at_ns == timestamp)
                & (DocumentMigrationRun.task_id < task_id),
            )
        )
    with sessions()() as db:
        rows = list(
            db.execute(
                query.order_by(
                    DocumentMigrationRun.created_at_ns.desc(),
                    DocumentMigrationRun.task_id.desc(),
                ).limit(limit + 1)
            )
        )
        more = len(rows) > limit
        rows = rows[:limit]
        return {
            "items": [
                {
                    **_document_batch_fields(row, task, snapshot_id, requester_name),
                    "status": row.status,
                    "total": row.total,
                    "processed": row.processed,
                    "created_at_ns": row.created_at_ns,
                }
                for row, task, snapshot_id, requester_name in rows
            ],
            "next_cursor": f"{rows[-1][0].created_at_ns}:{rows[-1][0].task_id}"
            if more
            else None,
        }


@router.get(
    "/api/v1/projects/{project_id}/migrate-documents/{task_id}",
    response_model=DocumentMigrationTask,
    responses={
        403: {"description": "Migration permission required"},
        404: {"description": "Document migration task not found"},
    },
)
def get_document_migration_task(
    project_id: str,
    task_id: str,
    requester: Annotated[Requester, Depends(read_only_requester)],
):
    scope = _resolve_project_context(project_id, requester, allow_frozen=True)
    require_project_permission(
        scope, requester, MIGRATION_MANAGE_PERMISSION, allow_frozen=True
    )
    with sessions()() as db:
        task = db.get(DiscoveryRun, task_id)
        if (
            task is None
            or task.project_id != scope.project_id
            or task.trigger_type != DOCUMENT_MIGRATION_SOURCE
        ):
            raise HTTPException(404, "Document migration task not found")
        snapshot = db.get(MigrationManifest, task_id)
        ledger = db.get(DocumentMigrationRun, task_id)
        roots = json.loads(ledger.roots_json) if ledger else []
        closure = json.loads(ledger.closure_json) if ledger else []
        config = json.loads(ledger.config_snapshot_json) if ledger else {}
        user = db.get(User, task.created_by) if task.created_by else None
        return DocumentMigrationTask(
            **_document_batch_fields(
                ledger,
                task,
                snapshot.snapshot_id if snapshot else None,
                user.name if user else None,
            ),
            counts={
                "roots": len(roots),
                "closure": len(set(closure) - set(roots)),
                "limit": config.get("limit", 0),
            }
            if ledger
            else {},
            failed=json.loads(ledger.failed_json) if ledger else [],
            status=ledger.status if ledger else task.status,
            progress=DocumentMigrationProgress(
                processed=ledger.processed if ledger else task.candidates_passed,
                total=ledger.total if ledger else task.candidates_recalled,
            ),
            truncated=json.loads(task.config_snapshot).get("truncated", False),
            error=task.error,
            started_at=task.started_at,
            finished_at=task.finished_at,
        )


class DocumentResultObligation(BaseModel):
    key: str
    category: str | None
    status: Literal["unsettled", "expressed", "adjudicated"]


class DocumentMigrationResult(BaseModel):
    doc_ref: str
    task_id: str
    snapshot_id: str | None
    status: DocumentOutcome
    finished_at: UtcDatetime | None
    obligations: list[DocumentResultObligation]
    concept_refs: list[str] = Field(
        description="Concept references recorded in the batch evidence."
    )
    failure_code: str | None
    failure_reason: str | None


@router.get(
    "/api/v1/projects/{project_id}/documents/migration-result",
    response_model=DocumentMigrationResult,
    responses={404: {"description": "No migration batch for this document"}},
)
def get_document_migration_result(
    project_id: str,
    doc_ref: Annotated[str, Query(pattern=r"^document:[^/\s]+/[^\s]+$")],
    requester: Annotated[Requester, Depends(read_only_requester)],
):
    """Return the latest batch outcome for a document reference."""
    scope = _resolve_project_context(project_id, requester, allow_frozen=True)
    require_project_permission(
        scope, requester, MIGRATION_MANAGE_PERMISSION, allow_frozen=True
    )
    with sessions()() as db:
        batch = next(
            document_batches(db, scope.project_id, {doc_ref}, full_history=True), None
        )
        if batch is None:
            raise HTTPException(404, "No migration batch for this document")
        _, run, task, members = batch
        status = members.outcome(doc_ref, run.status)
        snapshot = db.get(MigrationManifest, run.task_id)
        if snapshot is not None and snapshot.project_id != scope.project_id:
            snapshot = None
        obligations = []
        concept_refs = set()
        if snapshot is not None and status == "succeeded":
            obligations = [
                DocumentResultObligation(
                    key=row.obligation_key, category=row.category, status=row.status
                )
                for row in db.scalars(
                    select(MigrationObligation)
                    .filter_by(
                        project_id=scope.project_id,
                        snapshot_id=snapshot.snapshot_id,
                        doc_ref=doc_ref,
                    )
                    .order_by(MigrationObligation.obligation_key)
                )
            ]
            units = db.scalars(
                select(MigrationUnit).filter_by(
                    project_id=scope.project_id,
                    snapshot_id=snapshot.snapshot_id,
                    doc_ref=doc_ref,
                )
            )
            observations = latest_observations(
                units, snapshot.observation_watermarks or {}
            )
            for _, observation in observations.values():
                target = observation["evidence"].get("target")
                if isinstance(target, str) and target.startswith("concept:"):
                    concept_refs.add(target)
        failure = members.failures.get(doc_ref, {})
        return DocumentMigrationResult(
            doc_ref=doc_ref,
            task_id=run.task_id,
            snapshot_id=snapshot.snapshot_id if snapshot else None,
            status=status,
            finished_at=task.finished_at,
            obligations=obligations,
            concept_refs=sorted(concept_refs),
            failure_code=(failure.get("code") or "migration_failed")
            if status == "failed"
            else None,
            failure_reason=(
                failure.get("detail") or task.error or "Migration did not complete"
            )
            if status == "failed"
            else None,
        )
