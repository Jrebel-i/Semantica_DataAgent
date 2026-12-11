"""Knowledge category and document browsing for REST and MCP."""

from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import unquote

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select

from . import knowledge, migration_category_state, project_context
from .api_time import UtcDatetime
from .auth import Requester, current_requester, current_user
from .db import MigrationManifest, MigrationObligation, sessions
from .document_coexistence import (
    DocumentCoexistence,
    compare_document,
    current_projections,
)
from .document_migration_results import (
    DocumentMigrationState,
    derive_migration_state,
    document_batches,
)
from .knowledge_refs import (
    entries_from_data,
    knowledge_ref,
    knowledge_reference_index,
    parse_ref,
    resolve_knowledge_ref,
)
from .markdown import section_body, section_instances, section_range, source_lines
from .project_api import project_permission_scope
from .project_context import ProjectContext
from .provenance import read_graph_provenance
from .reading_view import render_document_view

router = APIRouter()


MigrationState = Literal["pending", "scanned", "settled"]


class DocumentSummary(BaseModel):
    ref: str
    path: str
    coexistence: DocumentCoexistence | None = None
    migration_state: MigrationState = "pending"
    migration_status: DocumentMigrationState | None = None
    state: dict | None = None
    last_migrated_at: UtcDatetime | None = None
    migration_task_id: str | None = None
    size_bytes: int | None = None
    updated_at: UtcDatetime | None = None
    section_count: int | None = None


class CategoryView(BaseModel):
    ref: str
    name: str
    description: str
    documents: list[DocumentSummary]


class SectionView(BaseModel):
    ref: str
    doc_ref: str
    section_path: list[str]
    section_ordinal: int
    line_start: int
    line_end: int
    anchor_sha256: str


class DocumentView(BaseModel):
    ref: str
    category: str
    path: str
    content: str
    content_sha256: str
    start_line: int
    end_line: int
    generated: bool
    sections: list[SectionView] | None = None
    doc_ref: str | None = None
    knowledge_ref: str | None = None
    knowledge_refs: list[str] | None = None
    knowledge: list[dict] | None = None
    state: dict | None = None
    coexistence: DocumentCoexistence | None = None
    migration_state: MigrationState = "pending"


def document_migration_states(
    project: ProjectContext, refs: set[str]
) -> dict[str, MigrationState]:
    """Derive document states from retained valid obligations and current admission."""
    if not refs:
        return {}
    with sessions()() as db:
        obligations = db.execute(
            select(MigrationObligation.doc_ref, MigrationObligation.category)
            .join(
                MigrationManifest,
                MigrationManifest.snapshot_id == MigrationObligation.snapshot_id,
            )
            .where(
                MigrationObligation.project_id == project.project_id,
                MigrationManifest.project_id == project.project_id,
                MigrationManifest.state != "abandoned",
                MigrationObligation.doc_ref.in_(refs),
            )
        ).all()
        if not obligations:
            return {}
        states = migration_category_state.category_states(db, project.project_id)
        adopted = {
            name for name, entry in states.items() if entry["state"] == "adopted"
        }
        admitted = (
            migration_category_state.admitted_categories(
                db, project, project.generation
            )
            if adopted
            else frozenset()
        )
        result: dict[str, MigrationState] = {}
        for ref, category in obligations:
            if ref not in result:
                result[ref] = "scanned"
            if category in adopted and category in admitted:
                result[ref] = "settled"
        return result


def _discovery_project(project_id) -> ProjectContext:
    project = project_context.from_values(knowledge._project_settings(project_id))
    if project.retrieval_mode == "structured":
        raise project_context.RetrievalForbidden("Category discovery is disabled")
    return project


def _source_file_metadata(
    project: ProjectContext, category: str, path: str
) -> dict[str, object]:
    """Read size and modification time from the source Markdown file."""
    directory = project.source_directory_value
    if directory is None:
        return {}
    try:
        stat = (Path(directory) / "knowledge" / category / path).stat()
    except OSError:
        return {}
    return {
        "size_bytes": stat.st_size,
        "updated_at": datetime.fromtimestamp(stat.st_mtime, UTC),
    }


def list_categories(project_id=None, *, include_coexistence: bool = True) -> list[dict]:
    project = _discovery_project(project_id)
    values = project.values
    rows = knowledge.execute(
        knowledge.read_graph(values),
        """MATCH (c:SDACategory {generation:$generation})
        OPTIONAL MATCH (c)-[:HAS_DOCUMENT]->(d:SDADocument {generation:$generation})
        WITH c, d, size([(d)-[:HAS_SECTION]->(s:SDASection {generation:$generation}) | s.ref]) AS section_count
        RETURN c.name AS name, c.ref AS ref,
               collect(d {.*, section_count: section_count}) AS docs
        ORDER BY name""",
        {"generation": project.generation},
    )
    projections = (
        current_projections(
            project.source_directory_value,
            {doc["ref"] for row in rows for doc in row["docs"] if doc},
        )
        if include_coexistence
        else {}
    )
    result = []
    for row in rows:
        docs = sorted(
            (d for d in row["docs"] if d),
            key=lambda item: (item.get("path") or "", item.get("ref") or ""),
        )
        index = next((d for d in docs if d["path"] == "index.md"), {})
        description = next(
            (
                line.strip()
                for line in index.get("content", "").splitlines()
                if line.strip() and not line.startswith("#")
            ),
            "",
        )
        result.append(
            {
                "name": row["name"],
                "ref": row["ref"],
                "description": description,
                "documents": [
                    {
                        "ref": d["ref"],
                        "path": d["path"],
                        "section_count": d.get("section_count"),
                        "state": _document_state(d),
                        "size_bytes": None,
                        "updated_at": None,
                        **_source_file_metadata(project, row["name"], d["path"]),
                        **(
                            {"coexistence": compare_document(d, projections)}
                            if include_coexistence
                            else {}
                        ),
                    }
                    for d in docs
                    if d["path"] != "index.md"
                ],
            }
        )
    return result


def _document_state(document: dict) -> dict | None:
    state = read_graph_provenance({"state": document.get("state")})["state"]
    entries = entries_from_data(document)
    return state or (entries[0].get("state") if len(entries) == 1 else None)


def _batch_summaries(project_id: str, refs: set[str]):
    latest = {}
    active = {}
    finished = {}
    if not refs:
        return latest, finished, {}
    with sessions()() as db:
        for ref, run, task, members in document_batches(db, project_id, refs):
            outcome = members.outcome(ref, run.status)
            if outcome == "skipped":
                continue
            latest.setdefault(ref, (run.task_id, outcome))
            if outcome in ("queued", "running"):
                active.setdefault(ref, (run.task_id, outcome))
            if task.finished_at is not None and (
                ref not in finished or task.finished_at > finished[ref]
            ):
                finished[ref] = task.finished_at
        latest.update(active)
        statuses = {}
        task_ids = {
            task_id for task_id, outcome in latest.values() if outcome == "succeeded"
        }
        if task_ids:
            for ref, snapshot_id, status in db.execute(
                select(
                    MigrationObligation.doc_ref,
                    MigrationObligation.snapshot_id,
                    MigrationObligation.status,
                ).where(
                    MigrationObligation.project_id == project_id,
                    MigrationObligation.snapshot_id.in_(task_ids),
                )
            ):
                if ref in latest and latest[ref][0] == snapshot_id:
                    statuses.setdefault(ref, []).append(status)
    return latest, finished, statuses


class DocumentNotFound(ValueError):
    """The requested document does not exist in the readable generation."""


def list_documents(category: str | None = None, project_id=None) -> list[dict]:
    """List visible documents in the current readable generation without content."""
    values = (
        knowledge.settings()
        if project_id in (None, project_context.DEFAULT_PROJECT_ID)
        else knowledge.settings(project_id)
    )
    project = project_context.from_values(values)
    decision = migration_category_state.read_policy(project, category=None)
    if decision.generation is None:
        raise migration_category_state.NoReadableGeneration()
    if project.generation != decision.generation:
        values = project_context.with_generation(values, decision.generation)
    rows = knowledge.execute(
        knowledge.read_graph(values),
        """MATCH (d:SDAEntity:SDADocument {generation:$generation})
        RETURN d { .ref, .path, .category, .generated } AS doc
        ORDER BY d.category, d.path, d.ref""",
        {"generation": decision.generation},
    )
    return [
        {
            "ref": doc["ref"],
            "path": doc["path"],
            "category": doc["category"],
            "generated": bool(doc.get("generated")),
        }
        for row in rows
        if (doc := row["doc"])
        and (category is None or doc.get("category") == category)
        and decision.document_visible(doc)
    ]


def read_document(
    doc_id: str,
    section: str | None = None,
    project_id=None,
    *,
    section_ref: str | None = None,
    rev: str | None = None,
    evidence_token: str | None = None,
    subject: str | None = None,
    include_coexistence: bool = True,
    persist_policy: bool = True,
    expected_purpose: project_context.ReadPurpose = "runtime",
) -> dict:
    """Read a document by its legacy ``document:`` ref or structured ref."""
    if section is not None and section_ref is not None:
        raise ValueError("Specify either section or section_ref")
    values = (
        knowledge.settings()
        if project_id in (None, project_context.DEFAULT_PROJECT_ID)
        else knowledge.settings(project_id)
    )
    project = project_context.from_values(values)
    decision = migration_category_state.read_policy(
        project, category=None, persist=persist_policy
    )
    if decision.generation is None:
        raise migration_category_state.NoReadableGeneration()
    if project.generation != decision.generation:
        values = project_context.with_generation(values, decision.generation)
        project = project_context.from_values(values)
    structured = project.retrieval_mode == "structured"
    knowledge_ref = doc_id if doc_id.startswith("knowledge:") else ""
    allowed_evidence = evidence_token is not None
    if allowed_evidence and (
        section is not None
        or not project_context.valid_evidence_token(
            project,
            subject,
            doc_id,
            section_ref,
            evidence_token,
            expected_purpose=expected_purpose,
        )
    ):
        raise project_context.RetrievalForbidden("A signed section is required")
    rollout = sorted(project.active_structured_categories) if structured else []
    if structured and not allowed_evidence:
        raise project_context.RetrievalForbidden("A signed section is required")
    if rev is not None:
        historical = _read_requested_revision(
            project,
            doc_id,
            rev,
            section,
            section_ref,
            allowed_evidence,
            structured=structured,
            rollout=rollout,
        )
        if historical is not None:
            return render_document_view(historical)
        if structured:
            raise project_context.RetrievalForbidden("A signed section is required")
        raise ValueError(f"{doc_id}: unknown revision {rev!r}")
    rows = knowledge.execute(
        knowledge.read_graph(values),
        """MATCH (d:SDAEntity:SDADocument {generation:$generation})
        WHERE (d.ref = $ref OR ($knowledge_ref <> '' AND
              (d.knowledge_ref = $knowledge_ref OR
               $knowledge_ref IN coalesce(d.knowledge_refs, []))))
          AND (NOT $structured OR $allowed_evidence OR
              (d.path <> 'index.md' AND d.category IS NOT NULL AND NOT d.category IN $rollout)
          )
        OPTIONAL MATCH (d)-[:HAS_SECTION]->(s:SDASection {generation:$generation})
        WHERE $include_sections AND ($section_ref IS NULL OR s.ref = $section_ref)
        WITH d, s ORDER BY s.line_start
        RETURN properties(d) AS doc, collect(s {
            .ref, .doc_ref, .section_path, .section_ordinal,
            .line_start, .line_end, .anchor_sha256
        }) AS sections""",
        {
            "generation": project.generation,
            "ref": doc_id,
            "knowledge_ref": knowledge_ref,
            "section_ref": section_ref,
            "include_sections": section is None,
            "structured": structured,
            "allowed_evidence": allowed_evidence,
            "rollout": rollout,
        },
    )
    rows = sorted(
        (row for row in rows if decision.document_visible(row["doc"])),
        key=lambda row: (
            (row.get("doc") or {}).get("ref") or "",
            (row.get("doc") or {}).get("path") or "",
        ),
    )
    if not rows:
        if knowledge_ref:
            historical = _read_source_document(
                project,
                doc_id,
                section,
                section_ref,
                allowed_evidence,
                structured=structured,
                rollout=rollout,
            )
            if historical is not None:
                return render_document_view(historical)
        if structured:
            raise project_context.RetrievalForbidden("A signed section is required")
        raise DocumentNotFound("Document not found")
    doc = rows[0]["doc"]
    sections = rows[0].get("sections", [])
    if section is not None:
        lines = doc["content"].splitlines()
        start, last = section_range(lines, section)
        first = start + 1
    else:
        lines = source_lines(doc["content"])
        first, last = 1, len(lines)
    if section_ref is not None:
        if not sections:
            raise ValueError("Section instance not found")
        instance = sections[0]
        first, last = instance["line_start"], instance["line_end"]
    result = {
        "ref": doc_id if knowledge_ref else doc["ref"],
        "category": doc["category"],
        "path": doc["path"],
        "content": section_body(lines, first, last),
        "start_line": first,
        "end_line": last,
        "generated": doc.get("generated", False),
    }
    entries = entries_from_data(doc)
    if entries:
        result["doc_ref"] = doc["ref"]
        result["knowledge"] = entries
        result["knowledge_refs"] = [item["ref"] for item in entries]
        match = next(
            (
                item
                for item in entries
                if knowledge_ref and item["ref"] == knowledge_ref
            ),
            entries[0] if len(entries) == 1 else None,
        )
        if match is not None:
            result["knowledge_ref"] = match["ref"]
            if match.get("state"):
                result["state"] = match["state"]
    if include_coexistence and not structured:
        coexistence = compare_document(
            doc, current_projections(project.source_directory_value, {doc["ref"]})
        )
        if coexistence is not None:
            result["coexistence"] = coexistence
    if section is None and not allowed_evidence:
        result["sections"] = sections
    return render_document_view(result)


def _read_requested_revision(
    project: ProjectContext,
    doc_id: str,
    rev: str,
    section: str | None,
    section_ref: str | None,
    allowed_evidence: bool,
    *,
    structured: bool,
    rollout: list[str],
) -> dict | None:
    """Resolve ``?rev=`` against the structured entry's immutable history."""
    try:
        root = project.source_directory
    except (KeyError, TypeError, ValueError):
        return None
    if doc_id.startswith("knowledge:"):
        parsed = parse_ref(doc_id)
        if parsed.rev is not None and parsed.rev != rev:
            raise ValueError(f"{doc_id}: conflicting requested revision {rev!r}")
        candidates = [knowledge_ref(parsed.id, rev)]
    else:
        entries = knowledge_reference_index(root)["by_document"].get(doc_id, [])
        candidates = sorted(
            {
                item["ref"]
                for item in entries
                if item.get("rev") == rev and item.get("ref")
            }
        )
    for candidate in candidates:
        result = _read_source_document(
            project,
            candidate,
            section,
            section_ref,
            allowed_evidence,
            structured=structured,
            rollout=rollout,
        )
        if result is not None:
            result["ref"] = doc_id
            return result
    return None


def _read_source_document(
    project: ProjectContext,
    doc_id: str,
    section: str | None,
    section_ref: str | None,
    allowed_evidence: bool,
    *,
    structured: bool,
    rollout: list[str],
) -> dict | None:
    """Restore a structured entry, including a superseded revision, from source."""
    try:
        root = project.source_directory
    except (KeyError, TypeError, ValueError):
        return None
    try:
        resolved = resolve_knowledge_ref(root, doc_id)
    except (KeyError, ValueError):
        return None
    if resolved.content is None:
        return None
    document_ref = resolved.document_ref
    if document_ref:
        parsed = parse_ref(document_ref)
        category, _, path = parsed.id.partition("/")
        category, path = unquote(category), unquote(path)
    else:
        category, _, path = resolved.source.partition("/")
    if (
        structured
        and not allowed_evidence
        and (path == "index.md" or not category or category in rollout)
    ):
        return None
    lines = source_lines(resolved.content)
    instances = (
        section_instances(document_ref, resolved.content) if document_ref else []
    )
    sections = [
        {
            **asdict(instance),
            "ref": instance.ref,
            "section_path": list(instance.section_path),
        }
        for instance in instances
    ]
    if section is not None:
        start, last = section_range(lines, section)
        first = start + 1
    else:
        first, last = 1, len(lines)
    if section_ref is not None:
        instance = next((item for item in instances if item.ref == section_ref), None)
        if instance is None:
            raise ValueError("Section instance not found")
        first, last = instance.line_start, instance.line_end
    result = {
        "ref": doc_id,
        "category": category,
        "path": path,
        "content": section_body(lines, first, last),
        "start_line": first,
        "end_line": last,
        "generated": True,
        "knowledge": [resolved.to_dict()],
        "knowledge_ref": resolved.ref,
        "knowledge_refs": [resolved.ref],
        "state": resolved.state,
    }
    if document_ref:
        result["doc_ref"] = document_ref
    if section is None and not allowed_evidence:
        result["sections"] = sections
    return result


def read_category_index(category: str, project_id=None) -> dict:
    from .markdown import doc_ref

    _discovery_project(project_id)
    return read_document(
        doc_ref(category, "index.md"), project_id=project_id, include_coexistence=False
    )


@router.get("/api/v1/categories", response_model=list[CategoryView])
def categories_route(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
):
    result = list_categories(scope.project_id)
    refs = {doc["ref"] for category in result for doc in category["documents"]}
    states = document_migration_states(scope, refs)
    latest, finished, statuses = _batch_summaries(scope.project_id, refs)
    for category in result:
        for doc in category["documents"]:
            ref = doc["ref"]
            legacy_state = states.get(ref, "pending")
            task_id, outcome = latest.get(ref, (None, None))
            retired = (doc.get("state") or {}).get("lifecycle") == "retired"
            doc["migration_state"] = legacy_state
            doc["migration_status"] = (
                derive_migration_state(outcome, statuses.get(ref, []), retired=retired)
                if outcome is not None or retired
                else legacy_state
            )
            doc["last_migrated_at"] = finished.get(ref)
            doc["migration_task_id"] = task_id
    return result


@router.get("/api/v1/category-index", response_model=DocumentView)
def index_route(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
    category: str,
):
    try:
        return read_category_index(category, scope.project_id)
    except project_context.RetrievalForbidden:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get(
    "/api/v1/document", response_model=DocumentView, response_model_exclude_unset=True
)
def document_route(
    requester: Annotated[Requester, Depends(current_requester)],
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
    doc_id: str,
    section: str | None = None,
    section_ref: Annotated[
        str | None, Query(description="Instance ref from the document's sections list")
    ] = None,
    rev: Annotated[
        str | None,
        Query(description="Immutable knowledge revision to render from history"),
    ] = None,
    evidence_token: Annotated[str | None, Header(alias="X-Dataagent-Evidence")] = None,
):
    """Read a published document or a source-line range from its section table."""
    if section is not None and section_ref is not None:
        raise HTTPException(
            status_code=422, detail="Specify either section or section_ref"
        )
    try:
        result = read_document(
            doc_id,
            section,
            scope.project_id,
            section_ref=section_ref,
            rev=rev,
            evidence_token=evidence_token,
            subject=project_context.evidence_subject(requester),
            expected_purpose="runtime",
        )
        ref = result.get("doc_ref") or result["ref"]
        result["migration_state"] = document_migration_states(scope, {ref}).get(
            ref, "pending"
        )
        return result
    except project_context.RetrievalForbidden:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
