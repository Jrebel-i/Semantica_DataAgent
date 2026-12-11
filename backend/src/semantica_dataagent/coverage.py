"""Current-generation statement coverage and document health."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Iterable
from contextlib import nullcontext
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
    KnowledgeGeneration,
    Project,
    ProjectSetting,
    sessions,
)
from .discovery_plans import identity
from .proposal_suppression import trigger_evidence

Disposition = Literal["expressed", "no_slot", "kept_in_doc", "conflict", "deferred"]
NARRATIVE_RATIO_LIMIT = 0.2
EMPTY_DENOMINATOR_BLOCKER = "必需分母为空，不得产生通过结论"
NARRATIVE_LIMIT_BLOCKER = "保留为叙述条目占比超过 20%，不得产生通过结论"
STATEMENT_MANIFEST_KEY = "coverage_statement_manifest"
STATEMENT_MANIFEST_SCHEMA = 2

# Index sections are only reconciliation inputs. No chunks or vectors are created.
DOCUMENT_UNITS = """
MATCH (d:SDADocument {generation:$generation})
WHERE NOT coalesce(d.generated, false)
  AND NOT (d.path = 'metrics.md')
  AND ($doc_path IS NULL OR d.source_file = $doc_path)
  AND ($category IS NULL OR d.category = $category)
  AND ($categories IS NULL OR d.category IN $categories)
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
    narrative_ratio: float | None = None
    narrative_limit_exceeded: bool = False
    admission_blockers: list[str] = Field(default_factory=list)
    health: Health = Field(default_factory=Health)


class CoverageReport(BaseModel):
    project_id: str
    generation: str
    categories: dict[str, CategoryCoverage]
    statement_manifest_version: str | None = None
    statement_manifest_commit: str | None = None
    complete_scan_rounds: int = 0


_DISPOSITION_PRIORITY = {
    "deferred": 0,
    "no_slot": 1,
    "kept_in_doc": 2,
    "expressed": 3,
    "conflict": 4,
}


def summarize(documents, scans, manifest=None) -> dict[str, CategoryCoverage]:
    """Merge the stored statement list with the current generation's observations."""
    categories: dict[str, CategoryCoverage] = defaultdict(CategoryCoverage)
    dispositions_by_category: dict[str, dict[str, Disposition]] = defaultdict(dict)
    # A statement duplicated across overlapping chunks in the same section counts once.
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
        dispositions_by_category[category].update(dispositions)
    # The stored statement list is the fixed denominator. Current-generation
    # observations update dispositions and add increments, but never remove
    # statements when a document disappears or a scan is invalidated.
    for category, entries in (manifest or {}).items():
        categories[category]
        for key, disposition in entries.items():
            dispositions_by_category[category].setdefault(key, disposition)
    for category, dispositions in dispositions_by_category.items():
        summary = categories[category]
        summary.denominator = len(dispositions)
        for disposition in dispositions.values():
            setattr(
                summary.counts, disposition, getattr(summary.counts, disposition) + 1
            )
    for summary in categories.values():
        if summary.denominator:
            summary.reconciled_statement_ratio = (
                summary.counts.expressed / summary.denominator
            )
            summary.narrative_ratio = summary.counts.kept_in_doc / summary.denominator
            summary.narrative_limit_exceeded = (
                summary.narrative_ratio > NARRATIVE_RATIO_LIMIT
            )
        else:
            summary.admission_blockers.append(EMPTY_DENOMINATOR_BLOCKER)
        if summary.narrative_limit_exceeded:
            summary.admission_blockers.append(NARRATIVE_LIMIT_BLOCKER)
    return dict(categories)


def _empty_manifest() -> dict:
    return {"schema_version": STATEMENT_MANIFEST_SCHEMA, "statements": {}}


def _read_statement_manifest(db, project_id: str) -> dict:
    row = db.get(ProjectSetting, (project_id, STATEMENT_MANIFEST_KEY))
    if row is None:
        return _empty_manifest()
    try:
        data = json.loads(row.value)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid coverage statement manifest") from exc
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("statements"), dict)
        or not isinstance(data.get("rounds", {}), dict)
    ):
        raise TypeError("invalid coverage statement manifest")
    version = data.get("schema_version")
    if version == 1:
        # Legacy evidence remains on disk until replaced by a fresh scan.
        return _empty_manifest()
    if version != STATEMENT_MANIFEST_SCHEMA:
        raise ValueError("unsupported coverage statement manifest version")
    return data


def _write_statement_manifest(db, project_id: str, manifest: dict) -> None:
    value = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    row = db.get(ProjectSetting, (project_id, STATEMENT_MANIFEST_KEY))
    if row is None:
        db.add(
            ProjectSetting(
                project_id=project_id, key=STATEMENT_MANIFEST_KEY, value=value
            )
        )
    else:
        row.value = value


def _merge_statement_manifest(
    manifest: dict, chunk: dict, statements, observed_at_ns: int
) -> bool:
    category = chunk.get("category")
    if not category:
        return False
    bucket = manifest["statements"].setdefault(category, {})
    changed = False
    for statement in statements:
        key = statement["statement_key"]
        previous = bucket.get(key)
        if previous is not None and previous.get("observed_at_ns", -1) > observed_at_ns:
            continue
        bucket[key] = {
            "doc_ref": chunk["document_ref"],
            "unit_ref": chunk["chunk_ref"],
            "disposition": statement["disposition"],
            "observed_at_ns": observed_at_ns,
        }
        changed = True
    return changed


def _merge_scan_round(
    manifest: dict,
    round_id: str | None,
    chunk: dict,
    observed_at_ns: int,
    *,
    complete: bool,
) -> bool:
    if not round_id:
        return False
    rounds = manifest.setdefault("rounds", {})
    entry = rounds.setdefault(
        round_id, {"observed_at_ns": observed_at_ns, "units": [], "failed": False}
    )
    entry["observed_at_ns"] = max(entry.get("observed_at_ns", 0), observed_at_ns)
    unit = [chunk["document_ref"], chunk["chunk_ref"]]
    if unit not in entry["units"]:
        entry["units"].append(unit)
    if not complete:
        entry["failed"] = True
    if len(rounds) > 200:
        keep = sorted(
            rounds.items(), key=lambda item: item[1].get("observed_at_ns", 0)
        )[-200:]
        manifest["rounds"] = dict(keep)
    return True


def statement_manifest_version(manifest: dict) -> str | None:
    entries = manifest.get("statements") or {}
    keys = sorted(
        (category, key)
        for category, statements in entries.items()
        for key in statements
    )
    if not keys:
        return None
    encoded = json.dumps(keys, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def complete_scan_rounds(
    manifest: dict, required_units: Iterable[tuple[str, str]]
) -> int:
    """Count rounds that covered every current input unit without a failure skip."""
    required = frozenset(required_units)
    if not required:
        return 0
    rounds = manifest.get("rounds") or {}
    return sum(
        1
        for entry in rounds.values()
        if isinstance(entry, dict)
        and not entry.get("failed")
        and required <= {tuple(unit) for unit in entry.get("units", [])}
    )


def record_batch(
    project_id: str,
    generation: str,
    observed_at_ns: int,
    observations: Iterable[tuple[dict, list[dict] | None]],
    *,
    round_id: str | None = None,
) -> None:
    with sessions()() as db, db.begin():
        db.execute(text("BEGIN IMMEDIATE"))
        project = db.get(Project, project_id)
        version = db.get(KnowledgeGeneration, generation)
        if (
            project is None
            or project.status != project_context.ACTIVE_STATUS
            or version is None
            or version.build_id == 0
            or project_context.generation_access_error(version, project_id) is not None
        ):
            return
        manifest = _read_statement_manifest(db, project_id)
        manifest_changed = False
        for chunk, statements in observations:
            key = {
                "project_id": project_id,
                "generation": generation,
                "doc_ref": chunk["document_ref"],
                "unit_ref": chunk["chunk_ref"],
            }
            if not record_unit(db, key, chunk["category"], observed_at_ns, statements):
                continue
            manifest_changed |= _merge_scan_round(
                manifest,
                round_id,
                chunk,
                observed_at_ns,
                complete=statements is not None,
            )
            if statements is None:
                continue
            manifest_changed |= _merge_statement_manifest(
                manifest, chunk, statements, observed_at_ns
            )
        if manifest_changed:
            _write_statement_manifest(db, project_id, manifest)


def record_unit(db, key, category, observed_at_ns, statements) -> bool:
    """Replace the evidence of one unit when the caller has a newer observation."""
    state = {
        "observed_at_ns": observed_at_ns,
        "complete": statements is not None,
        "manifest_version": STATEMENT_MANIFEST_SCHEMA,
    }
    updated = db.execute(
        insert(CoverageScan)
        .values(**key, **state)
        .on_conflict_do_update(
            index_elements=["project_id", "generation", "doc_ref", "unit_ref"],
            set_=state,
            where=CoverageScan.observed_at_ns < observed_at_ns,
        )
    )
    if updated.rowcount == 0:
        return False
    db.execute(delete(CoverageStatement).filter_by(**key))
    from .conflict_records import observe as observe_conflict

    for statement in statements or ():
        db.execute(
            insert(CoverageStatement)
            .values(**key, category=category, **statement)
            .on_conflict_do_nothing()
        )
        if statement.get("disposition") != "conflict":
            continue
        evidence = statement.get("evidence") or {}
        target_key = evidence.get("target_key")
        if not target_key or target_key == "document_source":
            continue
        observe_conflict(
            db,
            project_id=key["project_id"],
            category=category,
            target_key=target_key,
            doc_ref=key["doc_ref"],
            section_ref=evidence.get("section_ref"),
            content_version=evidence.get("content_version")
            or evidence.get("unit_fingerprint")
            or evidence.get("chunk_sha256"),
            statement=evidence.get("statement") or "",
            source_quote=evidence.get("source_quote") or "",
        )
    return True


def statement_record(disposition: Disposition, draft) -> dict:
    evidence = draft.evidence
    details = evidence["reconciliation"]
    record = {
        "statement_key": identity(
            evidence["section_ref"], " ".join(details["statement"].split())
        ),
        "disposition": disposition,
        "evidence": {
            "section_ref": evidence["section_ref"],
            "chunk_ref": evidence["chunk_ref"],
            "chunk_sha256": evidence["chunk_sha256"],
            **(
                {"unit_fingerprint": evidence["unit_fingerprint"]}
                if "unit_fingerprint" in evidence
                else {}
            ),
            "plan_id": evidence["plan_id"],
            "statement": details["statement"],
            "target": draft.target,
            "definition_version": details.get("definition_version"),
            "definition_basis": details.get("definition_basis"),
            "definition_attribute": details.get("definition_attribute"),
            "definition_quote": details.get("definition_quote"),
            "source_quote": details.get("source_quote"),
            "approval_id": details.get("approval_id"),
            "content_version": evidence.get("upload_content_version"),
        },
    }
    if disposition == "conflict":
        record["evidence"]["target_key"] = details.get(
            "conflict_target", details.get("target")
        )
    return record


def current_statements(project_id: str, generation: str):
    """Select statements from complete scans in the current coverage schema."""
    scan, statement = CoverageScan, CoverageStatement
    return (
        select(statement, scan.observed_at_ns)
        .join(
            scan,
            (scan.project_id == statement.project_id)
            & (scan.generation == statement.generation)
            & (scan.doc_ref == statement.doc_ref)
            & (scan.unit_ref == statement.unit_ref),
        )
        .where(
            statement.project_id == project_id,
            statement.generation == generation,
            scan.complete.is_(True),
            scan.manifest_version == STATEMENT_MANIFEST_SCHEMA,
        )
    )


def read_report(
    project: project_context.ProjectContext, category: str | None
) -> CoverageReport:
    report, _ = read_report_with_unscanned(project, category)
    return report


_COVERAGE_INVENTORY = DOCUMENT_UNITS + (
    "RETURN d.ref AS doc_ref, d.category AS category, collect(unit) AS units"
)
_COVERAGE_EVIDENCE = """
MATCH (e:SDAEvidence {generation:$generation, project_id:$project_id})
WHERE $category IS NULL OR e.category = $category
RETURN e.category AS category,
       sum(CASE WHEN e.status = 'missing' THEN 1 ELSE 0 END) AS missing,
       count(DISTINCT CASE WHEN e.status = 'drifted' THEN
           [e.doc_ref, e.section_ref] END) AS drifted
"""
_COVERAGE_OWNERS = """
MATCH (owner:SDAEntity {generation:$generation})
WHERE owner.ref IN $refs
MATCH (owner)-[:HAS_EVIDENCE]->(e:SDAEvidence {
    generation:$generation, project_id:$project_id
})
RETURN owner.ref AS ref, collect(DISTINCT e.category) AS categories
"""


def _read_admission_graph(graph, params, refs):
    # Read the graph inputs used by D11 in one storage round trip.
    query = f"""CALL {{ {_COVERAGE_INVENTORY} }}
    RETURN 'inventory' AS kind, doc_ref, category, units, null AS missing,
           null AS drifted, null AS ref, null AS categories
    UNION ALL
    CALL {{ {_COVERAGE_EVIDENCE} }}
    RETURN 'evidence' AS kind, null AS doc_ref, category, null AS units, missing,
           drifted, null AS ref, null AS categories
    UNION ALL
    CALL {{ {_COVERAGE_OWNERS} }}
    RETURN 'owners' AS kind, null AS doc_ref, null AS category, null AS units,
           null AS missing, null AS drifted, ref, categories
    """
    rows = knowledge.execute(graph, query, {**params, "refs": refs})
    grouped = defaultdict(list)
    for row in rows:
        grouped[row.get("kind", "inventory")].append(row)
    return grouped["inventory"], grouped["evidence"], grouped["owners"]


def read_report_with_unscanned(
    project: project_context.ProjectContext,
    category: str | None,
    *,
    db=None,
    admission_only=False,
    admission_graph=None,
) -> tuple[CoverageReport, dict[str, list[tuple[str, str | None]]]]:
    params = {
        "project_id": project.project_id,
        "generation": project.generation,
        "category": category,
        "categories": None,
        "doc_path": None,
    }
    graph = knowledge.read_graph(project.values)
    scope = {"project_id": project.project_id, "generation": project.generation}
    own_session = db is None
    with sessions()() if own_session else nullcontext(db) as report_db:
        if own_session:
            report_db.execute(text("BEGIN"))
        scans = {
            (row.doc_ref, row.unit_ref): []
            for row in report_db.scalars(
                select(CoverageScan).filter_by(
                    **scope, complete=True, manifest_version=STATEMENT_MANIFEST_SCHEMA
                )
            )
        }
        for row, _ in report_db.execute(current_statements(**scope)):
            scans[row.doc_ref, row.unit_ref].append(
                (row.statement_key, row.disposition)
            )
        warnings = report_db.scalar(
            select(Build.stale_overrides)
            .filter_by(**scope, status="succeeded")
            .order_by(Build.id.desc())
            .limit(1)
        )
        manifest = _read_statement_manifest(report_db, project.project_id)
        manifest_commit = report_db.scalar(
            select(Build.source_commit)
            .filter_by(**scope, status="succeeded")
            .order_by(Build.id.desc())
            .limit(1)
        )
    refs = [
        f"{warning['kind']}:{warning['key']}"
        for warning in json.loads(warnings or "[]")
    ]
    if admission_only:
        key = (project.project_id, project.generation, category, tuple(refs))
        if admission_graph is not None and key in admission_graph:
            inventory, evidence, owners = admission_graph[key]
        else:
            inventory, evidence, owners = _read_admission_graph(graph, params, refs)
            if admission_graph is not None:
                admission_graph[key] = (inventory, evidence, owners)
    else:
        inventory = knowledge.execute(graph, _COVERAGE_INVENTORY, params)
        evidence = knowledge.execute(graph, _COVERAGE_EVIDENCE, params)
        owners = (
            knowledge.execute(graph, _COVERAGE_OWNERS, {**params, "refs": refs})
            if refs
            else []
        )
    documents = {row["doc_ref"]: (row["category"], row["units"]) for row in inventory}
    manifest_categories = {
        name: {
            key: entry.get("disposition", "deferred")
            for key, entry in entries.items()
            if isinstance(entry, dict)
        }
        for name, entries in (manifest.get("statements") or {}).items()
        if category in (None, name) and isinstance(entries, dict)
    }
    categories = defaultdict(
        CategoryCoverage, summarize(documents, scans, manifest_categories)
    )
    for row in evidence:
        health = categories[row["category"] or "_unattributed"].health
        health.missing_evidence = row["missing"]
        health.drifted_sections = row["drifted"]
    ownership = {row["ref"]: row["categories"] for row in owners}
    for ref in refs:
        for source_category in ownership.get(ref) or ["_unattributed"]:
            if category in (None, source_category):
                categories[source_category].health.stale_overrides += 1
    if not admission_only:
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
        complete, unresolved = discovery_context.backfill_health(graph, project)
        for source_category in unresolved:
            if category in (None, source_category):
                categories.setdefault(source_category, CategoryCoverage())
        if complete:
            for source_category, summary in categories.items():
                summary.health.needs_reconciliation = unresolved.get(source_category, 0)
    if category is not None:
        categories.setdefault(category, CategoryCoverage())
    required_units = {
        (doc_ref, unit) for doc_ref, (_, units) in documents.items() for unit in units
    }
    unscanned = defaultdict(list)
    for doc_ref, (name, units) in documents.items():
        unscanned[name].extend(
            (doc_ref, unit) for unit in units or [None] if (doc_ref, unit) not in scans
        )
    report = CoverageReport(
        **scope,
        categories=dict(categories),
        statement_manifest_version=statement_manifest_version(manifest),
        statement_manifest_commit=manifest_commit,
        complete_scan_rounds=complete_scan_rounds(manifest, required_units),
    )
    return report, dict(unscanned)


def retention_approval(project_id: str, chunk: dict, statement: str) -> str | None:
    """Find a human-approved Markdown revision containing the retained statement."""
    if statement not in chunk["content"]:
        return None
    with sessions()() as db:
        rows = db.execute(
            select(CorrectionProposal.id, CorrectionProposal.gate_report)
            .filter_by(
                project_id=project_id,
                target=chunk["document_ref"],
                status="approved",
                source="manual",
                auto_applied=False,
                target_kind="document",
            )
            .where(
                CorrectionProposal.reviewer_id.is_not(None),
                CorrectionProposal.patch.contains(statement, autoescape=True),
            )
            .order_by(CorrectionProposal.reviewed_at.desc(), CorrectionProposal.id)
        )
        expected = {
            "disposition": "retain_in_document",
            "section_ref": chunk["section_ref"],
            "statement": statement,
        }
        return next(
            (
                approval_id
                for approval_id, report in rows
                if trigger_evidence(report).get("coverage_retention") == expected
            ),
            None,
        )


def _disposition(draft) -> Disposition | None:
    details = draft.evidence["reconciliation"]
    if draft.decision == "rejected" or not details.get("source_quote"):
        return None
    action = details["action"]
    if action == "retain":
        return "kept_in_doc" if details.get("approval_id") else "no_slot"
    if action == "noop":
        if details.get("definition_basis") == "published":
            if details.get("definition_version") and details.get("definition_quote"):
                return "expressed"
            return None
        if details.get("definition_basis") in {"source_override", "pending_proposal"}:
            return "deferred"
    if action == "conflict" or details.get("coverage_disposition") == "conflict":
        return "conflict"
    if action in {"create", "update", "defer"}:
        return "deferred"
    return None


class ScanPage:
    """Collect complete units across the model batches of one source page."""

    def __init__(
        self, chunks: list[dict], observed_at_ns: int, round_id: str | None = None
    ):
        self.observed_at_ns = observed_at_ns
        self.round_id = round_id
        self.chunks = {chunk["chunk_ref"]: chunk for chunk in chunks}
        self.remaining = Counter(chunk["chunk_ref"] for chunk in chunks)
        self.statements: dict[str, list[dict]] = defaultdict(list)

    def observe(self, batch, proposals, drafts, incomplete: set[str]) -> None:
        if any(
            not isinstance(item, dict) or "action" not in item for item in proposals
        ):
            return
        by_unit: dict[str, list[dict]] = defaultdict(list)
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

    def observations(self, *, invalidate: bool = False):
        complete = {
            unit: sorted(
                statements,
                key=lambda row: -_DISPOSITION_PRIORITY[row["disposition"]],
            )
            for unit, statements in self.statements.items()
            if self.remaining[unit] == 0
        }
        return [
            (chunk, complete.get(unit))
            for unit, chunk in self.chunks.items()
            if unit in complete or invalidate
        ]

    def save(
        self, project_id: str, generation: str, *, invalidate: bool = False
    ) -> None:
        observations = self.observations(invalidate=invalidate)
        if observations:
            record_batch(
                project_id,
                generation,
                self.observed_at_ns,
                observations,
                round_id=self.round_id,
            )


def definition_refs(graph, project: project_context.ProjectContext, batch) -> list[str]:
    """Offer bounded published definition candidates before legacy evidence backfill."""
    rows = knowledge.execute(
        graph,
        """
        MATCH (owner:SDAEntity {generation:$generation})
        WHERE owner:SDAConcept OR owner:SDAMetricDefinition
        WITH owner, EXISTS {
            MATCH (owner)-[:HAS_EVIDENCE]->(e:SDAEvidence {
                generation:$generation, project_id:$project_id
            })
            WHERE e.doc_ref IN $documents AND e.status = 'fresh'
        } AS bound
        WHERE bound OR any(alias IN [owner.name] + coalesce(owner.synonyms, [])
            WHERE trim(alias) <> '' AND $content CONTAINS toLower(trim(alias)))
        RETURN owner.ref AS ref
        ORDER BY bound DESC, owner.ref LIMIT 20
        """,
        {
            "generation": project.generation,
            "project_id": project.project_id,
            "documents": list({chunk["document_ref"] for chunk in batch}),
            "content": "\n".join(chunk["content"] for chunk in batch).lower(),
        },
    )
    return [row["ref"] for row in rows]
