"""Persistence primitives for immutable migration snapshots."""

import hashlib
import json
import time
import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from .db import MigrationGenerationState, MigrationManifest, MigrationUnit
from .migration_obligations import inherit_obligations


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
            MigrationManifest.source_type.is_(None),
            MigrationManifest.state.not_in(("superseded", "abandoned")),
        )
    )
    if previous is not None:
        previous.state = "superseded"
        previous.superseded_at = datetime.now(UTC)
        db.flush()
    frozen_at_ns = time.time_ns()
    snapshot = MigrationManifest(
        project_id=project_id,
        generation=generation,
        snapshot_id=uuid.uuid4().hex,
        snapshot_hash=hashlib.sha256(payload.encode()).hexdigest(),
        parent_snapshot=previous.snapshot_id if previous else None,
        snapshot_at_ns=frozen_at_ns,
        observation_watermarks=dict.fromkeys(categories, frozen_at_ns),
        categories=categories,
        exclusions=exclusions,
        run_id=uuid.uuid4().hex,
        created_by=actor,
        state="frozen",
    )
    db.add(snapshot)
    db.flush()
    frozen_units = [
        MigrationUnit(
            project_id=project_id,
            snapshot_id=snapshot.snapshot_id,
            scan_state="pending",
            **unit,
        )
        for unit in units
    ]
    db.add_all(frozen_units)
    inherit_obligations(db, snapshot, frozen_units)
    return snapshot


def get_generation_state(db, project_id, generation):
    return db.get(MigrationGenerationState, (project_id, generation))


def create_generation_state(db, project_id, generation):
    state = get_generation_state(db, project_id, generation)
    if state is None:
        state = MigrationGenerationState(project_id=project_id, generation=generation)
        db.add(state)
    return state


def read_generation_units(project_id, generation):
    """Read the same source-document inventory used by coverage scans."""
    from . import coverage, knowledge, project_context
    from .discovery_doc_source import section_body, source_lines
    from .storage_errors import StorageUnavailable

    project = project_context.current_project(project_id)
    if not project_context.generation_is_readable(project_id, generation):
        raise StorageUnavailable("Knowledge generation is not readable")
    params = {
        "generation": generation,
        "category": None,
        "categories": None,
        "doc_path": None,
        "excluded_document_refs": knowledge.published_generated_origins(
            project_id, generation
        ).get("excluded_document_refs", []),
    }
    rows = knowledge.execute(
        knowledge.read_graph(
            project_context.with_generation(project.values, generation),
            require_readable=True,
        ),
        coverage.DOCUMENT_UNITS
        + """
        WHERE NOT d.ref IN $excluded_document_refs
        RETURN d.ref AS doc_ref, d.category AS category, unit AS unit_ref,
               c.content AS chunk_content, d.content AS document_content,
               s.line_start AS line_start, s.line_end AS line_end,
               c IS NULL AS section_input
        """,
        params,
    )
    result = {}
    for row in rows:
        content = row["chunk_content"]
        if row["unit_ref"] is None:
            content = ""
        elif row["section_input"]:
            content = section_body(
                source_lines(row["document_content"]),
                row["line_start"],
                row["line_end"],
            )
        if not isinstance(content, str):
            raise StorageUnavailable("Migration unit content is missing")
        unit = {
            "category": row["category"],
            "doc_ref": row["doc_ref"],
            "unit_ref": row["unit_ref"],
            "kind": (
                "no_unit"
                if row["unit_ref"] is None
                else "section"
                if row["section_input"]
                else "chunk"
            ),
            "fingerprint": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "observed_at_ns": None,
        }
        key = (unit["category"], unit["doc_ref"], unit["unit_ref"], unit["kind"])
        if key in result and result[key] != unit:
            raise ValueError("Migration unit has conflicting content")
        result[key] = unit
    return list(result.values())
