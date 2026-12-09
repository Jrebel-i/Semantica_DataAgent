"""Persistent category authority and D12 read decisions."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import EllipsisType
from typing import Any, Literal

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from . import project_context, retrieval_gate
from .db import (
    KnowledgeGeneration,
    MigrationManifest,
    ProjectSetting,
    generation_pointer,
    sessions,
)
from .project_context import ProjectContext, RetrievalMode
from .storage_errors import StorageUnavailable

KEY = "migration_category_state"
CategoryState = Literal["pending", "adopted", "degraded"]
NO_READABLE_GENERATION = "no_readable_generation"
logger = logging.getLogger(__name__)


class NoReadableGeneration(RuntimeError):
    def __init__(self):
        super().__init__(NO_READABLE_GENERATION)


def category_states(db: Session, project_id: str) -> dict[str, dict[str, Any]]:
    row = db.get(ProjectSetting, (project_id, KEY))
    if row is None:
        return {}
    data = json.loads(row.value)
    if not isinstance(data, dict) or any(
        not isinstance(entry, dict)
        or entry.get("state") not in ("pending", "adopted", "degraded")
        for entry in data.values()
    ):
        raise ValueError("Invalid migration_category_state")
    return data


def managed_categories(states: dict[str, dict[str, Any]]) -> frozenset[str]:
    return frozenset(
        name for name, entry in states.items() if entry["state"] != "pending"
    )


def update_category(
    db: Session,
    project_id: str,
    states: dict[str, dict[str, Any]],
    category: str,
    *,
    state: CategoryState,
    generation: str | None,
    reason: str,
    actor: str,
) -> None:
    """Merge into the full state read by the caller under the writer lock."""
    states[category] = {
        "state": state,
        "generation": generation,
        "reason": reason,
        "updated_at": datetime.now(UTC).isoformat(),
        "updated_by": actor,
    }
    row = db.get(ProjectSetting, (project_id, KEY))
    value = json.dumps(states, ensure_ascii=False, sort_keys=True)
    if row is None:
        db.add(ProjectSetting(project_id=project_id, key=KEY, value=value))
    else:
        row.value = value


def check_structured_categories(
    db: Session, project_id: str, updates: Mapping[str, str | None]
) -> None:
    managed = managed_categories(category_states(db, project_id))
    if not managed:
        return
    key = project_context.STRUCTURED_CATEGORIES_KEY
    proposed = (
        updates[key]
        if key in updates
        else project_context.read_project_setting_value(db, project_id, key)
    )
    configured = project_context.parse_structured_categories(proposed)
    if configured - managed:
        raise ValueError("Pending categories require adopt")
    if managed - configured:
        raise ValueError("Removing adopted or degraded categories requires release")


def eligible(
    db: Session,
    project_id: str,
    generation: str | None,
    *,
    exclusive: bool,
    allow_bound_candidate: bool = False,
) -> bool:
    if generation is None:
        return False
    if not project_context._generation_is_readable(
        db,
        project_id,
        generation,
        allow_candidate=allow_bound_candidate,
        allow_legacy=True,
    ):
        return False
    return not exclusive or db.get(KnowledgeGeneration, generation).d1_marked


def admitted_categories(
    db: Session,
    project: ProjectContext,
    generation: str,
    *,
    admission_graph=None,
    require_known: bool = False,
) -> frozenset[str]:
    snapshot = db.scalar(
        select(MigrationManifest)
        .filter_by(project_id=project.project_id, generation=generation)
        .where(
            MigrationManifest.source_type.is_(None),
            MigrationManifest.state.not_in(("superseded", "abandoned")),
        )
    )
    if snapshot is None:
        return frozenset()
    target = project_context.from_values(
        project_context.with_generation(project.values, generation), project.project_id
    )
    details = retrieval_gate.admission_detail(
        db, snapshot, target, admission_graph=admission_graph
    )
    if require_known and any(
        {"coverage_read_failed", "source_freeze_read_failed"}.intersection(
            detail.blockers
        )
        for detail in details.values()
    ):
        raise StorageUnavailable("Could not determine admission for cleanup")
    return frozenset(name for name, detail in details.items() if detail.admitted)


def all_admitted(
    db: Session,
    project: ProjectContext,
    generation: str,
    states: dict[str, dict[str, Any]],
    *,
    admitted: frozenset[str] | None = None,
    require_known: bool = False,
) -> bool:
    adopted = _adopted_categories(states)
    if not adopted:
        return True
    if admitted is None:
        admitted = (
            admitted_categories(db, project, generation, require_known=True)
            if require_known
            else admitted_categories(db, project, generation)
        )
    return adopted <= admitted


def _adopted_categories(states: dict[str, dict[str, Any]]) -> set[str]:
    return {name for name, entry in states.items() if entry["state"] == "adopted"}


@dataclass(frozen=True)
class ReadDecision:
    generation: str | None
    mode: RetrievalMode | Literal["unavailable"]
    source_doc_readable: bool
    reason: str
    category_state: CategoryState | None
    hidden_categories: frozenset[str] = frozenset()

    def document_visible(self, document: Mapping[str, Any]) -> bool:
        return (
            bool(document.get("generated"))
            or (document.get("category") or "") not in self.hidden_categories
        )


def read_decision(
    state: CategoryState | None,
    generation: str | None,
    configured: RetrievalMode,
    *,
    exclusive: bool,
    readable: bool,
    admitted: bool,
) -> ReadDecision:
    """Decide category access for an already selected generation."""
    if not readable:
        return ReadDecision(None, "unavailable", False, NO_READABLE_GENERATION, state)
    if state == "adopted" and exclusive and admitted:
        return ReadDecision(generation, "structured", False, "admitted", state)
    if state in ("adopted", "degraded"):
        return ReadDecision(generation, "hybrid", True, "admission_lost", state)
    mode = "hybrid" if configured == "structured" else configured
    reason = "no_admitted_generation" if exclusive else "non_exclusive"
    return ReadDecision(generation, mode, True, reason, state)


def degrade_cas(
    project_id: str,
    generation: str | None,
    categories: set[str],
    *,
    admission_graph=None,
) -> None:
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        pointer = generation_pointer(db, project_id)
        if (pointer.generation if pointer else None) != generation:
            return
        states = category_states(db, project_id)
        adopted = {
            name
            for name in categories
            if states.get(name, {}).get("state") == "adopted"
        }
        if not adopted:
            return
        readable = eligible(db, project_id, generation, exclusive=True)
        admitted = frozenset()
        if readable:
            values = project_context.normalize_values(
                project_context._read_settings(db, project_id)
            )
            project = project_context.from_values(values, project_id)
            admitted = admitted_categories(
                db, project, generation, admission_graph=admission_graph
            )
        for name in sorted(adopted - admitted):
            update_category(
                db,
                project_id,
                states,
                name,
                state="degraded",
                generation=generation,
                reason="admission_lost" if readable else NO_READABLE_GENERATION,
                actor="system",
            )


def read_policy(
    project: ProjectContext,
    category: str | None,
    requested: RetrievalMode | None = None,
    *,
    persist: bool = True,
    generation: str | None | EllipsisType = ...,
) -> ReadDecision:
    """Resolve request policy and recheck any degradation in its own transaction."""
    project_id = project.project_id
    # The CAS rereads the pointer, freeze state and coverage rows under the
    # writer lock against the same generation's graph snapshot.
    admission_graph = {}
    with sessions().begin() as db:
        db.execute(text("BEGIN"))
        pointer_row = generation_pointer(db, project_id)
        pointer = pointer_row.generation if pointer_row else None
        if generation is ...:
            generation = project_context.read_generation(project_id, pointer)
        states = category_states(db, project_id)
        exclusive = bool(managed_categories(states))
        readable = eligible(
            db,
            project_id,
            generation,
            exclusive=exclusive,
            allow_bound_candidate=generation
            == project_context.bound_generation(project_id),
        )
        adopted = _adopted_categories(states)
        admitted = (
            admitted_categories(
                db, project, generation, admission_graph=admission_graph
            )
            if readable and adopted
            else frozenset()
        )

    if category is not None and readable:
        adopted.intersection_update((category,))
    lost = adopted - admitted
    if lost and persist:
        if (
            project_context.read_purpose(project_id) == "runtime"
            and generation == pointer
        ):
            if readable:
                degrade_cas(
                    project_id, generation, lost, admission_graph=admission_graph
                )
            else:
                degrade_cas(project_id, generation, lost)
        logger.warning(
            "Migration admission lost project=%s generation=%s categories=%s",
            project_id,
            generation,
            sorted(lost),
        )

    return decision_for_states(
        project, category, requested, generation, states, admitted, readable=readable
    )


def decision_for_states(
    project: ProjectContext,
    category: str | None,
    requested: RetrievalMode | None,
    generation: str | None,
    states: dict[str, dict[str, Any]],
    admitted: frozenset[str],
    *,
    readable: bool,
) -> ReadDecision:
    """Apply visibility to a snapshot of category state and admission."""
    adopted = _adopted_categories(states)
    hidden = frozenset(adopted & admitted)
    exclusive = bool(managed_categories(states))
    state = (
        states.get(category, {}).get("state", "pending")
        if category is not None
        else None
    )
    decision = read_decision(
        state,
        generation,
        project.configured_retrieval_mode
        if exclusive
        else project.search_mode_before_gate(requested),
        exclusive=exclusive,
        readable=readable,
        admitted=category in admitted,
    )
    if (
        category is None
        and readable
        and (
            adopted - admitted
            or any(entry["state"] == "degraded" for entry in states.values())
        )
    ):
        return ReadDecision(generation, "hybrid", True, "admission_lost", None, hidden)
    return replace(decision, hidden_categories=hidden)
