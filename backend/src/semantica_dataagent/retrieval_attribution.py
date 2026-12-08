"""Best-effort persistence for retrieval hits and answer citations.

Attribution is deliberately separate from the answer transaction.  Search tools
must still return hits when this store is unavailable, and a completed turn must
still be saved.  Raw query text is never persisted; only its digest and the
retrieved references are needed for reverse navigation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from collections import Counter
from datetime import UTC, datetime
from threading import Lock
from typing import TYPE_CHECKING, Any

from .db import (
    Conversation,
    KnowledgeAnswerCitation,
    KnowledgeRetrievalHit,
    Turn,
    sessions,
)
from .knowledge_refs import parse_ref

if TYPE_CHECKING:
    from .knowledge import SearchResult


logger = logging.getLogger(__name__)
_failure_lock = Lock()
_failure_counts: Counter[str] = Counter()


def _reset_after_fork() -> None:
    global _failure_lock
    _failure_lock = Lock()
    _failure_counts.clear()


os.register_at_fork(after_in_child=_reset_after_fork)


def failure_counts() -> dict[str, int]:
    with _failure_lock:
        return dict(_failure_counts)


def reset_failure_counts() -> None:
    with _failure_lock:
        _failure_counts.clear()


def _record_failure(kind: str, turn_id: int | None, exc: Exception) -> None:
    with _failure_lock:
        _failure_counts[kind] += 1
    logger.warning(
        "Could not persist %s attribution for turn %s (%s)",
        kind,
        turn_id,
        type(exc).__name__,
    )


def _query_sha256(query: str) -> str:
    return hashlib.sha256(query.encode("utf-8")).hexdigest()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _knowledge_refs(hit: dict[str, Any]) -> list[str]:
    values = hit.get("knowledge_refs") or []
    if not isinstance(values, list):
        return []
    refs = [value for value in values if isinstance(value, str) and value]
    hit_ref = hit.get("ref")
    if isinstance(hit_ref, str) and hit_ref.startswith("knowledge:"):
        refs.append(hit_ref)
    return list(dict.fromkeys(refs))


def _turn_context(db, turn_id: int, conversation_id: str | None = None):
    turn = db.get(Turn, turn_id)
    if turn is None or turn.source == "eval":
        return None
    if conversation_id is not None and turn.conversation_id != conversation_id:
        return None
    conversation = db.get(Conversation, turn.conversation_id)
    if conversation is None:
        return None
    return turn, conversation


def record_search_hits(
    result: SearchResult,
    *,
    query: str,
    conversation_id: str | None,
    turn_id: int | None,
) -> int:
    """Persist every hit from one search call, grouped by a generated search id."""
    if conversation_id is None or turn_id is None or not result.generation:
        return 0
    with sessions().begin() as db:
        context = _turn_context(db, turn_id, conversation_id)
        if context is None:
            return 0
        turn, conversation = context
        if turn.status != "running" or conversation.project_id != result.project_id:
            return 0
        search_id = uuid.uuid4().hex
        query_digest = _query_sha256(query)
        now = datetime.now(UTC)
        added = 0
        for rank, hit in enumerate(result.hits):
            if not isinstance(hit, dict) or not isinstance(hit.get("ref"), str):
                continue
            score = hit.get("score", 0.0)
            if not isinstance(score, (int, float)):
                score = 0.0
            db.add(
                KnowledgeRetrievalHit(
                    search_id=search_id,
                    project_id=conversation.project_id,
                    generation=result.generation,
                    conversation_id=conversation.id,
                    turn_id=turn.id,
                    query_sha256=query_digest,
                    rank=rank,
                    hit_ref=hit["ref"],
                    score=float(score),
                    sources=_json(hit.get("sources") or []),
                    knowledge_refs=_json(_knowledge_refs(hit)),
                    created_at=now,
                )
            )
            added += 1
        return added


def _match_generation(
    ref: str,
    entry_id: str,
    rev: str,
    by_ref: dict[str, set[str]],
    by_id_rev: dict[tuple[str, str], set[str]],
) -> str | None:
    generations = by_ref.get(ref) or by_id_rev.get((entry_id, rev)) or set()
    if len(generations) == 1:
        return next(iter(generations))
    # Missing or ambiguous hit evidence means the citation cannot be placed in
    # a generation without guessing, which would break cross-generation scope.
    return None


def record_answer_citations(turn_id: int, citations: list[dict[str, Any]]) -> int:
    """Persist knowledge refs from a completed answer onto their hit generation."""
    if not isinstance(citations, list):
        return 0
    with sessions().begin() as db:
        context = _turn_context(db, turn_id)
        if context is None:
            return 0
        turn, conversation = context
        if turn.status != "completed":
            return 0
        hits = (
            db.query(KnowledgeRetrievalHit)
            .filter(
                KnowledgeRetrievalHit.project_id == conversation.project_id,
                KnowledgeRetrievalHit.conversation_id == conversation.id,
                KnowledgeRetrievalHit.turn_id == turn.id,
            )
            .all()
        )
        by_ref: dict[str, set[str]] = {}
        by_id_rev: dict[tuple[str, str], set[str]] = {}
        for hit in hits:
            try:
                refs = json.loads(hit.knowledge_refs or "[]")
            except (TypeError, ValueError):
                refs = []
            for ref in refs if isinstance(refs, list) else []:
                if not isinstance(ref, str):
                    continue
                try:
                    parsed = parse_ref(ref)
                except ValueError:
                    continue
                if parsed.kind != "knowledge" or parsed.rev is None:
                    continue
                by_ref.setdefault(ref, set()).add(hit.generation)
                by_id_rev.setdefault((parsed.id, parsed.rev), set()).add(hit.generation)
        existing = {
            row.ref
            for row in db.query(KnowledgeAnswerCitation)
            .filter(
                KnowledgeAnswerCitation.project_id == conversation.project_id,
                KnowledgeAnswerCitation.conversation_id == conversation.id,
                KnowledgeAnswerCitation.turn_id == turn.id,
            )
            .all()
        }
        added = 0
        now = datetime.now(UTC)
        for citation in citations:
            if not isinstance(citation, dict):
                continue
            ref = citation.get("ref")
            if not isinstance(ref, str):
                continue
            try:
                parsed = parse_ref(ref)
            except ValueError:
                continue
            if parsed.kind != "knowledge" or parsed.rev is None:
                continue
            generation = _match_generation(
                ref, parsed.id, parsed.rev, by_ref, by_id_rev
            )
            if generation is None or ref in existing:
                continue
            db.add(
                KnowledgeAnswerCitation(
                    project_id=conversation.project_id,
                    generation=generation,
                    conversation_id=conversation.id,
                    turn_id=turn.id,
                    entry_id=parsed.id,
                    rev=parsed.rev,
                    ref=ref,
                    created_at=now,
                )
            )
            existing.add(ref)
            added += 1
        return added


def safe_record_search_hits(
    result: SearchResult,
    *,
    query: str,
    conversation_id: str | None,
    turn_id: str | int | None,
) -> None:
    if conversation_id is None or turn_id is None:
        return
    try:
        numeric_turn_id = int(turn_id)
        record_search_hits(
            result,
            query=query,
            conversation_id=conversation_id,
            turn_id=numeric_turn_id,
        )
    except Exception as exc:  # noqa: BLE001 - attribution must not block search
        _record_failure("search_hits", _int_or_none(turn_id), exc)


def safe_record_answer_citations(turn_id: int, citations: Any) -> None:
    try:
        record_answer_citations(turn_id, citations)
    except Exception as exc:  # noqa: BLE001 - attribution must not block the turn
        _record_failure("answer_citations", turn_id, exc)


def _int_or_none(value: str | int | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def citations_for_entry(
    project_id: str,
    entry_id: str,
    *,
    generation: str,
    rev: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return answers that cited an entry in exactly one project generation."""
    with sessions()() as db:
        query = (
            db.query(KnowledgeAnswerCitation, Turn)
            .join(Turn, Turn.id == KnowledgeAnswerCitation.turn_id)
            .filter(
                KnowledgeAnswerCitation.project_id == project_id,
                KnowledgeAnswerCitation.generation == generation,
                KnowledgeAnswerCitation.entry_id == entry_id,
                KnowledgeAnswerCitation.conversation_id == Turn.conversation_id,
            )
        )
        if rev is not None:
            query = query.filter(KnowledgeAnswerCitation.rev == rev)
        rows = (
            query.order_by(
                KnowledgeAnswerCitation.created_at.desc(),
                KnowledgeAnswerCitation.id.desc(),
            )
            .limit(max(1, min(int(limit), 500)))
            .all()
        )
        return [
            {
                "conversation_id": citation.conversation_id,
                "turn_id": citation.turn_id,
                "sequence": turn.sequence,
                "generation": citation.generation,
                "ref": citation.ref,
                "rev": citation.rev,
                "cited_at": citation.created_at,
            }
            for citation, turn in rows
        ]
