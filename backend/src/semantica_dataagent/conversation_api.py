"""Conversation REST + SSE endpoints for the online agent."""

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

from anyio import CancelScope
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, Json, ValidationError, field_validator
from sqlalchemy import func, text
from sqlalchemy.exc import SQLAlchemyError

from .agent_plugin import build_attachment_prompt, strip_sql_sections
from .agent_runner import DONE, ERROR, TEXT_DELTA, AgentEvent, AgentTurnRequest
from .api_time import UtcDatetime
from .assistant_catalog import (
    AssistantResolutionError,
    preview_runner_for_request,
    resolve_assistant_target,
    resolve_runner_adapter,
)
from .attachments import (
    AttachmentLimitError,
    AttachmentStorageError,
    remove_conversation_workspace,
    stage_uploads,
    store_uploads,
)
from .auth import Requester, current_requester, issue_agent_credential
from .clarification import (
    ClarificationAnswerChoice,
    ConceptSelection,
    clarification_answered_event,
    clarification_option_ids,
    record_concept_selection,
)
from .db import (
    AgentCredential,
    Clarification,
    Conversation,
    ConversationShare,
    Project,
    Provider,
    QueryExecution,
    RevokedCredentialDigest,
    Setting,
    Turn,
    TurnEvent,
    User,
    sessions,
)
from .failure_diagnostics import failure_details, failure_label
from .permissions import evaluate, require_permission
from .personal_settings import (
    PersonalLlmKeyMissingError,
    decrypt_user_env_vars,
    resolve_user_llm_key,
)
from .project_api import require_query_project_access
from .project_context import (
    ARCHIVED_DETAIL,
    DEFAULT_PROJECT_ID,
    FROZEN_STATUSES,
    current_project,
)
from .provider_api import EFFORT_LEVELS, EffortLevel, provider_config
from .query_api import query_requester
from .skill_catalog import NAME as SKILL_NAME_RE
from .skill_secrets import project_skill_run_secrets

router = APIRouter()
logger = logging.getLogger(__name__)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=20000, pattern=r"\S")
    agent_profile_id: str | None = None
    agent: str | None = None
    provider_id: str | None = None
    model: str | None = None
    effort: EffortLevel | None = None
    conversation_id: str | None = None
    project: str | None = None
    skill_name: str | None = None
    concept_selection: ConceptSelection | None = None

    @field_validator("skill_name", mode="before")
    @classmethod
    def validate_skill_name(cls, value):
        if value is None:
            return None
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        if not cleaned:
            return None
        if SKILL_NAME_RE.fullmatch(cleaned) is None:
            raise ValueError("Skill 名称格式不合法")
        return cleaned


class ClarificationAnswerRequest(BaseModel):
    choices: list[ClarificationAnswerChoice] = Field(min_length=1, max_length=100)


class EventView(BaseModel):
    seq: int
    type: str
    data: dict


class TurnAttachmentView(BaseModel):
    name: str
    size: int
    mime_type: str
    is_image: bool


class TurnView(BaseModel):
    id: int
    sequence: int
    provider_id: str | None
    model: str | None
    effort: str | None
    question: str
    skill_name: str | None = None
    attachments: list[TurnAttachmentView] = []
    status: str
    answer: str
    sql: list[dict]
    citations: list[dict]
    error: str | None
    started_at: UtcDatetime
    finished_at: UtcDatetime | None
    events: list[EventView] = []
    has_validated_sql: bool = False
    feedback_accurate: bool = False
    ticket_proposal_id: str | None = None
    ticket_proposal_status: str | None = None
    eval_question_id: str | None = None
    eval_answer_confirmed: bool | None = None


class ConversationView(BaseModel):
    id: str
    project_id: str
    project_name: str
    title: str
    agent: str
    agent_profile_id: str | None = None
    provider_id: str
    model: str
    created_at: UtcDatetime
    updated_at: UtcDatetime
    turn_count: int
    resumable: bool
    pinned: bool
    archived: bool
    shared: bool = False


class ConversationPatch(BaseModel):
    title: str | None = None
    pinned: bool | None = None
    archived: bool | None = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, value):
        if value is not None:
            value = value.strip()
            if not 1 <= len(value) <= 200:
                raise ValueError("Title must be 1–200 characters")
        return value


class ConversationDetail(ConversationView):
    turns: list[TurnView]


class ConversationShareStatus(BaseModel):
    shared: bool
    share_id: str | None = None
    share_path: str | None = None
    created_at: UtcDatetime | None = None


class SharedTurnView(BaseModel):
    id: int
    sequence: int
    question: str
    skill_name: str | None = None
    attachments: list[TurnAttachmentView] = []
    status: str
    answer: str
    sql: list[dict]
    citations: list[dict]
    error: str | None
    started_at: UtcDatetime
    finished_at: UtcDatetime | None
    events: list[EventView] = []


class SharedConversationDetail(BaseModel):
    share_id: str
    conversation_id: str
    title: str
    project_name: str
    model: str
    created_at: UtcDatetime
    updated_at: UtcDatetime
    shared_at: UtcDatetime
    turns: list[SharedTurnView]


def agent_root() -> Path:
    configured = os.environ.get("DATAAGENT_AGENT_ROOT")
    if configured:
        return Path(configured)
    database = Path(os.environ["DATAAGENT_DB_PATH"])
    return database.parent / "agent-workspaces"


def retention_cutoff(db):
    setting = db.get(Setting, "session_retention_days")
    return datetime.now(UTC) - timedelta(days=int(setting.value) if setting else 30)


def cleanup_conversation_attachments(conversation_id: str) -> None:
    """Let #188 remove a conversation's attachments when it is installed."""
    try:
        from . import attachments
    except ImportError:
        return
    cleanup = getattr(attachments, "cleanup_conversation", None)
    if callable(cleanup):
        cleanup(conversation_id)


def cleanup_expired_sessions() -> None:
    """Serialize cleanup with turn creation so active work cannot be removed."""
    with sessions()() as db:
        cutoff = retention_cutoff(db)
        active = db.query(Turn.conversation_id).filter(Turn.status == "running")
        has_expired = (
            db.query(Conversation.id)
            .filter(
                Conversation.resumable.is_(True),
                Conversation.updated_at < cutoff,
                ~Conversation.id.in_(active),
            )
            .first()
            is not None
        )
        has_expired_revoked = (
            db.query(RevokedCredentialDigest.digest)
            .filter(RevokedCredentialDigest.revoked_at < cutoff)
            .first()
            is not None
        )
    if not has_expired and not has_expired_revoked:
        return
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        cutoff = retention_cutoff(db)
        active = db.query(Turn.conversation_id).filter(Turn.status == "running")
        rows = (
            db.query(Conversation)
            .filter(
                Conversation.resumable.is_(True),
                Conversation.updated_at < cutoff,
                ~Conversation.id.in_(active),
            )
            .all()
        )
        for row in rows:
            remove_conversation_workspace(agent_root(), row.id)
            cleanup_conversation_attachments(row.id)
            turn_ids = db.query(Turn.id).filter_by(conversation_id=row.id)
            db.query(TurnEvent).filter(
                TurnEvent.turn_id.in_(turn_ids), TurnEvent.type == "query_result"
            ).delete(synchronize_session=False)
            db.query(QueryExecution).filter_by(conversation_id=row.id).delete(
                synchronize_session=False
            )
            db.query(AgentCredential).filter_by(conversation_id=row.id).delete(
                synchronize_session=False
            )
            row.resumable = False
        db.query(RevokedCredentialDigest).filter(
            RevokedCredentialDigest.revoked_at < cutoff
        ).delete(synchronize_session=False)


def public_base_url() -> str:
    configured = os.environ.get("DATAAGENT_PUBLIC_URL")
    if configured:
        return configured.rstrip("/")
    listen = os.environ.get("DATAAGENT_LISTEN", "127.0.0.1:8000")
    host, _, port = listen.rpartition(":")
    if host in {"", "0.0.0.0", "::", "[::]"}:
        host = "127.0.0.1"
    return f"http://{host}:{port}"


DEFAULT_SUMMARY_DEPTH = 4
# Clarification options put their id/label/ref at depth 5, just past the
# default limit, so persisted cards lost every option field.  Keep the same
# string and list caps for these events while allowing their full structure.
SUMMARY_DEPTH_BY_EVENT = {"clarification": 8}


def _summarize(value, depth: int = 0, max_depth: int = DEFAULT_SUMMARY_DEPTH):
    if depth > max_depth:
        return "…"
    if isinstance(value, str):
        return value if len(value) <= 4000 else value[:3999] + "…"
    if isinstance(value, list):
        return [_summarize(item, depth + 1, max_depth) for item in value[:100]]
    if isinstance(value, dict):
        return {
            str(key): _summarize(item, depth + 1, max_depth)
            for key, item in value.items()
        }
    return value


def _event(row: TurnEvent) -> EventView:
    return EventView(seq=row.seq, type=row.type, data=json.loads(row.data))


def _extract_query_plan_sql(raw: Any) -> str | None:
    if isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except ValueError:
            return None
    elif isinstance(raw, dict):
        payload = raw
    else:
        return None
    if not isinstance(payload, dict):
        return None
    sql = str(payload.get("sql") or "").strip()
    return sql or None


def _latest_query_plan_sql_from_events(events: list[TurnEvent]) -> str | None:
    for event in reversed(events):
        if event.type != "query_plan":
            continue
        sql = _extract_query_plan_sql(event.data)
        if sql:
            return sql
    return None


def _latest_query_plan_sql_from_db(db, turn_id: int) -> str | None:
    rows = (
        db.query(TurnEvent)
        .filter_by(turn_id=turn_id, type="query_plan")
        .order_by(TurnEvent.seq.desc())
        .all()
    )
    for event in rows:
        sql = _extract_query_plan_sql(event.data)
        if sql:
            return sql
    return None


_SHARE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_SHARED_RESPONSE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}


def _parse_turn_attachments(raw: str | None) -> list[TurnAttachmentView]:
    """Parse stored turn attachment metadata JSON, ignoring legacy or malformed rows."""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    items: list[TurnAttachmentView] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        try:
            items.append(TurnAttachmentView.model_validate(entry))
        except ValidationError:
            continue
    return items


def _attachment_metadata(attachments: Iterable[Any]) -> list[dict[str, Any]]:
    """Extract safe public attachment metadata without workspace paths."""
    return [
        {
            "name": item.name,
            "size": item.size,
            "mime_type": item.mime_type,
            "is_image": item.is_image,
        }
        for item in attachments
    ]


def _turn_sql_blocks(row: Turn, events: list[TurnEvent]) -> list[dict]:
    sql_blocks = json.loads(row.sql)
    if not sql_blocks:
        plan_sql = _latest_query_plan_sql_from_events(events)
        if plan_sql:
            sql_blocks = [{"sql": plan_sql, "dialect": "doris"}]
    return sql_blocks


def _turn(
    row: Turn,
    events: list[TurnEvent],
    provider_id: str | None = None,
    model: str | None = None,
    feedback_entry: dict | None = None,
) -> TurnView:
    from .eval_questions import turn_validated_sql

    sql_blocks = _turn_sql_blocks(row, events)
    validated = turn_validated_sql(sql_blocks, events)
    return TurnView(
        id=row.id,
        sequence=row.sequence,
        provider_id=row.provider_id or provider_id,
        model=row.model or model,
        effort=row.effort,
        question=row.question,
        skill_name=row.skill_name,
        attachments=_parse_turn_attachments(row.attachments),
        status=row.status,
        answer=row.answer,
        sql=sql_blocks,
        citations=json.loads(row.citations),
        error=row.error,
        started_at=row.started_at,
        finished_at=row.finished_at,
        events=[_event(item) for item in events],
        has_validated_sql=validated is not None,
        feedback_accurate=feedback_entry is not None,
        ticket_proposal_id=(
            str(feedback_entry["proposal_id"])
            if feedback_entry and feedback_entry.get("proposal_id")
            else None
        ),
        ticket_proposal_status=(
            str(feedback_entry["status"])
            if feedback_entry and feedback_entry.get("status")
            else None
        ),
        eval_question_id=None,
        eval_answer_confirmed=None,
    )


def _shared_turn(row: Turn, events: list[TurnEvent]) -> SharedTurnView:
    return SharedTurnView(
        id=row.id,
        sequence=row.sequence,
        question=row.question,
        skill_name=row.skill_name,
        attachments=_parse_turn_attachments(row.attachments),
        status=row.status,
        answer=row.answer,
        sql=_turn_sql_blocks(row, events),
        citations=json.loads(row.citations),
        error=row.error,
        started_at=row.started_at,
        finished_at=row.finished_at,
        events=[_event(item) for item in events],
    )


def _attach_query_plan_statuses(
    db, conversation: Conversation, turns: list[TurnView]
) -> None:
    plans = [
        (turn.id, event, event.data["id"])
        for turn in turns
        for event in turn.events
        if event.type == "query_plan" and isinstance(event.data.get("id"), str)
    ]
    if not plans:
        return

    rows = (
        db.query(QueryExecution.turn_id, QueryExecution.id, QueryExecution.status)
        .filter(
            QueryExecution.owner_id == conversation.owner_id,
            QueryExecution.conversation_id == conversation.id,
            QueryExecution.id.in_({query_id for _, _, query_id in plans}),
        )
        .all()
    )
    statuses = {(turn_id, query_id): status for turn_id, query_id, status in rows}
    for turn_id, event, query_id in plans:
        status = statuses.get((turn_id, query_id))
        if status is not None:
            event.data["execution_status"] = status
        else:
            event.data.pop("execution_status", None)


_CLARIFICATION_PROMPT_HEADERS = {
    "澄清选择：请只针对当前问题按所选口径继续回答，不要把它作为全局规则。",
    "澄清选择：请只针对当前问题按以下所选口径继续回答，不要把它们作为全局规则。",
}


def _attach_clarification_follow_ups(
    turns: list[TurnView] | list[SharedTurnView],
) -> None:
    """Supply legacy option IDs from later question text to the shared turn renderer."""
    follow_up_ids: dict[str, int] = {}
    prefix = "选项 id："
    for turn in reversed(turns):
        if follow_up_ids:
            for event in turn.events:
                if event.type != "clarification":
                    continue
                matches = []
                for options in clarification_option_ids(
                    event.data.get("questions")
                ).values():
                    matching_options = options & follow_up_ids.keys()
                    if matching_options:
                        matches.append(
                            max(
                                matching_options,
                                key=lambda option_id: (
                                    follow_up_ids[option_id],
                                    option_id,
                                ),
                            )
                        )
                if matches:
                    event.data["follow_up_option_ids"] = matches
        header, _, rest = turn.question.partition("\n")
        if header in _CLARIFICATION_PROMPT_HEADERS:
            for line in rest.splitlines():
                if line.startswith(prefix):
                    follow_up_ids.setdefault(line.removeprefix(prefix), turn.sequence)


def _load_turns_and_events(
    db, conversation_id: str
) -> tuple[list[Turn], dict[int, list[TurnEvent]]]:
    turns = (
        db.query(Turn)
        .filter(Turn.conversation_id == conversation_id)
        .order_by(Turn.sequence)
        .all()
    )
    events = (
        (
            db.query(TurnEvent)
            .filter(TurnEvent.turn_id.in_([turn.id for turn in turns]))
            .order_by(TurnEvent.turn_id, TurnEvent.seq)
            .all()
        )
        if turns
        else []
    )
    by_turn: dict[int, list[TurnEvent]] = {turn.id: [] for turn in turns}
    for event in events:
        by_turn[event.turn_id].append(event)
    return turns, by_turn


def _project_names(db, project_ids: list[str]) -> dict[str, str]:
    if not project_ids:
        return {}
    rows = (
        db.query(Project.id, Project.name)
        .filter(Project.id.in_(set(project_ids)))
        .all()
    )
    return {row.id: row.name for row in rows}


def _project_name(db, project_id: str) -> str:
    return _project_names(db, [project_id]).get(project_id, project_id)


def _is_conversation_shared(db, conversation_id: str) -> bool:
    return (
        db.query(ConversationShare.id)
        .filter(ConversationShare.conversation_id == conversation_id)
        .first()
        is not None
    )


def _share_status(share: ConversationShare | None) -> ConversationShareStatus:
    if share is None:
        return ConversationShareStatus(shared=False)
    return ConversationShareStatus(
        shared=True,
        share_id=share.id,
        share_path=f"/share/{share.id}",
        created_at=share.created_at,
    )


def _share_not_found() -> HTTPException:
    return HTTPException(
        status_code=404,
        detail="Shared conversation not found",
        headers=_SHARED_RESPONSE_HEADERS,
    )


def _view(
    row: Conversation,
    turn_count: int,
    project_name: str,
    *,
    shared: bool = False,
) -> ConversationView:
    return ConversationView(
        id=row.id,
        project_id=row.project_id,
        project_name=project_name,
        title=row.title,
        agent=row.agent,
        agent_profile_id=row.agent_profile_id,
        provider_id=row.provider_id,
        model=row.model,
        created_at=row.created_at,
        updated_at=row.updated_at,
        turn_count=turn_count,
        resumable=row.resumable,
        pinned=row.pinned_at is not None,
        archived=row.archived_at is not None,
        shared=shared,
    )


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _record_event(turn_id: int, seq: int, event: AgentEvent) -> None:
    with sessions().begin() as db:
        if event.type == "query_result" and (block := event.data.get("executed_sql")):
            db.get(Turn, turn_id).sql = json.dumps([block], ensure_ascii=False)
        db.add(
            TurnEvent(
                turn_id=turn_id,
                seq=seq,
                type=event.type,
                data=json.dumps(
                    event.data
                    if event.type in {DONE, TEXT_DELTA, "query_plan", "query_result"}
                    else _summarize(
                        event.data,
                        max_depth=SUMMARY_DEPTH_BY_EVENT.get(
                            event.type, DEFAULT_SUMMARY_DEPTH
                        ),
                    ),
                    ensure_ascii=False,
                ),
            )
        )


def _finish_turn(
    turn_id: int,
    status: str,
    event: AgentEvent | None,
    error=None,
    *,
    cancelled_by: str | None = None,
):
    effective_sql: list[dict] | None = None
    citations_to_record = None
    with sessions().begin() as db:
        if status == "cancelled":
            db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(Turn, turn_id)
        if row is None or (
            status == "cancelled"
            and row.status not in {"running", "awaiting_confirmation"}
        ):
            return
        db.query(AgentCredential).filter_by(turn_id=turn_id).delete()
        row.status = status
        row.finished_at = datetime.now(UTC)
        if status == "cancelled":
            db.query(QueryExecution).filter_by(
                turn_id=turn_id, status="planned"
            ).update({"status": "cancelled"})
            last_seq = (
                db.query(func.max(TurnEvent.seq)).filter_by(turn_id=turn_id).scalar()
            )
            db.add(
                TurnEvent(
                    turn_id=turn_id,
                    seq=0 if last_seq is None else last_seq + 1,
                    type="cancelled",
                    data=json.dumps(
                        {
                            "reason": error,
                            "cancelled_by": cancelled_by,
                        }
                    ),
                )
            )
        if error is not None:
            row.error = error
        if event is not None and event.type == DONE:
            row.answer = event.data.get("text", "")
            done_sql = event.data.get("sql", [])
            if done_sql:
                effective_sql = done_sql
            else:
                try:
                    existing_sql = json.loads(row.sql or "[]")
                except ValueError:
                    existing_sql = []
                if isinstance(existing_sql, list) and existing_sql:
                    effective_sql = existing_sql
                else:
                    plan_sql = _latest_query_plan_sql_from_db(db, turn_id)
                    effective_sql = (
                        [{"sql": plan_sql, "dialect": "doris"}] if plan_sql else []
                    )
            row.sql = json.dumps(effective_sql, ensure_ascii=False)
            row.citations = json.dumps(
                event.data.get("citations", []), ensure_ascii=False
            )
            if status == "completed":
                citations_to_record = row.citations
        else:
            try:
                existing_sql = json.loads(row.sql or "[]")
            except ValueError:
                existing_sql = []
            if not (isinstance(existing_sql, list) and existing_sql):
                plan_sql = _latest_query_plan_sql_from_db(db, turn_id)
                if plan_sql:
                    row.sql = json.dumps(
                        [{"sql": plan_sql, "dialect": "doris"}], ensure_ascii=False
                    )
        conversation = db.get(Conversation, row.conversation_id)
        if conversation is not None:
            conversation.updated_at = datetime.now(UTC)
    if citations_to_record is not None:
        from .retrieval_attribution import safe_record_answer_citations

        safe_record_answer_citations(turn_id, json.loads(citations_to_record))


class TurnWork:
    """Own one execution and its cleanup for the lifetime of this process."""

    def __init__(self, conversation_id: str):
        self.conversation_id = conversation_id
        self.task: asyncio.Task[Any]
        self.started = False
        self.closing = False
        self.cancelled_by: str | None = None
        self.cancel_reason: str | None = None

    def cancel(self, reason: str, actor: str | None = None) -> None:
        if self.cancel_reason is not None:
            return
        self.cancel_reason = reason
        self.cancelled_by = actor
        if self.started and not self.closing:
            self.task.cancel()


_turn_work: dict[int, TurnWork] = {}
os.register_at_fork(after_in_child=_turn_work.clear)


def conversation_has_work(conversation_id: str) -> bool:
    return any(
        work.conversation_id == conversation_id for work in tuple(_turn_work.values())
    )


def start_turn_work(
    conversation_id: str,
    turn_id: int,
    execute: Callable[[TurnWork], Coroutine[Any, Any, Any]],
) -> asyncio.Task[Any]:
    work = TurnWork(conversation_id)

    async def run():
        work.started = True
        try:
            return await execute(work)
        except asyncio.CancelledError:
            if work.cancel_reason is None:
                work.cancel_reason = "app_restarted"
            raise
        except Exception as exc:
            if work.cancel_reason is None:
                with sessions()() as db:
                    row = db.get(Turn, turn_id)
                    running = row is not None and row.status == "running"
                if running:
                    message = f"Agent failed: {failure_label(exc)}"
                    with sessions()() as db:
                        last_seq = (
                            db.query(func.max(TurnEvent.seq))
                            .filter_by(turn_id=turn_id)
                            .scalar()
                        )
                    event = AgentEvent(ERROR, {"message": message})
                    _record_event(
                        turn_id, 0 if last_seq is None else last_seq + 1, event
                    )
                    _finish_turn(turn_id, "failed", event, message)
            raise
        finally:
            if work.cancel_reason:
                _finish_turn(
                    turn_id,
                    "cancelled",
                    None,
                    work.cancel_reason,
                    cancelled_by=work.cancelled_by,
                )

    def finished(task: asyncio.Task) -> None:
        _turn_work.pop(turn_id, None)
        # Delegated callers may disconnect before receiving a raised error.
        if not task.cancelled():
            task.exception()

    work.task = asyncio.create_task(run(), name=f"turn-{turn_id}")
    _turn_work[turn_id] = work
    work.task.add_done_callback(finished)
    return work.task


async def stop_turn_work() -> None:
    active = list(_turn_work.values())
    for work in active:
        work.cancel("app_restarted")
    await asyncio.gather(*(work.task for work in active), return_exceptions=True)


def recover_turn_work() -> None:
    with sessions()() as db:
        ids = (
            db.query(Turn.id)
            .filter(Turn.status.in_(("running", "awaiting_confirmation")))
            .all()
        )
    for (turn_id,) in ids:
        _finish_turn(turn_id, "cancelled", None, "app_restarted")


@contextlib.asynccontextmanager
async def runner_events(runner, request: AgentTurnRequest, work: TurnWork):
    events = runner.run(request)
    try:
        yield events
    finally:
        work.closing = True
        try:
            close = getattr(events, "aclose", None)
            if callable(close):
                with CancelScope(shield=True):
                    await close()
        except Exception as exc:  # noqa: BLE001 - preserve the outcome
            logger.warning(
                "Runner cleanup failed conversation_id=%s turn_id=%s exception_type=%s",
                request.conversation_id,
                request.turn_id,
                type(exc).__name__,
            )


async def _subscribe(
    conversation_id: str,
    turn_id: int,
    after_seq: int = -1,
    initial: dict | None = None,
    *,
    report_status: bool = False,
) -> AsyncIterator[str]:
    if initial is not None:
        yield _sse("conversation", initial)
    loop = asyncio.get_running_loop()
    heartbeat = loop.time() + 10
    while True:
        # Read status before events so a concurrent commit cannot hide the last batch.
        with sessions()() as db:
            turn = db.get(Turn, turn_id)
            if turn is None:
                return
            status = turn.status
            events = (
                db.query(TurnEvent)
                .filter(TurnEvent.turn_id == turn_id, TurnEvent.seq > after_seq)
                .order_by(TurnEvent.seq)
                .limit(100)
                .all()
            )
        for event in events:
            after_seq = event.seq
            payload = {
                **json.loads(event.data),
                "conversation_id": conversation_id,
                "turn_id": turn_id,
                "seq": event.seq,
            }
            yield _sse(event.type, payload)
        if len(events) == 100:
            continue
        if status != "running" and turn_id not in _turn_work:
            if report_status:
                yield _sse("turn_status", {"status": status, "turn_id": turn_id})
            return
        if loop.time() >= heartbeat:
            yield ": keepalive\n\n"
            heartbeat = loop.time() + 10
        await asyncio.sleep(0.1)


def _stream_response(events: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(
        events,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _require_turn(db, conversation_id: str, turn_id: int, requester: Requester):
    _require_owned_conversation(db, conversation_id, requester)
    turn = db.get(Turn, turn_id)
    if turn is None or turn.conversation_id != conversation_id:
        raise HTTPException(404, "Turn not found")
    return turn


@router.get(
    "/api/v1/conversations/{conversation_id}/turns/{turn_id}/events",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def subscribe_turn(
    conversation_id: str,
    turn_id: int,
    requester: Annotated[Requester, Depends(current_requester)],
    after_seq: Annotated[int, Query(ge=-1)] = -1,
):
    with sessions()() as db:
        _require_turn(db, conversation_id, turn_id, requester)
    return _stream_response(
        _subscribe(conversation_id, turn_id, after_seq, report_status=True)
    )


class TurnCancellation(BaseModel):
    status: str


@router.post("/api/v1/conversations/{conversation_id}/turns/{turn_id}/cancel")
async def cancel_turn(
    conversation_id: str,
    turn_id: int,
    requester: Annotated[Requester, Depends(current_requester)],
) -> TurnCancellation:
    with sessions()() as db:
        turn = _require_turn(db, conversation_id, turn_id, requester)
        status = turn.status
    work = _turn_work.get(turn_id)
    cancellable = status in {"running", "awaiting_confirmation"}
    if work is not None:
        if cancellable:
            work.cancel("user_cancelled", requester.id)
        await asyncio.gather(asyncio.shield(work.task), return_exceptions=True)
    elif cancellable:
        _finish_turn(
            turn_id, "cancelled", None, "user_cancelled", cancelled_by=requester.id
        )
    with sessions()() as db:
        turn = _require_turn(db, conversation_id, turn_id, requester)
        return TurnCancellation(status=turn.status)


def _has_project_read(db, user_id: str, project: Project | None) -> bool:
    if project is None:
        return False
    return evaluate(
        db,
        user_id,
        "project.read",
        project.id,
        project_type=project.type,
        project_frozen=False,
    ).allowed


def _has_history_access(db, user_id: str, project: Project | None) -> bool:
    if project is None or project.status == "deleting":
        return False
    frozen = project.status in FROZEN_STATUSES
    return (
        evaluate(
            db,
            user_id,
            "project.read",
            project.id,
            project_type=project.type,
            project_frozen=frozen,
        ).allowed
        and evaluate(
            db,
            user_id,
            "history.read_own",
            project.id,
            project_type=project.type,
            project_frozen=frozen,
        ).allowed
    )


def _require_owned_conversation(
    db,
    conversation_id: str,
    requester: Requester,
    *,
    allow_archived: bool = True,
) -> tuple[Conversation, Project]:
    row = db.get(Conversation, conversation_id)
    if row is None or row.owner_id != requester.id:
        raise HTTPException(404, "Conversation not found")
    project = db.get(Project, row.project_id)
    if not _has_history_access(db, requester.id, project):
        raise HTTPException(404, "Conversation not found")
    if not allow_archived and project.status in FROZEN_STATUSES:
        raise HTTPException(409, ARCHIVED_DETAIL)
    return row, project


def _resolve_ask_project(db, project_id: str | None, requester: Requester) -> Project:
    if project_id is not None:
        project = db.get(Project, project_id)
        if not _has_project_read(db, requester.id, project):
            raise HTTPException(404, "Project not found")
    else:
        accessible = [
            item
            for item in db.query(Project).order_by(Project.created_at, Project.id).all()
            if _has_project_read(db, requester.id, item)
        ]
        by_id = {item.id: item for item in accessible}
        if DEFAULT_PROJECT_ID in by_id:
            project = by_id[DEFAULT_PROJECT_ID]
        elif len(accessible) == 1:
            project = accessible[0]
        else:
            raise HTTPException(422, "请指定项目")
    require_permission(
        db,
        requester.id,
        "knowledge.query",
        project.id,
        project_type=project.type,
        project_frozen=project.status in FROZEN_STATUSES,
    )
    if project.status in FROZEN_STATUSES:
        raise HTTPException(409, ARCHIVED_DETAIL)
    return project


@router.get("/api/v1/conversations", response_model=list[ConversationView])
def conversations(
    requester: Annotated[Requester, Depends(current_requester)],
    archived: bool = False,
    project: str | None = None,
):
    cleanup_expired_sessions()
    with sessions()() as db:
        if project is not None:
            target = db.get(Project, project)
            if not _has_history_access(db, requester.id, target):
                raise HTTPException(404, "Project not found")
            allowed = [target.id]
        else:
            all_projects = (
                db.query(Project).order_by(Project.created_at, Project.id).all()
            )
            allowed = [
                item.id
                for item in all_projects
                if _has_history_access(db, requester.id, item)
            ]
        if not allowed:
            return []
        rows = (
            db.query(Conversation)
            .filter(
                Conversation.owner_id == requester.id,
                Conversation.project_id.in_(allowed),
                Conversation.archived_at.is_not(None)
                if archived
                else Conversation.archived_at.is_(None),
            )
            .order_by(
                Conversation.pinned_at.desc(),
                Conversation.updated_at.desc(),
                Conversation.id,
            )
            .all()
        )
        counts = (
            dict(
                db.query(Turn.conversation_id, func.count(Turn.id))
                .filter(Turn.conversation_id.in_([row.id for row in rows]))
                .group_by(Turn.conversation_id)
                .all()
            )
            if rows
            else {}
        )
        names = _project_names(db, [row.project_id for row in rows])
        shared_ids = (
            {
                item[0]
                for item in db.query(ConversationShare.conversation_id)
                .filter(ConversationShare.conversation_id.in_([row.id for row in rows]))
                .all()
            }
            if rows
            else set()
        )
        return [
            _view(
                row,
                counts.get(row.id, 0),
                names.get(row.project_id, row.project_id),
                shared=row.id in shared_ids,
            )
            for row in rows
        ]


@router.get(
    "/api/v1/conversations/{conversation_id}", response_model=ConversationDetail
)
def conversation_detail(
    conversation_id: str, requester: Annotated[Requester, Depends(current_requester)]
):
    cleanup_expired_sessions()
    with sessions()() as db:
        row, project = _require_owned_conversation(
            db, conversation_id, requester, allow_archived=True
        )
        turns, by_turn = _load_turns_and_events(db, conversation_id)
        from .historical_tickets import list_feedback_proposals_by_turn

        feedback_by_turn = list_feedback_proposals_by_turn(
            row.project_id, conversation_id
        )
        turn_views = [
            _turn(
                turn,
                by_turn[turn.id],
                row.provider_id,
                row.model,
                feedback_entry=feedback_by_turn.get(turn.id),
            )
            for turn in turns
        ]
        _attach_query_plan_statuses(db, row, turn_views)
        _attach_clarification_follow_ups(turn_views)
        return ConversationDetail(
            **_view(
                row,
                len(turns),
                project.name,
                shared=_is_conversation_shared(db, row.id),
            ).model_dump(),
            turns=turn_views,
        )


@router.post("/api/v1/conversations/{conversation_id}/end", status_code=204)
async def end_conversation(
    conversation_id: str, requester: Annotated[Requester, Depends(current_requester)]
):
    from .agent_sandbox import end_session

    with sessions()() as db:
        _require_owned_conversation(db, conversation_id, requester, allow_archived=True)
    await asyncio.to_thread(end_session, conversation_id)


@router.patch(
    "/api/v1/conversations/{conversation_id}", response_model=ConversationView
)
def patch_conversation(
    conversation_id: str,
    body: ConversationPatch,
    requester: Annotated[Requester, Depends(current_requester)],
):
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row, project = _require_owned_conversation(
            db, conversation_id, requester, allow_archived=False
        )
        if body.archived is True and (
            conversation_has_work(conversation_id)
            or db.query(Turn)
            .filter_by(conversation_id=conversation_id, status="running")
            .first()
            or db.query(QueryExecution)
            .filter_by(conversation_id=conversation_id, status="running")
            .first()
        ):
            raise HTTPException(409, "Conversation is running")
        now = datetime.now(UTC)
        if body.title is not None:
            row.title = body.title
        if body.pinned is not None:
            if body.pinned and row.pinned_at is None:
                row.pinned_at = now
            elif not body.pinned:
                row.pinned_at = None
        if body.archived is not None:
            if body.archived and row.archived_at is None:
                row.archived_at = now
            elif not body.archived:
                row.archived_at = None
        count = (
            db.query(func.count(Turn.id))
            .filter_by(conversation_id=conversation_id)
            .scalar()
        )
        return _view(
            row,
            count,
            project.name,
            shared=_is_conversation_shared(db, row.id),
        )


@router.delete("/api/v1/conversations/{conversation_id}", status_code=204)
def delete_conversation(
    conversation_id: str, requester: Annotated[Requester, Depends(current_requester)]
):
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        conversation, _project = _require_owned_conversation(
            db, conversation_id, requester, allow_archived=True
        )
        turns = db.query(Turn).filter_by(conversation_id=conversation_id)
        if (
            conversation_has_work(conversation_id)
            or turns.filter_by(status="running").first()
            or db.query(QueryExecution)
            .filter_by(conversation_id=conversation_id, status="running")
            .first()
        ):
            raise HTTPException(409, "Conversation is running")
        turn_ids = [turn.id for turn in turns.all()]
        db.query(TurnEvent).filter(TurnEvent.turn_id.in_(turn_ids)).delete(
            synchronize_session=False
        )
        turns.delete(synchronize_session=False)
        db.query(QueryExecution).filter_by(conversation_id=conversation_id).delete(
            synchronize_session=False
        )
        db.query(ConversationShare).filter_by(conversation_id=conversation_id).delete(
            synchronize_session=False
        )
        db.delete(conversation)
    remove_conversation_workspace(agent_root(), conversation_id)
    cleanup_conversation_attachments(conversation_id)


@router.get(
    "/api/v1/conversations/{conversation_id}/share",
    response_model=ConversationShareStatus,
)
def get_conversation_share(
    conversation_id: str, requester: Annotated[Requester, Depends(current_requester)]
):
    with sessions()() as db:
        _require_owned_conversation(db, conversation_id, requester, allow_archived=True)
        share = (
            db.query(ConversationShare)
            .filter(ConversationShare.conversation_id == conversation_id)
            .first()
        )
        return _share_status(share)


@router.post(
    "/api/v1/conversations/{conversation_id}/share",
    response_model=ConversationShareStatus,
)
def create_conversation_share(
    conversation_id: str, requester: Annotated[Requester, Depends(current_requester)]
):
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(Conversation, conversation_id)
        if row is None or row.owner_id != requester.id:
            raise HTTPException(404, "Conversation not found")
        project = db.get(Project, row.project_id)
        if not _has_project_read(db, requester.id, project):
            raise HTTPException(404, "Conversation not found")
        require_permission(
            db,
            requester.id,
            "conversation.share",
            project.id,
            project_type=project.type,
            project_frozen=project.status in FROZEN_STATUSES,
        )
        share = (
            db.query(ConversationShare)
            .filter(ConversationShare.conversation_id == conversation_id)
            .first()
        )
        if share is None:
            share = ConversationShare(
                id=secrets.token_urlsafe(24),
                conversation_id=conversation_id,
                owner_id=requester.id,
                created_at=datetime.now(UTC),
            )
            db.add(share)
            db.flush()
        return _share_status(share)


@router.delete("/api/v1/conversations/{conversation_id}/share", status_code=204)
def delete_conversation_share(
    conversation_id: str, requester: Annotated[Requester, Depends(current_requester)]
):
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        _require_owned_conversation(db, conversation_id, requester, allow_archived=True)
        db.query(ConversationShare).filter(
            ConversationShare.conversation_id == conversation_id
        ).delete(synchronize_session=False)


@router.get("/api/v1/shared/{share_id}", response_model=SharedConversationDetail)
def shared_conversation_detail(share_id: str, response: Response):
    if _SHARE_ID_RE.fullmatch(share_id) is None:
        raise _share_not_found()
    with sessions()() as db:
        share = db.get(ConversationShare, share_id)
        if share is None:
            raise _share_not_found()
        conv = db.get(Conversation, share.conversation_id)
        if conv is None or conv.owner_id != share.owner_id:
            raise _share_not_found()
        owner = db.get(User, conv.owner_id)
        if owner is None or owner.status != "active":
            raise _share_not_found()
        project = db.get(Project, conv.project_id)
        if project is None or project.status == "deleting":
            raise _share_not_found()
        if not (
            evaluate(
                db,
                owner.id,
                "project.read",
                project.id,
                project_type=project.type,
                project_frozen=False,
            ).allowed
            and evaluate(
                db,
                owner.id,
                "conversation.share",
                project.id,
                project_type=project.type,
                project_frozen=False,
            ).allowed
        ):
            raise _share_not_found()
        turns, by_turn = _load_turns_and_events(db, conv.id)
        turn_views = [_shared_turn(turn, by_turn[turn.id]) for turn in turns]
        _attach_clarification_follow_ups(turn_views)
        response.headers.update(_SHARED_RESPONSE_HEADERS)
        return SharedConversationDetail(
            share_id=share.id,
            conversation_id=conv.id,
            title=conv.title,
            project_name=project.name,
            model=conv.model,
            created_at=conv.created_at,
            updated_at=conv.updated_at,
            shared_at=share.created_at,
            turns=turn_views,
        )


def _agent_allowed_providers(db, agent_id: str) -> set[str] | None:
    """Return the agent's provider allowlist, or None when unrestricted."""

    setting = db.get(Setting, "assistant_agent_profiles")
    if setting is None or not setting.value:
        return None
    try:
        profiles = json.loads(setting.value)
    except (TypeError, ValueError):
        raise HTTPException(422, "Agent provider profile is invalid") from None
    if not isinstance(profiles, dict):
        raise HTTPException(422, "Agent provider profile is invalid")
    profile = profiles.get(agent_id)
    if not isinstance(profile, dict):
        return None
    providers = profile.get("providers")
    if not isinstance(providers, list):
        return None
    allowed = {value for value in providers if isinstance(value, str) and value}
    return allowed or None


def _model_effort_levels(provider: Provider, model: str) -> set[str]:
    if not provider.model_capabilities:
        return set()
    try:
        capabilities = json.loads(provider.model_capabilities)
    except (TypeError, ValueError):
        return set()
    if not isinstance(capabilities, dict):
        return set()
    capability = capabilities.get(model)
    if not isinstance(capability, dict):
        return set()
    levels = capability.get("effort_levels")
    if not isinstance(levels, list):
        return set()
    return {level for level in levels if isinstance(level, str)}


def _validate_effort(provider, model: str, runner, effort: str | None) -> None:
    if effort is None:
        return
    agent_levels = set(getattr(runner, "effort_levels", ()) or ())
    if (
        effort not in EFFORT_LEVELS
        or effort not in _model_effort_levels(provider, model)
        or effort not in agent_levels
    ):
        raise HTTPException(
            422, "Effort level is not supported for this model and agent"
        )


def _model_allows_images(provider: Provider, model: str) -> bool:
    if not provider.model_capabilities:
        return False
    try:
        capabilities = json.loads(provider.model_capabilities)
    except (TypeError, ValueError):
        return False
    if not isinstance(capabilities, dict):
        return False
    capability = capabilities.get(model)
    return bool(isinstance(capability, dict) and capability.get("vision") is True)


def _reject_images_for_text_model(provider: Provider, model: str, staged) -> None:
    if any(item.is_image for item in staged) and not _model_allows_images(
        provider, model
    ):
        raise HTTPException(
            422,
            "当前模型不支持图片，请更换支持图片的模型或移除图片附件",
        )


async def _start_turn(
    body: AskRequest,
    staged,
    request: Request,
    requester: Requester,
):
    now = datetime.now(UTC)
    cleanup_expired_sessions()
    if body.conversation_id:
        with sessions()() as db:
            existing, existing_project = _require_owned_conversation(
                db, body.conversation_id, requester, allow_archived=True
            )
            if not existing.resumable:
                raise HTTPException(
                    409, "Conversation session expired and cannot be resumed"
                )
            try:
                _expected_agent_id, expected_runner = preview_runner_for_request(
                    db,
                    conversation=existing,
                    agent_profile_id=body.agent_profile_id,
                    agent=body.agent,
                )
            except AssistantResolutionError as exc:
                raise HTTPException(exc.status_code, exc.message) from None
            bound_project = existing_project.id
            if body.project is not None and body.project != bound_project:
                raise HTTPException(409, "对话已绑定其它项目，请新建对话")
            resolved_project = _resolve_ask_project(db, bound_project, requester)
            project_id = resolved_project.id
            project_type = resolved_project.type or "warehouse"
    else:
        with sessions()() as db:
            try:
                _expected_agent_id, expected_runner = preview_runner_for_request(
                    db,
                    agent_profile_id=body.agent_profile_id,
                    agent=body.agent,
                )
            except AssistantResolutionError as exc:
                raise HTTPException(exc.status_code, exc.message) from None
            resolved_project = _resolve_ask_project(db, body.project, requester)
            project_id = resolved_project.id
            project_type = resolved_project.type or "warehouse"
    from .mcp_context import (
        EVAL_HEADER,
        EVAL_MODE_HEADER,
        EVAL_MODE_QUERY,
        generation_bound_eval_credential,
        resolve_eval_binding,
    )
    from .project_context import RETRIEVAL_MODES, generation_is_built

    marker = request.headers.get(EVAL_HEADER)
    eval_binding = resolve_eval_binding(marker)
    source = "eval" if eval_binding and eval_binding[0] == project_id else "online"
    mode = request.headers.get(EVAL_MODE_HEADER)
    sampling_token = None
    if mode is not None:
        if mode not in RETRIEVAL_MODES:
            raise HTTPException(422, "Invalid evaluation retrieval mode")
        sampling_token = marker
        credential = generation_bound_eval_credential(sampling_token, project_id)
        assert credential.generation is not None
        if not generation_is_built(project_id, credential.generation):
            raise HTTPException(404, "Generation not found")
        source = "eval"
    mcp_url = public_base_url() + "/mcp/"
    if mode is not None:
        mcp_url += f"?{EVAL_MODE_QUERY}={mode}"

    if body.skill_name is not None and not bool(
        getattr(expected_runner, "supports_skills", False)
    ):
        raise HTTPException(422, "当前 Agent Runner 不支持调用 Skill")

    secret_stack = contextlib.ExitStack()
    skill_snapshot = None
    mounted_skills: tuple = ()
    skill_secrets: dict[str, str] = {}
    committed_turn_id = None
    try:
        if bool(getattr(expected_runner, "supports_skills", False)):
            skill_snapshot, mounted_skills, skill_secrets = secret_stack.enter_context(
                project_skill_run_secrets(requester, project_id, body.skill_name)
            )
        with sessions()() as env_db:
            personal_env = decrypt_user_env_vars(env_db, requester.id)
        if personal_env:
            merged_env = dict(personal_env)
            merged_env.update(skill_secrets)
            skill_secrets = merged_env
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            conversation: Conversation | None = None
            if body.conversation_id:
                conversation = db.get(Conversation, body.conversation_id)
                if conversation is None or conversation.owner_id != requester.id:
                    raise HTTPException(404, "Conversation not found")
                if not conversation.resumable:
                    raise HTTPException(
                        409, "Conversation session expired and cannot be resumed"
                    )
                if conversation.project_id != project_id:
                    raise HTTPException(409, "对话已绑定其它项目，请新建对话")
                if (
                    conversation_has_work(conversation.id)
                    or db.query(Turn.id)
                    .filter_by(conversation_id=conversation.id, status="running")
                    .first()
                ):
                    raise HTTPException(409, "回合正在处理")
                sequence = (
                    db.query(func.max(Turn.sequence))
                    .filter(Turn.conversation_id == conversation.id)
                    .scalar()
                    or 0
                ) + 1
            else:
                sequence = 1

            try:
                resolved = resolve_assistant_target(
                    db,
                    owner_id=requester.id,
                    conversation=conversation,
                    agent_profile_id=body.agent_profile_id,
                    agent=body.agent,
                    provider_id=body.provider_id,
                    model=body.model,
                    legacy_allowed_providers=_agent_allowed_providers,
                    check_runner_available=False,
                )
            except AssistantResolutionError as exc:
                raise HTTPException(exc.status_code, exc.message) from None

            agent_id = resolved.agent_id
            agent_profile_id = resolved.agent_profile_id
            provider = resolved.provider
            provider_id = provider.id
            model = resolved.model
            runner = resolved.runner
            if body.skill_name is not None and not bool(
                getattr(runner, "supports_skills", False)
            ):
                raise HTTPException(422, "当前 Agent Runner 不支持调用 Skill")
            _validate_effort(provider, model, runner, body.effort)
            _reject_images_for_text_model(provider, model, staged)
            if not resolved.runner_available:
                raise HTTPException(503, "Agent runtime is not installed")

            if conversation is None:
                conversation = Conversation(
                    id=uuid.uuid4().hex,
                    owner_id=requester.id,
                    project_id=project_id,
                    title=body.question.strip()[:100],
                    agent=agent_id,
                    agent_profile_id=agent_profile_id,
                    provider_id=provider_id,
                    model=model,
                    created_at=now,
                    updated_at=now,
                )
                db.add(conversation)
                db.flush()
            else:
                conversation.agent = agent_id
                if (
                    conversation.agent_profile_id is None
                    and agent_profile_id is not None
                ):
                    conversation.agent_profile_id = agent_profile_id
                conversation.provider_id = provider_id
                conversation.model = model
                conversation.updated_at = now
            provider_settings = provider_config(provider)
            if source != "eval":
                try:
                    provider_settings.api_key = resolve_user_llm_key(db, requester.id)
                except PersonalLlmKeyMissingError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from None
            turn = Turn(
                conversation_id=conversation.id,
                provider_id=provider_id,
                model=model,
                effort=body.effort,
                sequence=sequence,
                question=body.question.strip(),
                skill_name=skill_snapshot.name if skill_snapshot is not None else None,
                source=source,
                status="running",
                answer="",
                sql="[]",
                citations="[]",
                started_at=now,
            )
            db.add(turn)
            db.flush()
            turn_id = turn.id
            conversation_id = conversation.id
            initial_events: list[EventView] = []
            if body.concept_selection is not None and source == "online":
                try:
                    with db.begin_nested():
                        events = record_concept_selection(
                            db, conversation, turn_id, body.concept_selection
                        )
                        db.add_all(events)
                    initial_events = [_event(event) for event in events]
                except SQLAlchemyError:
                    logger.warning(
                        "Could not save concept selection for turn %s", turn_id
                    )

        committed_turn_id = turn_id
        workspace = agent_root() / conversation_id
        prompt = body.question.strip()
        if sampling_token is not None:
            prompt += (
                "\n\n本轮为只读评测。需要计算时，返回通过 validate_sql 的完整 SQL"
                " 代码块及引用，由评测器执行。请直接提交 SQL 答案，无需调用 propose_query。"
            )
        if staged:
            try:
                attachments = store_uploads(agent_root(), conversation_id, staged)
            except (AttachmentLimitError, AttachmentStorageError, OSError):
                message = "附件保存失败，请重试"
                _finish_turn(
                    turn_id, "failed", AgentEvent(ERROR, {"message": message}), message
                )
                raise HTTPException(500, message) from None
            attachment_json = json.dumps(
                _attachment_metadata(attachments), ensure_ascii=False
            )
            with sessions().begin() as db:
                turn_row = db.get(Turn, turn_id)
                if turn_row is not None:
                    turn_row.attachments = attachment_json
            prompt = build_attachment_prompt(prompt, attachments)
        else:
            attachments = []
        retrieval_project = current_project(project_id)
        run_request = AgentTurnRequest(
            conversation_id=conversation_id,
            prompt=prompt,
            session_id=conversation_id,
            workspace=workspace,
            provider=provider_settings,
            model=model,
            mcp_url=mcp_url,
            mcp_token=sampling_token
            or issue_agent_credential(
                requester.id, conversation_id, turn_id, project_id=project_id
            ),
            turn_id=turn_id,
            effort=body.effort,
            project_type=project_type,
            knowledge_retrieval_mode=mode or retrieval_project.retrieval_mode,
            migration_exclusive=retrieval_project.migration_exclusive,
            attachments=tuple(attachments),
            skill=skill_snapshot,
            mounted_skills=mounted_skills,
            skill_secrets=skill_secrets,
        )
        if source == "eval" and sampling_token is None:
            from .mcp_context import register_eval_token, unregister_eval_token

            register_eval_token(run_request.mcp_token, project_id)
            secret_stack.callback(unregister_eval_token, run_request.mcp_token)
        response = _stream_response(
            _subscribe(
                conversation_id,
                turn_id,
                initial={
                    "conversation_id": conversation_id,
                    "turn_id": turn_id,
                    "attachments": _attachment_metadata(run_request.attachments),
                },
            )
        )
        eval_token = request.headers.get("x-dataagent-eval-token", "")
        start_turn_work(
            conversation_id,
            turn_id,
            lambda work: _run_stream(
                run_request,
                runner,
                work,
                eval_token,
                start_seq=len(initial_events),
                project_id=project_id,
                cleanup_stack=secret_stack,
            ),
        )
        return response
    except BaseException:
        try:
            if committed_turn_id is not None:
                with sessions()() as db:
                    turn = db.get(Turn, committed_turn_id)
                    running = turn is not None and turn.status == "running"
                if running:
                    _finish_turn(
                        committed_turn_id, "failed", None, "Agent preparation failed"
                    )
        finally:
            secret_stack.close()
        raise


@router.post("/api/v1/conversations/ask")
async def ask(
    body: AskRequest,
    request: Request,
    requester: Annotated[Requester, Depends(current_requester)],
):
    return await _start_turn(body, [], request, requester)


@router.post("/api/v1/conversations/ask-with-attachments")
async def ask_with_attachments(
    request: Request,
    requester: Annotated[Requester, Depends(current_requester)],
    question: Annotated[str, Form(min_length=1, max_length=20000, pattern=r"\S")],
    attachments: Annotated[list[UploadFile] | None, File()] = None,
    agent_profile_id: Annotated[str | None, Form()] = None,
    agent: Annotated[str | None, Form()] = None,
    provider_id: Annotated[str | None, Form()] = None,
    model: Annotated[str | None, Form()] = None,
    effort: Annotated[str | None, Form()] = None,
    conversation_id: Annotated[str | None, Form()] = None,
    project: Annotated[str | None, Form()] = None,
    skill_name: Annotated[str | None, Form()] = None,
    concept_selection: Annotated[Json[ConceptSelection] | None, Form()] = None,
):
    try:
        body = AskRequest(
            question=question,
            agent_profile_id=agent_profile_id,
            agent=agent,
            provider_id=provider_id,
            model=model,
            effort=effort,
            conversation_id=conversation_id,
            project=project,
            skill_name=skill_name,
            concept_selection=concept_selection,
        )
    except ValueError:
        raise HTTPException(422, "请求参数不合法") from None
    try:
        staged = await stage_uploads(attachments or [])
    except AttachmentLimitError as exc:
        raise HTTPException(413, str(exc)) from None
    try:
        return await _start_turn(body, staged.items, request, requester)
    finally:
        staged.close()


@router.post(
    "/api/v1/conversations/{conversation_id}/turns/{turn_id}/clarifications/answer",
    status_code=204,
)
def answer_clarification(
    conversation_id: str,
    turn_id: int,
    body: ClarificationAnswerRequest,
    requester: Annotated[Requester, Depends(current_requester)],
) -> None:
    not_found = HTTPException(404, "Conversation not found")
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        _, project = _require_owned_conversation(db, conversation_id, requester)
        turn = db.get(Turn, turn_id)
        if turn is None or turn.conversation_id != conversation_id:
            raise not_found
        rows = (
            db.query(TurnEvent).filter_by(turn_id=turn_id).order_by(TurnEvent.seq).all()
        )
        offered: dict[str, set[str]] = {}
        answered: dict[str, str] = {}
        for row in rows:
            if row.type == "clarification":
                offered.update(
                    clarification_option_ids(json.loads(row.data).get("questions"))
                )
            elif row.type == "clarification_answered":
                answered.update(
                    (choice["question_id"], choice["option_id"])
                    for choice in json.loads(row.data)["choices"]
                )

        choices = {choice.question_id: choice for choice in body.choices}
        if len(choices) != len(body.choices):
            raise HTTPException(422, "每个澄清问题只能选一个选项")
        if any(
            choice.option_id not in offered.get(question_id, ())
            for question_id, choice in choices.items()
        ):
            raise not_found
        if any(
            choices[qid].option_id != answered[qid]
            for qid in choices.keys() & answered.keys()
        ):
            raise HTTPException(409, "澄清问题已应答")
        remaining = choices.keys() - answered.keys()
        if not remaining:
            return
        seq = rows[-1].seq + 1
        for clarification in db.query(Clarification).filter_by(
            conversation_id=conversation_id, owner_id=requester.id
        ):
            options_by_question = clarification_option_ids(
                json.loads(clarification.questions)
            )
            group = [
                choices[question_id]
                for question_id, options in options_by_question.items()
                if question_id in remaining
                and choices[question_id].option_id in options
            ]
            if not group:
                continue
            clarification.status = "answered"
            db.add(clarification_answered_event(turn_id, seq, clarification.id, group))
            remaining.difference_update(choice.question_id for choice in group)
            if not remaining:
                if project.status in FROZEN_STATUSES:
                    raise HTTPException(409, ARCHIVED_DETAIL)
                if turn.status == "running":
                    raise HTTPException(409, "澄清所在轮次仍在运行")
                return
            seq += 1
        raise not_found


@router.post(
    "/api/v1/conversations/{conversation_id}/turns/{turn_id}/queries/{query_id}/execute"
)
async def confirm_query(
    conversation_id: str,
    turn_id: int,
    query_id: str,
    request: Request,
    requester: Annotated[Requester, Depends(query_requester)],
):
    from .query_api import _call_config, execute_for_turn

    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        conversation = db.get(Conversation, conversation_id)
        turn = db.get(Turn, turn_id)
        if (
            conversation is None
            or conversation.owner_id != requester.id
            or turn is None
            or turn.conversation_id != conversation_id
        ):
            raise HTTPException(404, "Conversation not found")
        if conversation_has_work(conversation_id):
            raise HTTPException(409, "回合正在处理")
        if turn.status != "awaiting_confirmation":
            if not _has_project_read(
                db, requester.id, db.get(Project, conversation.project_id)
            ):
                raise HTTPException(404, "Conversation not found")
            if turn.status not in ("failed", "completed"):
                raise HTTPException(409, "查询不在等待确认状态")
            retryable = (
                ("planned", "failed") if turn.status == "failed" else ("failed",)
            )
            saved = db.get(QueryExecution, query_id)
            if (
                saved is None
                or saved.owner_id != requester.id
                or saved.conversation_id != conversation_id
                or saved.turn_id != turn_id
                or saved.status not in retryable
            ):
                raise HTTPException(409, "查询不在等待确认状态")
        plans = db.query(TurnEvent).filter_by(turn_id=turn_id, type="query_plan").all()
        if not any(json.loads(event.data).get("id") == query_id for event in plans):
            raise HTTPException(404, "查询计划不存在")
        runner = resolve_runner_adapter(db, conversation.agent)
        provider_id = turn.provider_id or conversation.provider_id
        provider = db.get(Provider, provider_id)
        if runner is None or not runner.available() or provider is None:
            require_query_project_access(
                db, conversation.project_id, requester, permission="sql.execute"
            )
            raise HTTPException(503, "Agent runtime is unavailable")
        provider_settings = provider_config(provider)
        if turn.source != "eval":
            try:
                provider_settings.api_key = resolve_user_llm_key(db, requester.id)
            except PersonalLlmKeyMissingError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from None
        model = turn.model or conversation.model
        effort = turn.effort
        conversation_project_id = conversation.project_id
        turn_source = turn.source
        project_row = db.get(Project, conversation_project_id)
        conversation_project_type = (
            project_row.type if project_row is not None else "warehouse"
        )
        seq = (
            db.query(func.max(TurnEvent.seq)).filter_by(turn_id=turn_id).scalar() or 0
        ) + 1
        turn.status = "running"
        turn.finished_at = None
        turn.error = None
    ready = asyncio.get_running_loop().create_future()
    eval_token = request.headers.get("x-dataagent-eval-token", "")

    async def execute(work: TurnWork):
        try:
            await resume(work)
        except asyncio.CancelledError:
            if not ready.done():
                ready.cancel()
            raise
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            raise

    async def resume(work: TurnWork):
        if work.cancel_reason is not None:
            ready.cancel()
            return
        try:
            result = await execute_for_turn(
                query_id, requester, conversation_id, turn_id
            )
            _, config = _call_config(conversation_project_id)
            with sessions()() as db:
                saved = db.get(QueryExecution, query_id)
                full = json.loads(saved.rows)
            agent_input = {
                "status": "executed",
                "row_count": result["row_count"],
                "columns": result["columns"],
            }
            if config.get("interpret_results", True):
                agent_input["rows"] = full["data"][:50]
            prompt = "查询已执行，请根据以下结果信息给出结论：\n" + json.dumps(
                agent_input, ensure_ascii=False
            )
            if result.get("executed_sql"):
                prompt = (
                    "只解释查询结果。系统会展示实际执行的 SQL 和方言，请勿在结论中写 SQL 或 SQL 标题。\n"
                    + prompt
                )
            event = AgentEvent("query_result", result)
            _record_event(turn_id, seq, event)
        except Exception:
            if work.cancel_reason is None:
                with sessions().begin() as db:
                    turn = db.get(Turn, turn_id)
                    saved = db.get(QueryExecution, query_id)
                    if saved and saved.status == "planned":
                        turn.status = "awaiting_confirmation"
                    else:
                        turn.status = "failed"
                        turn.finished_at = datetime.now(UTC)
            raise
        if work.cancel_reason is not None:
            ready.cancel()
            return
        retrieval_project = current_project(conversation_project_id)
        run_request = AgentTurnRequest(
            conversation_id=conversation_id,
            prompt=prompt,
            session_id=conversation_id,
            workspace=agent_root() / conversation_id,
            provider=provider_settings,
            model=model,
            mcp_url=public_base_url() + "/mcp/",
            mcp_token=issue_agent_credential(
                requester.id,
                conversation_id,
                turn_id,
                project_id=conversation_project_id,
            ),
            turn_id=turn_id,
            effort=effort,
            project_type=conversation_project_type,
            knowledge_retrieval_mode=retrieval_project.retrieval_mode,
            migration_exclusive=retrieval_project.migration_exclusive,
        )

        cleanup_stack = contextlib.ExitStack()
        if turn_source == "eval":
            from .mcp_context import register_eval_token, unregister_eval_token

            register_eval_token(run_request.mcp_token, conversation_project_id)
            cleanup_stack.callback(unregister_eval_token, run_request.mcp_token)

        ready.set_result(None)
        await _run_stream(
            run_request,
            runner,
            work,
            eval_token,
            seq + 1,
            False,
            project_id=conversation_project_id,
            cleanup_stack=cleanup_stack,
            confirmed_result=result,
        )

    task = start_turn_work(conversation_id, turn_id, execute)
    try:
        await asyncio.shield(ready)
    except asyncio.CancelledError:
        if not ready.cancelled():
            # The request disconnected. Observe a later handshake error.
            ready.add_done_callback(
                lambda future: None if future.cancelled() else future.exception()
            )
            raise
        await asyncio.gather(asyncio.shield(task), return_exceptions=True)
    return _stream_response(_subscribe(conversation_id, turn_id, seq - 1))


def _warn_about_stale_citations(project_id: str, event: AgentEvent) -> AgentEvent:
    from .change_impact_service import stale_query_warnings

    refs = [
        ref
        for citation in event.data.get("citations", [])
        if isinstance(citation, dict) and isinstance(ref := citation.get("ref"), str)
    ]
    warnings = stale_query_warnings(project_id, refs, "")
    if not warnings:
        return event
    text = "\n\n".join([event.data.get("text", ""), *warnings])
    return AgentEvent(DONE, {**event.data, "text": text})


async def _run_stream(
    run_request: AgentTurnRequest,
    runner,
    work: TurnWork,
    eval_token: str,
    start_seq: int = 0,
    include_conversation: bool = True,
    project_id: str | None = None,
    cleanup_stack: contextlib.ExitStack | None = None,
    confirmed_result: dict | None = None,
) -> None:
    with cleanup_stack or contextlib.nullcontext():
        await _process_events(
            run_request,
            runner,
            work,
            eval_token,
            start_seq,
            include_conversation,
            project_id,
            confirmed_result,
        )


async def _process_events(
    run_request: AgentTurnRequest,
    runner,
    work: TurnWork,
    eval_token: str,
    start_seq: int,
    include_conversation: bool,
    project_id: str | None,
    confirmed_result: dict | None,
) -> None:
    from .project_context import DEFAULT_PROJECT_ID
    from .telemetry import submit, trace_id

    if work.cancel_reason is not None:
        return
    turn_id = run_request.turn_id
    assert turn_id is not None
    conversation_id = run_request.conversation_id

    if project_id is None:
        with sessions()() as db:
            conv = db.get(Conversation, conversation_id)
            project_id = conv.project_id if conv is not None else DEFAULT_PROJECT_ID
    observation_id = trace_id(conversation_id, turn_id)
    secrets = (
        eval_token,
        run_request.mcp_token,
        run_request.provider.api_key or "",
        *(v for v in (run_request.skill_secrets or {}).values() if v),
    )
    with sessions()() as db:
        trace_turn = db.get(Turn, turn_id)
        # A missing Turn cannot be proven online, so fail closed: never send
        # conversation text and never attach the online source marker.
        evaluation = trace_turn is None or trace_turn.source == "eval"
        question = (
            trace_turn.question
            if trace_turn is not None and include_conversation
            else ""
        )
    trace_messages = [{"role": "user", "content": question}] if question else []
    trace = {
        "id": observation_id,
        "name": "online-conversation",
        "messages": trace_messages,
        "metadata": {
            "agent": runner.agent_id,
            "provider": run_request.provider.name,
            "model": run_request.model,
            "source": "eval" if evaluation else "online",
            "project_id": project_id,
            "traceId": observation_id,
        },
    }
    if include_conversation:
        submit("trace-create", trace, secrets, evaluation=evaluation)
    seq = start_seq
    has_query_result = confirmed_result is not None
    executed_sql = confirmed_result.get("executed_sql") if confirmed_result else None
    fallback_occurred = (
        confirmed_result is not None
        and confirmed_result.get("fallback_occurred") is True
    )
    try:
        async with runner_events(runner, run_request, work) as events:
            async for event in events:
                if work.cancel_reason is not None:
                    return
                if event.type == "query_result":
                    has_query_result = True
                if executed_sql and event.type == TEXT_DELTA:
                    # The final event carries the interpretation after removing SQL drafts.
                    continue
                if event.type == DONE:
                    if executed_sql:
                        answer = strip_sql_sections(event.data.get("text", ""))
                        if fallback_occurred:
                            notice = "该表不在 Doris，已改查 Hive。"
                            if notice not in answer:
                                answer = f"{answer}\n\n{notice}" if answer else notice
                        event = AgentEvent(
                            DONE, {**event.data, "text": answer, "sql": [executed_sql]}
                        )
                    elif not has_query_result:
                        event = _warn_about_stale_citations(project_id, event)
                _record_event(turn_id, seq, event)
                seq += 1
                if (
                    event.type == "tool_end"
                    and str(event.data.get("name", "")).endswith("propose_query")
                    and not event.data.get("is_error")
                ):
                    with sessions()() as db:
                        planned = (
                            db.query(QueryExecution)
                            .filter_by(
                                conversation_id=conversation_id,
                                turn_id=turn_id,
                                status="planned",
                            )
                            .order_by(QueryExecution.created_at.desc())
                            .first()
                        )
                        plan_data = (
                            json.loads(planned.plan_data)
                            if planned and planned.plan_data
                            else None
                        )
                    if plan_data:
                        plan_event = AgentEvent("query_plan", plan_data)
                        _record_event(turn_id, seq, plan_event)
                        _finish_turn(turn_id, "awaiting_confirmation", None)
                        return
                if event.type == "query_plan":
                    _finish_turn(turn_id, "awaiting_confirmation", None)
                    return
                if event.type == DONE:
                    answer_text = event.data.get("text", "")
                    done_messages = [
                        *trace_messages,
                        {"role": "assistant", "content": answer_text},
                    ]
                    submit(
                        "trace-create",
                        {**trace, "messages": done_messages},
                        secrets,
                        evaluation=evaluation,
                    )
                    _finish_turn(turn_id, "completed", event)
                    return
                elif event.type == ERROR:
                    _finish_turn(turn_id, "failed", event, event.data.get("message"))
                    return
        if work.cancel_reason is None:
            message = "Agent ended without a final event"
            event = AgentEvent(ERROR, {"message": message})
            _record_event(turn_id, seq, event)
            _finish_turn(turn_id, "failed", event, message)
    except Exception as exc:  # noqa: BLE001 - report through the persisted stream
        if work.cancel_reason is not None:
            return
        details = failure_details(exc)
        label = failure_label(exc)
        logger.error(
            "Agent stream failed for conversation %s: %s", conversation_id, label
        )
        message = f"Agent failed: {label}"
        data = {"message": message}
        if details is not None:
            data["failure"] = details
        event = AgentEvent(ERROR, data)
        _record_event(turn_id, seq, event)
        _finish_turn(turn_id, "failed", event, message)
