"""Compare committed pull artifacts and apply their impact to persisted runs."""

from __future__ import annotations

import logging
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from itertools import batched
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from . import knowledge, project_context
from .change_impact_diff import Change, diff_snapshots, read_snapshot
from .db import (
    ChangeImpactRun,
    EntityHealthStaleReason,
    EntityHealthStatus,
    Project,
    ProjectPullInstance,
    PullRecord,
    sessions,
)

LOGGER = logging.getLogger(__name__)
_BREAKING = frozenset(
    {"table_deleted", "field_deleted", "incompatible_change", "partition_changed"}
)
_TASK_CHANGES = frozenset(
    {"task_sql_unconfirmed", "task_logic_changed", "task_deleted"}
)
_UNKNOWN = "snapshot_unavailable"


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
        metrics[concept].update(row["metric_refs"])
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
    if not generation or not project_context.generation_is_readable(
        project.project_id, generation
    ):
        return (
            dependencies,
            producers,
            table_edges,
            direct_metrics,
            "pinned_lineage_unavailable",
        )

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
    except Exception:  # Neo4j is supplemental to the saved pre-change snapshot.
        LOGGER.exception(
            "Pinned graph lineage is unavailable for project %s", project.project_id
        )
        return [], {}, {}, {}, "pinned_lineage_unavailable"
    return dependencies, producers, table_edges, direct_metrics, None


def _dependency_refs(rows: list[dict] | None) -> set[str]:
    return {
        ref
        for row in rows or []
        for ref in (row["concept_ref"], *row["target_refs"], *row["metric_refs"])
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
        earlier.where(ChangeImpactRun.status == "completed")
        .order_by(ChangeImpactRun.id.desc())
        .limit(1)
    )
    base = run.base_commit
    if previous is not None and not (previous.analysis_result or {}).get(
        "snapshot_unavailable"
    ):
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


def _analyze(run: ChangeImpactRun, base: str, directory: str | None) -> dict:
    project = project_context.current_project(run.project_id)
    depth = project_context.impact_lineage_max_depth(project.values)
    dependencies = run.pre_change_dependencies
    warnings: list[str] = []
    changes: list[Change] = []
    impacts: list[Impact] = []
    unavailable = dependencies is None or not run.pre_change_snapshot_ref
    try:
        root = Path(directory) if directory else project.source_directory
        old = read_snapshot(root, base, run.instance_id)
        new = read_snapshot(root, run.head_commit, run.instance_id)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        unavailable = True
        warnings.append(f"artifact_unavailable:{type(exc).__name__}")
    else:
        changes = diff_snapshots(old, new)
        if unavailable:
            # Keep positive observations, withholding destructive claims without the saved snapshot.
            changes = [
                change for change in changes if not change.kind.endswith("_deleted")
            ]
        else:
            extra, producers, edges, direct, warning = _pinned_lineage(
                project, run.pre_change_snapshot_ref, changes, depth
            )
            if warning:
                warnings.append(warning)
            impacts = trace_impacts(
                changes,
                [*(dependencies or []), *extra],
                old.field_tables() | new.field_tables(),
                depth=depth,
                table_edges=edges,
                producers=producers,
                direct_metrics=direct,
            )
    if unavailable:
        warnings.append(_UNKNOWN)
        impacts = [
            Impact(ref, _UNKNOWN, ref, (ref,), "low")
            for ref in sorted(_dependency_refs(dependencies))
        ]
    return {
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


def _apply_health(db: Session, run: ChangeImpactRun, result: dict) -> None:
    pending: dict[str, int] = {}
    for other in _open_runs(db, run.project_id):
        if other.id != run.id:
            pending.update(
                dict.fromkeys(_dependency_refs(other.pre_change_dependencies), other.id)
            )
    health = {
        row.entity_ref: row
        for row in db.scalars(
            select(EntityHealthStatus).filter_by(project_id=run.project_id)
        )
    }
    refs = _dependency_refs(run.pre_change_dependencies)
    refs.update(ref for ref, row in health.items() if row.impact_run_id == run.id)
    changes = {change["ref"] for change in result["changes"] if change["candidates"]}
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
        if broken_ref in changes and impact["reason_type"] in _BREAKING:
            new_reasons.add((ref, "suspected_rename", broken_ref))
        refs.add(ref)

    causes: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for batch in batched(sorted(refs), 500):
        for reason in db.scalars(
            select(EntityHealthStaleReason)
            .filter_by(project_id=run.project_id)
            .where(EntityHealthStaleReason.entity_ref.in_(batch))
        ):
            causes[reason.entity_ref].append((reason.impact_run_id, reason.reason_type))
    for ref, kind, _ in new_reasons:
        causes[ref].append((run.id, kind))

    for ref in sorted(refs):
        row = health.get(ref)
        if row is None:
            row = EntityHealthStatus(project_id=run.project_id, entity_ref=ref)
            db.add(row)
        next_pending = pending.get(ref)
        if (
            row.status == "pending_analysis"
            and row.impact_run_id is not None
            and row.impact_run_id > run.id
        ):
            # A newer recorder owns this barrier even when its saved dependencies are missing.
            next_pending = max(row.impact_run_id, next_pending or 0)
        cause_run = None
        if causes[ref]:
            cause_run, kind = max(
                causes[ref], key=lambda item: (item[1] in _BREAKING, item[0], item[1])
            )
            if row.severity != "breaking" or kind in _BREAKING:
                row.severity = "breaking" if kind in _BREAKING else "semantic_drift"
                row.stale_reason = kind
        if next_pending is not None:
            row.status = "pending_analysis"
            row.impact_run_id = next_pending
        elif row.status == "stale" or row.stale_reason or row.severity or cause_run:
            row.status = "stale"
            row.impact_run_id = cause_run or row.impact_run_id
        else:
            row.status = "active"
            row.impact_run_id = None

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
