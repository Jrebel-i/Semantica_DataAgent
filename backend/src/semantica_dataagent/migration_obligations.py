"""Text anchors and settlement rules for migration snapshots."""

import hashlib
import re
from dataclasses import dataclass
from unicodedata import normalize

from sqlalchemy import select

from . import coverage
from .db import (
    CoverageStatement,
    MigrationAdjudication,
    MigrationManifest,
    MigrationObligation,
    MigrationUnit,
)

_NUMBERING = re.compile(r"^(?:\d+(?:\.\d+)*[.)）][ \t]+|\d+、[ \t]*)")
_TERMINAL_KINDS = ("revoked", "merged", "non_semantic")
DEFAULT_OBLIGATION_RETENTION = 10
SCANNABLE_KINDS = ("chunk", "section", "forced_include")


def obligation_key(doc_ref: str, statement: str) -> str:
    """Use NFC, strip leading ordered-list markers, and collapse Unicode whitespace.

    Keep case, punctuation and numbers inside the statement. Section and chunk
    references are input metadata and never enter the text anchor.
    """
    statement = normalize("NFC", statement).lstrip()
    normalized_text = " ".join(_NUMBERING.sub("", statement).split())
    if not normalized_text:
        raise ValueError("Migration statement is empty")
    return hashlib.sha256(f"{doc_ref}\x00{normalized_text}".encode()).hexdigest()


def adjudication_effective(obligation: MigrationObligation) -> str | None:
    """Read the binding already recorded for this snapshot."""
    return obligation.resolved_by


def active_terminal_adjudications(project_id):
    return (
        select(MigrationAdjudication)
        .filter_by(project_id=project_id, scope="project", active=True)
        .where(MigrationAdjudication.kind.in_(_TERMINAL_KINDS))
    )


def matches_fingerprint(evidence, fingerprint):
    return evidence.get("unit_fingerprint", evidence.get("chunk_sha256")) == fingerprint


@dataclass
class _Inherited:
    origin_snapshot: str
    category: str | None
    resolved_by: str | None = None


def inherit_obligations(db, snapshot, units):
    project_id = snapshot.project_id
    active = {
        row.id: row for row in db.scalars(active_terminal_adjudications(project_id))
    }
    by_key = {(row.doc_ref, row.obligation_key): row.id for row in active.values()}
    inherited = {}
    # Prefer the oldest retained source for provenance. An origin can outlive its manifest.
    sources = (
        select(MigrationObligation)
        .outerjoin(
            MigrationManifest,
            MigrationManifest.snapshot_id == MigrationObligation.snapshot_id,
        )
        .where(
            MigrationObligation.project_id == project_id,
            MigrationManifest.source_type.is_(None),
        )
        .order_by(MigrationManifest.snapshot_at_ns, MigrationObligation.snapshot_id)
    )
    # Older rows did not record ownership. Recover it from retained inventories
    # only when a document had a single category in that snapshot.
    legacy_categories = {}
    for snapshot_id, doc_ref, category in db.execute(
        select(MigrationUnit.snapshot_id, MigrationUnit.doc_ref, MigrationUnit.category)
        .join(
            MigrationObligation,
            (MigrationObligation.project_id == MigrationUnit.project_id)
            & (MigrationObligation.snapshot_id == MigrationUnit.snapshot_id)
            & (MigrationObligation.doc_ref == MigrationUnit.doc_ref)
            & (MigrationObligation.category.is_(None)),
        )
        .where(MigrationUnit.project_id == project_id)
        .distinct()
    ):
        legacy_categories.setdefault((snapshot_id, doc_ref), set()).add(category)

    for row in db.scalars(sources):
        key = (row.doc_ref, row.obligation_key)
        candidates = legacy_categories.get((row.snapshot_id, row.doc_ref), set())
        category = row.category or (
            next(iter(candidates)) if len(candidates) == 1 else None
        )
        entry = inherited.setdefault(key, _Inherited(row.origin_snapshot, category))
        if category is not None:
            entry.category = category
        binding = active.get(adjudication_effective(row))
        if binding is not None and (binding.doc_ref, binding.obligation_key) == key:
            entry.resolved_by = binding.id

    inventory = {
        (unit.category, unit.doc_ref, unit.unit_ref): unit
        for unit in units
        if unit.kind in SCANNABLE_KINDS
    }
    # Coverage is generation-scoped. Only use complete observations of the frozen content.
    observations = coverage.current_statements(project_id, snapshot.generation).where(
        CoverageStatement.category.in_(snapshot.categories)
    )
    current_categories = {}
    for row, observed_at_ns in db.execute(observations):
        if observed_at_ns > snapshot.observation_watermarks[row.category]:
            continue
        unit = inventory.get((row.category, row.doc_ref, row.unit_ref))
        if unit is None:
            # A previously observed unit can leave the manifest before its
            # outstanding statements have ever been frozen into an obligation.
            if row.disposition == "expressed":
                continue
        else:
            if not matches_fingerprint(row.evidence, unit.fingerprint):
                continue
            if unit.observations is None:
                unit.observations = []
            unit.observations.append(
                {"disposition": row.disposition, "evidence": row.evidence}
            )
            unit.observed_at_ns = observed_at_ns
        key = (row.doc_ref, obligation_key(row.doc_ref, row.evidence["statement"]))
        inherited.setdefault(key, _Inherited(snapshot.snapshot_id, row.category))
        if unit is not None:
            current_categories.setdefault(key, set()).add(row.category)

    # The union also retains removed units' unresolved obligations. An inactive
    # binding (including a reopened one) falls back to a matching active ruling.
    for (doc_ref, key), entry in inherited.items():
        binding = entry.resolved_by or by_key.get((doc_ref, key))
        candidates = current_categories.get((doc_ref, key), set())
        category = next(iter(candidates)) if len(candidates) == 1 else entry.category
        db.add(
            MigrationObligation(
                project_id=project_id,
                snapshot_id=snapshot.snapshot_id,
                doc_ref=doc_ref,
                obligation_key=key,
                origin_snapshot=entry.origin_snapshot,
                category=category,
                status="adjudicated" if binding else "unsettled",
                resolved_by=binding,
            )
        )


def obligation_can_be_collected(
    db, obligation: MigrationObligation, retention: int = DEFAULT_OBLIGATION_RETENTION
) -> bool:
    """Require N newer project snapshots and a retained copy in a newer snapshot."""
    source = db.get(MigrationManifest, obligation.snapshot_id)
    if source is None or source.state not in ("superseded", "abandoned"):
        return False
    newer = (
        select(MigrationManifest.snapshot_id)
        .filter_by(project_id=obligation.project_id)
        .where(
            MigrationManifest.source_type.is_(None),
            MigrationManifest.snapshot_at_ns > source.snapshot_at_ns,
        )
    )
    window = max(retention, DEFAULT_OBLIGATION_RETENTION)
    if len(db.scalars(newer.limit(window)).all()) < window:
        return False
    return (
        db.scalar(
            select(MigrationObligation.snapshot_id)
            .filter_by(
                project_id=obligation.project_id,
                doc_ref=obligation.doc_ref,
                obligation_key=obligation.obligation_key,
            )
            .where(MigrationObligation.snapshot_id.in_(newer))
            .limit(1)
        )
        is not None
    )


def snapshot_adjudication_effective(adjudication, snapshot) -> bool:
    """Snapshot rulings cease to apply when their snapshot is superseded."""
    return bool(
        adjudication.active
        and (
            adjudication.scope == "project"
            or (
                adjudication.snapshot_id == snapshot.snapshot_id
                and snapshot.state not in ("superseded", "abandoned")
            )
        )
    )


def latest_observations(units, watermarks):
    """Match text anchors to the latest evidence inside the frozen snapshot."""
    latest = {}
    for unit in units:
        observed_at_ns = unit.observed_at_ns
        if (
            unit.kind not in SCANNABLE_KINDS
            or observed_at_ns is None
            or observed_at_ns > watermarks.get(unit.category, -1)
        ):
            continue
        for observation in unit.observations or ():
            evidence = observation["evidence"]
            if not matches_fingerprint(evidence, unit.fingerprint):
                continue
            disposition = observation["disposition"]
            key = (
                unit.category,
                unit.doc_ref,
                obligation_key(unit.doc_ref, evidence["statement"]),
            )
            rank = (
                observed_at_ns,
                coverage._DISPOSITION_PRIORITY[disposition],
                unit.id,
            )
            if key not in latest or rank > latest[key][0]:
                latest[key] = (rank, unit, observation)
    return {key: (unit, observation) for key, (_, unit, observation) in latest.items()}


def observation_is_expressed(observation):
    review = observation["evidence"].get("migration_review", {})
    return observation["disposition"] == "expressed" and review.get(
        "conclusion"
    ) not in (
        "rejected",
        "withdrawn",
    )


def expressed_obligations(units, watermarks):
    """Resolve text anchors from the snapshot's own bounded unit observations."""
    return {
        key
        for key, (_, observation) in latest_observations(units, watermarks).items()
        if observation_is_expressed(observation)
    }


def completion_criteria(units, obligations, waived_units, expressed, empty_ruling):
    """Evaluate D3 for one category using snapshot-scoped evidence and bindings."""
    required = (
        unit
        for unit in units
        if unit.kind in SCANNABLE_KINDS
        and (unit.doc_ref, unit.unit_ref) not in waived_units
    )
    scan_complete = all(unit.scan_state == "done" for unit in required)
    effective = [row for row in obligations if adjudication_effective(row) is None]
    all_expressed = bool(effective) and all(
        (row.doc_ref, row.obligation_key) in expressed for row in effective
    )
    return {
        "scan_complete": scan_complete,
        "all_expressed": all_expressed,
        "empty_category": scan_complete and not effective and bool(empty_ruling),
        "all_settled": scan_complete
        and all(
            adjudication_effective(row) is not None
            or (row.doc_ref, row.obligation_key) in expressed
            for row in obligations
        ),
    }
