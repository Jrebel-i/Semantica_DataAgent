"""Table knowledge REST endpoints and MCP tools."""

import base64
import binascii
import hashlib
import json
from typing import Annotated, ClassVar, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from . import knowledge, project_context
from .adjudications import Adjudication, read_adjudications
from .auth import Requester, current_requester
from .db import sessions
from .project_api import project_permission_scope
from .project_context import DEFAULT_PROJECT_ID, ProjectContext
from .provenance import (
    EntryFingerprints,
    Provenance,
    attribute_sources,
    read_graph_provenance,
)
from .semantic_overrides import StructureProvenance

router = APIRouter()


class FieldView(StructureProvenance):
    ref: str | None = Field(default=None, exclude_if=lambda value: value is None)
    provenance: Provenance | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Source layer and evidence by attribute name.",
    )
    fingerprints: EntryFingerprints | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    name: str
    display_name: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    type: str
    comment: str
    partition: bool
    synonyms: list[str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    instructions: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    dimension_count: int | None = None
    dimension_too_many: bool | None = None
    dimension_samples: list[str] | None = None

    @model_validator(mode="before")
    @classmethod
    def _attribute_sources(cls, value):
        if not isinstance(value, dict):
            return value
        field = read_graph_provenance(value)
        if "provenance" not in field and field.get("origin"):
            # Builds published before the attribute extension only stored entity sources.
            observable = {"class", "origin", "verified_by_human", *cls.model_fields}
            legacy = {
                key: value
                for key, value in field.items()
                if key in observable and key != "ref"
            }
            field["provenance"] = {"attributes": attribute_sources("field", legacy)}
        return field


class _OmitOptionalResponseFields(BaseModel):
    omit_when_none: ClassVar[frozenset[str]] = frozenset()

    @model_serializer(mode="wrap")
    def serialize_optional_fields(self, handler: SerializerFunctionWrapHandler):
        result = handler(self)
        return {
            key: value
            for key, value in result.items()
            if key not in self.omit_when_none or value is not None
        }


class DocumentLink(_OmitOptionalResponseFields):
    model_config = ConfigDict(exclude_none=True)
    omit_when_none = frozenset({"generated"})

    ref: str
    path: str
    category: str
    generated: bool | None = None


class DocumentEvidence(BaseModel):
    doc_ref: str
    section_ref: str
    evidence_token: str | None = None


class RelationshipLink(StructureProvenance):
    name: str
    ref: str
    from_table: str
    from_columns: list[str]
    to_table: str
    to_columns: list[str]
    description: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    instructions: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class TableSummary(_OmitOptionalResponseFields, StructureProvenance):
    model_config = ConfigDict(exclude_none=True)
    omit_when_none = frozenset({"catalog"})

    catalog: str | None = None
    name: str
    database: str
    comment: str
    ref: str
    field_count: int
    document_count: int = Field(description="Count of visible linked documents.")
    has_partition: bool


class TableView(_OmitOptionalResponseFields, StructureProvenance):
    model_config = ConfigDict(exclude_none=True)
    omit_when_none = frozenset({"catalog", "relationships"})

    display_name: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    catalog: str | None = None
    name: str
    database: str
    comment: str
    ref: str
    synonyms: list[str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    instructions: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    fields: list[FieldView]
    documents: list[DocumentLink | DocumentEvidence]
    relationships: list[RelationshipLink] | None = None


@router.get("/api/v1/adjudications", response_model=list[Adjudication])
def adjudications(
    context: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
    fact_ref: Annotated[str, Query(min_length=1)],
):
    with sessions()() as db:
        return read_adjudications(db, context.project_id, context.generation, fact_ref)


class TablePage(BaseModel):
    items: list[TableView | TableSummary]
    total: int
    next_cursor: str | None = None


def _table_sort_key(row: dict) -> tuple[str, str, str, str]:
    return (
        row.get("catalog") or "",
        row.get("database") or "",
        row.get("name") or "",
        row.get("ref") or "",
    )


def _table_scope_digest(
    project_id: str,
    generation: str | None,
    database: str | None,
    search: str | None,
    view: Literal["summary", "full"],
    exact: bool,
    retrieval_mode: str,
) -> str:
    payload = {
        "database": database,
        "exact": exact,
        "generation": generation,
        "project": project_id,
        "retrieval_mode": retrieval_mode,
        "search": search,
        "view": view,
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _encode_table_cursor(generation: str | None, scope: str, row: dict) -> str:
    payload = {
        "after": list(_table_sort_key(row)),
        "generation": generation,
        "scope": scope,
        "v": 1,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_table_cursor(
    cursor: str, generation: str | None, scope: str
) -> tuple[str, str, str, str]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        if not isinstance(payload, dict) or payload.get("v") != 1:
            raise ValueError("Unsupported cursor")
        after = payload["after"]
        if (
            not isinstance(after, list)
            or len(after) != 4
            or not all(isinstance(part, str) for part in after)
        ):
            raise ValueError("Invalid cursor key")
        if payload.get("generation") != generation:
            raise ValueError("Cursor generation changed")
        if payload.get("scope") != scope:
            raise ValueError("Cursor scope changed")
        return tuple(after)
    except (
        binascii.Error,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        raise HTTPException(
            status_code=422,
            detail=(
                "Invalid table cursor; remove cursor and restart from the first page"
                f" ({exc})"
            ),
        ) from exc


def _exact_table_match(row: dict, search: str) -> bool:
    needle = search.casefold()
    catalog = row.get("catalog") or ""
    database = row.get("database") or ""
    name = row.get("name") or ""
    candidates = {name, f"{database}.{name}"}
    if catalog:
        candidates.add(f"{catalog}.{database}.{name}")
    return needle in {candidate.casefold() for candidate in candidates}


@router.get(
    "/api/v1/tables",
    response_model=list[TableView | TableSummary] | TablePage,
)
def tables(
    requester: Annotated[Requester, Depends(current_requester)],
    context: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
    database: str | None = None,
    search: str | None = None,
    view: Literal["summary", "full"] = "full",
    page_size: Annotated[int | None, Query(ge=1, le=500)] = None,
    cursor: str | None = None,
    exact: bool = False,
):
    generation = project_context.read_generation(context.project_id)
    arguments = {
        "database": database,
        "generation": generation,
        "search": search,
        "summary": view == "summary",
    }
    if context.project_id != DEFAULT_PROJECT_ID:
        arguments["project_id"] = context.project_id
    if context.retrieval_mode == "structured":
        arguments["subject"] = project_context.evidence_subject(requester)
    rows = knowledge.describe(**arguments)
    if exact and search:
        rows = [row for row in rows if _exact_table_match(row, search)]
    if page_size is None and cursor is None:
        return rows

    size = 100 if page_size is None else page_size
    rows.sort(key=_table_sort_key)
    total = len(rows)
    scope = _table_scope_digest(
        context.project_id,
        generation,
        database,
        search,
        view,
        exact,
        context.retrieval_mode,
    )
    start = 0
    if cursor:
        after = _decode_table_cursor(cursor, generation, scope)
        start = next(
            (index for index, row in enumerate(rows) if _table_sort_key(row) > after),
            total,
        )
    items = rows[start : start + size]
    next_cursor = (
        _encode_table_cursor(generation, scope, items[-1])
        if items and start + len(items) < total
        else None
    )
    return TablePage(items=items, total=total, next_cursor=next_cursor)


@router.get("/api/v1/tables/{database}/{table}", response_model=TableView)
def table_detail(
    requester: Annotated[Requester, Depends(current_requester)],
    context: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
    database: str,
    table: str,
    catalog: str | None = None,
):
    arguments = {
        "database": database,
        "generation": project_context.read_generation(context.project_id),
        "names": [f"{database}.{table}"],
    }
    if context.project_id != DEFAULT_PROJECT_ID:
        arguments["project_id"] = context.project_id
    if context.retrieval_mode == "structured":
        arguments["subject"] = project_context.evidence_subject(requester)
    rows = knowledge.describe(**arguments)
    matches = [
        row
        for row in rows
        if row.get("database") == database
        and row.get("name") == table
        and (catalog is None or (row.get("catalog") or "") == catalog)
    ]
    if catalog is None and len(matches) > 1:
        defaults = [row for row in matches if not row.get("catalog")]
        if len(defaults) == 1:
            return defaults[0]
        names = sorted(
            ".".join(part for part in (row.get("catalog"), database, table) if part)
            for row in matches
        )
        candidates = sorted(
            (
                {
                    "catalog": row.get("catalog") or "",
                    "database": database,
                    "name": table,
                }
                for row in matches
            ),
            key=lambda row: (row["catalog"], row["database"], row["name"]),
        )
        return JSONResponse(
            status_code=422,
            content={
                "detail": "Ambiguous table; specify catalog. Candidates: "
                + ", ".join(names),
                "candidates": candidates,
            },
        )
    match = next(iter(matches), None)
    if match is None:
        raise HTTPException(status_code=404, detail="Table not found")
    return match


def describe_tables(
    names: list[str],
    project_id: str | None = None,
    *,
    subject: str | None = None,
    generation=...,
) -> list[dict]:
    options = {"generation": generation}
    if project_id not in (None, DEFAULT_PROJECT_ID):
        options["project_id"] = project_id
    if subject is not None:
        options["subject"] = subject
    return knowledge.describe(names=names, **options)


def search_knowledge_with_meta(
    query: str,
    scope: knowledge.SearchScope,
    top_k: int = 5,
    category: str | None = None,
    project_id: str | None = None,
    *,
    mode: project_context.RetrievalMode | None = None,
    subject: str | None = None,
) -> knowledge.SearchResult:
    if not query or not 1 <= top_k <= 100:
        raise ValueError("Invalid query or top_k")
    if knowledge.search is not knowledge._DEFAULT_SEARCH:
        hits = (
            knowledge.search(query, scope, top_k, category)
            if project_id in (None, DEFAULT_PROJECT_ID)
            else knowledge.search(query, scope, top_k, category, project_id=project_id)
        )
        return knowledge.SearchResult(
            hits=hits,
            project_id=project_id or DEFAULT_PROJECT_ID,
            project_type="warehouse",
            generation="",
            ranking_version=knowledge.RANKING_VERSION,
            rerank_enabled=False,
            rerank_status="off",
            rerank_reason="monkeypatched",
            rerank_model=None,
            rerank_candidate_count=0,
            rerank_elapsed_ms=0.0,
            policy_fingerprint="",
        )
    return knowledge._search_with_meta(
        query, scope, top_k, category, project_id=project_id, mode=mode, subject=subject
    )


def capture_docs_fusion_candidates(
    query: str,
    top_k: int = 5,
    category: str | None = None,
    project_id: str | None = None,
    prefix_limit: int = 30,
) -> list[dict]:
    """Capture post-fusion, pre-rerank docs candidates under real top_k recall budgets."""
    if not query or not 1 <= top_k <= 100:
        raise ValueError("Invalid query or top_k")
    capture_limit = max(int(prefix_limit), top_k)
    if project_id in (None, DEFAULT_PROJECT_ID):
        result = knowledge._search_with_meta(
            query,
            "docs",
            top_k,
            category,
            skip_rerank=True,
            capture_pre_rerank_limit=capture_limit,
        )
    else:
        result = knowledge._search_with_meta(
            query,
            "docs",
            top_k,
            category,
            project_id=project_id,
            skip_rerank=True,
            capture_pre_rerank_limit=capture_limit,
        )
    return [dict(item) for item in result.pre_rerank_candidates]


def search_knowledge(
    query: str,
    scope: knowledge.SearchScope,
    top_k: int = 5,
    category: str | None = None,
    project_id: str | None = None,
) -> list[dict]:
    return search_knowledge_with_meta(
        query, scope, top_k, category, project_id=project_id
    ).hits


_DEFAULT_SEARCH_KNOWLEDGE = search_knowledge


class ConceptMatch(BaseModel):
    name: str | None
    concept_ref: str
    description: str | None
    condition: str | None
    is_primary: bool


class SearchHit(BaseModel):
    model_config = ConfigDict(extra="allow")

    ref: str
    type: str
    score: float
    sources: list[Literal["exact", "fulltext", "vector", "graph", "alias"]] = Field(
        min_length=1
    )
    confidence: Literal["high", "medium", "low"]
    ambiguous: bool
    ambiguity_refs: list[str]
    name: str | None = None
    content: str | None = None
    comment: str | None = None
    description: str | None = None
    path: str | None = None
    concept_matches: list[ConceptMatch] | None = None
    evidence: list[DocumentEvidence] | None = None


@router.get(
    "/api/v1/search", response_model=list[SearchHit], response_model_exclude_unset=True
)
def search_route(
    requester: Annotated[Requester, Depends(current_requester)],
    context: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.query"))
    ],
    query: Annotated[str, Query(min_length=1)],
    scope: knowledge.SearchScope = "all",
    top_k: Annotated[int, Query(ge=1, le=100)] = 5,
    category: Annotated[
        str | None,
        Query(
            description="Valid with effective docs or all scope. In structured mode selects the rollout policy while structural recall remains category-independent. In hybrid all, metrics match categories of fresh direct evidence."
        ),
    ] = None,
    mode: project_context.RetrievalMode | None = None,
):
    try:
        return search_knowledge_with_meta(
            query,
            scope,
            top_k,
            category,
            project_id=context.project_id,
            mode=mode,
            subject=project_context.evidence_subject(requester),
        ).hits
    except project_context.RetrievalForbidden:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
