"""Persist debounced auto-build requests and serve project source status."""

from __future__ import annotations

import logging
import math
import os
import threading
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text, update

from . import migration_category_state, project_context, upload_extraction
from .build_queue import active_build, has_successful_full_build
from .db import (
    Build,
    CorrectionBatchBuild,
    CorrectionProposal,
    DocumentExtractionJob,
    KnowledgeGeneration,
    ProjectPendingBuild,
    ProjectSetting,
    Setting,
    generation_pointer,
    sessions,
)

LOGGER = logging.getLogger(__name__)

DEBOUNCE_KEY = "auto_build_debounce_seconds"
AUTO_BUILD_KEY = "auto_build"
DEFAULT_DEBOUNCE_SECONDS = 30.0
MAX_ERROR_CHARS = 300


def debounce_seconds(db=None) -> float:
    """Return the global debounce window, falling back to 30 seconds."""
    if db is None:
        with sessions()() as own:
            return debounce_seconds(own)
    row = db.get(Setting, DEBOUNCE_KEY)
    if row is None or row.value is None or not row.value.strip():
        return DEFAULT_DEBOUNCE_SECONDS
    try:
        value = float(row.value)
    except (TypeError, ValueError):
        return DEFAULT_DEBOUNCE_SECONDS
    if not math.isfinite(value):
        return DEFAULT_DEBOUNCE_SECONDS
    return max(0.0, value)


def auto_build_enabled(project_id: str, db=None) -> bool:
    """Project-level switch; a missing row means enabled."""
    if db is None:
        with sessions()() as own:
            return auto_build_enabled(project_id, own)
    row = db.get(ProjectSetting, (project_id, AUTO_BUILD_KEY))
    if row is None:
        return True
    return row.value.strip().lower() not in {"false", "0", "off", "no"}


def _due_seconds(due_at: str | None, now: datetime) -> int | None:
    if not due_at:
        return None
    try:
        due = datetime.fromisoformat(due_at)
    except (TypeError, ValueError):
        return None
    if due.tzinfo is None:
        due = due.replace(tzinfo=UTC)
    return max(0, math.ceil((due - now).total_seconds()))


def request_upload_build(
    project_id: str, requested_by: str, *, source_commit: str | None = None
) -> bool:
    """Register or extend this project's pending build window.

    The request lives in the database, so a restart inside the window still
    builds once the deadline passes.
    """
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        if project_context.project_is_frozen(project_id, db) or not auto_build_enabled(
            project_id, db
        ):
            return False
        row = _extend_window(db, project_id, requested_by)
        row.upload_requested = True
        if source_commit is not None:
            db.execute(
                update(DocumentExtractionJob)
                .where(
                    DocumentExtractionJob.project_id == project_id,
                    DocumentExtractionJob.source_commit == source_commit,
                    DocumentExtractionJob.status == "pending",
                    DocumentExtractionJob.batch_id.is_(None),
                )
                .values(build_requested=True)
            )
    pending_build_scheduler.wake()
    return True


def _extend_window(db, project_id: str, requested_by: str) -> ProjectPendingBuild:
    now = datetime.now(UTC)
    due = now + timedelta(seconds=debounce_seconds(db))
    row = db.get(ProjectPendingBuild, project_id)
    if row is None:
        row = ProjectPendingBuild(project_id=project_id, upload_requested=False)
        db.add(row)
    row.due_at = due.isoformat()
    row.requested_by = requested_by
    row.requested_at = now.isoformat()
    return row


def reserve_correction_batch(db, project_id: str, requested_by: str) -> str:
    """Reserve in the same write transaction that makes the proposal durable."""
    row = _extend_window(db, project_id, requested_by)
    if row.correction_batch_id is None:
        row.correction_batch_id = uuid.uuid4().hex
    return row.correction_batch_id


def finish_correction_batch_member(
    db, project_id: str, batch_id: str, requested_by: str
) -> None:
    row = _extend_window(db, project_id, requested_by)
    if row.correction_batch_id not in (None, batch_id):
        raise ValueError("Correction batch changed while auto-applying")
    row.correction_batch_id = batch_id


def _close_extraction_window(db, project_id: str, batch_id: str | None) -> None:
    db.execute(
        update(DocumentExtractionJob)
        .where(
            DocumentExtractionJob.project_id == project_id,
            DocumentExtractionJob.build_requested.is_(True),
        )
        .values(build_requested=False, batch_id=batch_id)
    )


def discard_pending_builds(project_id: str, db=None) -> None:
    """Drop this project's upload request, retaining committed corrections."""
    if db is None:
        with sessions().begin() as own:
            discard_pending_builds(project_id, own)
        return
    row = db.get(ProjectPendingBuild, project_id)
    if row is not None:
        _close_extraction_window(db, project_id, None)
        if row.correction_batch_id is None:
            db.delete(row)
        else:
            row.upload_requested = False


def _ready_correction_ids(db, row: ProjectPendingBuild) -> list[str] | None:
    """Return None while a member still has an unfinished source mutation."""
    if row.correction_batch_id is None:
        return []
    members = (
        db.query(CorrectionProposal)
        .filter_by(project_id=row.project_id, batch_id=row.correction_batch_id)
        .order_by(CorrectionProposal.created_at, CorrectionProposal.id)
        .all()
    )
    if any(member.status in {"pending", "applying", "reverting"} for member in members):
        return None
    return [member.id for member in members if member.auto_applied]


def _attach_correction_batch(
    db, row: ProjectPendingBuild, build_id: int, proposal_ids: list[str]
) -> None:
    build = db.get(Build, build_id)
    if build.correction_proposal_id is None:
        build.correction_proposal_id = proposal_ids[0]
    db.merge(
        CorrectionBatchBuild(
            batch_id=row.correction_batch_id,
            build_id=build_id,
            proposal_ids=proposal_ids,
        )
    )


def enqueue_manual_build(project_id: str, build_type: str, requested_by: str) -> int:
    """Attach ready corrections to the explicit build in the queue transaction."""
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(ProjectPendingBuild, project_id)
        proposal_ids = _ready_correction_ids(db, row) if row is not None else None
        if (
            proposal_ids
            and build_type == "incremental"
            and not has_successful_full_build(db, project_id)
        ):
            build_type = "full"
        build_id = project_context.add_queued_build(
            db, build_type, requested_by, project_id=project_id
        )
        if row is not None and proposal_ids:
            _attach_correction_batch(db, row, build_id, proposal_ids)
            _close_extraction_window(db, project_id, row.correction_batch_id)
            db.delete(row)
    return build_id


def _retry_correction_builds(db) -> list[str]:
    # These are the existing queue's restart/archive reasons. Build execution
    # failures need operator review and must not loop in the scheduler.
    builds = (
        db.query(Build)
        .filter(
            Build.status.in_(("failed", "cancelled")),
            Build.error.in_(
                (
                    "Build interrupted by application shutdown",
                    "Build cancelled because the project was archived",
                    "Build cancelled because the project is archived",
                )
            ),
            Build.id.in_(select(CorrectionBatchBuild.build_id)),
        )
        .all()
    )
    projects = []
    for build in builds:
        if not project_context.project_is_frozen(build.project_id, db):
            build.status = "queued"
            build.finished_at = None
            build.error = None
            projects.append(build.project_id)
    return projects


def process_due_pending_builds(now: datetime | None = None) -> list[str]:
    """Delete due requests and queue one build in one transaction.

    A project without a successful full build gets a full build; an incremental
    build would be rejected before it starts.  One already queued build still
    merges the request, while a running build gets one follow-up.
    """
    now = now or datetime.now(UTC)
    stamp = now.isoformat()
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        processed = _retry_correction_builds(db)
        rows = (
            db.query(ProjectPendingBuild)
            .filter(ProjectPendingBuild.due_at <= stamp)
            .order_by(ProjectPendingBuild.due_at, ProjectPendingBuild.project_id)
            .all()
        )
        for row in rows:
            project_id = row.project_id
            batch_id = row.correction_batch_id
            if project_context.project_is_frozen(project_id, db):
                if batch_id is None:
                    _close_extraction_window(db, project_id, None)
                    db.delete(row)
                continue
            enabled = auto_build_enabled(project_id, db)
            proposal_ids = _ready_correction_ids(db, row)
            if proposal_ids is None or (proposal_ids and not enabled):
                continue
            _close_extraction_window(db, project_id, batch_id if proposal_ids else None)
            db.delete(row)
            if not proposal_ids and not (row.upload_requested and enabled):
                continue
            queued = active_build(db, project_id, status="queued")
            if queued is None:
                build_type = (
                    "incremental"
                    if has_successful_full_build(db, project_id)
                    else "full"
                )
                build_id = project_context.add_queued_build(
                    db,
                    build_type,
                    row.requested_by if proposal_ids else "upload",
                    correction_proposal_id=proposal_ids[0] if proposal_ids else None,
                    project_id=project_id,
                )
                processed.append(project_id)
            else:
                build_id = queued.id
            if proposal_ids:
                _attach_correction_batch(db, row, build_id, proposal_ids)
    if processed:
        project_context.wake_build_queue()
    return processed


def _source_head(project_id: str) -> str | None:
    from . import project_context
    from .source_directory import git

    value = project_context.source_directory_value(project_id)
    if not value:
        return None
    try:
        return git(value, "rev-parse", "--verify", "HEAD").decode().strip()
    except (OSError, RuntimeError, ValueError):
        return None


def source_status(project_id: str) -> dict[str, object]:
    now = datetime.now(UTC)
    head = _source_head(project_id)
    with sessions()() as db:
        db.execute(text("BEGIN"))
        pending = db.get(ProjectPendingBuild, project_id)
        builds = db.query(Build).filter(
            func.coalesce(Build.project_id, "default") == project_id
        )
        latest = builds.order_by(Build.id.desc()).first()
        latest_success = (
            builds.filter(Build.status == "succeeded").order_by(Build.id.desc()).first()
        )
        running = builds.filter(Build.status == "running").first() is not None
        queued_incremental = (
            builds.filter(
                Build.status == "queued", Build.build_type == "incremental"
            ).first()
            is not None
        )
        queued = builds.filter(Build.status == "queued").first() is not None
        enabled = auto_build_enabled(project_id, db)
        if not enabled and pending is not None and pending.correction_batch_id is None:
            pending = None
        # The persisted batch ID and project setting carry the hold across restarts.
        waiting = pending is not None and not enabled
        remaining = (
            _due_seconds(pending.due_at, now) if pending and not waiting else None
        )
        source_commit = latest_success.source_commit if latest_success else None
        head_built = head is not None and (
            source_commit == head
            or builds.filter(
                Build.status == "succeeded", Build.source_commit == head
            ).first()
            is not None
        )
        pointer = generation_pointer(db, project_id)
        serving = db.get(KnowledgeGeneration, pointer.generation) if pointer else None
        serving_build = (
            project_context.successful_generation_build(db, serving)
            if serving is not None and serving.project_id == project_id
            else None
        )
        serving_commit = serving_build.source_commit if serving_build else None
        candidate = _source_candidate(db, project_id, serving)
        candidate_commit = candidate.source_commit if candidate else None
    error = None
    if running:
        state = "building"
    elif queued_incremental or (pending is not None and not waiting):
        state = "pending"
    elif queued:
        state = "building"
    elif waiting:
        state = "pending"
        error = "auto_build_disabled"
    elif latest is None:
        state = "unknown"
    elif latest.status == "failed":
        state = "failed"
        error = latest.error[:MAX_ERROR_CHARS] if latest.error else None
    elif head_built and head == serving_commit:
        state = "effective"
    elif head_built and head == candidate_commit:
        state = "candidate_ready"
    elif head_built or latest.status == "succeeded":
        state = "pending"
    else:
        state = "unknown"
    return {
        "state": state,
        "due_in_seconds": remaining if pending is not None else None,
        "last_build_id": latest.id if latest is not None else None,
        "source_commit": source_commit,
        "serving_generation": pointer.generation if pointer else None,
        "serving_commit": serving_commit,
        "candidate_commit": candidate_commit,
        "candidate_pending": candidate is not None,
        "auto_build": enabled,
        "error": error,
    }


def _source_candidate(db, project_id: str, serving: KnowledgeGeneration | None):
    states = migration_category_state.category_states(db, project_id)
    if not migration_category_state.managed_categories(states):
        return None
    rows = (
        select(KnowledgeGeneration, Build)
        .join(Build, Build.id == KnowledgeGeneration.build_id)
        .where(
            KnowledgeGeneration.project_id == project_id,
            KnowledgeGeneration.d1_marked.is_(True),
            KnowledgeGeneration.deleting.is_(False),
            Build.project_id == project_id,
            Build.status == "succeeded",
            Build.go_live_settled.is_(False),
        )
        .order_by(KnowledgeGeneration.created_at.desc(), Build.id.desc())
    )
    if serving is not None:
        rows = rows.where(KnowledgeGeneration.name != serving.name)
        if serving.created_at is not None:
            rows = rows.where(
                (KnowledgeGeneration.created_at > serving.created_at)
                | (
                    (KnowledgeGeneration.created_at == serving.created_at)
                    & (Build.id > (serving.build_id or 0))
                )
            )
    for row, build in db.execute(rows):
        if migration_category_state.eligible(db, project_id, row.name, exclusive=True):
            return build
    return None


class PendingBuildScheduler:
    """Small loop that turns due persisted requests into queued builds."""

    def __init__(self, interval: float = 1.0, clock=lambda: datetime.now(UTC)):
        self.interval = interval
        self.clock = clock
        self._condition = threading.Condition()
        self._thread = None
        self._stopping = False

    def fork_child(self):
        """Drop parent-thread state inherited by a forked child (#231)."""
        self._condition = threading.Condition()
        self._thread = None
        self._stopping = False

    def start(self):
        with self._condition:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping = False
            self._thread = threading.Thread(
                target=self._run, name="dataagent-pending-builds", daemon=True
            )
            self._thread.start()

    def wake(self):
        with self._condition:
            self._condition.notify_all()

    def stop(self):
        with self._condition:
            self._stopping = True
            self._condition.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)

    def _run(self):
        while True:
            with self._condition:
                if self._stopping:
                    return
            try:
                process_due_pending_builds(self.clock())
                upload_extraction.post_build_hook()
            except Exception:
                LOGGER.exception("Could not process pending auto-build requests")
            with self._condition:
                if self._stopping:
                    return
                self._condition.wait(timeout=self.interval)


pending_build_scheduler = PendingBuildScheduler()


def _reset_after_fork() -> None:
    pending_build_scheduler.fork_child()


os.register_at_fork(after_in_child=_reset_after_fork)
