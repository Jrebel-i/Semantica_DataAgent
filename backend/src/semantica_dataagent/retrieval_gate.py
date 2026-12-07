"""Category admission for production structured retrieval."""

from __future__ import annotations

import logging

from pydantic import BaseModel

from . import coverage, project_context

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
    elif ratio < threshold:
        reasons.append("coverage_below_threshold")
    if health.missing_evidence:
        reasons.append("missing_evidence")
    if health.stale_overrides:
        reasons.append("stale_overrides")
    if health.drifted_sections:
        reasons.append("drifted_sections")
    if health.unscanned_documents:
        reasons.append("unscanned_or_incomplete")
    if summary.narrative_limit_exceeded:
        reasons.append("narrative_ratio_above_limit")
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
