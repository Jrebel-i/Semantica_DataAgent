"""Current-generation statement coverage and document health."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.sqlite import insert

from . import discovery_context, knowledge, project_context
from .db import (
    Build,
    CorrectionProposal,
    CoverageScan,
    CoverageStatement,
    Project,
    sessions,
)
from .discovery_plans import identity

Disposition = Literal["expressed", "no_slot", "kept_in_doc", "conflict", "deferred"]

# Index sections are only reconciliation inputs. No chunks or vectors are created.
DOCUMENT_UNITS = """
MATCH (d:SDADocument {generation:$generation})
WHERE NOT coalesce(d.generated, false)
  AND NOT (d.path = 'metrics.md')
  AND ($doc_path IS NULL OR d.source_file = $doc_path)
  AND ($category IS NULL OR d.category = $category)
OPTIONAL MATCH (d)-[:HAS_CHUNK]->(c:SDAChunk {generation:$generation})
OPTIONAL MATCH (d)-[:HAS_SECTION]->(s:SDASection {generation:$generation})
WHERE d.is_index OR s.ref = c.section_ref
WITH d, c, s, coalesce(c.ref, s.ref) AS unit
"""


class Counts(BaseModel):
    expressed: int = 0
    no_slot: int = 0
    kept_in_doc: int = 0
    conflict: int = 0
    deferred: int = 0


class Health(BaseModel):
    missing_evidence: int = 0
    drifted_sections: int = 0
    sections: int = 0
    stale_overrides: int = 0
    needs_reconciliation: int | None = None
    unscanned_documents: int = 0


class CategoryCoverage(BaseModel):
    counts: Counts = Field(default_factory=Counts)
    denominator: int = 0
    reconciled_statement_ratio: float | None = None
    health: Health = Field(default_factory=Health)


class CoverageReport(BaseModel):
    project_id: str
    generation: str
    categories: dict[str, CategoryCoverage]


_DISPOSITION_PRIORITY = {
    "deferred": 0,
    "no_slot": 1,
    "kept_in_doc": 2,
    "expressed": 3,
    "conflict": 4,
}


def summarize(documents, scans) -> dict[str, CategoryCoverage]:
    categories: dict[str, CategoryCoverage] = defaultdict(CategoryCoverage)
    # A statement duplicated across overlapping chunks counts once per document.
    for doc_ref, (category, units) in documents.items():
        summary = categories[category]
        if not units or any((doc_ref, unit) not in scans for unit in units):
            summary.health.unscanned_documents += 1
            continue
        dispositions = {}
        for unit in units:
            for key, disposition in scans[(doc_ref, unit)]:
                previous = dispositions.get(key, "deferred")
                dispositions[key] = max(
                    previous, disposition, key=_DISPOSITION_PRIORITY.__getitem__
                )
        summary.denominator += len(dispositions)
        for disposition in dispositions.values():
            setattr(
                summary.counts, disposition, getattr(summary.counts, disposition) + 1
            )
    for summary in categories.values():
        if summary.denominator:
            summary.reconciled_statement_ratio = (
                summary.counts.expressed / summary.denominator
            )
    return dict(categories)


def record_batch(
    project_id: str, generation: str, observations: Iterable[tuple[dict, list[dict]]]
) -> None:
    with sessions()() as db, db.begin():
        db.execute(text("BEGIN IMMEDIATE"))
        project = db.get(Project, project_id)
        if project is None or project.status != project_context.ACTIVE_STATUS:
            return
        for chunk, statements in observations:
            key = {
                "project_id": project_id,
                "generation": generation,
                "doc_ref": chunk["document_ref"],
                "unit_ref": chunk["chunk_ref"],
            }
            db.execute(insert(CoverageScan).values(**key).on_conflict_do_nothing())
            db.execute(delete(CoverageStatement).filter_by(**key))
            for statement in statements:
                db.execute(
                    insert(CoverageStatement)
                    .values(**key, category=chunk["category"], **statement)
                    .on_conflict_do_nothing()
                )


def statement_record(disposition: Disposition, draft) -> dict:
    evidence = draft.evidence
    details = evidence["reconciliation"]
    return {
        "statement_key": identity(" ".join(details["statement"].split())),
        "disposition": disposition,
        "evidence": {
            "section_ref": evidence["section_ref"],
            "chunk_ref": evidence["chunk_ref"],
            "chunk_sha256": evidence["chunk_sha256"],
            "plan_id": evidence["plan_id"],
            "statement": details["statement"],
            "target": draft.target,
            "definition_version": details.get("definition_version"),
            "approval_id": details.get("approval_id"),
        },
    }


def read_report(
    project: project_context.ProjectContext, category: str | None
) -> CoverageReport:
    params = {
        "project_id": project.project_id,
        "generation": project.generation,
        "category": category,
        "doc_path": None,
    }
    graph = knowledge.read_graph(project.values)
    inventory = knowledge.execute(
        graph,
        DOCUMENT_UNITS
        + "RETURN d.ref AS doc_ref, d.category AS category, collect(unit) AS units",
        params,
    )
    documents = {row["doc_ref"]: (row["category"], row["units"]) for row in inventory}
    scope = {"project_id": project.project_id, "generation": project.generation}
    with sessions()() as db:
        db.execute(text("BEGIN"))
        scans = {
            (row.doc_ref, row.unit_ref): []
            for row in db.scalars(select(CoverageScan).filter_by(**scope))
        }
        for row in db.scalars(select(CoverageStatement).filter_by(**scope)):
            if (row.doc_ref, row.unit_ref) in scans:
                scans[row.doc_ref, row.unit_ref].append(
                    (row.statement_key, row.disposition)
                )
        warnings = db.scalar(
            select(Build.stale_overrides)
            .filter_by(**scope, status="succeeded")
            .order_by(Build.id.desc())
            .limit(1)
        )
    categories = defaultdict(CategoryCoverage, summarize(documents, scans))
    for row in knowledge.execute(
        graph,
        """
        MATCH (e:SDAEvidence {generation:$generation, project_id:$project_id})
        WHERE $category IS NULL OR e.category = $category
        RETURN e.category AS category,
               sum(CASE WHEN e.status = 'missing' THEN 1 ELSE 0 END) AS missing,
               count(DISTINCT CASE WHEN e.status = 'drifted' THEN
                   [e.doc_ref, e.section_ref] END) AS drifted
        """,
        params,
    ):
        health = categories[row["category"] or "_unattributed"].health
        health.missing_evidence = row["missing"]
        health.drifted_sections = row["drifted"]
    for row in knowledge.execute(
        graph,
        """
        MATCH (d:SDADocument {generation:$generation})-[:HAS_SECTION]->
              (s:SDASection {generation:$generation})
        WHERE NOT coalesce(d.generated, false) AND d.path <> 'metrics.md'
          AND ($category IS NULL OR d.category = $category)
        RETURN d.category AS category, count(s) AS sections
        """,
        params,
    ):
        categories[row["category"]].health.sections = row["sections"]
    if warnings:
        refs = [
            f"{warning['kind']}:{warning['key']}" for warning in json.loads(warnings)
        ]
        if refs:
            ownership = {
                row["ref"]: row["categories"]
                for row in knowledge.execute(
                    graph,
                    """
                    MATCH (owner:SDAEntity {generation:$generation})
                    WHERE owner.ref IN $refs
                    MATCH (owner)-[:HAS_EVIDENCE]->(e:SDAEvidence {
                        generation:$generation, project_id:$project_id
                    })
                    RETURN owner.ref AS ref, collect(DISTINCT e.category) AS categories
                    """,
                    {**params, "refs": refs},
                )
            }
            for ref in refs:
                for source_category in ownership.get(ref) or ["_unattributed"]:
                    if category in (None, source_category):
                        categories[source_category].health.stale_overrides += 1
    complete, unresolved = discovery_context.backfill_health(graph, project)
    for source_category in unresolved:
        if category in (None, source_category):
            categories.setdefault(source_category, CategoryCoverage())
    if category is not None:
        categories.setdefault(category, CategoryCoverage())
    if complete:
        for source_category, summary in categories.items():
            summary.health.needs_reconciliation = unresolved.get(source_category, 0)
    return CoverageReport(**scope, categories=dict(categories))


def retention_approval(project_id: str, chunk: dict, statement: str) -> str | None:
    """Find a human-approved Markdown revision containing the retained statement."""
    if statement not in chunk["content"]:
        return None
    with sessions()() as db:
        return db.scalar(
            select(CorrectionProposal.id)
            .filter_by(
                project_id=project_id,
                target=chunk["document_ref"],
                status="approved",
                auto_applied=False,
                target_kind="document",
            )
            .where(
                CorrectionProposal.reviewer_id.is_not(None),
                CorrectionProposal.patch.contains(statement, autoescape=True),
            )
            .order_by(CorrectionProposal.reviewed_at.desc(), CorrectionProposal.id)
            .limit(1)
        )


def _disposition(draft) -> Disposition | None:
    if draft.decision == "rejected":
        return None
    details = draft.evidence["reconciliation"]
    action = details["action"]
    if action == "retain":
        return "kept_in_doc" if details.get("approval_id") else "no_slot"
    if (
        action == "noop"
        and details.get("definition_basis") == "published"
        and details.get("definition_version")
    ):
        return "expressed"
    if action in {"update", "conflict"}:
        return "conflict"
    if action == "defer" or details.get("coverage_disposition") == "deferred":
        return "deferred"
    return None


class ScanPage:
    """Collect complete units across the model batches of one source page."""

    def __init__(self, chunks: list[dict]):
        self.chunks = {chunk["chunk_ref"]: chunk for chunk in chunks}
        self.remaining = Counter(chunk["chunk_ref"] for chunk in chunks)
        self.statements: dict[str, list[dict]] = defaultdict(list)

    def observe(self, batch, proposals, drafts) -> None:
        if any(
            not isinstance(item, dict) or "action" not in item for item in proposals
        ):
            return
        if len(proposals) != len(drafts):
            return
        by_unit: dict[str, list[dict]] = defaultdict(list)
        incomplete = set()
        for draft in drafts:
            evidence = draft.evidence
            if "reconciliation" not in evidence:
                return
            unit = evidence["chunk_ref"]
            if disposition := _disposition(draft):
                by_unit[unit].append(statement_record(disposition, draft))
            elif (
                evidence["reconciliation"]["action"] != "deprecate"
                or draft.decision == "rejected"
            ):
                incomplete.add(unit)
        for chunk in batch:
            unit = chunk["chunk_ref"]
            if (
                chunk.get("category")
                and chunk.get("section_ref")
                and not chunk["coverage_truncated"]
                and unit not in incomplete
            ):
                self.statements[unit].extend(by_unit[unit])
                self.remaining[unit] -= 1

    def save(self, project_id: str, generation: str) -> None:
        if not self.statements:
            return
        record_batch(
            project_id,
            generation,
            (
                (
                    self.chunks[unit],
                    sorted(
                        statements,
                        key=lambda row: -_DISPOSITION_PRIORITY[row["disposition"]],
                    ),
                )
                for unit, statements in self.statements.items()
                if self.remaining[unit] == 0
            ),
        )
