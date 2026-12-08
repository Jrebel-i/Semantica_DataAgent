"""Execute one page of reconciliation against a frozen migration manifest."""

import sqlite3
import time
import uuid
from dataclasses import dataclass

from sqlalchemy import exists, false, func, select, text, update
from sqlalchemy.exc import OperationalError

from . import coverage, discovery_doc_source, project_context
from .db import (
    MigrationAdjudication,
    MigrationGenerationState,
    MigrationManifest,
    MigrationObligation,
    MigrationUnit,
    Project,
    sessions,
)
from .migration_obligations import (
    SCANNABLE_KINDS,
    active_terminal_adjudications,
    adjudication_effective,
    expressed_obligations,
    obligation_key,
)
from .storage_errors import StorageUnavailable

PAGE_SIZE = 20


class ScanConflict(Exception):
    """The requested page or run is no longer current."""


@dataclass(frozen=True)
class ScanProgress:
    run_id: str
    next_page: int | None


def _required_units(snapshot):
    unit = MigrationUnit
    waived = exists().where(
        MigrationAdjudication.project_id == unit.project_id,
        MigrationAdjudication.snapshot_id == unit.snapshot_id,
        MigrationAdjudication.scope == "snapshot",
        MigrationAdjudication.kind == "hash_semantic",
        MigrationAdjudication.active.is_(True),
        MigrationAdjudication.category == unit.category,
        MigrationAdjudication.doc_ref == unit.doc_ref,
        MigrationAdjudication.unit_ref == unit.unit_ref,
    )
    if snapshot.state in ("superseded", "abandoned"):
        waived = false()
    return (
        select(unit)
        .filter_by(project_id=snapshot.project_id, snapshot_id=snapshot.snapshot_id)
        .where(unit.kind.in_(SCANNABLE_KINDS), ~waived)
    )


def scan_progress(db, snapshot) -> ScanProgress:
    if snapshot.observation_watermarks is None and snapshot.state not in (
        "superseded",
        "abandoned",
    ):
        return ScanProgress(snapshot.run_id, 0)
    required = _required_units(snapshot).subquery()
    first_incomplete = db.scalar(
        select(func.min(required.c.id)).where(required.c.scan_state != "done")
    )
    if first_incomplete is None:
        return ScanProgress(snapshot.run_id, None)
    index = db.scalar(
        select(func.count())
        .select_from(required)
        .where(required.c.id < first_incomplete)
    )
    return ScanProgress(snapshot.run_id, index // PAGE_SIZE)


def _current_snapshot(db, snapshot_id, run_id):
    snapshot = db.get(MigrationManifest, snapshot_id)
    if (
        snapshot is None
        or snapshot.run_id != run_id
        or snapshot.state not in ("frozen", "scanning", "scanned")
    ):
        raise ScanConflict("Migration snapshot or run is no longer current")
    project = db.get(Project, snapshot.project_id)
    generation_state = db.get(
        MigrationGenerationState, (snapshot.project_id, snapshot.generation)
    )
    if (
        project is None
        or project.status != project_context.ACTIVE_STATUS
        or (generation_state and generation_state.abandoned_at is not None)
        or not project_context._generation_is_readable(
            db,
            snapshot.project_id,
            snapshot.generation,
            allow_candidate=True,
            allow_legacy=True,
        )
    ):
        raise ScanConflict("Migration project or generation is unavailable")
    return snapshot


def _page_units(db, snapshot, page):
    return db.scalars(
        _required_units(snapshot)
        .order_by(MigrationUnit.id)
        .offset(page * PAGE_SIZE)
        .limit(PAGE_SIZE)
    ).all()


def _frozen_units(units):
    return {
        (unit.category, unit.doc_ref, unit.unit_ref): (unit.kind, unit.fingerprint)
        for unit in units
    }


def _observations(project_id, generation, run_id, units, requester):
    with project_context.bind_generation(project_id, generation):
        result = discovery_doc_source.run_document_source(
            project_id,
            run_id,
            requester,
            project_context.discovery_config(project_id),
            [],
            llm_fn=None,
            frozen_units=units,
        )
    observations = {
        (chunk["category"], chunk["document_ref"], chunk["chunk_ref"]): statements
        for chunk, statements in result.observations
        if statements is not None
    }
    if result.errors or observations.keys() != units.keys():
        raise StorageUnavailable("Migration page extraction did not complete")
    return observations


def _insert_obligations(db, snapshot, known, observations):
    categories = {}
    for (category, doc_ref, _), statements in observations.items():
        for statement in statements:
            key = (doc_ref, obligation_key(doc_ref, statement["evidence"]["statement"]))
            categories.setdefault(key, set()).add(category)
    for key in categories.keys() & known.keys():
        if len(categories[key]) == 1:
            known[key].category = next(iter(categories[key]))
    new_keys = categories.keys() - known.keys()
    if not new_keys:
        return
    bindings = {
        (row.doc_ref, row.obligation_key): row.id
        for row in db.scalars(
            active_terminal_adjudications(snapshot.project_id).where(
                MigrationAdjudication.doc_ref.in_({key[0] for key in new_keys})
            )
        )
    }
    for doc_ref, key in sorted(new_keys):
        binding = bindings.get((doc_ref, key))
        obligation = MigrationObligation(
            project_id=snapshot.project_id,
            snapshot_id=snapshot.snapshot_id,
            doc_ref=doc_ref,
            obligation_key=key,
            origin_snapshot=snapshot.snapshot_id,
            category=(
                next(iter(categories[doc_ref, key]))
                if len(categories[doc_ref, key]) == 1
                else None
            ),
            status="adjudicated" if binding else "unsettled",
            resolved_by=binding,
        )
        db.add(obligation)
        known[doc_ref, key] = obligation


def _refresh_status(db, snapshot, known, doc_refs):
    units = db.scalars(
        _required_units(snapshot).where(MigrationUnit.doc_ref.in_(doc_refs))
    )
    expressed = expressed_obligations(units, snapshot.observation_watermarks or {})
    for key, obligation in known.items():
        if adjudication_effective(obligation) is not None:
            obligation.status = "adjudicated"
        elif (obligation.category, *key) in expressed:
            obligation.status = "expressed"
        else:
            obligation.status = "unsettled"


def _commit_page(db, snapshot, units, observations, observed_at_ns):
    if not units:
        snapshot.state = "scanned"
        return ScanProgress(snapshot.run_id, None)
    doc_refs = {unit.doc_ref for unit in units}
    known = {
        (row.doc_ref, row.obligation_key): row
        for row in db.scalars(
            select(MigrationObligation)
            .filter_by(project_id=snapshot.project_id, snapshot_id=snapshot.snapshot_id)
            .where(MigrationObligation.doc_ref.in_(doc_refs))
        )
    }
    _insert_obligations(db, snapshot, known, observations)
    db.flush()
    watermarks = dict(snapshot.observation_watermarks or {})
    for unit in units:
        key = {
            "project_id": snapshot.project_id,
            "generation": snapshot.generation,
            "doc_ref": unit.doc_ref,
            "unit_ref": unit.unit_ref,
        }
        deduplicated = {}
        for statement in observations[unit.category, unit.doc_ref, unit.unit_ref]:
            evidence = statement["evidence"]
            anchor = obligation_key(unit.doc_ref, evidence["statement"])
            # ScanPage already sorts statements in descending disposition order.
            deduplicated.setdefault(
                anchor,
                {
                    **statement,
                    "evidence": {**evidence, "unit_fingerprint": unit.fingerprint},
                },
            )
        if not coverage.record_unit(
            db, key, unit.category, observed_at_ns, deduplicated.values()
        ):
            raise StorageUnavailable("A newer coverage observation already exists")
        unit.observed_at_ns = observed_at_ns
        unit.observations = list(deduplicated.values())
        watermarks[unit.category] = max(
            watermarks.get(unit.category, 0), observed_at_ns
        )

    snapshot.observation_watermarks = watermarks
    db.flush()
    _refresh_status(db, snapshot, known, doc_refs)
    for unit in units:
        unit.scan_state = "done"
    db.flush()
    progress = scan_progress(db, snapshot)
    snapshot.state = "scanned" if progress.next_page is None else "scanning"
    return progress


def _mark_failed(snapshot_id, run_id, page, unit_ids):
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        snapshot = _current_snapshot(db, snapshot_id, run_id)
        units = [
            unit
            for unit in _page_units(db, snapshot, page)
            if unit.scan_state != "done"
        ]
        if [unit.id for unit in units] != unit_ids:
            return
        for unit in units:
            unit.scan_state = "failed"
        snapshot.state = "scanning"
        snapshot.run_id = uuid.uuid4().hex


def is_sqlite_busy(exc: OperationalError) -> bool:
    code = getattr(exc.orig, "sqlite_errorcode", 0)
    return (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def scan_page(snapshot_id, run_id, page, requester, *, restart=False):
    """Run exactly one page, releasing the SQLite lock during graph and model I/O."""
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE" if restart else "BEGIN"))
        snapshot = _current_snapshot(db, snapshot_id, run_id)
        legacy_snapshot = snapshot.observation_watermarks is None
        if legacy_snapshot and not restart:
            raise ScanConflict("Legacy migration snapshot requires a restart")
        if restart:
            if page != 0:
                raise ScanConflict("A rescan must start on page zero")
            run_id = snapshot.run_id = uuid.uuid4().hex
            snapshot.state = "scanning"
            if legacy_snapshot:
                snapshot.observation_watermarks = dict.fromkeys(snapshot.categories, 0)
                db.execute(
                    update(MigrationUnit)
                    .filter_by(
                        project_id=snapshot.project_id, snapshot_id=snapshot.snapshot_id
                    )
                    .values(observed_at_ns=None, observations=None)
                )
            db.execute(
                update(MigrationUnit)
                .where(
                    MigrationUnit.id.in_(
                        _required_units(snapshot).with_only_columns(MigrationUnit.id)
                    )
                )
                .values(scan_state="pending")
            )
        progress = scan_progress(db, snapshot)
        units = _page_units(db, snapshot, page)
        if units and all(unit.scan_state == "done" for unit in units):
            return progress
        empty_scan = page == 0 and not units and progress.next_page is None
        if empty_scan and snapshot.state == "scanned":
            return progress
        if not empty_scan and progress.next_page != page:
            raise ScanConflict("Migration page is out of order")
        units = [unit for unit in units if unit.scan_state != "done"]
        project_id, generation = snapshot.project_id, snapshot.generation
        frozen = _frozen_units(units)
        unit_ids = [unit.id for unit in units]

    try:
        observed_at_ns = time.time_ns()
        observations = (
            _observations(project_id, generation, run_id, frozen, requester)
            if frozen
            else {}
        )
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            snapshot = _current_snapshot(db, snapshot_id, run_id)
            units = _page_units(db, snapshot, page)
            if units and all(unit.scan_state == "done" for unit in units):
                return scan_progress(db, snapshot)
            units = [unit for unit in units if unit.scan_state != "done"]
            if [unit.id for unit in units] != unit_ids:
                raise ScanConflict("Migration page inputs changed")
            return _commit_page(db, snapshot, units, observations, observed_at_ns)
    except ScanConflict:
        raise
    except Exception as exc:
        if isinstance(exc, OperationalError) and is_sqlite_busy(exc):
            raise
        try:
            _mark_failed(snapshot_id, run_id, page, unit_ids)
        except ScanConflict:
            # A newer run or a superseding snapshot owns the progress now.
            pass
        raise
