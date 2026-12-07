"""Generation-scoped context shared by document discovery and its REST preview."""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from hashlib import sha256
from typing import Literal
from urllib.parse import unquote

import yaml
from pydantic import BaseModel

from . import knowledge, project_context
from .db import CorrectionProposal, sessions
from .proposal_suppression import trigger_evidence
from .refs import bounded_ref
from .semantic_overrides import (
    DOCUMENT_PRIVATE_KEY_PATTERN,
    scrub_document_model_text,
    scrub_untrusted_text,
)

BINDING_PAGE_SIZE = 100
DEFAULT_SEMANTIC_TOP_K = 12
MAX_SEMANTIC_TOP_K = 50

# Neo4j constraint names must not carry the project storage prefix. The legacy
# name is kept only so deployed databases can drop it during the rename.
_BACKFILL_CONSTRAINT = "reconciliation_backfill_key"
_LEGACY_BACKFILL_CONSTRAINT = "sda_reconciliation_backfill_key"

_STATUS = """
MATCH (m:SDAReconciliationBackfill {generation:$generation, ref:$marker_ref})
RETURN m.needs_reconciliation AS needs_reconciliation,
       m.needs_reconciliation_by_category AS needs_reconciliation_by_category
"""

_BINDINGS = """
MATCH (e:SDAEvidence {generation:$generation, project_id:$project_id, doc_ref:$doc_ref})
OPTIONAL MATCH (owner:SDAEntity {generation:$generation})-[:HAS_EVIDENCE]->(e)
WHERE (owner:SDAConcept OR owner:SDAMetricDefinition)
  AND owner.ref = e.owner_ref
WITH e, owner
WHERE ($cursor IS NULL OR e.ref > $cursor)
RETURN e.ref AS evidence_ref, owner.ref AS ref, owner.name AS name,
       owner.description AS description
ORDER BY e.ref LIMIT $limit
"""

_LINKS = """
MATCH (d:SDADocument {generation:$generation, ref:$doc_ref})
     <-[:HAS_DOCUMENT]-(t:SDATable {generation:$generation})
OPTIONAL MATCH (t)-[:HAS_FIELD]->(f:SDAField {generation:$generation})
RETURN t.ref AS ref, t.name AS name, t.description AS description,
       collect(DISTINCT f.ref) AS field_refs, collect(DISTINCT f.name) AS fields
ORDER BY t.ref
"""

_ALIASES = """
MATCH (n:SDAEntity {generation:$generation})
WHERE (n:SDAConcept OR n:SDAMetricDefinition)
  AND NOT n.ref IN $excluded
  AND any(alias IN [n.name] + coalesce(n.synonyms, [])
          WHERE trim(alias) <> '' AND $text CONTAINS toLower(trim(alias)))
RETURN n.ref AS ref, n.name AS name, n.description AS description
ORDER BY size(n.name) DESC, n.ref LIMIT $limit
"""

_MAPPINGS = """
MATCH (c:SDAConcept {generation:$generation})-[:MAPS_TO]->(n:SDAEntity {generation:$generation})
WHERE n.ref IN $refs AND NOT c.ref IN $excluded
RETURN DISTINCT c.ref AS ref, c.name AS name, c.description AS description
ORDER BY c.ref LIMIT $limit
"""

_LEGACY_BINDINGS = """
MATCH (c:SDAConcept {generation:$generation})-[:REFERENCED_BY]->
      (d:SDADocument {generation:$generation, ref:$doc_ref})
RETURN DISTINCT c.ref AS ref
"""


class ContextItem(BaseModel):
    ref: str
    name: str
    summary: str


class PendingItem(BaseModel):
    id: str
    target_slug: str
    action: Literal["create", "update", "deprecate"]


class ChunkCandidates(BaseModel):
    chunk_ref: str
    candidates: list[ContextItem]


class BackfillState(BaseModel):
    complete: bool
    needs_reconciliation: int | None = None


class DocumentContext(BaseModel):
    doc_ref: str
    generation: str
    backfill: BackfillState
    strong_bindings: list[ContextItem]
    orphan_declarations: int
    semantic_candidates: list[ChunkCandidates]
    pending_proposals: list[PendingItem]
    legacy_bindings_match: bool | None = None
    legacy_concepts: list[dict[str, str]]


def semantic_top_k() -> int:
    value = os.getenv("DATAAGENT_DISCOVERY_SEMANTIC_TOP_K")
    return (
        max(1, min(int(value), MAX_SEMANTIC_TOP_K))
        if value and value.isdecimal() and len(value) <= 9
        else DEFAULT_SEMANTIC_TOP_K
    )


def _marker_ref(project_id: str) -> str:
    return f"reconciliation-backfill:{project_id}"


def _backfill_marker(graph, project: project_context.ProjectContext) -> dict:
    rows = knowledge.execute(
        graph,
        _STATUS,
        {
            "generation": project.generation,
            "marker_ref": _marker_ref(project.project_id),
        },
    )
    return rows[0] if rows else {}


def backfill_state(graph, project: project_context.ProjectContext) -> BackfillState:
    marker = _backfill_marker(graph, project)
    return BackfillState(
        complete=bool(marker), needs_reconciliation=marker.get("needs_reconciliation")
    )


def backfill_health(
    graph, project: project_context.ProjectContext
) -> tuple[bool, dict[str, int]]:
    marker = _backfill_marker(graph, project)
    if encoded := marker.get("needs_reconciliation_by_category"):
        return True, json.loads(encoded)
    if count := marker.get("needs_reconciliation"):
        return True, {"_unattributed": count}
    return bool(marker), {}


def legacy_concepts(known_concepts, limit):
    return [
        {
            "slug": scrub_document_model_text(item["ref"].removeprefix("concept:"))[
                :128
            ],
            "name": scrub_document_model_text(item["name"])[:100],
            **(
                {"description": scrub_document_model_text(item["description"])[:500]}
                if item.get("description")
                else {}
            ),
        }
        for item in known_concepts[:limit]
    ]


def _item(row) -> ContextItem:
    description = scrub_document_model_text(str(row.get("description") or "")).strip()
    summary = re.split(r"[\r\n]+|(?<=[。！？])|(?<=[.!?])\s+", description, maxsplit=1)[
        0
    ]
    return ContextItem(
        ref=scrub_document_model_text(row["ref"]),
        name=scrub_document_model_text(str(row.get("name") or ""))[:100],
        summary=summary[:200],
    )


def _bindings(graph, params):
    owners = {}
    orphan_count = 0
    cursor = None
    while True:
        rows = knowledge.execute(
            graph, _BINDINGS, {**params, "cursor": cursor, "limit": BINDING_PAGE_SIZE}
        )
        for row in rows:
            if row["ref"] is None:
                orphan_count += 1
            else:
                owners[row["ref"]] = _item(row)
        if len(rows) < BINDING_PAGE_SIZE:
            return owners, orphan_count
        cursor = rows[-1]["evidence_ref"]


def _document_proposals(project_id, statuses, *, discovery_only=False):
    with sessions()() as db:
        query = (
            db.query(CorrectionProposal)
            .filter_by(project_id=project_id, target_kind="override")
            .filter(CorrectionProposal.status.in_(statuses))
        )
        if discovery_only:
            query = query.filter_by(source="discovery")
        return query.order_by(CorrectionProposal.id).all()


def _pending(project_id, doc_ref):
    items = []
    for row in _document_proposals(project_id, ("pending",), discovery_only=True):
        trigger = trigger_evidence(row.gate_report)
        if trigger.get("document_ref") != doc_ref:
            continue
        kind, _, slug = row.target.partition(":")
        if kind not in {"concept", "metric"} or not slug:
            continue
        original = yaml.safe_load(row.original) or {}
        details = trigger.get("reconciliation")
        action = details.get("action") if isinstance(details, dict) else None
        if action not in ("create", "update", "deprecate"):
            action = "update" if slug in (original.get(f"{kind}s") or {}) else "create"
        items.append(
            PendingItem(
                id=row.id,
                target_slug=scrub_document_model_text(slug)[:128],
                action=action,
            )
        )
    return items


def _candidates(graph, project, params, chunks, excluded):
    limit = semantic_top_k()
    params = {**params, "excluded": sorted(excluded), "limit": limit}
    links = knowledge.execute(graph, _LINKS, params)
    refs = [ref for row in links for ref in [row["ref"], *row["field_refs"]]]
    mappings = (
        knowledge.execute(graph, _MAPPINGS, {**params, "refs": refs}) if refs else []
    )
    links_text = "\n".join(
        scrub_document_model_text(" ".join([row["ref"], *sorted(row["fields"])]))
        for row in links
    )[:2000]
    results = []
    with project_context.bind_generation(project.project_id, project.generation):
        for chunk in chunks:
            query = "\n".join(filter(None, [chunk["content"], links_text]))
            aliases = knowledge.execute(
                graph, _ALIASES, {**params, "text": query.lower()}
            )
            hits = (
                knowledge.search(
                    query,
                    "concepts",
                    limit + min(len(excluded), limit),
                    project_id=project.project_id,
                )
                if query
                else []
            )
            items = {}
            for row in [*aliases, *mappings, *hits, *links]:
                if row["ref"] not in excluded and row["ref"] not in items:
                    items[row["ref"]] = _item(row)
                if len(items) == limit:
                    break
            results.append(
                ChunkCandidates(
                    chunk_ref=chunk["chunk_ref"], candidates=list(items.values())
                )
            )
    return results


def build_document_context(graph, project, doc_ref, chunks, state, legacy):
    params = {
        "generation": project.generation,
        "project_id": project.project_id,
        "doc_ref": doc_ref,
    }
    owners, orphan_count = _bindings(graph, params)
    old = knowledge.execute(
        graph, _LEGACY_BINDINGS, {**params, "doc_ref": bounded_ref(doc_ref)}
    )
    match = all(row["ref"] in owners for row in old)
    enabled = state.complete and match
    return DocumentContext(
        doc_ref=doc_ref,
        generation=project.generation,
        backfill=state,
        strong_bindings=[owners[ref] for ref in sorted(owners)] if enabled else [],
        orphan_declarations=orphan_count,
        semantic_candidates=_candidates(graph, project, params, chunks, owners)
        if enabled
        else [],
        pending_proposals=_pending(project.project_id, doc_ref) if enabled else [],
        legacy_bindings_match=match,
        legacy_concepts=[] if enabled else legacy,
    )


_REFERENCE_EDGES = """
MATCH (c:SDAConcept {generation:$generation})-[:REFERENCED_BY]->
      (d:SDADocument {generation:$generation})
WHERE NOT EXISTS {
    MATCH (c)-[:HAS_EVIDENCE]->(e:SDAEvidence {generation:$generation, project_id:$project_id})
    WHERE e.doc_ref = d.ref AND e.attribute = 'references' AND e.section_ref IS NULL
      AND NOT e:SDABackfilledEvidence
}
RETURN DISTINCT c.ref AS owner_ref, d.ref AS doc_ref, d.category AS category
"""

_RECHECK = """
MATCH (owner:SDAEntity {generation:$generation, ref:$owner_ref})
WHERE owner:SDAConcept OR owner:SDAMetricDefinition
MATCH (d:SDADocument {generation:$generation, ref:$doc_ref})
      -[:HAS_CHUNK]->(c:SDAChunk {generation:$generation})
WHERE coalesce(d.generated, false) = false
  AND NOT (d.content =~ $private_key_document_pattern)
OPTIONAL MATCH (d)-[:HAS_SECTION]->(s:SDASection {generation:$generation, ref:c.section_ref})
RETURN c.content AS content, c.section AS section,
       d.category AS category, properties(s) AS section_instance
"""

_WRITE_BACKFILL = """
MERGE (m:SDAEntity:SDAReconciliationBackfill {generation:$generation, ref:$marker_ref})
SET m.project_id = $project_id, m.needs_reconciliation = $needs_reconciliation,
    m.needs_reconciliation_by_category = $needs_reconciliation_by_category
WITH m
CALL {
    WITH m
    MATCH (e:SDAEvidence:SDABackfilledEvidence {generation:$generation, project_id:$project_id})
    DETACH DELETE e
}
WITH m
UNWIND $rows AS row
MATCH (owner:SDAEntity {generation:$generation, ref:row.owner_ref})
WHERE owner:SDAConcept OR owner:SDAMetricDefinition
CREATE (owner)-[:HAS_EVIDENCE]->(e:SDAEntity:SDAEvidence:SDABackfilledEvidence)
SET e = row, e.generation = $generation, e.project_id = $project_id
"""


def _matches_trigger(chunk, hint):
    # Document discovery stored the scrubbed chunk digest. Older proposals
    # predate the stricter document-specific scrubber.
    return any(
        scrub(chunk["section"]) == hint.get("section")
        and sha256(scrub(chunk["content"]).encode()).hexdigest()
        == hint.get("chunk_sha256")
        for scrub in (scrub_document_model_text, scrub_untrusted_text)
    )


def backfill(project: project_context.ProjectContext) -> BackfillState:
    """Recover legacy evidence into an atomically replaced, generation-local overlay."""
    params = {"generation": project.generation, "project_id": project.project_id}
    graph = knowledge.graph(project.values)
    try:
        # A single marker serializes concurrent replacement of the same overlay.
        # Drop the pre-rename constraint before creating its replacement; an
        # equivalent constraint under another name blocks CREATE CONSTRAINT.
        knowledge.execute(
            graph,
            f"DROP CONSTRAINT {_LEGACY_BACKFILL_CONSTRAINT} IF EXISTS",
            {},
        )
        knowledge.execute(
            graph,
            f"""
            CREATE CONSTRAINT {_BACKFILL_CONSTRAINT} IF NOT EXISTS
            FOR (m:SDAReconciliationBackfill) REQUIRE (m.generation, m.ref) IS UNIQUE
            """,
            {},
        )
        rows = {}
        # #634 already materializes source references (even unresolved ones).
        # Resolved legacy edges cover generations built without those declarations.
        for edge in knowledge.execute(graph, _REFERENCE_EDGES, params):
            key = (edge["owner_ref"], edge["doc_ref"], "references", "")
            rows[key] = {**edge, "attribute": "references", "status": "fresh"}
        unresolved_by_category: Counter[str] = Counter()
        verified = {}
        for proposal in _document_proposals(
            project.project_id, ("approved", "auto_applied")
        ):
            hint = trigger_evidence(proposal.gate_report)
            doc_ref = hint.get("document_ref")
            if not isinstance(doc_ref, str) or not doc_ref.startswith("document:"):
                continue
            owner_ref = bounded_ref(proposal.target)
            owner_document = (owner_ref, doc_ref)
            if owner_document not in verified:
                verified[owner_document] = knowledge.execute(
                    graph,
                    _RECHECK,
                    {
                        **params,
                        "doc_ref": bounded_ref(doc_ref),
                        "owner_ref": owner_ref,
                        "private_key_document_pattern": DOCUMENT_PRIVATE_KEY_PATTERN,
                    },
                )
            matches = [
                row for row in verified[owner_document] if _matches_trigger(row, hint)
            ]
            # Reused identical text provides no unique section anchor.
            if len(matches) != 1:
                category, separator, _ = doc_ref.removeprefix("document:").partition(
                    "/"
                )
                unresolved_by_category[
                    unquote(category) if separator else "_unattributed"
                ] += 1
                continue
            (match,) = matches
            section = match["section_instance"]
            identity = (
                owner_ref,
                doc_ref,
                "definition",
                section["ref"] if section else "",
            )
            rows[identity] = {
                "owner_ref": owner_ref,
                "doc_ref": doc_ref,
                "category": match["category"],
                "status": "fresh",
                "attribute": "definition",
                **(
                    {
                        "section_ref": section["ref"],
                        "section_path": section["section_path"],
                        "line_start": section["line_start"],
                        "line_end": section["line_end"],
                        "anchor_sha256": section["anchor_sha256"],
                    }
                    if section
                    else {}
                ),
            }
        entries = [
            {
                **row,
                "ref": "evidence:" + sha256(repr(key).encode()).hexdigest(),
                "owner_kind": "concept"
                if row["owner_ref"].startswith("concept:")
                else "metric_definition",
            }
            for key, row in rows.items()
        ]
        unresolved = sum(unresolved_by_category.values())
        knowledge.execute(
            graph,
            _WRITE_BACKFILL,
            {
                **params,
                "marker_ref": _marker_ref(project.project_id),
                "rows": entries,
                "needs_reconciliation": unresolved,
                "needs_reconciliation_by_category": json.dumps(
                    unresolved_by_category, sort_keys=True
                ),
            },
        )
        return BackfillState(complete=True, needs_reconciliation=unresolved)
    finally:
        graph.close()
