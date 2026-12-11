"""Durable extraction of Markdown uploads from published knowledge snapshots."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import math
import os
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, computed_field
from sqlalchemy import case, delete, func, or_, select, text, update
from sqlalchemy.dialects.sqlite import insert

from . import discovery_doc_source, knowledge, project_context
from .api_time import UtcDatetime
from .audit_log import record_audit_event
from .db import (
    Build,
    CorrectionBatchBuild,
    GenerationPointer,
    KnowledgeGeneration,
    MigrationGenerationState,
    Project,
    ProjectMember,
    Setting,
    User,
    generation_pointer,
    sessions,
)
from .db import (
    DocumentExtractionJob as Job,
)
from .db import (
    DocumentExtractionWatermark as Watermark,
)
from .permissions import authorize_background_initiator
from .semantic_overrides import scrub_document_model_text
from .source_directory import git, preview_repository

LOGGER = logging.getLogger(__name__)
RECOVERY_AGE_KEY = "document_extraction_recover_after_hours"
DEFAULT_RECOVERY_AGE_HOURS = 24.0
MAX_RECOVERY_AGE_HOURS = 24 * 365
_UPLOAD_JOURNAL = "dataagent-document-extraction.json"


class JobView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    source_commit: str | None
    build_id: int | None
    doc_path: str
    change_type: Literal["A", "M", "R", "D"]
    old_doc_path: str | None
    status: Literal["pending", "queued", "running", "succeeded", "failed", "skipped"]
    generation: str | None
    build_state: Literal["pending", "candidate_ready", "effective"]
    batch_id: str | None
    created_at: UtcDatetime
    updated_at: UtcDatetime
    message: str | None

    @computed_field
    def stage(self) -> Literal["build", "extraction"]:
        if self.status == "pending":
            return "build"
        return "extraction"


class RecoveryResult(BaseModel):
    queued: int


def filter_generated_upload(
    project_id: str, documents: dict[str, bytes], requester_id: str | None
) -> tuple[dict[str, bytes], list[str]]:
    if not documents:
        return {}, []
    origins = knowledge.published_generated_origins(project_id).get("origins", ())
    hashes = {origin["canonical_byte_hash"] for origin in origins}
    source_keys = {origin["source_key"] for origin in origins}
    derived_paths = {origin["derived_path"] for origin in origins}
    derived_suffixes = tuple(f"/{path}" for path in derived_paths if "/" in path)
    accepted, skipped = {}, []
    for path, data in documents.items():
        if hashes and knowledge.canonical_markdown_hash(data) in hashes:
            skipped.append(path)
        else:
            accepted[path] = data
            if requester_id is not None and (
                path in source_keys
                or path in derived_paths
                or path.endswith(derived_suffixes)
            ):
                record_audit_event(
                    actor=requester_id,
                    action="generated_document_path_reused",
                    target_type="project",
                    target_id=project_id,
                    details={
                        "path_sha256": hashlib.sha256(path.encode("utf-8")).hexdigest()
                    },
                )
    return accepted, skipped


def record_upload(
    project_id: str, commit: str, documents: dict[str, bytes], requester_id: str
) -> None:
    _record_hashes(
        project_id,
        commit,
        {path: hashlib.sha256(data).hexdigest() for path, data in documents.items()},
        requester_id,
    )


def _record_hashes(
    project_id: str,
    commit: str,
    documents: dict[str, str],
    requester_id: str,
    *,
    created_at: datetime | None = None,
) -> None:
    if not documents:
        return
    now = datetime.now(UTC)
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        if project_context.project_is_frozen(project_id, db):
            raise ValueError("Project is frozen")
        db.execute(
            insert(Job).on_conflict_do_nothing(
                index_elements=["project_id", "event_key", "doc_path"]
            ),
            [
                {
                    "project_id": project_id,
                    "source_commit": commit,
                    "build_id": None,
                    "event_key": f"commit:{commit}",
                    "doc_path": path,
                    "change_type": "A",
                    "old_doc_path": None,
                    "document_sha256": digest,
                    "requester_id": requester_id,
                    "status": "pending",
                    "created_at": created_at or now,
                    "updated_at": now,
                }
                for path, digest in documents.items()
            ],
        )


def resolve_event_requester(db, project_id: str, triggered_by: str | None) -> str:
    """Resolve the durable initiator for a build-discovered source change."""
    if triggered_by:
        user = db.get(User, triggered_by)
        if user is not None and user.status == "active":
            return user.id
    members = db.scalars(
        select(User)
        .join(ProjectMember, ProjectMember.token_id == User.id)
        .where(
            ProjectMember.project_id == project_id,
            User.status == "active",
        )
        .order_by((User.role == "admin").desc(), User.id)
    ).all()
    if members:
        return members[0].id
    admin = db.scalar(
        select(User)
        .where(User.role == "admin", User.status == "active")
        .order_by(User.id)
        .limit(1)
    )
    return admin.id if admin is not None else "system"


def register_manifest_changes(
    db,
    *,
    project_id: str,
    build_id: int,
    changes: dict,
    requester_id: str | None = None,
    live_event_key: str | None = None,
) -> int:
    """Register one durable extraction or metadata event per published change."""
    build = db.get(Build, build_id)
    if build is None or build.project_id != project_id:
        raise ValueError("Published build not found in project")
    candidate = not build.go_live_settled
    actor = requester_id or resolve_event_requester(db, project_id, build.triggered_by)
    event_key = live_event_key or f"build:{build_id}"
    now = datetime.now(UTC)
    kinds = (
        ("renamed", "deleted")
        if live_event_key
        else ("added", "modified", "renamed", "deleted")
    )
    events = [event for kind in kinds for event in changes.get(kind, ())]
    created = 0
    for event in events:
        doc_path = event["source_file"]
        existing = db.scalar(
            select(Job).where(
                Job.project_id == project_id,
                Job.event_key == event_key,
                Job.doc_path == doc_path,
            )
        )
        if existing is not None:
            continue
        change_type = event["change_type"]
        old_doc_path = (
            (event.get("old_source_file") if change_type == "R" else doc_path)
            if change_type in {"R", "D"}
            else None
        )
        affected_paths = {doc_path}
        if old_doc_path:
            affected_paths.add(old_doc_path)
        if not candidate:
            for pending in db.scalars(
                select(Job).where(
                    Job.project_id == project_id,
                    Job.doc_path.in_(affected_paths),
                    Job.status == "pending",
                    Job.event_key != event_key,
                    (Job.build_id != build_id) | Job.build_id.is_(None),
                )
            ).all():
                pending.status = "skipped"
                pending.message = "superseded by a later published change"
                pending.updated_at = now
        row = None
        if change_type in {"A", "M"}:
            uploads = select(Job).where(
                Job.project_id == project_id,
                Job.doc_path == doc_path,
                Job.document_sha256 == event["sha256"],
                Job.build_id.is_(None),
                Job.source_commit.is_not(None),
                Job.event_key != event_key,
            )
            if candidate:
                uploads = uploads.where(Job.generation.is_(None))
            row = db.scalar(uploads.order_by(Job.id.desc()).limit(1))
        if row is None:
            row = Job(
                project_id=project_id,
                source_commit=build.source_commit,
                build_id=build_id,
                event_key=event_key,
                doc_path=doc_path,
                change_type=change_type,
                old_doc_path=old_doc_path,
                document_sha256=event["sha256"],
                status="pending" if change_type in {"A", "M"} else "skipped",
                requester_id=actor,
                build_requested=False,
                generation=build.generation,
                model_batches={},
                created_at=now,
                updated_at=now,
                message=(
                    None
                    if change_type in {"A", "M"}
                    else "document metadata change handled without extraction"
                ),
            )
            db.add(row)
        else:
            row.source_commit = row.source_commit or build.source_commit
            row.build_id = build_id
            row.event_key = event_key
            row.change_type = change_type
            row.old_doc_path = old_doc_path
            row.generation = build.generation
            row.build_requested = False
            row.updated_at = now
            row.status = "pending" if row.status == "skipped" else row.status
            row.message = None
        if candidate and row.status == "pending":
            row.status = "queued"
        created += 1
    return created


def prepare_upload(
    root: Path,
    project_id: str,
    documents: dict[str, bytes],
    requester_id: str,
    author: str,
    category: str,
) -> None:
    """Write the upload intent under the source repository lock, before Git changes."""
    journal = root / ".git" / _UPLOAD_JOURNAL
    intent = {
        "generated_origins_checked": True,
        "parent": _head(root),
        "created_at": datetime.now(UTC).isoformat(),
        "project_id": project_id,
        "requester_id": requester_id,
        "author": author,
        "subject_prefix": f"上传知识类 {category}：",
        "documents": {
            path: hashlib.sha256(data).hexdigest() for path, data in documents.items()
        },
    }
    if journal.exists():
        raise ValueError("A previous Markdown upload still needs reconciliation")
    _write_upload_journal(journal, intent)


def _write_upload_journal(journal: Path, intent: dict) -> None:
    temp = journal.with_suffix(".new")
    temp.write_text(json.dumps(intent), encoding="utf-8")
    temp.replace(journal)


def _head(root: Path) -> str | None:
    try:
        return git(root, "rev-parse", "--verify", "HEAD").decode().strip()
    except ValueError:
        branch = git(root, "symbolic-ref", "--quiet", "HEAD").decode().strip()
        if git(root, "for-each-ref", "--format=%(refname)", branch):
            raise
        return None


def reconcile_upload(root: Path, project_id: str, commit: str | None = None) -> None:
    """Replay an upload interrupted after Git commit and before SQLite registration.

    The repository lock serializes application writers. When the caller lost the
    return value, verify the first child of the pre-upload HEAD, its upload
    metadata and all Markdown blobs before accepting it.
    """
    journal = root / ".git" / _UPLOAD_JOURNAL
    try:
        intent = json.loads(journal.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    if intent["project_id"] != project_id:
        raise ValueError("Markdown upload journal belongs to another project")
    verify_commit = commit is None
    if verify_commit:
        head = _head(root)
        parent = intent["parent"]
        if head is None or head == parent:
            journal.unlink()
            return
        if parent is not None and not _is_ancestor(root, parent, head):
            return
        commits = (
            git(
                root,
                "rev-list",
                "--first-parent",
                "--reverse",
                f"{parent}..{head}" if parent else head,
            )
            .decode()
            .splitlines()
        )
        commit = commits[0]
        actual_parent, author, subject = (
            git(
                root,
                "show",
                "-s",
                "--format=%P%x00%an%x00%s",
                commit,
            )
            .decode()
            .rstrip("\n")
            .split("\x00", 2)
        )
        if (
            actual_parent != (parent or "")
            or author != intent["author"]
            or not subject.startswith(intent["subject_prefix"])
        ):
            journal.unlink()
            return
    documents = intent["documents"]
    legacy = not intent.get("generated_origins_checked")
    if legacy or verify_commit:
        blobs = {}
        for path, digest in documents.items():
            try:
                blob = git(root, "show", f"{commit}:{path}")
            except ValueError:
                return
            if hashlib.sha256(blob).hexdigest() != digest:
                journal.unlink()
                return
            if legacy:
                blobs[path] = blob
        if legacy:
            accepted, _ = filter_generated_upload(
                project_id, blobs, intent["requester_id"]
            )
            documents = {path: documents[path] for path in accepted}
            intent["documents"] = documents
            intent["generated_origins_checked"] = True
            _write_upload_journal(journal, intent)
    _record_hashes(
        intent["project_id"],
        commit,
        documents,
        intent["requester_id"],
        created_at=datetime.fromisoformat(intent["created_at"])
        if "created_at" in intent
        else None,
    )
    journal.unlink()


def reconcile_project(project_id: str) -> None:
    if project_context.project_is_frozen(project_id):
        return
    directory = project_context.source_directory_value(project_id)
    if directory and (Path(directory) / ".git" / _UPLOAD_JOURNAL).is_file():
        with preview_repository(directory) as root:
            reconcile_upload(root, project_id)


def reconcile_interrupted_uploads() -> None:
    with sessions()() as db:
        projects = db.scalars(select(Project.id)).all()
    for project in projects:
        try:
            reconcile_project(project)
        except Exception:
            LOGGER.exception(
                "Could not reconcile interrupted Markdown upload for %s", project
            )


def list_jobs(
    project_id: str, before: int | None, limit: int, *, source_commit: str | None = None
) -> list[JobView]:
    with sessions()() as db:
        # Older recovery jobs recorded only the generation. Resolve that
        # linkage from build history even after a settled generation is pruned.
        legacy_build = (
            select(Build.id)
            .where(
                Build.project_id == Job.project_id,
                Build.generation == Job.generation,
                Build.status == "succeeded",
            )
            .order_by(Build.id.desc())
            .limit(1)
            .correlate(Job)
            .scalar_subquery()
        )
        build_state = case(
            (
                Build.go_live_settled.is_(True)
                | (GenerationPointer.generation == Build.generation),
                "effective",
            ),
            (
                KnowledgeGeneration.deleting.is_(False)
                & MigrationGenerationState.abandoned_at.is_(None),
                "candidate_ready",
            ),
            else_="pending",
        )
        query = (
            select(*Job.__table__.c, build_state.label("build_state"))
            .outerjoin(
                Build,
                (Build.id == func.coalesce(Job.build_id, legacy_build))
                & (Build.project_id == Job.project_id)
                & (Build.status == "succeeded")
                & Build.generation.is_not(None)
                & (Job.generation.is_(None) | (Job.generation == Build.generation)),
            )
            .outerjoin(
                KnowledgeGeneration,
                (KnowledgeGeneration.name == Build.generation)
                & (KnowledgeGeneration.build_id == Build.id)
                & (KnowledgeGeneration.project_id == Job.project_id),
            )
            .outerjoin(
                GenerationPointer, GenerationPointer.project_id == Job.project_id
            )
            .outerjoin(
                MigrationGenerationState,
                (MigrationGenerationState.project_id == Job.project_id)
                & (MigrationGenerationState.generation == Build.generation),
            )
            .where(Job.project_id == project_id)
        )
        if source_commit is not None:
            query = query.where(Job.source_commit == source_commit)
        if before is not None:
            query = query.where(Job.id < before)
        return [
            JobView.model_validate(row)
            for row in db.execute(query.order_by(Job.id.desc()).limit(limit)).mappings()
        ]


def _is_ancestor(root: str | Path | None, earlier: str, later: str | None) -> bool:
    if earlier == later:
        return True
    if not root or later is None:
        return False
    try:
        return git(root, "merge-base", earlier, later).decode().strip() == earlier
    except (OSError, ValueError):
        return False


def discard_candidate_jobs(db, build):
    db.execute(
        update(Job)
        .where(
            Job.project_id == build.project_id,
            Job.build_id == build.id,
            Job.status.in_(("pending", "queued", "running", "failed")),
        )
        .values(status="skipped", message="not_published", updated_at=datetime.now(UTC))
    )


def _published_builds(db, project_id: str):
    return (
        db.query(Build)
        .join(KnowledgeGeneration, KnowledgeGeneration.build_id == Build.id)
        .filter(
            Build.project_id == project_id,
            Build.status == "succeeded",
            Build.source_commit.is_not(None),
            KnowledgeGeneration.name == Build.generation,
            KnowledgeGeneration.project_id == project_id,
            KnowledgeGeneration.deleting.is_(False),
            ~select(MigrationGenerationState)
            .where(
                MigrationGenerationState.project_id == Build.project_id,
                MigrationGenerationState.generation == Build.generation,
                MigrationGenerationState.abandoned_at.is_not(None),
            )
            .exists(),
        )
    )


def _eligible_batch(db, job: Job, build: Build, *, exact: bool) -> bool:
    if job.batch_id is None:
        return True
    linkage = db.get(CorrectionBatchBuild, job.batch_id)
    if linkage is None:
        return False
    if exact:
        return linkage.build_id == build.id
    # A later snapshot can recover a previously published batch, including
    # after its original generation has been collected.
    linked = db.get(Build, linkage.build_id)
    return (
        linked is not None
        and linked.status == "succeeded"
        and linked.project_id == job.project_id
        and bool(linked.generation)
        and bool(linked.source_commit)
        and _is_ancestor(
            project_context.source_directory_value(job.project_id),
            linked.source_commit,
            build.source_commit,
        )
    )


def _covered_jobs(
    project_id: str, *, recover: bool, age_hours: float | None
) -> list[tuple[int, str, str, str | None, int | None]]:
    """Find published coverage without holding SQLite's writer lock during Git IO."""
    with sessions()() as db:
        if project_context.project_is_frozen(project_id, db):
            return []
        jobs = db.query(Job).filter(Job.project_id == project_id)
        builds = _published_builds(db, project_id)
        first_full_id = db.scalar(
            select(Build.id)
            .where(
                Build.project_id == project_id,
                Build.status == "succeeded",
                Build.build_type == "full",
                Build.generation.is_not(None),
            )
            .order_by(Build.id)
            .limit(1)
        )
        if recover:
            hours = _recovery_age(db) if age_hours is None else age_hours
            cutoff = datetime.now(UTC) - timedelta(hours=hours)
            jobs = jobs.filter(
                (Job.status == "failed")
                | ((Job.status == "pending") & (Job.created_at <= cutoff))
            )
        else:
            jobs = jobs.filter(Job.status == "pending", Job.build_requested.is_(False))
            batch_builds = select(CorrectionBatchBuild.build_id).where(
                CorrectionBatchBuild.batch_id.in_(
                    jobs.with_entities(Job.batch_id).statement
                )
            )
            builds = builds.filter(
                or_(
                    Build.id == first_full_id,
                    Build.id.in_(batch_builds),
                    Build.source_commit.in_(
                        jobs.with_entities(Job.source_commit).statement
                    ),
                )
            )
        pending = jobs.all()
        candidate_build_ids = (
            set(
                db.scalars(
                    select(Build.id).where(
                        Build.id.in_(
                            {
                                job.build_id
                                for job in pending
                                if job.build_id is not None
                            }
                        ),
                        Build.go_live_settled.is_(False),
                    )
                )
            )
            if recover
            else set()
        )
        matches = {}
        preferred = {
            job.id: job.generation for job in pending if recover and job.generation
        }
        pointer = generation_pointer(db, project_id) if recover else None
        if pointer is not None:
            builds = builds.order_by((Build.generation == pointer.generation).desc())
        root = project_context.source_directory_value(project_id)
        ancestry = {}
        for build in builds.order_by(Build.id.desc()):
            hashes = json.loads(build.source_hashes or "{}")
            remaining = []
            for job in pending:
                if job.build_id in candidate_build_ids and job.build_id != build.id:
                    remaining.append(job)
                    continue
                if hashes.get(job.doc_path) != job.document_sha256:
                    remaining.append(job)
                    continue
                if (
                    not recover
                    and job.source_commit != build.source_commit
                    and build.id != first_full_id
                    and job.batch_id is None
                ):
                    remaining.append(job)
                    continue
                commits = (job.source_commit, build.source_commit)
                if commits not in ancestry:
                    ancestry[commits] = _is_ancestor(root, *commits)
                if ancestry[commits] and _eligible_batch(
                    db, job, build, exact=not recover
                ):
                    linkage = (
                        db.get(CorrectionBatchBuild, job.batch_id)
                        if job.batch_id
                        else None
                    )
                    match = (
                        job.id,
                        job.status,
                        build.generation,
                        job.batch_id,
                        linkage.build_id if linkage else None,
                    )
                    if preferred.get(job.id) == build.generation:
                        matches[job.id] = match
                    else:
                        matches.setdefault(job.id, match)
                        if job.id in preferred:
                            remaining.append(job)
                else:
                    remaining.append(job)
            pending = remaining
            if not pending:
                break
        return list(matches.values())


def parse_recovery_age(value: str) -> float:
    hours = float(value)
    if not math.isfinite(hours) or not 0 <= hours <= MAX_RECOVERY_AGE_HOURS:
        raise ValueError("Invalid document extraction recovery age")
    return hours


def _recovery_age(db) -> float:
    setting = db.get(Setting, RECOVERY_AGE_KEY)
    if setting is not None:
        try:
            return parse_recovery_age(setting.value)
        except (ValueError, TypeError):
            pass
    return DEFAULT_RECOVERY_AGE_HOURS


def _enqueue_covered(
    project_id: str, *, recover: bool, age_hours: float | None = None
) -> int:
    matches = _covered_jobs(project_id, recover=recover, age_hours=age_hours)
    if not matches:
        return 0
    queued = 0
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        if project_context.project_is_frozen(project_id, db):
            return 0
        published = dict(
            _published_builds(db, project_id)
            .with_entities(Build.generation, Build.id)
            .all()
        )
        for job_id, status, generation, batch_id, linked_build_id in matches:
            job = db.get(Job, job_id)
            if (
                job is None
                or job.status != status
                or job.batch_id != batch_id
                or job.build_requested
                or generation not in published
            ):
                continue
            if job.batch_id is not None:
                linkage = db.get(CorrectionBatchBuild, job.batch_id)
                if linkage is None or linkage.build_id != linked_build_id:
                    continue
                linked_build = db.get(Build, linked_build_id)
                if linked_build is None or linked_build.status != "succeeded":
                    continue
                if not recover and linkage.build_id != published[generation]:
                    continue
            # Coverage proves identical document bytes. Retain the cursor,
            # budget and model checkpoint when a pruned snapshot is replaced.
            job.generation = generation
            job.build_id = published[generation]
            job.status = "queued"
            job.updated_at = datetime.now(UTC)
            job.message = None
            queued += 1
    return queued


def post_build_hook() -> int:
    """Consume published build records as a durable post-build signal."""
    with sessions()() as db:
        projects = db.scalars(
            select(Job.project_id).where(Job.status == "pending").distinct()
        ).all()
    queued = 0
    for project in projects:
        try:
            queued += _enqueue_covered(project, recover=False)
        except Exception:
            LOGGER.exception(
                "Could not queue published Markdown uploads for %s", project
            )
    return queued


def recover(project_id: str, *, age_hours: float | None = None) -> RecoveryResult:
    reconcile_project(project_id)
    return RecoveryResult(
        queued=_enqueue_covered(project_id, recover=True, age_hours=age_hours)
    )


def _scrub_output(value):
    if isinstance(value, str):
        return scrub_document_model_text(value)
    if isinstance(value, list):
        return [_scrub_output(item) for item in value]
    if isinstance(value, dict):
        return {
            scrub_document_model_text(key): _scrub_output(item)
            for key, item in value.items()
        }
    return value


def watermark_processed(db, project_id: str, doc_path: str, chunk: dict) -> bool:
    """Return whether this exact chunk already ran, regardless of generation."""
    mark = db.get(Watermark, (project_id, doc_path, chunk["chunk_ref"]))
    return (
        mark is not None
        and mark.section == chunk["section"]
        and mark.chunk_sha256 == chunk["chunk_sha256"]
        and mark.content_version == chunk["upload_content_version"]
    )


def retrigger_document(project_id: str, doc_path: str, requester_id: str) -> JobView:
    """Drop one document's watermarks and enqueue a fresh extraction pass."""
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        if project_context.project_is_frozen(project_id, db):
            raise ValueError("Project is frozen")
        pointer = generation_pointer(db, project_id)
        if pointer is None:
            raise ValueError("Published generation unavailable")
        build = db.scalar(
            select(Build)
            .filter_by(project_id=project_id, generation=pointer.generation)
            .order_by(Build.id.desc())
            .limit(1)
        )
        if build is None or build.status != "succeeded":
            raise ValueError("Published build unavailable")
        digest = json.loads(build.source_hashes or "{}").get(doc_path)
        if digest is None:
            raise ValueError("Document not found in the published build")
        db.execute(
            delete(Watermark).where(
                Watermark.project_id == project_id,
                Watermark.doc_path == doc_path,
            )
        )
        now = datetime.now(UTC)
        job = Job(
            project_id=project_id,
            source_commit=build.source_commit,
            build_id=build.id,
            event_key=f"retrigger:{uuid4().hex}",
            doc_path=doc_path,
            change_type="A",
            old_doc_path=None,
            document_sha256=digest,
            status="queued",
            requester_id=requester_id,
            build_requested=False,
            generation=pointer.generation,
            batch_id=None,
            cursor=None,
            model_batches={},
            created_at=now,
            updated_at=now,
            message=None,
        )
        db.add(job)
        db.flush()
        return JobView.model_validate({**job.__dict__, "build_state": "effective"})


def _process_page(job: Job) -> None:
    assert job.generation is not None
    project_id = job.project_id
    generation = job.generation
    if not project_context.generation_is_readable(project_id, generation):
        raise ValueError("Published generation unavailable")

    def processed(chunk):
        with sessions()() as db:
            return watermark_processed(db, project_id, job.doc_path, chunk)

    def replay_batch(batch, invoke):
        # The graph generation can change on recovery, while the same
        # document bytes and chunk identities make this page replayable.
        replay_input = [
            {key: value for key, value in chunk.items() if key != "upload_generation"}
            for chunk in batch
        ]
        key = hashlib.sha256(
            json.dumps(replay_input, sort_keys=True).encode()
        ).hexdigest()
        if key in job.model_batches:
            return job.model_batches[key]
        output = invoke()
        if not isinstance(output, dict) or not isinstance(
            output.get("proposals"), list
        ):
            return output
        output = _scrub_output(output)
        with sessions().begin() as db:
            row = db.get(Job, job.id)
            if row is None:
                raise ValueError("Extraction job was deleted")
            job.model_batches = row.model_batches = {**row.model_batches, key: output}
        return output

    with sessions()() as db:
        requester = authorize_background_initiator(
            db,
            user_id=job.requester_id,
            permission="knowledge.edit",
            project_id=project_id,
        )
    config = project_context.discovery_config(project_id)
    page_config = job.model_batches.get("page_config")
    if page_config is None:
        page_config = {
            key: config.get(key)
            for key in ("doc_source_max_chunks", "doc_source_max_chars")
        }
        with sessions().begin() as db:
            row = db.get(Job, job.id)
            if row is None:
                raise ValueError("Extraction job was deleted")
            job.model_batches = row.model_batches = {
                **row.model_batches,
                "page_config": page_config,
            }
    config.update(page_config)
    progress = job.model_batches.get("progress", {})
    shape_cache = progress.get("document_shapes", {})
    budget = discovery_doc_source._DraftBudget(**progress.get("budget", {}))
    earlier_concepts = set(progress.get("concepts", []))
    with project_context.bind_generation(project_id, generation):
        result = discovery_doc_source.run_document_source(
            project_id,
            f"upload:{job.id}",
            requester,
            config,
            knowledge.describe(summary=False, project_id=project_id),
            llm_fn=None,
            doc_path=job.doc_path,
            after_chunk=job.cursor,
            processed=processed,
            budget=budget,
            earlier_concepts=earlier_concepts,
            replay_batch=replay_batch,
            shape_cache=shape_cache,
        )

    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(Job, job.id)
        if row is None or row.status != "running":
            return
        row.updated_at = datetime.now(UTC)
        fatal_errors = [
            error for error in result.errors if "requires_physical_schema" not in error
        ]
        if fatal_errors:
            row.status = "failed"
            row.message = "；".join(filter(None, [result.message, *fatal_errors]))
            return
        snapshot = db.get(KnowledgeGeneration, generation)
        if snapshot is None or snapshot.deleting:
            row.status = "failed"
            row.message = "已发布的知识代已清理，请通过补领接口重试"
            return
        dispositions = defaultdict(list)
        for draft in result.drafts:
            dispositions[draft.evidence.get("chunk_ref")].append(
                {
                    "target": draft.target,
                    "decision": draft.decision,
                    "proposal_id": draft.proposal_id,
                    "reason": draft.reason,
                }
            )
        for chunk in result.page:
            db.merge(
                Watermark(
                    project_id=project_id,
                    doc_path=job.doc_path,
                    chunk_ref=chunk["chunk_ref"],
                    section=chunk["section"],
                    chunk_sha256=chunk["chunk_sha256"],
                    content_version=chunk["upload_content_version"],
                    disposition=dispositions[chunk["chunk_ref"]]
                    or [chunk.get("shape_disposition", {"decision": "skipped"})],
                )
            )
        row.model_batches = {}
        reported_errors = list(
            dict.fromkeys([*progress.get("errors", []), *result.errors])
        )
        row.message = "；".join([result.message, *reported_errors])
        if result.next_cursor is not None:
            row.model_batches = {
                "progress": {
                    "budget": {
                        "remaining_drafts": budget.remaining_drafts,
                        "remaining_chars": budget.remaining_chars,
                    },
                    "concepts": sorted(earlier_concepts),
                    "errors": reported_errors,
                    "document_shapes": shape_cache,
                }
            }
            row.status = "queued"
            row.cursor = result.next_cursor
        else:
            row.status = (
                "succeeded"
                if result.llm_used or result.processed_by_shape or job.cursor
                else "skipped"
            )


def work_once() -> bool:
    """Claim one page. The OS releases the exclusive worker lock on process exit."""
    database = Path(os.environ["DATAAGENT_DB_PATH"]).resolve()
    lock_path = database.with_name(database.name + ".extraction.lock")
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            # A dead process can leave one page running. Resume it before a
            # second job for the same document can start a new model call.
            candidates = db.scalars(
                select(Job)
                .where(Job.status.in_(("queued", "running")))
                .order_by((Job.status == "running").desc(), Job.updated_at, Job.id)
            )
            job = None
            for row in candidates:
                if project_context.project_is_frozen(row.project_id, db):
                    row.status = "queued"
                    continue
                job = row
                break
            if job is None:
                return False
            job.status = "running"
            job.updated_at = datetime.now(UTC)
            db.flush()
            db.expunge(job)
        try:
            _process_page(job)
        except Exception:
            LOGGER.exception("Markdown extraction failed for job %s", job.id)
            with sessions().begin() as db:
                db.execute(
                    update(Job)
                    .where(Job.id == job.id, Job.status == "running")
                    .values(
                        status="failed",
                        message="文档抽取失败，可通过补领接口重试",
                        updated_at=datetime.now(UTC),
                    )
                )
        return True


async def run_worker(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            if await asyncio.to_thread(work_once):
                continue
        except Exception:
            LOGGER.exception("Could not poll document extraction jobs")
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
        except TimeoutError:
            pass
