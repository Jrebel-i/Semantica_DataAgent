"""Project-scoped duplicate history and evidence comparison for proposal retries."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Query, Session
from sqlalchemy.sql import ColumnElement

from . import project_context
from .db import CorrectionProposal

# discovery_runner._enrich_proposal_evidence persists only the first ten clusters.
_PERSISTED_CLUSTER_LIMIT = 10


def write_revert_entry(
    db: Session,
    proposal_id: str,
    *,
    mode: str,
    reverted_at: datetime | None = None,
) -> dict[str, Any]:
    """Persist an explicit suppression marker on a successfully reverted proposal.

    The cooldown pool is still driven by the reverted row and ``reverted_at``;
    this marker only records why the proposal is suppressed.  It deliberately
    does not participate in retry eligibility decisions.
    """
    row = db.get(CorrectionProposal, proposal_id)
    if row is None:
        raise ValueError("Proposal not found")
    raw_gate = row.gate_report
    try:
        gate = json.loads(raw_gate) if raw_gate else {}
    except (TypeError, ValueError):
        gate = {"_unparsed_gate_report": raw_gate}
    if not isinstance(gate, dict):
        gate = {"_unparsed_gate_report": raw_gate}
    marker = {
        "proposal_id": row.id,
        "status": "reverted",
        "mode": mode,
        "reverted_at": (reverted_at or datetime.now(UTC)).isoformat(),
        "cooldown_source": "reverted_pool",
    }
    gate["proposal_suppression"] = marker
    row.gate_report = json.dumps(gate, ensure_ascii=False)
    return marker


def duplicate_pool(
    db: Session, project_id: str, active_statuses: tuple[str, ...]
) -> Query[CorrectionProposal]:
    """Select active proposals and negative decisions still inside the cooldown."""
    days = project_context.read_proposal_suppression_cooldown_days(db, project_id)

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


def _candidate_tables(patch: Mapping[str, Any]) -> set[str]:
    """Mirror the candidate table scope used when discovery persists evidence."""
    refs = set()
    for section, pairs in (
        ("tables", (("database", "name"),)),
        ("fields", (("database", "table"),)),
        (
            "relationships",
            (("from_database", "from_table"), ("to_database", "to_table")),
        ),
        ("metrics", ()),
    ):
        entries = patch.get(section)
        if not isinstance(entries, Mapping):
            continue
        for key, entry in entries.items():
            if section == "tables":
                refs.add(str(key))
            if not isinstance(entry, Mapping):
                continue
            for database, table in pairs:
                if entry.get(database) and entry.get(table):
                    refs.add(f"{entry[database]}.{entry[table]}")
            if section == "metrics":
                refs.update(_strings(entry.get("tables")))
                if entry.get("table"):
                    refs.add(str(entry["table"]))
    concepts = patch.get("concepts")
    if isinstance(concepts, Mapping):
        for entry in concepts.values():
            if not isinstance(entry, Mapping):
                continue
            for mapping in entry.get("maps_to") or ():
                if not isinstance(mapping, Mapping):
                    continue
                mapped_table = concept_mapping_table(mapping.get("ref"))
                if mapped_table:
                    refs.add(mapped_table)
    return {name.lower() for name in refs}


def concept_mapping_target(
    ref: Any,
) -> tuple[str, str | None, str, str, str | None] | None:
    """Parse a concept ``maps_to`` ref, including optional catalog qualification."""
    value = str(ref or "").strip()
    prefix, separator, target = value.partition(":")
    if not separator:
        return None
    kind = prefix.strip().lower()
    parts = [part.strip().casefold() for part in target.split(".")]
    if not all(parts):
        return None
    if kind == "table" and len(parts) == 2:
        return kind, None, parts[0], parts[1], None
    if kind == "table" and len(parts) == 3:
        return kind, parts[0], parts[1], parts[2], None
    if kind == "field" and len(parts) == 3:
        return kind, None, parts[0], parts[1], parts[2]
    if kind == "field" and len(parts) == 4:
        return kind, parts[0], parts[1], parts[2], parts[3]
    return None


def concept_mapping_table(ref: Any) -> str | None:
    """Return the target table ref for a concept ``maps_to`` ref."""
    mapping = concept_mapping_target(ref)
    if mapping is None:
        return None
    _, catalog, database, table, _ = mapping
    return ".".join(part for part in (catalog, database, table) if part)


def concept_evidence_terms(concepts: Mapping[str, Any]) -> set[str]:
    """Collect stable terms that can tie a concept-only patch to a SQL cluster."""
    terms: set[str] = set()
    for slug, entry in concepts.items():
        values = [str(slug)]
        if isinstance(entry, Mapping):
            values.append(str(entry.get("name") or ""))
            values.extend(str(item) for item in (entry.get("synonyms") or ()))
        for value in values:
            normalized = value.strip().casefold()
            if len(normalized) >= 2:
                terms.add(normalized)
            terms.update(
                token
                for token in re.findall(r"[a-z0-9]+", normalized)
                if len(token) >= 3
            )
    return terms


def concept_terms_match(text: str, terms: set[str]) -> bool:
    """Match concept terms on token boundaries so slugs do not hit substrings."""
    return any(
        re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", text)
        for term in terms
    )


def concept_cluster_text(cluster: Mapping[str, Any]) -> str:
    return " ".join(
        [
            str(cluster.get("template_sql") or ""),
            *[str(table) for table in (cluster.get("tables") or ())],
        ]
    ).casefold()


def _matches_candidate_table(table: str, refs: set[str]) -> bool:
    short = ".".join(table.split(".")[-2:])
    return (
        table in refs or short in refs or any(ref.endswith(f".{short}") for ref in refs)
    )


def _frequency(
    evidence: Mapping[str, Any], legacy_key: str
) -> tuple[int, int | None] | None:
    if "query_history_sample" in evidence:
        sample = evidence["query_history_sample"]
        if isinstance(sample, Mapping):
            matches, size = sample.get("matches"), sample.get("size")
            if (
                type(matches) is int
                and type(size) is int
                and size > 0
                and 0 <= matches <= size
            ):
                return matches, size
        return None

    count = evidence.get(legacy_key)
    return (count, None) if type(count) is int and count >= 0 else None


def _history_frequency(
    evidence: Mapping[str, Any], clusters: Sequence[Mapping[str, Any]]
) -> tuple[int, int | None] | None:
    if "query_history_sample" in evidence or "query_history_frequency" in evidence:
        return _frequency(evidence, "query_history_frequency")
    if not clusters:
        return None

    first = _frequency(clusters[0], "execution_count")
    if first is None:
        return None
    matches, size = first
    for cluster in clusters[1:]:
        frequency = _frequency(cluster, "execution_count")
        if frequency is None or frequency[1] != size:
            return None
        matches += frequency[0]
    return (matches, size) if size is None or matches <= size else None


def _frequency_grew(
    previous: tuple[int, int | None] | None,
    current: tuple[int, int | None] | None,
) -> bool:
    if previous is None or current is None:
        return False
    old_matches, old_size = previous
    new_matches, new_size = current
    if old_size == new_size:
        return new_matches - old_matches >= 5 and new_matches * 2 >= old_matches * 3
    if old_size is None or new_size is None:
        # A legacy count has no denominator for comparison with a sampled frequency.
        return False

    # Require five additional hits when both rates are projected onto the smaller
    # sample. A larger sample alone cannot make a smaller rate increase significant.
    old_scaled = old_matches * new_size
    new_scaled = new_matches * old_size
    return (
        new_scaled - old_scaled >= 5 * max(old_size, new_size)
        and new_scaled * 2 >= old_scaled * 3
    )


def _has_new_evidence(
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
    structured_patch: Mapping[str, Any] | None,
) -> bool:
    previous_clusters = _clusters(previous)
    current_clusters = _clusters(current)
    raw_cluster_batch = (
        "query_history_sample" not in current
        and "query_history_frequency" not in current
    )
    if raw_cluster_batch and current_clusters and structured_patch:
        refs = _candidate_tables(structured_patch)
        concepts = structured_patch.get("concepts")
        if refs:
            relevant = [
                cluster
                for cluster in current_clusters
                if any(
                    _matches_candidate_table(table, refs)
                    for table in _tables([cluster])
                )
            ]
            if relevant:
                current_clusters = relevant
        elif (
            isinstance(concepts, Mapping)
            and concepts
            and current.get("concept_batch_fallback") is not True
        ):
            terms = concept_evidence_terms(concepts)
            current_clusters = [
                cluster
                for cluster in current_clusters
                if concept_terms_match(concept_cluster_text(cluster), terms)
            ]

    frequency_clusters = current_clusters
    if raw_cluster_batch and len(previous_clusters) == _PERSISTED_CLUSTER_LIMIT:
        current_clusters = current_clusters[:_PERSISTED_CLUSTER_LIMIT]

    if _tables([current, *current_clusters]) - _tables([previous, *previous_clusters]):
        return True

    for key in ("trace_ids", "session_ids"):
        if _strings(current.get(key)) - _strings(previous.get(key)):
            return True

    previous_by_fingerprint = {
        cluster["fingerprint"]: cluster
        for cluster in previous_clusters
        if isinstance(cluster.get("fingerprint"), str)
    }
    if previous_by_fingerprint and any(
        isinstance(cluster.get("fingerprint"), str)
        and cluster["fingerprint"]
        and cluster["fingerprint"] not in previous_by_fingerprint
        for cluster in current_clusters
    ):
        return True

    if current.get("concept_batch_fallback") is True:
        # A busier template in the same batch can mask growth of this template.
        for cluster in frequency_clusters:
            fingerprint = cluster.get("fingerprint")
            if isinstance(fingerprint, str) and fingerprint in previous_by_fingerprint:
                old_callers = _count(
                    previous_by_fingerprint[fingerprint].get("distinct_callers")
                )
                if 0 < old_callers < _count(cluster.get("distinct_callers")):
                    return True

    previous_callers = _count(previous.get("distinct_callers"))
    current_callers = _count(current.get("distinct_callers"))
    if raw_cluster_batch:
        current_callers = max(
            (_count(cluster.get("distinct_callers")) for cluster in frequency_clusters),
            default=current_callers,
        )
    if previous_callers and current_callers > previous_callers:
        return True

    return _frequency_grew(
        _history_frequency(previous, previous_clusters),
        _history_frequency(current, frequency_clusters),
    )


def _scope_concept_retry_evidence(
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
    structured_patch: Mapping[str, Any] | None,
) -> Mapping[str, Any]:
    if (
        previous.get("concept_batch_fallback") is not True
        or not current.get("discovery_run_id")
        or not structured_patch
        or _candidate_tables(structured_patch)
    ):
        return current
    concepts = structured_patch.get("concepts")
    if not isinstance(concepts, Mapping) or not concepts:
        return current

    previous_clusters = _clusters(previous)
    old_tables = _tables(previous_clusters)
    old_fingerprints = {
        cluster["fingerprint"]
        for cluster in previous_clusters
        if isinstance(cluster.get("fingerprint"), str) and cluster["fingerprint"]
    }
    terms = concept_evidence_terms(concepts)
    # A shared table can connect a new template or join to the stored batch.
    # Keep this scope when saving a retry so unrelated tables do not join it.
    return {
        **current,
        "concept_batch_fallback": True,
        "sql_clusters": [
            cluster
            for cluster in _clusters(current)
            if _tables([cluster]) & old_tables
            or str(cluster.get("fingerprint") or "") in old_fingerprints
            or concept_terms_match(concept_cluster_text(cluster), terms)
        ],
    }


def retry_evidence(
    proposal: CorrectionProposal,
    current: Mapping[str, Any],
    *,
    structured_patch: Mapping[str, Any] | None = None,
) -> Mapping[str, Any] | None:
    """Return the evidence that allows retrying a matching proposal, if any."""
    if proposal.status not in {"rejected", "reverted"}:
        return None
    previous = trigger_evidence(proposal.gate_report)
    if not previous:
        return None
    if "chunk_ref" in current:
        chunk_ref = current["chunk_ref"]
        if not isinstance(chunk_ref, str) or not chunk_ref:
            return None
        if chunk_ref != previous.get("chunk_ref"):
            return None
        old_hash = previous.get("chunk_sha256")
        new_hash = current.get("chunk_sha256")
        if (
            isinstance(old_hash, str)
            and isinstance(new_hash, str)
            and old_hash != new_hash
        ):
            return current
        # Older proposals already store the section path alongside the body hash.
        # An empty path identifies unsectioned content. A missing path is unknown.
        old_section = previous.get("section")
        new_section = current.get("section")
        if (
            isinstance(old_section, str)
            and isinstance(new_section, str)
            and old_section != new_section
        ):
            return current
        return None
    current = _scope_concept_retry_evidence(previous, current, structured_patch)
    return current if _has_new_evidence(previous, current, structured_patch) else None


def blocks_retry(
    proposal: CorrectionProposal,
    current: Mapping[str, Any],
    *,
    structured_patch: Mapping[str, Any] | None = None,
) -> bool:
    """Decide whether a matching row from duplicate_pool still blocks a candidate."""
    return retry_evidence(proposal, current, structured_patch=structured_patch) is None
