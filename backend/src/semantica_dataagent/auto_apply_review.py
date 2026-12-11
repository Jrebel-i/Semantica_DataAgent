"""Daily automatic-application summaries, review accounting and quota policy."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import case, func, or_, select, text

from . import project_context
from .api_time import UtcDatetime, as_utc
from .auth import Requester, current_requester
from .db import CorrectionProposal, Project, ProjectAudit, Setting, sessions
from .project_api import project_permission_scope
from .project_audit import record_project_audit
from .provenance import ReviewState

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/corrections/auto-apply")
ReviewStatus = Literal["none", "pending_review", "reviewed", "expired"]
ReadScope = Annotated[
    project_context.ProjectContext,
    Depends(project_permission_scope("correction.review", allow_frozen=True)),
]
WriteScope = Annotated[
    project_context.ProjectContext,
    Depends(project_permission_scope("correction.review")),
]

HISTORY_DAYS = 30
AUTO_REVIEW_WINDOW = timedelta(days=7)
TIGHTENED = "auto_apply_quota_tightened"
RESTORED = "auto_apply_quota_restored"
NOTIFICATION = "auto_apply_daily_notification"
NOTIFICATION_FAILURES = "auto_apply_daily_notification_failures"
MAX_FAILURES = 5
audit_detail = case(
    (func.json_valid(ProjectAudit.detail), ProjectAudit.detail), else_="{}"
)

Proposal = CorrectionProposal
safe_report = case(
    (func.json_valid(Proposal.gate_report), Proposal.gate_report), else_="{}"
)
historical_auto = or_(
    Proposal.auto_applied.is_(True), Proposal.approval_origin == "auto_l1"
)
application_time = func.coalesce(
    func.json_extract(safe_report, "$.auto_applied_at"),
    case((historical_auto, Proposal.created_at), else_=Proposal.reviewed_at),
    Proposal.created_at,
)


class ReviewPolicy(BaseModel):
    tightened_limit: int = Field(default=10, ge=1)
    low_rate: float = Field(default=0.5, gt=0, le=1)
    low_windows: int = Field(default=2, ge=1, le=HISTORY_DAYS)
    recovery_rate: float = Field(default=0.8, gt=0, le=1)
    recovery_windows: int = Field(default=2, ge=1, le=HISTORY_DAYS)

    @model_validator(mode="after")
    def check_thresholds(self):
        if self.recovery_rate < self.low_rate:
            raise ValueError("Recovery rate must be at least the low review rate")
        return self


SETTING_FIELDS = {
    f"ontology_auto_apply_review_{field}": field for field in ReviewPolicy.model_fields
}


def read_policy(db, updates=None) -> ReviewPolicy:
    values = {
        row.key: row.value
        for row in db.scalars(select(Setting).where(Setting.key.in_(SETTING_FIELDS)))
    }
    values.update(updates or {})
    return ReviewPolicy.model_validate(
        {field: values[key] for key, field in SETTING_FIELDS.items() if values.get(key)}
    )


class AutoApplyQuota(ReviewPolicy):
    base_limit: int
    effective_limit: int
    tightened: bool


class AutoApplyReviewWindow(BaseModel):
    date: date
    auto_applied: int
    reviewed: int
    rate: float


class AutoApplyStatistics(BaseModel):
    windows: list[AutoApplyReviewWindow]
    quota: AutoApplyQuota


class AutoApplySummaryItem(BaseModel):
    proposal_id: str
    target: str
    reason: str
    auto_applied: bool
    originally_auto_applied: bool
    applied_at: UtcDatetime
    review_status: ReviewStatus
    review_started_at: UtcDatetime | None
    review_deadline: UtcDatetime | None
    reviewed_at: UtcDatetime | None
    generation: str | None


class AutoApplyCounts(BaseModel):
    total: int = 0
    auto_applied: int = 0
    pending_review: int = 0
    reviewed: int = 0
    expired: int = 0


class AutoApplyNotification(BaseModel):
    status: Literal["retrying", "failed", "delivered"]
    failed_attempts: int


class AutoApplySummary(BaseModel):
    date: date | None
    counts: AutoApplyCounts
    items: list[AutoApplySummaryItem]
    notification: AutoApplyNotification | None


def _report(row) -> dict:
    try:
        report = json.loads(row.gate_report or "{}")
    except (TypeError, ValueError):
        return {}
    return report if isinstance(report, dict) else {}


def _window(report) -> ReviewState:
    return ReviewState.model_validate(
        report.get("auto_review_closed") or report.get("auto_review", {})
    )


def _reviewed_at(row, report) -> datetime | None:
    return as_utc(report.get("auto_review_ack", {}).get("at")) or as_utc(
        row.reverted_at
    )


def _item(row, applied_at, now) -> AutoApplySummaryItem:
    report = _report(row)
    state = _window(report)
    automatic = row.auto_applied or row.approval_origin == "auto_l1"
    reviewed_at = _reviewed_at(row, report) if automatic else None
    status: ReviewStatus = "none"
    if reviewed_at is not None:
        status = "reviewed"
    elif state.review_deadline is not None:
        status = "pending_review" if state.review_deadline > now else "expired"
    return AutoApplySummaryItem(
        proposal_id=row.id,
        target=row.target,
        reason=row.reason,
        auto_applied=row.auto_applied,
        originally_auto_applied=automatic,
        applied_at=applied_at,
        review_status=status,
        review_started_at=state.review_started_at,
        review_deadline=state.review_deadline,
        reviewed_at=reviewed_at,
        generation=report.get("auto_review_generation"),
    )


def _applied_rows(project_id):
    return select(Proposal, application_time).where(
        Proposal.project_id == project_id,
        or_(
            historical_auto, Proposal.status.in_(("approved", "reverting", "reverted"))
        ),
    )


review_start = func.coalesce(
    func.json_extract(safe_report, "$.auto_review_closed.review_started_at"),
    func.json_extract(safe_report, "$.auto_review.review_started_at"),
)


def _summary_day(day):
    return or_(
        func.date(application_time) == day.isoformat(),
        func.date(review_start) == day.isoformat(),
    )


def _summary_items(db, project_id, now, day=None, auto_applied=None):
    query = _applied_rows(project_id)
    if day is not None:
        query = query.where(_summary_day(day))
    if auto_applied is not None:
        query = query.where(Proposal.auto_applied.is_(auto_applied))
    return [
        _item(row, applied_at, now)
        for row, applied_at in db.execute(
            query.order_by(func.julianday(application_time).desc(), Proposal.id)
        )
    ]


def _counts(items) -> AutoApplyCounts:
    return AutoApplyCounts(
        total=len(items),
        auto_applied=sum(item.auto_applied for item in items),
        pending_review=sum(item.review_status == "pending_review" for item in items),
        reviewed=sum(item.review_status == "reviewed" for item in items),
        expired=sum(item.review_status == "expired" for item in items),
    )


def _audits(project_id, *actions):
    return select(ProjectAudit).where(
        ProjectAudit.project_id == project_id,
        ProjectAudit.action.in_(actions),
        ProjectAudit.created_at
        >= select(Project.created_at).where(Project.id == project_id).scalar_subquery(),
    )


def _quota_event(db, project_id):
    return db.scalar(
        _audits(project_id, TIGHTENED, RESTORED)
        .order_by(ProjectAudit.id.desc())
        .limit(1)
    )


def _quota(db, policy, event) -> AutoApplyQuota:
    base = project_context.ontology_auto_apply_batch_limit(db)
    tightened = event is not None and event.action == TIGHTENED
    return AutoApplyQuota(
        **policy.model_dump(),
        base_limit=base,
        effective_limit=min(base, policy.tightened_limit) if tightened else base,
        tightened=tightened,
    )


def effective_limit(db, project_id: str) -> int:
    event = _quota_event(db, project_id)
    if event is None or event.action == RESTORED:
        return project_context.ontology_auto_apply_batch_limit(db)
    return _quota(db, read_policy(db), event).effective_limit


def _windows(db, project_id, today) -> list[AutoApplyReviewWindow]:
    first = today - timedelta(days=HISTORY_DAYS)
    deadline_expr = func.coalesce(
        func.json_extract(safe_report, "$.auto_review_closed.review_deadline"),
        func.json_extract(safe_report, "$.auto_review.review_deadline"),
    )
    deadline_day = func.date(deadline_expr)
    query = _applied_rows(project_id).where(
        historical_auto,
        deadline_day >= first.isoformat(),
        deadline_day < today.isoformat(),
    )
    totals = {}
    for row, applied_at in db.execute(query):
        report = _report(row)
        state = _window(report)
        applied_at = as_utc(applied_at)
        end = state.review_deadline or applied_at + timedelta(days=7)
        start = state.review_started_at or applied_at
        reviewed = _reviewed_at(row, report)
        total, seen = totals.get(end.date(), (0, 0))
        totals[end.date()] = (
            total + 1,
            seen + (reviewed is not None and start <= reviewed < end),
        )
    return [
        AutoApplyReviewWindow(
            date=day, auto_applied=total, reviewed=seen, rate=seen / total
        )
        for day, (total, seen) in sorted(totals.items())
    ]


def statistics(project_id: str, now: datetime) -> AutoApplyStatistics:
    with sessions()() as db:
        return AutoApplyStatistics(
            windows=_windows(db, project_id, now.date()),
            quota=_quota(db, read_policy(db), _quota_event(db, project_id)),
        )


def _system_audit(db, project_id, action, detail):
    record_project_audit(
        db,
        project_id=project_id,
        actor_id="system",
        actor_name="system",
        action=action,
        detail=detail,
    )


def _active_project_created_at(db, project_id):
    return db.scalar(
        select(Project.created_at).where(
            Project.id == project_id, Project.status == project_context.ACTIVE_STATUS
        )
    )


def _evaluate_quota(project_id, today):
    with sessions()() as db:
        created_at = _active_project_created_at(db, project_id)
        if created_at is None:
            return
        event = _quota_event(db, project_id)
        event_id = event.id if event else None
        quota = _quota(db, read_policy(db), event)
        after = (
            date.fromisoformat(json.loads(event.detail)["date"]) if event else date.min
        )
        windows = _windows(db, project_id, today)

    actions = []
    streak = []
    tightened = quota.tightened
    for window in windows:
        if window.date <= after:
            continue
        qualifies = (
            window.rate >= quota.recovery_rate
            if tightened
            else window.rate < quota.low_rate
        )
        if not qualifies:
            streak.clear()
            continue
        streak.append(window)
        required = quota.recovery_windows if tightened else quota.low_windows
        if len(streak) == required:
            tightened = not tightened
            actions.append((tightened, streak))
            streak = []

    if not actions:
        return
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        current = _quota_event(db, project_id)
        if (
            _active_project_created_at(db, project_id) != created_at
            or (current.id if current else None) != event_id
            or _quota(db, read_policy(db), current) != quota
        ):
            return
        previous_limit = quota.effective_limit
        for tightened, streak in actions:
            next_limit = (
                min(quota.base_limit, quota.tightened_limit)
                if tightened
                else quota.base_limit
            )
            _system_audit(
                db,
                project_id,
                TIGHTENED if tightened else RESTORED,
                {
                    "date": streak[-1].date.isoformat(),
                    "previous_limit": previous_limit,
                    "effective_limit": next_limit,
                    "windows": [item.model_dump(mode="json") for item in streak],
                },
            )
            previous_limit = next_limit


def _notification_rows(db, project_id, day):
    return {
        row.action: row
        for row in db.scalars(
            _audits(project_id, NOTIFICATION, NOTIFICATION_FAILURES).where(
                func.json_extract(audit_detail, "$.date") == day.isoformat()
            )
        )
    }


def _failed_attempts(rows) -> int:
    row = rows.get(NOTIFICATION_FAILURES)
    return json.loads(row.detail)["failed_attempts"] if row is not None else 0


def _notification(db, project_id, day):
    rows = _notification_rows(db, project_id, day)
    failed = _failed_attempts(rows)
    if NOTIFICATION in rows:
        return AutoApplyNotification(status="delivered", failed_attempts=failed)
    if failed:
        return AutoApplyNotification(
            status="failed" if failed >= MAX_FAILURES else "retrying",
            failed_attempts=failed,
        )
    return None


def _deliver_notification(db, project_id, day, counts):
    _system_audit(
        db,
        project_id,
        NOTIFICATION,
        {"date": day.isoformat(), "counts": counts.model_dump()},
    )


def _notify(project_id, day, now):
    created_at = None
    try:
        with sessions()() as db:
            created_at = _active_project_created_at(db, project_id)
            if created_at is None:
                return
            items = [
                _item(row, applied_at, now)
                for row, applied_at in db.execute(
                    _applied_rows(project_id).where(historical_auto, _summary_day(day))
                )
            ]
        if not items:
            return
        counts = _counts(items)
        counts.auto_applied = counts.total
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            if _active_project_created_at(db, project_id) != created_at:
                return
            rows = _notification_rows(db, project_id, day)
            if NOTIFICATION not in rows and _failed_attempts(rows) < MAX_FAILURES:
                _deliver_notification(db, project_id, day, counts)
    except Exception:
        logger.exception(
            "Daily auto-apply notification failed for %s on %s", project_id, day
        )
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            rows = _notification_rows(db, project_id, day)
            count = _failed_attempts(rows)
            if (
                created_at is None
                or _active_project_created_at(db, project_id) != created_at
                or NOTIFICATION in rows
                or count >= MAX_FAILURES
            ):
                return
            detail = {"date": day.isoformat(), "failed_attempts": count + 1}
            failure = rows.get(NOTIFICATION_FAILURES)
            if failure is None:
                _system_audit(db, project_id, NOTIFICATION_FAILURES, detail)
            else:
                failure.detail = json.dumps(detail)


def _notify_project(project_id, now):
    # Backfill recent digests after downtime and retain older recorded retries.
    today = now.date()
    first = today - timedelta(days=7)
    with sessions()() as db:
        day_key = func.json_extract(audit_detail, "$.date")
        failures = _audits(project_id, NOTIFICATION_FAILURES).with_only_columns(day_key)
        retries = failures.where(
            func.json_extract(audit_detail, "$.failed_attempts") < MAX_FAILURES
        )
        exhausted = failures.where(
            func.json_extract(audit_detail, "$.failed_attempts") >= MAX_FAILURES
        )
        delivered = _audits(project_id, NOTIFICATION).with_only_columns(day_key)
        days = set(db.scalars(retries.except_(delivered)))
        skipped = set(db.scalars(delivered.union(exhausted)))
        for timestamp in (application_time, review_start):
            activity_day = func.date(timestamp)
            days.update(
                db.scalars(
                    select(activity_day)
                    .where(
                        Proposal.project_id == project_id,
                        historical_auto,
                        activity_day >= first.isoformat(),
                        activity_day < today.isoformat(),
                    )
                    .distinct()
                )
            )
    for day in sorted(days - skipped):
        _notify(project_id, date.fromisoformat(day), now)


def run_once(now: datetime) -> None:
    with sessions()() as db:
        project_ids = list(
            db.scalars(
                select(Project.id).where(
                    Project.status == project_context.ACTIVE_STATUS
                )
            )
        )
    for project_id in project_ids:
        try:
            _evaluate_quota(project_id, now.date())
        except Exception:
            logger.exception("Auto-apply quota evaluation failed for %s", project_id)
        try:
            _notify_project(project_id, now)
        except Exception:
            logger.exception("Auto-apply notification worker failed for %s", project_id)


async def run_worker(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.to_thread(run_once, datetime.now(UTC))
        except Exception:
            logger.exception("Auto-apply review worker failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=300)
        except TimeoutError:
            pass


@router.get("/summary")
def get_summary(
    scope: ReadScope,
    day: Annotated[date | None, Query(alias="date")] = None,
    auto_applied: bool | None = None,
    review_status: ReviewStatus | None = None,
) -> AutoApplySummary:
    now = datetime.now(UTC)
    with sessions()() as db:
        items = _summary_items(db, scope.project_id, now, day, auto_applied)
        if review_status is not None:
            items = [item for item in items if item.review_status == review_status]
        return AutoApplySummary(
            date=day,
            items=items,
            counts=_counts(items),
            notification=_notification(db, scope.project_id, day)
            if day is not None
            else None,
        )


@router.get("/statistics")
def get_statistics(scope: ReadScope) -> AutoApplyStatistics:
    return statistics(scope.project_id, datetime.now(UTC))


@router.post("/{proposal_id}/review")
def acknowledge_review(
    proposal_id: str,
    scope: WriteScope,
    requester: Annotated[Requester, Depends(current_requester)],
) -> AutoApplySummaryItem:
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        match = db.execute(
            _applied_rows(scope.project_id).where(Proposal.id == proposal_id)
        ).one_or_none()
        if match is None:
            raise HTTPException(404, "Applied proposal not found")
        row, applied_at = match
        now = datetime.now(UTC)
        item = _item(row, applied_at, now)
        if item.review_status == "reviewed":
            return item
        if (
            not row.auto_applied
            or row.status != "auto_applied"
            or item.review_status != "pending_review"
        ):
            raise HTTPException(409, "Proposal is outside its automatic review window")
        report = _report(row)
        report["auto_review_ack"] = {"at": now.isoformat(), "reviewer_id": requester.id}
        row.gate_report = json.dumps(report, ensure_ascii=False)
        return _item(row, applied_at, now)
