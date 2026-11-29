"""Project-scoped duplicate history and evidence comparison for proposal retries."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Query, Session
from sqlalchemy.sql import ColumnElement

from . import project_context
from .db import CorrectionProposal

COOLDOWN_DAYS_KEY = "proposal_suppression_cooldown_days"
DEFAULT_COOLDOWN_DAYS = 30
# discovery_runner._enrich_proposal_evidence persists only the first ten clusters.
_PERSISTED_CLUSTER_LIMIT = 10


def duplicate_pool(
    db: Session, project_id: str, active_statuses: tuple[str, ...]
) -> Query[CorrectionProposal]:
    """Select active proposals and negative decisions still inside the cooldown."""
    raw = project_context.read_project_setting_value(db, project_id, COOLDOWN_DAYS_KEY)
    try:
        days = int(raw) if raw is not None else DEFAULT_COOLDOWN_DAYS
    except ValueError:
        days = DEFAULT_COOLDOWN_DAYS

    if not 0 <= days <= 3650:
        days = DEFAULT_COOLDOWN_DAYS

    row = CorrectionProposal
    active: ColumnElement[bool] = row.status.in_(active_statuses)
    if days:
        cutoff = (datetime.now(UTC) - timedelta(days=days)).replace(tzinfo=None)
        active = or_(
            active,
            and_(
                row.status == "rejected",
                func.coalesce(row.reviewed_at, row.created_at) > cutoff,
            ),
            and_(
                row.status == "reverted",
                func.coalesce(row.reverted_at, row.reviewed_at, row.created_at)
                > cutoff,
            ),
        )
    return db.query(row).filter(row.project_id == project_id, active)


def trigger_evidence(gate_report: str | None) -> dict[str, Any]:
    """Read the unified correction evidence, including legacy discovery reports."""
    try:
        gate = json.loads(gate_report) if gate_report else {}
    except ValueError:
        return {}
    if not isinstance(gate, dict):
        return {}
    evidence = gate.get("evidence")
    if isinstance(evidence, dict) and isinstance(
        evidence.get("trigger_evidence"), dict
    ):
        return evidence["trigger_evidence"]
    legacy = gate.get("discovery_evidence")
    return legacy if isinstance(legacy, dict) else {}


def _strings(values: Any) -> set[str]:
    if not isinstance(values, (list, tuple)):
        return set()
    return {
        value.strip() for value in values if isinstance(value, str) and value.strip()
    }


def _clusters(evidence: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    clusters = evidence.get("sql_clusters")
    if not isinstance(clusters, (list, tuple)):
        return []
    return [cluster for cluster in clusters if isinstance(cluster, Mapping)]


def _tables(items: Sequence[Mapping[str, Any]]) -> set[str]:
    return {name.casefold() for item in items for name in _strings(item.get("tables"))}


def _count(value: Any) -> int:
    return value if type(value) is int and value > 0 else 0


def _has_new_evidence(previous: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    previous_clusters = _clusters(previous)
    current_clusters = _clusters(current)
    previous_tables = _tables([previous, *previous_clusters])
    raw_cluster_batch = "query_history_frequency" not in current
    if raw_cluster_batch and previous_tables:
        # The synthesizer sees the whole batch. Compare clusters that touch
        # tables in the previous decision, or whose template was cited directly.
        old_fingerprints = {
            item.get("fingerprint")
            for item in previous_clusters
            if isinstance(item.get("fingerprint"), str)
        }
        if isinstance(previous.get("fingerprint"), str):
            old_fingerprints.add(previous["fingerprint"])
        current_clusters = [
            cluster
            for cluster in current_clusters
            if _tables([cluster]) & previous_tables
            or (
                isinstance(cluster.get("fingerprint"), str)
                and cluster["fingerprint"] in old_fingerprints
            )
        ]

    frequency_clusters = current_clusters
    if raw_cluster_batch and len(previous_clusters) == _PERSISTED_CLUSTER_LIMIT:
        current_clusters = current_clusters[:_PERSISTED_CLUSTER_LIMIT]

    if _tables([current, *current_clusters]) - _tables([previous, *previous_clusters]):
        return True

    for key in ("trace_ids", "session_ids"):
        if _strings(current.get(key)) - _strings(previous.get(key)):
            return True

    old_fingerprints = {
        cluster.get("fingerprint")
        for cluster in previous_clusters
        if isinstance(cluster.get("fingerprint"), str)
    }
    if old_fingerprints and any(
        isinstance(cluster.get("fingerprint"), str)
        and cluster["fingerprint"]
        and cluster["fingerprint"] not in old_fingerprints
        for cluster in current_clusters
    ):
        return True

    previous_callers = _count(previous.get("distinct_callers"))
    if previous_callers and _count(current.get("distinct_callers")) > previous_callers:
        return True

    old_frequency = _count(previous.get("query_history_frequency"))
    new_frequency = _count(current.get("query_history_frequency"))
    if "query_history_frequency" not in current:
        new_frequency = sum(
            _count(cluster.get("execution_count")) for cluster in frequency_clusters
        )
    if "query_history_frequency" not in previous:
        old_frequency = sum(
            _count(cluster.get("execution_count")) for cluster in previous_clusters
        )
    # Require both a five-execution increase and a 50% relative increase.
    return new_frequency - old_frequency >= 5 and new_frequency * 2 >= old_frequency * 3


def blocks_retry(proposal: CorrectionProposal, current: Mapping[str, Any]) -> bool:
    """Decide whether a matching row from duplicate_pool still blocks a candidate."""
    if proposal.status not in {"rejected", "reverted"}:
        return True
    return not _has_new_evidence(trigger_evidence(proposal.gate_report), current)
