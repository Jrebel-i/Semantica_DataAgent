"""Delegate a complete warehouse question to the online agent over MCP."""

import asyncio
import json
import logging
import os
import uuid
from datetime import UTC, datetime

from anyio.lowlevel import checkpoint_if_cancelled
from sqlalchemy import func, text

from .agent_runner import DONE, ERROR, AgentEvent, AgentTurnRequest
from .assistant_catalog import (
    AssistantResolutionError,
    is_catalog_governed,
    resolve_assistant_target,
)
from .auth import issue_agent_credential
from .conversation_api import (
    TurnWork,
    _finish_turn,
    _record_event,
    agent_root,
    cleanup_expired_sessions,
    conversation_has_work,
    public_base_url,
    runner_events,
    start_turn_work,
)
from .db import Conversation, Provider, Setting, Turn, sessions
from .mcp_context import current_requester
from .mcp_contract import ToolInvalidInput, ToolUnavailable
from .personal_settings import PersonalLlmKeyMissingError, resolve_user_llm_key
from .project_context import current_project
from .provider_api import provider_config

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 300.0
SETTING_KEYS = {
    "assistant_agent": "DATAAGENT_ASK_AGENT",
    "assistant_provider_id": "DATAAGENT_ASK_PROVIDER_ID",
    "assistant_model": "DATAAGENT_ASK_MODEL",
    "assistant_timeout_seconds": "DATAAGENT_ASK_TIMEOUT_SECONDS",
}


def _configured(key: str) -> str | None:
    with sessions()() as db:
        row = db.get(Setting, key)
    value = row.value if row is not None else None
    if value:
        return value
    return os.environ.get(SETTING_KEYS[key]) or None


def _timeout() -> float:
    raw = _configured("assistant_timeout_seconds")
    if raw is None:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = 0
    if not 0.1 <= value <= 3600:
        raise RuntimeError("assistant_timeout_seconds must be between 0.1 and 3600")
    return value


def _legacy_choices(db) -> tuple[str, str, str]:
    agent_id = _configured("assistant_agent") or "pi"
    provider_id = _configured("assistant_provider_id")
    model = _configured("assistant_model")
    provider = db.get(Provider, provider_id) if provider_id else None
    if provider is None and provider_id is None:
        provider = db.query(Provider).order_by(Provider.name, Provider.id).first()
    if provider is None:
        raise ToolInvalidInput("The default assistant provider is not configured")
    models = json.loads(provider.models)
    if not models:
        raise ToolInvalidInput("The default assistant model is not configured")
    if not model:
        model = models[0]
    if model not in models:
        raise ToolInvalidInput("The default assistant model is not configured")
    return agent_id, provider.id, model


def _resolve_target_for_mcp(db, **kwargs):
    try:
        return resolve_assistant_target(db, **kwargs)
    except AssistantResolutionError as exc:
        if exc.status_code == 503:
            raise ToolUnavailable(exc.message) from None
        raise ToolInvalidInput(exc.message) from None


def _choices() -> tuple[str, str, str]:
    with sessions()() as db:
        if is_catalog_governed(db):
            resolved = _resolve_target_for_mcp(db, owner_id=None)
            return resolved.agent_id, resolved.provider.id, resolved.model
        return _legacy_choices(db)


def _start_turn(
    question: str,
    conversation_id: str | None,
    owner_id: str,
    project_id: str,
):
    now = datetime.now(UTC)
    cleanup_expired_sessions()
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        conversation: Conversation | None = None
        if conversation_id:
            conversation = db.get(Conversation, conversation_id)
            if conversation is None or conversation.owner_id != owner_id:
                raise ValueError("Conversation not found")
            if conversation.project_id != project_id:
                raise ToolInvalidInput("对话已绑定其它项目，请新建对话")
            if not conversation.resumable:
                raise ValueError("Conversation session expired and cannot be resumed")
            if (
                conversation_has_work(conversation.id)
                or db.query(Turn.id)
                .filter_by(conversation_id=conversation.id, status="running")
                .first()
            ):
                raise ToolInvalidInput("回合正在处理")
            sequence = (
                db.query(func.max(Turn.sequence))
                .filter(Turn.conversation_id == conversation.id)
                .scalar()
                or 0
            ) + 1
        else:
            sequence = 1

        governed = is_catalog_governed(db)
        if governed or conversation is not None:
            resolved = _resolve_target_for_mcp(
                db,
                owner_id=owner_id,
                conversation=conversation,
            )
        else:
            agent_id, provider_id, model = _legacy_choices(db)
            resolved = _resolve_target_for_mcp(
                db,
                owner_id=owner_id,
                conversation=None,
                agent=agent_id,
                provider_id=provider_id,
                model=model,
            )

        agent_id = resolved.agent_id
        provider = resolved.provider
        provider_id = provider.id
        model = resolved.model
        runner = resolved.runner

        if conversation is None:
            conversation = Conversation(
                id=uuid.uuid4().hex,
                owner_id=owner_id,
                project_id=project_id,
                title=question.strip()[:100],
                agent=agent_id,
                agent_profile_id=resolved.agent_profile_id,
                provider_id=provider_id,
                model=model,
                created_at=now,
                updated_at=now,
            )
            db.add(conversation)
            db.flush()
        else:
            if (
                conversation.agent_profile_id is None
                and resolved.agent_profile_id is not None
            ):
                conversation.agent_profile_id = resolved.agent_profile_id
            conversation.updated_at = now

        cfg = provider_config(provider)
        try:
            cfg.api_key = resolve_user_llm_key(db, current_requester().id)
        except PersonalLlmKeyMissingError as exc:
            raise ToolInvalidInput(str(exc)) from None

        turn = Turn(
            conversation_id=conversation.id,
            provider_id=provider_id,
            model=model,
            sequence=sequence,
            question=question.strip(),
            status="running",
            answer="",
            sql="[]",
            citations="[]",
            started_at=now,
        )
        db.add(turn)
        db.flush()
        return {
            "conversation_id": conversation.id,
            "turn_id": turn.id,
            "agent": agent_id,
            "provider": cfg,
            "model": model,
            "runner": runner,
            "project_id": project_id,
        }


async def _run_turn(
    context: dict, question: str, timeout: float, work: TurnWork
) -> dict:
    if work.cancel_reason is not None:
        raise asyncio.CancelledError
    project_id = context["project_id"]
    retrieval_project = current_project(project_id)
    request = AgentTurnRequest(
        conversation_id=context["conversation_id"],
        prompt=question.strip(),
        session_id=context["conversation_id"],
        workspace=agent_root() / context["conversation_id"],
        provider=context["provider"],
        model=context["model"],
        mcp_url=public_base_url() + "/mcp/",
        mcp_token=issue_agent_credential(
            current_requester().id,
            context["conversation_id"],
            context["turn_id"],
            project_id=context["project_id"],
        ),
        turn_id=context["turn_id"],
        project_type=retrieval_project.project_type,
        knowledge_retrieval_mode=retrieval_project.retrieval_mode,
        migration_exclusive=retrieval_project.migration_exclusive,
    )
    seq = 0
    terminal = False
    try:
        # Exit the answer deadline before closing the iterator, even on timeout.
        async with (
            runner_events(context["runner"], request, work) as events,
            asyncio.timeout(timeout),
        ):
            async for event in events:
                if work.cancel_reason is not None:
                    raise asyncio.CancelledError
                _record_event(context["turn_id"], seq, event)
                seq += 1
                if event.type == DONE:
                    terminal = True
                    _finish_turn(context["turn_id"], "completed", event)
                    return {
                        "status": "completed",
                        "conversation_id": context["conversation_id"],
                        "turn_id": context["turn_id"],
                        "answer": event.data.get("text", ""),
                        "sql": event.data.get("sql", []),
                        "citations": event.data.get("citations", []),
                    }
                if event.type == ERROR:
                    terminal = True
                    message = event.data.get("message", "Agent failed")
                    _finish_turn(context["turn_id"], "failed", event, message)
                    raise RuntimeError(message)
        if work.cancel_reason is not None:
            raise asyncio.CancelledError
        terminal = True
        message = "Agent ended without a final event"
        _finish_turn(context["turn_id"], "failed", None, message)
        raise RuntimeError(message)
    except TimeoutError:
        if work.cancel_reason is not None:
            raise asyncio.CancelledError from None
        message = f"Online agent did not finish within {timeout:g} seconds"
        event = AgentEvent(ERROR, {"message": message})
        _record_event(context["turn_id"], seq, event)
        _finish_turn(context["turn_id"], "failed", event, message)
        raise ToolUnavailable(
            message,
            conversation_id=context["conversation_id"],
            turn_id=context["turn_id"],
        ) from None
    except Exception as exc:
        if not terminal and work.cancel_reason is None:
            _finish_turn(
                context["turn_id"],
                "failed",
                None,
                str(exc) or type(exc).__name__,
            )
        raise


async def ask_dataagent(
    question: str,
    conversation_id: str | None = None,
    project_id: str | None = None,
) -> dict:
    """Ask the configured online agent and wait for its final answer.

    Reuse ``conversation_id`` to continue the same conversation and agent
    session.  The conversation belongs to the MCP caller's token and stays
    bound to the project resolved for the MCP request.  A timeout is reported
    as ``unavailable`` together with that conversation id so the caller can
    continue instead of losing the work.
    """
    if not question or not question.strip():
        raise ValueError("question is required")
    from .project_context import DEFAULT_PROJECT_ID

    requester = current_requester()
    timeout = _timeout()
    context = _start_turn(
        question,
        conversation_id,
        requester.id,
        project_id or DEFAULT_PROJECT_ID,
    )
    task = start_turn_work(
        context["conversation_id"],
        context["turn_id"],
        lambda work: _run_turn(context, question, timeout, work),
    )
    try:
        result = await asyncio.shield(task)
    except asyncio.CancelledError:
        if task.cancelled():
            raise ToolUnavailable(
                "Online turn was cancelled",
                conversation_id=context["conversation_id"],
                turn_id=context["turn_id"],
            ) from None
        raise
    await checkpoint_if_cancelled()
    return result
