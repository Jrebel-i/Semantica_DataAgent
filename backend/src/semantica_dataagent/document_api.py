"""Knowledge category and document browsing for REST and MCP."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel

from . import knowledge, project_context
from .auth import Requester, current_requester, current_user
from .markdown import section_body, section_range, source_lines
from .project_api import project_permission_scope
from .project_context import ProjectContext

router = APIRouter()


class DocumentSummary(BaseModel):
    ref: str
    path: str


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
    start_line: int
    end_line: int
    generated: bool
    sections: list[SectionView] | None = None


def _discovery_project(project_id) -> ProjectContext:
    project = project_context.from_values(knowledge._project_settings(project_id))
    if project.retrieval_mode == "structured":
        raise project_context.RetrievalForbidden("Category discovery is disabled")
    return project


def list_categories(project_id=None) -> list[dict]:
    project = _discovery_project(project_id)
    values = project.values
    rows = knowledge.execute(
        knowledge.read_graph(values),
        """MATCH (c:SDACategory {generation:$generation})
        OPTIONAL MATCH (c)-[:HAS_DOCUMENT]->(d:SDADocument {generation:$generation})
        RETURN c.name AS name, c.ref AS ref, collect(properties(d)) AS docs ORDER BY name""",
        {"generation": project.generation},
    )
    result = []
    for row in rows:
        docs = [d for d in row["docs"] if d]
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
                    {"ref": d["ref"], "path": d["path"]}
                    for d in docs
                    if d["path"] != "index.md"
                ],
            }
        )
    return result


def read_document(
    doc_id: str,
    section: str | None = None,
    project_id=None,
    *,
    section_ref: str | None = None,
    evidence_token: str | None = None,
    subject: str | None = None,
) -> dict:
    if section is not None and section_ref is not None:
        raise ValueError("Specify either section or section_ref")
    values = (
        knowledge.settings()
        if project_id in (None, project_context.DEFAULT_PROJECT_ID)
        else knowledge.settings(project_id)
    )
    project = project_context.from_values(values)
    structured = project.retrieval_mode == "structured"
    allowed_evidence = (
        structured
        and section is None
        and project_context.valid_evidence_token(
            project, subject, doc_id, section_ref, evidence_token
        )
    )
    rollout = sorted(project.active_structured_categories) if structured else []
    if (
        structured
        and not allowed_evidence
        and (not rollout or evidence_token is not None)
    ):
        raise project_context.RetrievalForbidden("A signed section is required")
    rows = knowledge.execute(
        knowledge.read_graph(values),
        """MATCH (d:SDAEntity:SDADocument {generation:$generation, ref:$ref})
        WHERE NOT $structured OR $allowed_evidence OR
              (d.path <> 'index.md' AND d.category IS NOT NULL AND NOT d.category IN $rollout)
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
            "section_ref": section_ref,
            "include_sections": section is None,
            "structured": structured,
            "allowed_evidence": allowed_evidence,
            "rollout": rollout,
        },
    )
    if not rows:
        if structured:
            raise project_context.RetrievalForbidden("A signed section is required")
        raise ValueError("Document not found")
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
        "ref": doc["ref"],
        "category": doc["category"],
        "path": doc["path"],
        "content": section_body(lines, first, last),
        "start_line": first,
        "end_line": last,
        "generated": doc.get("generated", False),
    }
    if section is None and not allowed_evidence:
        result["sections"] = sections
    return result


def read_category_index(category: str, project_id=None) -> dict:
    from .markdown import doc_ref

    _discovery_project(project_id)
    return read_document(doc_ref(category, "index.md"), project_id=project_id)


@router.get("/api/v1/categories", response_model=list[CategoryView])
def categories_route(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
):
    return list_categories(scope.project_id)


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
    evidence_token: Annotated[str | None, Header(alias="X-Dataagent-Evidence")] = None,
):
    """Read a published document or a source-line range from its section table."""
    if section is not None and section_ref is not None:
        raise HTTPException(
            status_code=422, detail="Specify either section or section_ref"
        )
    try:
        return read_document(
            doc_id,
            section,
            scope.project_id,
            section_ref=section_ref,
            evidence_token=evidence_token,
            subject=project_context.evidence_subject(requester),
        )
    except project_context.RetrievalForbidden:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
