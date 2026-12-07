"""Compare committed pull artifacts and apply their impact to persisted runs."""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path

import yaml
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from . import knowledge, project_context
from .adjudications import Adjudication, Candidate, current_build
from .change_impact_diff import Change, diff_snapshots, read_snapshot
from .db import (
    Build,
    ChangeImpactRun,
    CorrectionProposal,
    EntityHealthStaleReason,
    EntityHealthStatus,
    Project,
    ProjectPullInstance,
    PullRecord,
    User,
    sessions,
)
from .refs import bounded_ref
from .semantic_overrides import (
    OVERRIDE_RELATIVE_PATH,
    normalize_override_document,
    strip_review_metadata,
)
from .source_directory import git

LOGGER = logging.getLogger(__name__)
_BREAKING = frozenset(
    {"table_deleted", "field_deleted", "incompatible_change", "partition_changed"}
)
_TASK_CHANGES = frozenset(
    {"task_sql_unconfirmed", "task_logic_changed", "task_deleted"}
)
_TIER2_CHANGES = _BREAKING | _TASK_CHANGES
_DTB_BASELINE_CHANGED = "dtb_baseline_changed"
_UNKNOWN = "snapshot_unavailable"
_RESTORABLE_DELETIONS = {"field_added": "field_deleted", "table_added": "table_deleted"}
_RENAME_REPAIR_REASONS = (*_RESTORABLE_DELETIONS.values(), "suspected_rename")
_ACKNOWLEDGEABLE = frozenset({"task_logic_changed", "schema_drift"})
_TIER3_RUNNING_STALE_SECONDS = 600


def classify_changes(changes: list[Change]) -> dict[str, int]:
    """Count Tier 1 noise and Tier 2 findings without deciding entity health."""
    counts = {"tier1": 0, "tier2": 0}
    for change in changes:
        counts["tier2" if change.kind in _TIER2_CHANGES else "tier1"] += 1
    return counts


@dataclass(frozen=True)
class Impact:
    entity_ref: str
    reason_type: str
    broken_ref: str
    path: tuple[str, ...]
    confidence: str


def trace_impacts(
    changes: list[Change],
    dependencies: list[dict],
    field_tables: dict[str, str],
    *,
    depth: int,
    table_edges: dict[str, set[str]] | None = None,
    producers: dict[str, set[str]] | None = None,
    direct_metrics: dict[str, set[str]] | None = None,
) -> list[Impact]:
    """Walk saved mappings and task outputs, emitting low confidence at the frontier."""
    direct: dict[str, set[str]] = defaultdict(set)
    metrics: dict[str, set[str]] = defaultdict(set)
    table_concepts: dict[str, set[str]] = defaultdict(set)
    table_edges = table_edges or {}
    producers = producers or {}
    direct_metrics = direct_metrics or {}

    for row in dependencies:
        concept = row["concept_ref"]
        if concept is None:
            continue
        metrics[concept].update(row["metric_refs"])
        if output := row.get("output_ref"):
            table_concepts[output].add(concept)
        for ref in row["target_refs"]:
            direct[ref].add(concept)
            table = field_tables.get(ref, ref)
            table_concepts[table].add(concept)

    results: set[Impact] = set()
    for change in changes:
        if change.kind in _BREAKING:
            # A table removal also impacts consumers mapped solely to its columns.
            bindings = (
                table_concepts[change.ref]
                if change.kind == "table_deleted"
                else direct[change.ref]
            )
            for ref in sorted(set(bindings) | direct_metrics.get(change.ref, set())):
                results.add(
                    Impact(ref, change.kind, change.ref, (change.ref, ref), "high")
                )
                for metric in metrics[ref]:
                    results.add(
                        Impact(
                            metric,
                            change.kind,
                            change.ref,
                            (change.ref, ref, metric),
                            "high" if depth >= 2 else "low",
                        )
                    )
            if bindings or direct_metrics.get(change.ref):
                results.add(
                    Impact(change.ref, change.kind, change.ref, (change.ref,), "high")
                )
        if change.kind not in _TASK_CHANGES:
            continue
        task_confidence = "low" if change.reason else "high"
        outputs = set(change.outputs) | producers.get(change.ref, set())
        frontier: deque[tuple[str, ...]] = deque(
            (change.ref, table) for table in sorted(outputs)
        )
        visited = {change.ref}
        while frontier:
            path = frontier.popleft()
            ref = path[-1]
            if ref in visited:
                continue
            visited.add(ref)
            hops = len(path) - 1
            confidence = "low" if hops > depth else task_confidence
            results.add(Impact(ref, change.kind, change.ref, path, confidence))
            if hops > depth:
                continue
            linked = table_concepts[ref] | direct_metrics.get(ref, set())
            for concept in table_concepts[ref]:
                linked.update(metrics[concept])
            for entity in sorted(linked):
                results.add(
                    Impact(
                        entity,
                        change.kind,
                        change.ref,
                        (*path, entity),
                        task_confidence if hops < depth else "low",
                    )
                )
            frontier.extend(
                (*path, table)
                for table in sorted(table_edges.get(ref, set()))
                if table not in visited
            )
    # A path beyond the configured depth is not low confidence when the same
    # entity is also confirmed by a shorter path for the same cause.
    confirmed = {
        (item.entity_ref, item.reason_type, item.broken_ref)
        for item in results
        if item.confidence == "high"
    }
    return sorted(
        (
            item
            for item in results
            if item.confidence == "high"
            or (item.entity_ref, item.reason_type, item.broken_ref) not in confirmed
        ),
        key=lambda item: (item.broken_ref, item.path, item.reason_type),
    )


_TASK_PRODUCERS = """
MATCH (task:SDATask {generation: $generation})-[:PRODUCES]->(output:SDATable {generation: $generation})
WHERE task.ref IN $refs
RETURN DISTINCT task.ref AS source, output.ref AS target
"""

_TABLE_LINEAGE = """
MATCH (up:SDATable {generation: $generation})-[:DEPENDS_ON]->(down:SDATable {generation: $generation})
WHERE up.ref IN $refs
RETURN DISTINCT up.ref AS source, down.ref AS target
"""

_TABLE_BINDINGS = """
MATCH (table:SDATable {generation: $generation})
WHERE table.ref IN $refs
CALL (table) {
    RETURN table AS target
    UNION
    MATCH (table)-[:HAS_FIELD]->(field:SDAField {generation: $generation})
    RETURN field AS target
}
MATCH (concept:SDAConcept {generation: $generation})-[:MAPS_TO]->(target)
OPTIONAL MATCH (concept)-[:HAS_METRIC]->(metric:SDAMetricDefinition {generation: $generation})
RETURN concept.ref AS concept_ref, [table.ref] AS target_refs,
       collect(DISTINCT metric.ref) AS metric_refs
"""

_METRIC_DEPENDENCIES = """
MATCH (metric:SDAMetricDefinition {generation: $generation})
      -[:DEPENDS_ON|MAPS_TO]->(target:SDAEntity {generation: $generation})
WHERE target.ref IN $refs AND (target:SDAField OR target:SDATable)
RETURN DISTINCT target.ref AS source, metric.ref AS target
"""


def _pinned_lineage(project, generation, changes, depth):
    """Supplement captured bindings with bounded lineage in the same old generation."""
    dependencies: list[dict] = []
    producers: dict[str, set[str]] = defaultdict(set)
    table_edges: dict[str, set[str]] = defaultdict(set)
    direct_metrics: dict[str, set[str]] = defaultdict(set)
    tasks = [change for change in changes if change.kind in _TASK_CHANGES]
    breaking = [change.ref for change in changes if change.kind in _BREAKING]
    if not tasks and not breaking:
        return dependencies, producers, table_edges, direct_metrics, None
    try:
        graph = knowledge.read_graph(
            project_context.with_generation(project.values, generation)
        )

        def query(cypher, refs):
            return knowledge.execute(
                graph, cypher, {"generation": generation, "refs": sorted(refs)}
            )

        if breaking:
            for row in query(_METRIC_DEPENDENCIES, set(breaking)):
                direct_metrics[row["source"]].add(row["target"])
        if tasks:
            for row in query(_TASK_PRODUCERS, {change.ref for change in tasks}):
                producers[row["source"]].add(row["target"])
            original = {
                ref
                for change in tasks
                for ref in (*change.outputs, *producers[change.ref])
            }
            seen: set[str] = set()
            frontier = original
            for _ in range(depth):
                if not frontier:
                    break
                seen.update(frontier)
                for row in query(_TABLE_LINEAGE, frontier):
                    table_edges[row["source"]].add(row["target"])
                frontier = {
                    target for ref in frontier for target in table_edges[ref]
                } - seen
            if seen:
                dependencies = [dict(row) for row in query(_TABLE_BINDINGS, seen)]
    except Exception:
        LOGGER.exception(
            "Pinned graph lineage is unavailable for project %s", project.project_id
        )
        return [], {}, {}, {}, "pinned_lineage_unavailable"
    return dependencies, producers, table_edges, direct_metrics, None


def _dependency_refs(rows: list[dict] | None) -> set[str]:
    return {
        ref
        for row in rows or []
        for ref in (
            row["concept_ref"],
            *row["target_refs"],
            *row["metric_refs"],
            row.get("task_ref"),
            row.get("output_ref"),
            *(item["metric_ref"] for item in row.get("metric_dependencies", ())),
        )
        if ref is not None
    }


def _open_runs(db: Session, project_id: str):
    return db.scalars(
        select(ChangeImpactRun)
        .where(
            ChangeImpactRun.project_id == project_id,
            ChangeImpactRun.status != "completed",
        )
        .order_by(ChangeImpactRun.id)
    )


def _run_context(db: Session, run_id: int):
    run = db.get(ChangeImpactRun, run_id)
    if run is None or run.status == "completed":
        return None
    project = db.get(Project, run.project_id)
    if project is None or project.status != project_context.ACTIVE_STATUS:
        return None
    instance = db.get(ProjectPullInstance, (run.project_id, run.instance_id))
    if instance is None or run.created_at < instance.created_at:
        return None
    earlier = (
        select(ChangeImpactRun)
        .filter_by(project_id=run.project_id, instance_id=run.instance_id)
        .where(
            ChangeImpactRun.id < run.id,
            ChangeImpactRun.created_at >= instance.created_at,
        )
    )
    if (
        db.scalar(
            earlier.with_only_columns(ChangeImpactRun.id)
            .where(ChangeImpactRun.status != "completed")
            .limit(1)
        )
        is not None
    ):
        return None
    previous = db.scalar(
        earlier.where(
            ChangeImpactRun.status == "completed",
            ChangeImpactRun.analysis_result["snapshot_unavailable"]
            .as_boolean()
            .is_not(True),
        )
        .order_by(ChangeImpactRun.id.desc())
        .limit(1)
    )
    base = run.base_commit
    if previous is not None:
        base = previous.head_commit
    directory = db.scalar(
        select(PullRecord.source_directory)
        .filter_by(
            project_id=run.project_id,
            instance_id=run.instance_id,
            commit=run.head_commit,
        )
        .where(PullRecord.started_at >= instance.created_at)
        .order_by(PullRecord.id)
        .limit(1)
    )
    return run, base, directory


def _tier3_candidates(result: dict) -> list[dict]:
    """Return entities whose suspected rename has a concrete replacement candidate."""
    candidates = {
        change["ref"]: tuple(change.get("candidates") or ())
        for change in result.get("changes") or ()
        if change.get("kind") in _BREAKING and change.get("candidates")
    }
    found: dict[tuple[str, str], dict] = {}
    for impact in result.get("impacts") or ():
        broken_ref = impact.get("broken_ref")
        options = candidates.get(broken_ref)
        if (
            impact.get("reason_type") not in _BREAKING
            or not options
            or impact.get("entity_ref") == broken_ref
        ):
            continue
        key = (impact["entity_ref"], broken_ref)
        found.setdefault(
            key,
            {
                "entity_ref": impact["entity_ref"],
                "broken_ref": broken_ref,
                "candidates": list(options),
                "confidence": impact.get("confidence"),
            },
        )
    return [found[key] for key in sorted(found)]


def _dtb_metric_repairs(root, commit, old, new, impacted_refs) -> list[dict]:
    changed = {
        ref
        for ref, digest in old.metric_hashes.items()
        if new.metric_hashes.get(ref) != digest
    }
    affected = changed | (old.metric_hashes.keys() & impacted_refs)
    if not affected or not git(root, "ls-tree", commit, "--", OVERRIDE_RELATIVE_PATH):
        return []
    raw = git(root, "show", f"{commit}:{OVERRIDE_RELATIVE_PATH}")
    doc = normalize_override_document(yaml.safe_load(raw))
    repaired = []
    for key, entry in doc["metrics"].items():
        ref = f"metric:{key}"
        baseline = entry.get("dtb_baseline_hash")
        if ref not in affected:
            continue
        if (
            ref not in impacted_refs
            and baseline is not None
            and baseline == new.metric_hashes.get(ref)
        ):
            continue
        if ref not in changed and not baseline:
            continue
        entry = strip_review_metadata(entry)
        repaired.append(
            {
                "entity_ref": bounded_ref(ref),
                "broken_ref": bounded_ref(ref),
                "confidence": "high",
                "reason_type": _DTB_BASELINE_CHANGED,
                "structured_patch": {"metrics": {key: entry}},
                "dtb_baseline_hash": new.metric_hashes.get(ref),
            }
        )
    return repaired


def _analyze(run: ChangeImpactRun, base: str, directory: str | None) -> dict:
    project = project_context.current_project(run.project_id)
    depth = project_context.impact_lineage_max_depth(project.values)
    dependencies = run.pre_change_dependencies
    warnings: list[str] = []
    changes: list[Change] = []
    impacts: list[Impact] = []
    dtb_repairs: list[dict] = []
    generation = run.pre_change_snapshot_ref or ""
    unavailable = dependencies is None or not generation
    if not unavailable:
        unavailable = not project_context.generation_is_readable(
            run.project_id, generation
        )
    try:
        root = Path(directory) if directory else project.source_directory
        old = read_snapshot(root, base, run.instance_id)
        new = read_snapshot(root, run.head_commit, run.instance_id)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        unavailable = True
        warnings.append(f"artifact_unavailable:{type(exc).__name__}")
    else:
        changes = diff_snapshots(old, new)
        if not unavailable:
            extra, producers, edges, direct, warning = _pinned_lineage(
                project, generation, changes, depth
            )
            if warning:
                warnings.append(warning)
            # Pruning can claim the old generation while the graph is being read.
            unavailable = bool(warning) or not project_context.generation_is_readable(
                run.project_id, generation
            )
            if not unavailable:
                field_tables = old.field_tables() | new.field_tables()
                for row in dependencies or []:
                    task = row.get("task_ref")
                    output = row.get("output_ref")
                    if task and output:
                        producers[task].add(output)
                    for target in row["target_refs"]:
                        for dependency in row.get("metric_dependencies", ()):
                            metric = dependency["metric_ref"]
                            direct[target].add(metric)
                            if table := output or field_tables.get(target):
                                direct[table].add(metric)
                impacts = trace_impacts(
                    changes,
                    [*(dependencies or []), *extra],
                    field_tables,
                    depth=depth,
                    table_edges=edges,
                    producers=producers,
                    direct_metrics=direct,
                )
        try:
            dtb_repairs = _dtb_metric_repairs(
                root,
                run.head_commit,
                old,
                new,
                {impact.entity_ref for impact in impacts},
            )
        except (OSError, ValueError, yaml.YAMLError) as exc:
            warnings.append(f"override_snapshot_unavailable:{type(exc).__name__}")
        if unavailable:
            changes = [
                change for change in changes if not change.kind.endswith("_deleted")
            ]
    if unavailable:
        warnings.append(_UNKNOWN)
        impacts = [
            Impact(ref, _UNKNOWN, ref, (ref,), "low")
            for ref in sorted(_dependency_refs(dependencies))
        ]
    impacts.extend(
        Impact(
            item["entity_ref"],
            _DTB_BASELINE_CHANGED,
            item["broken_ref"],
            (item["entity_ref"],),
            "high",
        )
        for item in dtb_repairs
    )
    result = {
        "effective_base_commit": base,
        "snapshot_unavailable": unavailable,
        "confidence": "low"
        if warnings
        or any(impact.confidence == "low" for impact in impacts)
        or any(change.reason for change in changes)
        else "high",
        "warnings": warnings,
        "changes": [asdict(change) for change in changes],
        "impacts": [asdict(impact) for impact in impacts],
    }
    tier_counts = classify_changes(changes)
    tier3 = [*_tier3_candidates(result), *dtb_repairs]
    tier_counts["tier3"] = len(tier3)
    result["tier_counts"] = tier_counts
    result["tier3"] = {"status": "not_applicable", "attempts": 0}
    if tier3:
        result["tier3_candidates"] = tier3
        result["tier3"] = {"status": "pending", "attempts": 0}
    return result


def _reconcile_health(
    db: Session,
    project_id: str,
    entity_ref: str,
    *,
    pending_run_id: int | None = None,
    clear_repair: bool = False,
) -> EntityHealthStatus:
    """Rebuild one denormalized health row from its persisted reason rows."""
    row = db.get(EntityHealthStatus, (project_id, entity_ref))
    if row is None:
        row = EntityHealthStatus(project_id=project_id, entity_ref=entity_ref)
        db.add(row)
    reasons = db.scalars(
        select(EntityHealthStaleReason)
        .filter_by(project_id=project_id, entity_ref=entity_ref)
        .order_by(
            EntityHealthStaleReason.impact_run_id.desc(),
            EntityHealthStaleReason.reason_type,
            EntityHealthStaleReason.broken_ref,
        )
    ).all()
    if clear_repair:
        row.repair_proposal_id = None
    if pending_run_id is not None:
        row.status = "pending_analysis"
        row.impact_run_id = pending_run_id
        return row
    if not reasons:
        row.status = "active"
        row.severity = None
        row.stale_reason = None
        row.impact_run_id = None
        row.repair_proposal_id = None
        return row
    # Breaking reasons outrank semantic drift; within that band the newest run wins.
    cause = max(
        reasons,
        key=lambda item: (
            item.reason_type in _BREAKING,
            item.impact_run_id,
            item.reason_type,
            item.broken_ref,
        ),
    )
    row.status = "stale"
    row.severity = "breaking" if cause.reason_type in _BREAKING else "semantic_drift"
    row.stale_reason = cause.reason_type
    row.impact_run_id = cause.impact_run_id
    return row


def _pending_for_run(db: Session, run: ChangeImpactRun) -> dict[str, int]:
    pending: dict[str, int] = {}
    for other in _open_runs(db, run.project_id):
        if other.id != run.id:
            pending.update(
                dict.fromkeys(_dependency_refs(other.pre_change_dependencies), other.id)
            )
    for row in db.scalars(
        select(EntityHealthStatus).filter_by(project_id=run.project_id)
    ):
        if (
            row.status == "pending_analysis"
            and row.impact_run_id is not None
            and row.impact_run_id > run.id
        ):
            # A newer recorder owns this barrier even when its saved dependencies are missing.
            pending[row.entity_ref] = max(
                row.impact_run_id, pending.get(row.entity_ref, 0)
            )
    return pending


def _clear_restored_reasons(
    db: Session, run: ChangeImpactRun, changes: list[dict]
) -> set[str]:
    restored = {
        change["ref"]: _RESTORABLE_DELETIONS[change["kind"]]
        for change in changes
        if change["kind"] in _RESTORABLE_DELETIONS
    }
    affected: set[str] = set()
    if not restored:
        return affected
    instance = db.get(ProjectPullInstance, (run.project_id, run.instance_id))
    if instance is None:
        return affected
    history = (
        select(ChangeImpactRun)
        .filter_by(
            project_id=run.project_id, instance_id=run.instance_id, status="completed"
        )
        .where(
            ChangeImpactRun.id < run.id,
            ChangeImpactRun.created_at >= instance.created_at,
        )
    )
    reasons = (
        history.with_only_columns(
            EntityHealthStaleReason.broken_ref, func.min(ChangeImpactRun.id)
        )
        .join(
            EntityHealthStaleReason,
            (EntityHealthStaleReason.project_id == ChangeImpactRun.project_id)
            & (EntityHealthStaleReason.impact_run_id == ChangeImpactRun.id),
        )
        .where(EntityHealthStaleReason.reason_type.in_(_RENAME_REPAIR_REASONS))
        .group_by(EntityHealthStaleReason.broken_ref)
    )
    candidates: dict[str, int] = {}
    for batch in batched(restored, 500):
        candidates.update(
            db.execute(
                reasons.where(EntityHealthStaleReason.broken_ref.in_(batch))
            ).all()
        )
    if not candidates:
        return affected
    restored = {ref: restored[ref] for ref in candidates}
    prior_runs = db.scalars(
        history.where(ChangeImpactRun.id >= min(candidates.values())).order_by(
            ChangeImpactRun.id.desc()
        )
    )
    # The latest known add/delete event identifies the deletion being reversed.
    for prior in prior_runs:
        result = prior.analysis_result or {}
        if result.get("snapshot_unavailable"):
            continue
        for change in result.get("changes", ()):
            ref, kind = change["ref"], change["kind"]
            if ref not in restored:
                continue
            if kind in _RESTORABLE_DELETIONS:
                restored.pop(ref)
                continue
            if kind != restored[ref]:
                continue
            restored.pop(ref)
            types = [kind]
            if change.get("candidates"):
                types.append("suspected_rename")
            for reason in db.scalars(
                select(EntityHealthStaleReason)
                .filter_by(
                    project_id=run.project_id, impact_run_id=prior.id, broken_ref=ref
                )
                .where(EntityHealthStaleReason.reason_type.in_(types))
            ).all():
                affected.add(reason.entity_ref)
                db.delete(reason)
        if not restored:
            break
    db.flush()
    return affected


def _apply_health(db: Session, run: ChangeImpactRun, result: dict) -> None:
    pending = _pending_for_run(db, run)
    health = {
        row.entity_ref: row
        for row in db.scalars(
            select(EntityHealthStatus).filter_by(project_id=run.project_id)
        )
    }
    refs = _dependency_refs(run.pre_change_dependencies)
    refs.update(ref for ref, row in health.items() if row.impact_run_id == run.id)
    rename_candidates = {
        change["ref"] for change in result["changes"] if change["candidates"]
    }
    if result["snapshot_unavailable"]:
        recorded = {impact["entity_ref"] for impact in result["impacts"]}
        result["impacts"].extend(
            asdict(Impact(ref, _UNKNOWN, ref, (ref,), "low"))
            for ref in sorted(refs - recorded)
        )
    new_reasons: set[tuple[str, str, str]] = set()
    confirmed = {
        (impact["entity_ref"], impact["reason_type"], impact["broken_ref"])
        for impact in result["impacts"]
        if impact["confidence"] == "high"
    }
    for impact in result["impacts"]:
        ref = impact["entity_ref"]
        broken_ref = impact["broken_ref"]
        reason = impact["reason_type"]
        if impact["confidence"] == "low" and reason not in {
            _UNKNOWN,
            "task_sql_unconfirmed",
        }:
            if (ref, reason, broken_ref) in confirmed:
                continue
            reason = "schema_drift"
        new_reasons.add((ref, reason, broken_ref))
        if broken_ref in rename_candidates and impact["reason_type"] in _BREAKING:
            new_reasons.add((ref, "suspected_rename", broken_ref))
        refs.add(ref)

    if not result["snapshot_unavailable"]:
        refs.update(_clear_restored_reasons(db, run, result["changes"]))

    if new_reasons:
        db.flush()
        db.execute(
            insert(EntityHealthStaleReason).on_conflict_do_nothing(),
            [
                {
                    "project_id": run.project_id,
                    "entity_ref": ref,
                    "impact_run_id": run.id,
                    "reason_type": kind,
                    "broken_ref": broken,
                }
                for ref, kind, broken in sorted(new_reasons)
            ],
        )
        db.flush()

    for ref in sorted(refs):
        _reconcile_health(db, run.project_id, ref, pending_run_id=pending.get(ref))


def _health_view(db: Session, project_id: str, entity_ref: str) -> dict:
    row = db.get(EntityHealthStatus, (project_id, entity_ref))
    remaining = db.scalars(
        select(EntityHealthStaleReason).filter_by(
            project_id=project_id, entity_ref=entity_ref
        )
    ).all()
    if row is None:
        return {
            "entity_ref": entity_ref,
            "status": "active",
            "severity": None,
            "stale_reason": None,
            "remaining_reasons": 0,
        }
    return {
        "entity_ref": entity_ref,
        "status": row.status,
        "severity": row.severity,
        "stale_reason": row.stale_reason,
        "remaining_reasons": len(remaining),
    }


def acknowledge_stale_reason(
    project_id: str,
    entity_ref: str,
    impact_run_id: int,
    reason_type: str,
) -> dict:
    """Remove one semantic-drift reason for a specific completed impact run."""
    from fastapi import HTTPException

    if reason_type not in _ACKNOWLEDGEABLE:
        raise HTTPException(
            422, "Only task_logic_changed and schema_drift can be acknowledged"
        )
    with sessions().begin() as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        run = db.get(ChangeImpactRun, impact_run_id)
        if run is None or run.project_id != project_id:
            raise HTTPException(404, "Impact run not found in project")
        if run.status != "completed":
            raise HTTPException(409, "Impact run has not completed")
        row = db.get(EntityHealthStatus, (project_id, entity_ref))
        if row is None:
            raise HTTPException(404, "Entity health not found in project")
        reasons = db.scalars(
            select(EntityHealthStaleReason).filter_by(
                project_id=project_id,
                entity_ref=entity_ref,
                impact_run_id=impact_run_id,
                reason_type=reason_type,
            )
        ).all()
        for reason in reasons:
            db.delete(reason)
        db.flush()
        pending_run_id = None
        if row.status == "pending_analysis":
            pending_run_id = row.impact_run_id
        _reconcile_health(db, project_id, entity_ref, pending_run_id=pending_run_id)
        db.flush()
        return {
            "acknowledged": len(reasons),
            **_health_view(db, project_id, entity_ref),
        }


def _repair_entries(
    db: Session, project_id: str, entity_ref: str, run_ids: set[int]
) -> list[dict]:
    """Return Tier 3 proposals that can explain this entity's persisted reasons."""
    if not run_ids:
        return []
    entries: list[dict] = []
    seen: set[str] = set()
    runs = db.scalars(
        select(ChangeImpactRun)
        .filter(
            ChangeImpactRun.project_id == project_id,
            ChangeImpactRun.id.in_(run_ids),
            ChangeImpactRun.status == "completed",
        )
        .order_by(ChangeImpactRun.id.desc())
    )
    for run in runs:
        for entry in (run.analysis_result or {}).get("tier3", {}).get("proposals", ()):
            if entry.get("entity_ref") != entity_ref:
                continue
            broken_ref = entry.get("broken_ref") or ""
            deletion_type = broken_ref.partition(":")[0] + "_deleted"
            if entry.get("reason_type") == _DTB_BASELINE_CHANGED:
                reason_types = (_DTB_BASELINE_CHANGED,)
            elif deletion_type in _RESTORABLE_DELETIONS.values():
                reason_types = (deletion_type, "suspected_rename")
            else:
                continue
            if str(entry.get("impact_run_id", run.id)) != str(run.id):
                continue
            proposal_id = str(entry.get("proposal_id") or "")
            if not proposal_id or proposal_id in seen:
                continue
            seen.add(proposal_id)
            entries.append(
                {
                    "proposal_id": proposal_id,
                    "impact_run_id": run.id,
                    "broken_ref": broken_ref,
                    "reason_types": reason_types,
                }
            )
    return entries


def _repair_build_succeeded(
    db: Session, project_id: str, proposal_id: str, *, metric_ref: str | None = None
) -> bool:
    build = db.scalar(
        select(Build)
        .filter_by(
            project_id=project_id,
            correction_proposal_id=proposal_id,
            status="succeeded",
        )
        .order_by(Build.id.desc())
        .limit(1)
    )
    if build is None:
        return False
    if metric_ref is None:
        return True
    stale_overrides = json.loads(build.stale_overrides or "[]")
    return not any(
        item["kind"] == "metric" and bounded_ref(f"metric:{item['key']}") == metric_ref
        for item in stale_overrides
    )


def recover_repaired_entities() -> int:
    """Restore entities whose repair proposal was approved and built successfully."""
    recovered = 0
    with sessions().begin() as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        rows = db.scalars(
            select(EntityHealthStatus).where(
                EntityHealthStatus.repair_proposal_id.is_not(None)
            )
        ).all()
        for row in rows:
            reasons = db.scalars(
                select(EntityHealthStaleReason).filter_by(
                    project_id=row.project_id, entity_ref=row.entity_ref
                )
            ).all()
            entries = _repair_entries(
                db,
                row.project_id,
                row.entity_ref,
                {reason.impact_run_id for reason in reasons},
            )
            if not entries:
                if reasons:
                    LOGGER.warning(
                        "Cannot map repair proposal %s to entity %s in project %s",
                        row.repair_proposal_id,
                        row.entity_ref,
                        row.project_id,
                    )
                row.repair_proposal_id = None
                continue
            cleared = False
            for entry in entries:
                dtb_repair = _DTB_BASELINE_CHANGED in entry["reason_types"]
                if not _repair_build_succeeded(
                    db,
                    row.project_id,
                    entry["proposal_id"],
                    metric_ref=row.entity_ref if dtb_repair else None,
                ):
                    continue
                statement = delete(EntityHealthStaleReason).where(
                    EntityHealthStaleReason.project_id == row.project_id,
                    EntityHealthStaleReason.entity_ref == row.entity_ref,
                    (EntityHealthStaleReason.impact_run_id <= entry["impact_run_id"])
                    if dtb_repair
                    else (
                        EntityHealthStaleReason.impact_run_id == entry["impact_run_id"]
                    ),
                    EntityHealthStaleReason.broken_ref == entry["broken_ref"],
                    EntityHealthStaleReason.reason_type.in_(entry["reason_types"]),
                )
                result = db.execute(statement)
                cleared = cleared or bool(result.rowcount)
                db.flush()
            if cleared:
                _reconcile_health(
                    db,
                    row.project_id,
                    row.entity_ref,
                    pending_run_id=row.impact_run_id
                    if row.status == "pending_analysis"
                    else None,
                    clear_repair=True,
                )
                recovered += row.status == "active"
            remaining = db.scalars(
                select(EntityHealthStaleReason).filter_by(
                    project_id=row.project_id, entity_ref=row.entity_ref
                )
            ).all()
            pending = None
            for entry in entries:
                if not any(
                    reason.impact_run_id == entry["impact_run_id"]
                    and reason.broken_ref == entry["broken_ref"]
                    and reason.reason_type in entry["reason_types"]
                    for reason in remaining
                ):
                    continue
                proposal = db.get(CorrectionProposal, entry["proposal_id"])
                if proposal is not None and proposal.status in {"rejected", "reverted"}:
                    continue
                pending = entry["proposal_id"]
                break
            row.repair_proposal_id = pending
    if recovered:
        LOGGER.info("Restored %d entities after repair builds", recovered)
    return recovered


def _repair_actor(db: Session, project_id: str):
    from .auth import Requester

    user = (
        db.query(User)
        .filter(User.status == "active", User.role == "admin")
        .order_by(User.created_at, User.id)
        .first()
    )
    if user is None:
        user = (
            db.query(User)
            .filter(User.status == "active")
            .order_by(User.created_at, User.id)
            .first()
        )
    if user is None:
        return None
    return Requester(id=user.id, role=user.role, token="", project_id=project_id)


def _tier3_prompt(candidate: dict, run_id: int) -> str:
    return (
        f"变更影响分析运行 {run_id} 发现疑似重命名。实体 {candidate['entity_ref']} "
        f"依赖的 {candidate['broken_ref']} 已消失，候选替代为 "
        f"{', '.join(candidate['candidates'])}。请生成最小修复提案，把该实体的映射"
        "调整为候选对象；不要删除既有知识，也不要扩大到无关实体。"
    )


def _dtb_reproposal(corrections, actor, project_id, run_id, candidate) -> dict:
    from .mcp_context import bind_mcp_context

    with (
        bind_mcp_context(actor, project_id=project_id),
        corrections.trusted_evolution_source(),
    ):
        return corrections.propose_in_project(
            project_id,
            target=candidate["entity_ref"],
            patch="",
            reason="DTB 指标计算基线已变更，请复核现有计算覆盖",
            source="evolution",
            target_kind="override",
            structured_patch=candidate["structured_patch"],
            extra_gate_report={
                "provenance": {
                    "dtb_baseline_repair": True,
                    "dtb_baseline_hash": candidate["dtb_baseline_hash"],
                    "impact_run_id": run_id,
                },
            },
            evidence={
                "impact_run_id": run_id,
                "dtb_baseline_hash": candidate["dtb_baseline_hash"],
                "trace_ids": [str(run_id)],
                "trace_source_plugin": "change_impact",
            },
        )


def _tier3_adjudications(candidates, proposals, build_id, failure_reason):
    decisions = []
    for item in candidates:
        ref = item["entity_ref"]
        related = [
            f"proposal:{proposal['proposal_id']}"
            for proposal in proposals
            if proposal["entity_ref"] == ref
            and proposal["broken_ref"] == item["broken_ref"]
        ]
        candidate_refs = sorted(
            set(item.get("candidates") or [item["broken_ref"]]) | set(related)
        )
        reasons = {
            candidate: (
                "Repair proposed; awaiting publication"
                if candidate in related
                else failure_reason
            )
            for candidate in candidate_refs
        }
        decisions.append(
            Adjudication(
                fact_ref=bounded_ref(ref),
                attribute="expression"
                if item.get("reason_type") == _DTB_BASELINE_CHANGED
                else "dependencies",
                candidates=[
                    Candidate(id=candidate, value=candidate)
                    for candidate in candidate_refs
                ],
                winners=[],
                rejected_reasons=reasons,
                build_id=build_id,
                stage="tier3",
            ).model_dump(mode="json")
        )
    return decisions


def _process_tier3_run(run_id: int) -> None:
    with sessions().begin() as db:
        run = db.get(ChangeImpactRun, run_id)
        if run is None or run.status != "completed":
            return
        project = db.get(Project, run.project_id)
        if project is None or project.status != project_context.ACTIVE_STATUS:
            return
        result = dict(run.analysis_result or {})
        tier3 = dict(result.get("tier3") or {})
        status = tier3.get("status")
        started_at = tier3.get("started_at")
        if status == "running" and isinstance(started_at, str):
            try:
                started = datetime.fromisoformat(started_at)
            except ValueError:
                started = None
            if started is not None and datetime.now(UTC) - started < timedelta(
                seconds=_TIER3_RUNNING_STALE_SECONDS
            ):
                return
        elif status not in {None, "pending", "running"}:
            return
        candidates = [item for item in result.get("tier3_candidates") or () if item]
        if not candidates:
            return
        build = current_build(db, run.project_id)
        build_id = tier3.get("build_id", build.id if build is not None else None)
        actor = _repair_actor(db, run.project_id)
        if actor is None:
            tier3.update(
                status="failed",
                attempts=int(tier3.get("attempts") or 0) + 1,
                errors=["no active user"],
            )
            result["tier3"] = tier3
            result["adjudications"] = _tier3_adjudications(
                candidates, (), build_id, "No active user can propose a repair"
            )
            run.analysis_result = result
            return
        project_id = run.project_id
        tier3.update(
            status="running",
            build_id=build_id,
            started_at=datetime.now(UTC).isoformat(),
            attempts=int(tier3.get("attempts") or 0) + 1,
        )
        result["tier3"] = tier3
        result["adjudications"] = _tier3_adjudications(
            candidates,
            tier3.get("proposals", ()),
            build_id,
            "Repair evaluation is running",
        )
        run.analysis_result = result

    from . import corrections, knowledge_synthesizer
    from .knowledge_synthesizer import LLMUnavailableError
    from .mcp_context import bind_mcp_context

    proposals: list[dict] = []
    errors: list[str] = []
    for candidate in candidates:
        created_proposals = []
        if candidate.get("reason_type") == _DTB_BASELINE_CHANGED:
            try:
                created_proposals.append(
                    _dtb_reproposal(corrections, actor, project_id, run_id, candidate)
                )
            except (ValueError, OSError) as exc:
                errors.append(f"proposal_error: {type(exc).__name__}")
        else:
            try:
                synthesized = knowledge_synthesizer.synthesize_proposals(
                    project_id=project_id,
                    source_type="evolution",
                    description=_tier3_prompt(candidate, run_id),
                    raw_evidence={
                        "impact_run_id": run_id,
                        "entity_ref": candidate["entity_ref"],
                        "broken_ref": candidate["broken_ref"],
                        "candidates": candidate["candidates"],
                        "source": "change_impact",
                    },
                    target=candidate["entity_ref"],
                    allow_multi=False,
                    skip_duplicates=True,
                )
            except LLMUnavailableError as exc:
                errors.append(f"llm_unavailable: {exc.message}")
                continue
            except Exception as exc:  # keep deterministic stale state
                LOGGER.exception("Tier 3 synthesis failed for impact run %s", run_id)
                errors.append(f"synthesis_error: {type(exc).__name__}")
                continue
            for proposal in synthesized:
                if proposal.is_duplicate or not proposal.gate_report.get(
                    "passed", False
                ):
                    continue
                extra_gate = {
                    "checks": [
                        check
                        for check in (proposal.gate_report.get("checks") or ())
                        if isinstance(check, dict)
                        and check.get("name") == "anti_duplication"
                    ],
                    "provenance": {
                        "impact_run_id": run_id,
                        "broken_ref": candidate["broken_ref"],
                    },
                }
                try:
                    with (
                        bind_mcp_context(actor, project_id=project_id),
                        corrections.trusted_evolution_source(),
                    ):
                        created = corrections.propose_in_project(
                            project_id,
                            target=proposal.target,
                            patch=proposal.patch,
                            reason=proposal.reason,
                            source="evolution",
                            target_kind=proposal.target_kind,
                            structured_patch=proposal.structured_patch,
                            eval_candidate=(
                                {"reference_sql": proposal.reference_sql}
                                if proposal.reference_sql
                                else None
                            ),
                            extra_gate_report=extra_gate,
                            evidence={
                                "impact_run_id": run_id,
                                "entity_ref": candidate["entity_ref"],
                                "broken_ref": candidate["broken_ref"],
                                "candidates": candidate["candidates"],
                            },
                        )
                except Exception as exc:  # noqa: BLE001 - proposal failure must not clear stale
                    LOGGER.info(
                        "Tier 3 proposal rejected for impact run %s: %s", run_id, exc
                    )
                    errors.append(f"proposal_error: {type(exc).__name__}")
                    continue
                created_proposals.append(created)
        for created in created_proposals:
            proposal_id = str(created.get("id") or "")
            if not proposal_id:
                continue
            proposals.append(
                {
                    "proposal_id": proposal_id,
                    "impact_run_id": run_id,
                    "entity_ref": candidate["entity_ref"],
                    "broken_ref": candidate["broken_ref"],
                    **(
                        {"reason_type": _DTB_BASELINE_CHANGED}
                        if candidate.get("reason_type") == _DTB_BASELINE_CHANGED
                        else {}
                    ),
                }
            )
            with sessions().begin() as db:
                row = db.get(
                    EntityHealthStatus,
                    (project_id, candidate["entity_ref"]),
                )
                if row is not None:
                    row.repair_proposal_id = proposal_id
                run = db.get(ChangeImpactRun, run_id)
                if run is not None:
                    result = dict(run.analysis_result or {})
                    tier3_saved = dict(result.get("tier3") or {})
                    saved = list(tier3_saved.get("proposals") or ())
                    if not any(
                        entry.get("proposal_id") == proposal_id for entry in saved
                    ):
                        saved.append(proposals[-1])
                    tier3_saved["proposals"] = saved
                    result["tier3"] = tier3_saved
                    result["adjudications"] = _tier3_adjudications(
                        candidates, saved, build_id, "Repair evaluation is running"
                    )
                    run.analysis_result = result

    with sessions().begin() as db:
        run = db.get(ChangeImpactRun, run_id)
        if run is None:
            return
        result = dict(run.analysis_result or {})
        tier3 = dict(result.get("tier3") or {})
        saved_by_id = {
            entry.get("proposal_id"): entry
            for entry in tier3.get("proposals") or ()
            if entry.get("proposal_id")
        }
        for entry in proposals:
            saved_by_id[entry["proposal_id"]] = entry
        tier3.update(
            status="failed" if errors and not proposals else "completed",
            finished_at=datetime.now(UTC).isoformat(),
            proposals=list(saved_by_id.values()),
            errors=errors,
        )
        result["tier3"] = tier3
        result["adjudications"] = _tier3_adjudications(
            candidates, saved_by_id.values(), build_id, "No repair was published"
        )
        run.analysis_result = result


def process_tier3_proposals() -> int:
    """Process persisted Tier 3 queues on the background scheduler thread."""
    with sessions()() as db:
        tier3_status = ChangeImpactRun.analysis_result["tier3"]["status"].as_string()
        run_ids = db.scalars(
            select(ChangeImpactRun.id)
            .join(Project, Project.id == ChangeImpactRun.project_id)
            .where(
                Project.status == project_context.ACTIVE_STATUS,
                ChangeImpactRun.status == "completed",
                tier3_status.in_(("pending", "running")),
            )
            .order_by(ChangeImpactRun.id)
        ).all()
    processed = 0
    for run_id in run_ids:
        try:
            _process_tier3_run(run_id)
        except Exception:  # one run must not block the queue
            LOGGER.exception("Tier 3 processing failed for impact run %s", run_id)
        else:
            processed += 1
    return processed


def stale_query_warnings(project_id: str, tables: list[str], sql: str) -> list[str]:
    """Return warnings when a query touches an entity with stale/dirty health."""
    haystack = " ".join([*(tables or ()), sql or ""]).lower()
    if not haystack:
        return []
    try:
        with sessions()() as db:
            rows = db.scalars(
                select(EntityHealthStatus).filter(
                    EntityHealthStatus.project_id == project_id,
                    EntityHealthStatus.status.in_(("stale", "pending_analysis")),
                )
            ).all()
            if not rows:
                return []
            refs = {row.entity_ref for row in rows}
            reasons: dict[str, set[str]] = defaultdict(set)
            for batch in batched(sorted(refs), 500):
                for reason in db.scalars(
                    select(EntityHealthStaleReason)
                    .filter_by(project_id=project_id)
                    .where(EntityHealthStaleReason.entity_ref.in_(batch))
                ):
                    reasons[reason.entity_ref].add(reason.broken_ref)
    except Exception:  # warnings must never break a query
        LOGGER.exception("Could not read entity health for query warnings")
        return []

    matched = []
    for row in rows:
        candidates = {row.entity_ref, *reasons.get(row.entity_ref, ())}
        for ref in candidates:
            suffix = ref.split(":", 1)[-1].lower()
            parts = suffix.split(".")
            windows = {
                ".".join(parts[start:end])
                for start in range(len(parts))
                for end in range(start + 2, len(parts) + 1)
            }
            if any(window in haystack for window in windows):
                matched.append((row.entity_ref, row.status))
                break
            if parts and re.search(rf"\b{re.escape(parts[-1])}\b", haystack):
                matched.append((row.entity_ref, row.status))
                break
    if not matched:
        return []
    stale = sorted({ref for ref, _ in matched})
    pending = sorted({ref for ref, status in matched if status == "pending_analysis"})
    message = (
        "警告：以下知识实体因底层结构变更已标记为 stale："
        + "、".join(stale)
        + "。检索与回答仍可用，自动取数前需先确认变更影响。"
    )
    if pending:
        message += " 其中仍在分析中的实体：" + "、".join(pending) + "。"
    return [message]


def analyze_run(run_id: int) -> bool:
    """Analyze an eligible run, committing all effects together after a second check."""
    with sessions()() as db:
        context = _run_context(db, run_id)
        if context is None:
            return False
        run, base, directory = context
        db.expunge(run)
    try:
        result = _analyze(run, base, directory)
        with sessions().begin() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            context = _run_context(db, run_id)
            if context is None or (base, directory) != context[1:]:
                return False
            current = context[0]
            _prepare_retry(current)
            current.transition_to("diffing")
            current.transition_to("analyzing")
            current.transition_to("proposing")
            _apply_health(db, current, result)
            current.analysis_result = result
            current.transition_to("completed")
    except Exception as exc:
        LOGGER.exception("Change impact run %s failed", run_id)
        with sessions().begin() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            context = _run_context(db, run_id)
            if context is not None and context[0].status != "failed":
                context[0].transition_to("failed")
                context[0].analysis_result = {"error": type(exc).__name__}
        return False
    return True


def _prepare_retry(run: ChangeImpactRun) -> None:
    if run.status not in {"pending", "failed"}:
        run.transition_to("failed")
    if run.status == "failed":
        run.transition_to("pending")


def analyze_pending_runs() -> None:
    """Consume eligible runs in order, retrying failed work on the next tick."""
    with sessions()() as db:
        candidates = db.execute(
            select(
                ChangeImpactRun.id,
                ChangeImpactRun.project_id,
                ChangeImpactRun.instance_id,
            )
            .join(Project, Project.id == ChangeImpactRun.project_id)
            .join(
                ProjectPullInstance,
                (ProjectPullInstance.project_id == ChangeImpactRun.project_id)
                & (ProjectPullInstance.id == ChangeImpactRun.instance_id),
            )
            .where(
                Project.status == project_context.ACTIVE_STATUS,
                ChangeImpactRun.status != "completed",
                ChangeImpactRun.created_at >= ProjectPullInstance.created_at,
            )
            .order_by(ChangeImpactRun.id)
        ).all()
    blocked = set()
    for run_id, project_id, instance_id in candidates:
        key = (project_id, instance_id)
        if key not in blocked and not analyze_run(run_id):
            blocked.add(key)
    recover_repaired_entities()
    process_tier3_proposals()
