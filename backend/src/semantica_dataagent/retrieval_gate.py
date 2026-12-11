"""Category admission for production structured retrieval."""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass

from pydantic import BaseModel
from sqlalchemy import and_, or_, select

from . import coverage, project_context, source_freeze
from .db import (
    MigrationAdjudication,
    MigrationGenerationState,
    MigrationObligation,
    MigrationUnit,
)
from .migration_obligations import (
    SCANNABLE_KINDS,
    adjudication_effective,
    completion_criteria,
    expressed_obligations,
    snapshot_adjudication_effective,
)

logger = logging.getLogger(__name__)
UNATTRIBUTED = "_unattributed"


class CategoryDecision(BaseModel):
    admitted: bool
    reasons: list[str]
    denominator: int
    coverage_ratio: float | None
    health: coverage.Health


class GateSnapshot(BaseModel):
    generation: str
    threshold: float
    read_error: str | None = None
    categories: dict[str, CategoryDecision]

    @property
    def admitted_categories(self) -> frozenset[str]:
        return frozenset(
            name for name, decision in self.categories.items() if decision.admitted
        )


def _decision(
    category: str,
    summary: coverage.CategoryCoverage,
    unattributed: coverage.Health,
    *,
    configured: bool,
    threshold: float,
    read_error: str | None,
) -> CategoryDecision:
    denominator = summary.denominator
    counts = summary.counts
    ratio = (
        (counts.expressed + counts.kept_in_doc) / denominator if denominator else None
    )
    health = summary.health
    reasons = []
    if not configured:
        reasons.append("not_selected")
    if read_error:
        reasons.append(read_error)
    elif ratio is None:
        reasons.append("empty_denominator")
    # Coverage ratio and narrative share are observation metrics only (spec
    # #958 D5); they no longer gate admission.  Only deterministic document
    # health conditions below deny, keeping their historical semantics.
    if health.missing_evidence:
        reasons.append("missing_evidence")
    if health.stale_overrides:
        reasons.append("stale_overrides")
    if health.drifted_sections:
        reasons.append("drifted_sections")
    if health.unscanned_documents:
        reasons.append("unscanned_or_incomplete")
    if category == UNATTRIBUTED:
        reasons.append("unattributed")
    else:
        if unattributed.missing_evidence:
            reasons.append("unattributed_missing_evidence")
        if unattributed.stale_overrides:
            reasons.append("unattributed_stale_overrides")
        if unattributed.unscanned_documents:
            reasons.append("unattributed_unscanned_or_incomplete")
    return CategoryDecision(
        admitted=not reasons,
        reasons=reasons,
        denominator=denominator,
        coverage_ratio=ratio,
        health=health,
    )


def assess(project: project_context.ProjectContext) -> GateSnapshot:
    configured = project.structured_categories
    threshold = project.coverage_threshold
    categories = {}
    read_error = None
    try:
        if project_context.generation_is_readable(
            project.project_id, project.generation
        ):
            categories = coverage.read_report(project, None).categories
        else:
            read_error = "generation_unreadable"
    except Exception:  # Any failed coverage read denies admission.
        logger.exception("Coverage read failed for project %s", project.project_id)
        read_error = "coverage_read_failed"
    unattributed = categories.get(UNATTRIBUTED, coverage.CategoryCoverage()).health
    snapshot = GateSnapshot(
        generation=project.generation,
        threshold=threshold,
        read_error=read_error,
        categories={
            name: _decision(
                name,
                categories.get(name, coverage.CategoryCoverage()),
                unattributed,
                configured=not configured or name in configured,
                threshold=threshold,
                read_error=read_error,
            )
            for name in sorted(categories.keys() | configured)
        },
    )
    logger.info(
        "Retrieval gate project=%s mode=%s configured=%s snapshot=%s",
        project.project_id,
        project.configured_retrieval_mode,
        sorted(configured),
        snapshot.model_dump_json(),
    )
    return snapshot


def migration_admission_reasons(
    criteria, blockers, missing_units, unscanned_reasons, freeze_state
):
    """Evaluate the D11 truth table without changing the legacy coverage report."""
    reasons = []
    if not (
        criteria["scan_complete"]
        and (criteria["all_expressed"] or criteria["empty_category"])
        and criteria["all_settled"]
    ):
        reasons.append("completion_incomplete")
    if freeze_state not in ("frozen", "structured_authority"):
        reasons.append("source_not_frozen")
    for blocker in blockers:
        if blocker == "empty_denominator" and criteria["empty_category"]:
            continue
        if (
            blocker == "unscanned_or_incomplete"
            and not missing_units
            and set(unscanned_reasons) <= {"no_unit", "out_of_scope", "hash_semantic"}
        ):
            continue
        reasons.append(blocker)
    return reasons


@dataclass(frozen=True)
class AdmissionDetail:
    criteria: dict[str, bool]
    units: list[MigrationUnit]
    missing_units: set[tuple[str, str | None]]
    unscanned_reasons: set[str]
    obligations: list[MigrationObligation]
    denominator: int
    expressed: int
    adjudications: dict[str, int]
    freeze_state: source_freeze.FreezeState | None
    blockers: list[str]

    @property
    def admitted(self) -> bool:
        return not self.blockers


def admission_detail(
    db, snapshot, project: project_context.ProjectContext, *, admission_graph=None
):
    """Evaluate D11 for each category in the specified generation's snapshot."""
    if (snapshot.project_id, snapshot.generation) != (
        project.project_id,
        project.generation,
    ):
        raise ValueError("Migration admission requires the snapshot's generation")

    scope = {"project_id": snapshot.project_id, "snapshot_id": snapshot.snapshot_id}
    units = defaultdict(list)
    for unit in db.scalars(select(MigrationUnit).filter_by(**scope)):
        units[unit.category].append(unit)
    obligations = defaultdict(list)
    for obligation in db.scalars(select(MigrationObligation).filter_by(**scope)):
        obligations[obligation.category].append(obligation)
    snapshot_rulings = defaultdict(list)
    for ruling in db.scalars(
        select(MigrationAdjudication).where(
            MigrationAdjudication.project_id == snapshot.project_id,
            or_(
                and_(
                    MigrationAdjudication.snapshot_id == snapshot.snapshot_id,
                    MigrationAdjudication.scope == "snapshot",
                ),
                and_(
                    MigrationAdjudication.scope == "project",
                    MigrationAdjudication.kind == "empty_category",
                ),
            ),
        )
    ):
        if snapshot_adjudication_effective(ruling, snapshot):
            snapshot_rulings[ruling.category].append(ruling)

    try:
        freeze_states = source_freeze.admission_freeze_states(db, snapshot.project_id)
    except Exception:
        logger.exception(
            "Migration freeze read failed for project %s", snapshot.project_id
        )
        freeze_states = None

    coverage_error = None
    categories, unscanned = {}, {}
    try:
        generation_state = db.get(
            MigrationGenerationState, (snapshot.project_id, snapshot.generation)
        )
        if generation_state is not None and generation_state.abandoned_at is not None:
            coverage_error = "generation_abandoned"
        elif project_context._generation_is_readable(
            db,
            snapshot.project_id,
            snapshot.generation,
            allow_candidate=False,
            allow_legacy=True,
        ):
            report, unscanned = coverage.read_report_with_unscanned(
                project,
                None,
                db=db,
                admission_only=True,
                admission_graph=admission_graph,
            )
            categories = report.categories
        else:
            coverage_error = "generation_unreadable"
    except Exception:
        logger.exception(
            "Migration coverage read failed for project %s", snapshot.project_id
        )
        coverage_error = "coverage_read_failed"

    unknown_obligations = any(
        adjudication_effective(row) is None for row in obligations.get(None, ())
    )
    unattributed = categories.get(UNATTRIBUTED)
    unattributed_health = unattributed.health if unattributed else coverage.Health()
    has_unattributed = any(
        (
            unattributed_health.missing_evidence,
            unattributed_health.stale_overrides,
            unattributed_health.unscanned_documents,
            unattributed_health.drifted_sections,
        )
    )
    return {
        name: _admission_for_category(
            name,
            units[name],
            obligations[name],
            snapshot_rulings[name],
            snapshot.observation_watermarks,
            snapshot.state,
            freeze_states.get(name, "document_authority")
            if freeze_states is not None
            else None,
            categories.get(name),
            unscanned.get(name, ()),
            coverage_error,
            has_unattributed,
            unknown_obligations,
        )
        for name in snapshot.categories
    }


def _admission_for_category(
    name,
    units,
    obligations,
    rulings,
    watermarks,
    snapshot_state,
    freeze_state,
    summary,
    unscanned,
    coverage_error,
    unattributed,
    unknown_obligations,
):
    waived = {
        (row.doc_ref, row.unit_ref) for row in rulings if row.kind == "hash_semantic"
    }
    inventory = {(unit.doc_ref, unit.unit_ref): unit.kind for unit in units}
    documents = {unit.doc_ref for unit in units}
    required = [
        unit
        for unit in units
        if unit.kind in SCANNABLE_KINDS and (unit.doc_ref, unit.unit_ref) not in waived
    ]
    expressed = {
        (doc_ref, key)
        for _, doc_ref, key in expressed_obligations(units, watermarks or {})
    }
    effective = [row for row in obligations if adjudication_effective(row) is None]
    empty_ruling = not unknown_obligations and any(
        row.kind == "empty_category" for row in rulings
    )
    criteria = completion_criteria(units, obligations, waived, expressed, empty_ruling)

    missing_units = {
        (unit.doc_ref, unit.unit_ref) for unit in required if unit.scan_state != "done"
    }
    unscanned_reasons = set()
    for doc_ref, unit_ref in unscanned:
        key = (doc_ref, unit_ref)
        if key in waived:
            unscanned_reasons.add("hash_semantic")
        elif unit_ref is None or inventory.get(key) == "no_unit":
            unscanned_reasons.add("no_unit")
        elif doc_ref not in documents or (
            key in inventory and inventory[key] not in SCANNABLE_KINDS
        ):
            unscanned_reasons.add("out_of_scope")
        else:
            missing_units.add(key)
            unscanned_reasons.add("missing_unit")

    blockers = []
    if coverage_error:
        blockers.append(coverage_error)
    if snapshot_state in ("superseded", "abandoned"):
        blockers.append("snapshot_inactive")
    if watermarks is None:
        blockers.append("snapshot_rescan_required")
    if freeze_state is None:
        blockers.append("source_freeze_read_failed")
    if not effective:
        blockers.append("empty_denominator")
    if summary is not None:
        for reason in ("missing_evidence", "stale_overrides", "drifted_sections"):
            if getattr(summary.health, reason):
                blockers.append(reason)
        if summary.health.unscanned_documents:
            blockers.append("unscanned_or_incomplete")
            if not unscanned:
                unscanned_reasons.add("unknown")
    if name == UNATTRIBUTED or unattributed or unknown_obligations:
        blockers.append("unattributed")

    return AdmissionDetail(
        criteria=criteria,
        units=units,
        missing_units=missing_units,
        unscanned_reasons=unscanned_reasons,
        obligations=obligations,
        denominator=len(effective),
        expressed=sum(
            (row.doc_ref, row.obligation_key) in expressed for row in effective
        ),
        adjudications={
            "terminal": len(obligations) - len(effective),
            "empty_category": sum(row.kind == "empty_category" for row in rulings),
            "hash_semantic": sum(row.kind == "hash_semantic" for row in rulings),
        },
        freeze_state=freeze_state,
        blockers=migration_admission_reasons(
            criteria, blockers, missing_units, unscanned_reasons, freeze_state
        ),
    )
