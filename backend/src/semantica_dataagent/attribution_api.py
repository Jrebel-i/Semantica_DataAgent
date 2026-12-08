"""Reverse navigation from a knowledge entry to answers that cited it."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from .api_time import UtcDatetime
from .project_api import project_permission_scope
from .project_context import ProjectContext
from .retrieval_attribution import citations_for_entry

router = APIRouter()


class KnowledgeCitationView(BaseModel):
    conversation_id: str
    turn_id: int
    sequence: int
    generation: str
    ref: str
    rev: str
    cited_at: UtcDatetime


@router.get("/api/v1/knowledge-citations", response_model=list[KnowledgeCitationView])
def knowledge_citations_route(
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.read"))
    ],
    entry_id: Annotated[str, Query(min_length=1)],
    generation: Annotated[
        str | None,
        Query(description="Defaults to the project's current knowledge generation."),
    ] = None,
    rev: Annotated[str | None, Query(min_length=1)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    return citations_for_entry(
        scope.project_id,
        entry_id,
        generation=generation or scope.generation,
        rev=rev,
        limit=limit,
    )
