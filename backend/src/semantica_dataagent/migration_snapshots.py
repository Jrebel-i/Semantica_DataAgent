"""Persistence primitives for immutable migration snapshots."""

import hashlib
import json
import time
import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from .db import MigrationGenerationState, MigrationManifest, MigrationUnit


def freeze_snapshot(db, project_id, generation, categories, exclusions, units, actor):
    """Replace the active snapshot inside the caller's serialized transaction."""
    categories = sorted(set(categories))
    exclusions = sorted(exclusions, key=lambda value: json.dumps(value, sort_keys=True))
    units = sorted(units, key=lambda value: json.dumps(value, sort_keys=True))
    payload = json.dumps(
        {"categories": categories, "exclusions": exclusions, "units": units},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    previous = db.scalar(
        select(MigrationManifest).where(
            MigrationManifest.project_id == project_id,
            MigrationManifest.generation == generation,
            MigrationManifest.state.not_in(("superseded", "abandoned")),
        )
    )
    if previous is not None:
        previous.state = "superseded"
        previous.superseded_at = datetime.now(UTC)
        db.flush()
    snapshot = MigrationManifest(
        project_id=project_id,
        generation=generation,
        snapshot_id=uuid.uuid4().hex,
        snapshot_hash=hashlib.sha256(payload.encode()).hexdigest(),
        parent_snapshot=previous.snapshot_id if previous else None,
        snapshot_at_ns=time.time_ns(),
        categories=categories,
        exclusions=exclusions,
        run_id=uuid.uuid4().hex,
        created_by=actor,
        state="frozen",
    )
    db.add(snapshot)
    db.flush()
    for unit in units:
        db.add(
            MigrationUnit(
                project_id=project_id,
                snapshot_id=snapshot.snapshot_id,
                scan_state="pending",
                **unit,
            )
        )
    return snapshot


def get_generation_state(db, project_id, generation):
    return db.get(MigrationGenerationState, (project_id, generation))


def create_generation_state(db, project_id, generation):
    state = get_generation_state(db, project_id, generation)
    if state is None:
        state = MigrationGenerationState(project_id=project_id, generation=generation)
        db.add(state)
    return state
