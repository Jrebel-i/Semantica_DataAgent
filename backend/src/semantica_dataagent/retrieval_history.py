"""Version retrieval settings and record them in the project audit log."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.orm import Session

from . import project_context
from .api_time import UtcDatetime
from .db import ProjectAudit
from .project_audit import actor_name
from .retrieval_gate import UNATTRIBUTED, GateSnapshot

ACTION = "retrieval_settings_changed"

VERSIONS = sa.Table(
    "retrieval_setting_versions",
    sa.MetaData(),
    sa.Column("id", sa.Integer(), primary_key=True),
    sa.Column("project_id", sa.String(), nullable=False),
    sa.Column("actor_id", sa.String(), nullable=False),
    sa.Column("actor_name", sa.String(), nullable=False),
    sa.Column("fingerprint", sa.String(), nullable=False),
    sa.Column("settings", sa.JSON(), nullable=False),
    sa.Column("previous_settings", sa.JSON(), nullable=False),
    sa.Column("effective_mode", sa.String(), nullable=False),
    sa.Column("verified", sa.Boolean(), nullable=False),
    sa.Column("assessment", sa.JSON(), nullable=False),
    sa.Column("created_at", sa.DateTime(), nullable=False),
)


class RetrievalSettingsView(BaseModel):
    settings: dict[str, str]
    effective_mode: project_context.RetrievalMode
    policy: project_context.ModePolicy
    assessment: GateSnapshot
    verified: bool


class RetrievalVersion(RetrievalSettingsView):
    id: int
    actor_id: str
    created_at: UtcDatetime
    fingerprint: str
    previous_settings: dict[str, str]


class RetrievalSettingsConflict(ValueError):
    """The assessed configuration or generation moved before the save."""


def settings(project: project_context.ProjectContext) -> dict[str, str]:
    return {
        project_context.RETRIEVAL_MODE_KEY: project.configured_retrieval_mode,
        project_context.MODE_POLICY_KEY: project.mode_policy,
        project_context.STRUCTURED_CATEGORIES_KEY: json.dumps(
            sorted(project.structured_categories),
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        project_context.COVERAGE_THRESHOLD_KEY: str(project.coverage_threshold),
    }


def view(project: project_context.ProjectContext) -> RetrievalSettingsView:
    assessment = project.retrieval_gate
    configured = project.configured_retrieval_mode
    admitted = assessment.admitted_categories
    selected = project.structured_categories or (
        assessment.categories.keys() - {UNATTRIBUTED}
    )
    return RetrievalSettingsView(
        settings=settings(project),
        policy=project.mode_policy,
        assessment=assessment,
        effective_mode=project.retrieval_mode,
        verified=configured != "structured" or bool(admitted and admitted == selected),
    )


@dataclass(frozen=True)
class SettingsChange:
    project_id: str
    previous_settings: dict[str, str]
    generation: str
    view: RetrievalSettingsView | None


def prepare(
    project: project_context.ProjectContext, updates: Mapping[str, str | None]
) -> SettingsChange:
    values = project.values
    for key in updates.keys() & project_context.RETRIEVAL_SETTING_KEYS:
        values[key] = updates[key]
    candidate = replace(project, _values=values)
    previous = settings(project)
    assessment = view(candidate) if settings(candidate) != previous else None
    return SettingsChange(project.project_id, previous, project.generation, assessment)


def record(db: Session, change: SettingsChange, requester) -> None:
    """Record the change in the transaction that will persist its settings."""
    values = project_context._read_settings(db, change.project_id)
    current = project_context.from_values(values)
    if (
        settings(current) != change.previous_settings
        or values.get(
            project_context.GENERATION_KEY, project_context.DEFAULT_PROJECT_ID
        )
        != change.generation
    ):
        raise RetrievalSettingsConflict(
            "Retrieval settings or generation changed. Retry."
        )

    if change.view is None:
        return

    now = datetime.now(UTC)
    fingerprint_payload = json.dumps(
        [change.project_id, requester.id, now.isoformat(), change.view.settings],
        ensure_ascii=False,
        sort_keys=True,
    )
    detail = change.view.model_dump(mode="json")
    detail["previous_settings"] = change.previous_settings
    detail["fingerprint"] = hashlib.sha256(fingerprint_payload.encode()).hexdigest()
    actor = actor_name(db, requester)
    db.add(
        ProjectAudit(
            project_id=change.project_id,
            actor_id=requester.id,
            actor_name=actor,
            action=ACTION,
            created_at=now,
            detail=json.dumps(detail, ensure_ascii=False, sort_keys=True),
        )
    )
    db.execute(
        VERSIONS.insert().values(
            project_id=change.project_id,
            actor_id=requester.id,
            actor_name=actor,
            fingerprint=detail["fingerprint"],
            settings=change.view.settings,
            previous_settings=change.previous_settings,
            effective_mode=change.view.effective_mode,
            verified=change.view.verified,
            assessment=change.view.assessment.model_dump(mode="json"),
            created_at=now,
        )
    )


def history(
    db: Session, project_id: str, limit: int, offset: int
) -> list[RetrievalVersion]:
    rows = db.execute(
        sa.select(VERSIONS)
        .where(VERSIONS.c.project_id == project_id)
        .order_by(VERSIONS.c.id.desc())
        .limit(limit)
        .offset(offset)
    ).mappings()
    return [
        RetrievalVersion(
            id=row["id"],
            actor_id=row["actor_id"],
            created_at=row["created_at"],
            settings=row["settings"],
            policy=project_context.parse_mode_policy(
                row["settings"].get(project_context.MODE_POLICY_KEY)
            ),
            previous_settings=row["previous_settings"],
            effective_mode=row["effective_mode"],
            verified=row["verified"],
            assessment=row["assessment"],
            fingerprint=row["fingerprint"],
        )
        for row in rows
    ]
