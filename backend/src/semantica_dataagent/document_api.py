"""Knowledge category and document browsing for REST and MCP."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from . import knowledge, project_context
from .auth import current_user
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


def list_categories(project_id=None) -> list[dict]:
    values = (
        knowledge.settings()
        if project_id in (None, project_context.DEFAULT_PROJECT_ID)
        else knowledge.settings(project_id)
    )
    project = project_context.from_values(values)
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
) -> dict:
    if section is not None and section_ref is not None:
        raise ValueError("Specify either section or section_ref")
    values = (
        knowledge.settings()
        if project_id in (None, project_context.DEFAULT_PROJECT_ID)
        else knowledge.settings(project_id)
    )
    project = project_context.from_values(values)
    rows = knowledge.execute(
        knowledge.read_graph(values),
        """MATCH (d:SDAEntity:SDADocument {generation:$generation, ref:$ref})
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
        },
    )
    if not rows:
        raise ValueError("Document not found")
    doc = rows[0]["doc"]
    sections = rows[0].get("sections", [])
    if section_ref is not None:
        if not sections:
            raise ValueError("Section instance not found")
        instance = sections[0]
        first, last = instance["line_start"], instance["line_end"]
        lines = source_lines(doc["content"])
    else:
        lines = doc["content"].splitlines()
        start, last = (
            (0, len(lines)) if section is None else section_range(lines, section)
        )
        first = start + 1
    result = {
        "ref": doc["ref"],
        "category": doc["category"],
        "path": doc["path"],
        "content": section_body(lines, first, last),
        "start_line": first,
        "end_line": last,
        "generated": doc.get("generated", False),
    }
    if section is None:
        result["sections"] = sections
    return result


def read_category_index(category: str, project_id=None) -> dict:
    from .markdown import doc_ref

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
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get(
    "/api/v1/document", response_model=DocumentView, response_model_exclude_unset=True
)
def document_route(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
    doc_id: str,
    section: str | None = None,
    section_ref: Annotated[
        str | None, Query(description="Instance ref from the document's sections list")
    ] = None,
):
    """Read a published document or a source-line range from its section table."""
    if section is not None and section_ref is not None:
        raise HTTPException(
            status_code=422, detail="Specify either section or section_ref"
        )
    try:
        return read_document(doc_id, section, scope.project_id, section_ref=section_ref)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
