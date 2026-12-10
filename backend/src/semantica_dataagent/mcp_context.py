"""Per-request identity shared by MCP tools.

The MCP transport authenticates the bearer token in middleware.  Tools run
inside that middleware's context, so they can use the same caller identity and,
for requests made by an online agent, the conversation that owns the turn.

The middleware also resolves one project for the request.  Credentials issued
to an online agent or a dedicated evaluation run carry the project they are
locked to; ordinary tokens may select a project in the query string or the
``X-Dataagent-Project`` header.  The resolved id (or a safe tool error when
selection is ambiguous) is bound together with the identity so every tool reads
the same project.
"""

from __future__ import annotations

import json
import os
import secrets
import time
import uuid
from collections.abc import Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import TYPE_CHECKING

from .auth import Requester
from .db import EvalCredential, Project, digest, sessions
from .project_context import DEFAULT_PROJECT_ID

if TYPE_CHECKING:
    from .knowledge import SearchResult

CONVERSATION_HEADER = "x-dataagent-conversation-id"
TURN_HEADER = "x-dataagent-turn-id"
PROJECT_HEADER = "x-dataagent-project"
PROJECT_QUERY = "project"
EVAL_HEADER = "x-dataagent-eval-token"
EVAL_MODE_HEADER = "x-dataagent-eval-retrieval-mode"
EVAL_MODE_QUERY = "eval_retrieval_mode"
EVAL_BASELINE_HEADER = "x-dataagent-eval-baseline-generation"

_eval_retrieval_mode: ContextVar[str | None] = ContextVar(
    "mcp_eval_retrieval_mode", default=None
)


def evaluation_retrieval_mode() -> str | None:
    return _eval_retrieval_mode.get()


DEFAULT_EVAL_TTL_SECONDS = 3600
MAX_EVAL_TTL_SECONDS = 86400
DEFAULT_EVAL_ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        "describe_tables",
        "search_knowledge",
        "lookup_dim_values",
        "list_categories",
        "list_documents",
        "read_category_index",
        "read_document",
        "read_concept",
        "read_metric",
        "get_lineage",
        "read_task_sql",
        "validate_sql",
        "find_join_path",
        "request_clarification",
        "get_capabilities",
    }
)

_requester: ContextVar[Requester | None] = ContextVar("mcp_requester", default=None)
_conversation_id: ContextVar[str | None] = ContextVar(
    "mcp_conversation_id", default=None
)


_turn_id: ContextVar[str | None] = ContextVar("mcp_turn_id", default=None)
_project_id: ContextVar[str | None] = ContextVar("mcp_project_id", default=None)
_project_error: ContextVar[str | None] = ContextVar("mcp_project_error", default=None)
_project_error_status: ContextVar[int | None] = ContextVar(
    "mcp_project_error_status", default=None
)
_suppress_trajectory: ContextVar[bool] = ContextVar(
    "mcp_suppress_trajectory", default=False
)


_evaluation_read_only: ContextVar[bool] = ContextVar(
    "mcp_evaluation_read_only", default=False
)
_allowed_tools: ContextVar[frozenset[str] | None] = ContextVar(
    "mcp_allowed_tools", default=None
)


@dataclass
class SearchMetaSlot:
    """Mutable per-request holder so to_thread calls can pass SearchResult back."""

    meta: SearchResult | None = None


_search_meta_slot: ContextVar[SearchMetaSlot | None] = ContextVar(
    "mcp_search_meta_slot", default=None
)


@contextmanager
def bind_search_meta_slot():
    slot = SearchMetaSlot()
    token = _search_meta_slot.set(slot)
    try:
        yield slot
    finally:
        _search_meta_slot.reset(token)


def record_search_meta(meta: SearchResult) -> None:
    slot = _search_meta_slot.get()
    if slot is not None:
        slot.meta = meta


def evaluation_read_only() -> bool:
    return _evaluation_read_only.get()


def current_allowed_tools() -> frozenset[str] | None:
    return _allowed_tools.get()


@contextmanager
def bind_mcp_context(
    requester: Requester,
    conversation_id: str | None = None,
    turn_id: str | None = None,
    *,
    project_id: str | None = None,
    project_error: str | None = None,
    project_error_status: int | None = None,
    suppress_trajectory: bool = False,
    evaluation_read_only: bool = False,
    allowed_tools: frozenset[str] | None = None,
    evaluation_mode: str | None = None,
):
    requester_token = _requester.set(requester)
    conversation_token = _conversation_id.set(conversation_id or None)
    turn_token = _turn_id.set(turn_id)
    project_token = _project_id.set(project_id or None)
    project_error_token = _project_error.set(project_error or None)
    project_error_status_token = _project_error_status.set(project_error_status)
    suppress_token = _suppress_trajectory.set(suppress_trajectory)
    read_only_token = _evaluation_read_only.set(evaluation_read_only)
    allowed_tools_token = _allowed_tools.set(allowed_tools)
    mode_token = _eval_retrieval_mode.set(
        evaluation_mode if evaluation_read_only else None
    )
    try:
        yield
    finally:
        _eval_retrieval_mode.reset(mode_token)
        _allowed_tools.reset(allowed_tools_token)
        _evaluation_read_only.reset(read_only_token)
        _suppress_trajectory.reset(suppress_token)
        _project_error_status.reset(project_error_status_token)
        _project_error.reset(project_error_token)
        _project_id.reset(project_token)
        _turn_id.reset(turn_token)
        _conversation_id.reset(conversation_token)
        _requester.reset(requester_token)


def current_requester() -> Requester:
    requester = _requester.get()
    if requester is None:
        raise RuntimeError("MCP request identity is unavailable")
    return requester


def current_conversation_id() -> str | None:
    return _conversation_id.get()


def current_turn_id() -> str | None:
    return _turn_id.get()


def current_project_id() -> str:
    """Return the project resolved for this request.

    Direct tool calls in tests and internal helpers that run outside the MCP
    middleware keep the historical default project.  A middleware resolution
    failure is raised as a tool error instead of silently falling back, so an
    ambiguous or forbidden selection can never read the default project.
    """
    error = _project_error.get()
    if error:
        from .mcp_contract import ToolInvalidInput

        raise ToolInvalidInput(error)
    return _project_id.get() or DEFAULT_PROJECT_ID


def current_project_error_status() -> int | None:
    """HTTP-style status for the rejection bound by the MCP middleware."""
    return _project_error_status.get()


def current_suppress_trajectory() -> bool:
    """Whether synthetic/evaluation MCP calls should skip trajectory persistence."""
    return bool(_suppress_trajectory.get())


@dataclass(frozen=True)
class EvalCredentialBinding:
    id: str
    project_id: str
    generation: str | None
    allowed_tools: frozenset[str]
    expires_at: datetime | None = None


_eval_lock = Lock()
_eval_bindings: dict[str, tuple[EvalCredentialBinding, float, bool]] = {}
_expired_eval_digests: set[str] = set()


def _reset_after_fork() -> None:
    global _eval_lock
    _eval_lock = Lock()
    _eval_bindings.clear()
    _expired_eval_digests.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def validate_eval_allowed_tools(
    allowed_tools: Sequence[str] | None,
) -> frozenset[str]:
    if allowed_tools is None:
        return DEFAULT_EVAL_ALLOWED_TOOLS
    if isinstance(allowed_tools, str) or not allowed_tools:
        raise ValueError("allowed_tools must be a non-empty list of allowed eval tools")
    requested = frozenset(allowed_tools)
    invalid = sorted(requested - DEFAULT_EVAL_ALLOWED_TOOLS)
    if invalid:
        raise ValueError(f"Unsupported evaluation tools: {', '.join(invalid)}")
    return requested


def _mark_eval_row_revoked(token_digest: str) -> None:
    if not os.environ.get("DATAAGENT_DB_PATH"):
        return
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        with sessions().begin() as db:
            row = db.get(EvalCredential, token_digest)
            if row is not None and row.revoked_at is None:
                row.revoked_at = now
    except Exception:  # noqa: BLE001, S110 - best-effort expiry persistence
        pass


def issue_eval_credential(
    project_id: str,
    *,
    generation: str | None = None,
    allowed_tools: Sequence[str] | None = None,
    ttl_seconds: float = MAX_EVAL_TTL_SECONDS,
    created_by: str | None = None,
    require_project_exists: bool = True,
) -> tuple[str, EvalCredentialBinding]:
    """Mint a dedicated, TTL-limited, project- and tool-scoped eval credential.

    Writes ONLY to ``eval_credentials`` (never ``users``, ``tokens``, or
    ``project_members``) so evaluation runs cannot authenticate on workbench or
    ordinary REST login endpoints.
    """
    if not 1 <= ttl_seconds <= MAX_EVAL_TTL_SECONDS:
        raise ValueError(f"ttl_seconds must be between 1 and {MAX_EVAL_TTL_SECONDS}")
    tools = validate_eval_allowed_tools(allowed_tools)
    token = secrets.token_urlsafe(32)
    token_digest = digest(token)
    cred_id = f"eval-{uuid.uuid4().hex}"
    now = datetime.now(UTC)
    now_naive = _naive_utc(now)
    expires_at = now + timedelta(seconds=ttl_seconds)
    expires_naive = _naive_utc(expires_at)

    with sessions().begin() as db:
        if require_project_exists and db.get(Project, project_id) is None:
            raise ValueError(f"project not found: {project_id}")
        db.query(EvalCredential).filter(
            EvalCredential.expires_at < now_naive - timedelta(days=7)
        ).delete(synchronize_session=False)
        db.add(
            EvalCredential(
                digest=token_digest,
                id=cred_id,
                project_id=project_id,
                generation=generation,
                allowed_tools=json.dumps(sorted(tools)),
                created_by=created_by,
                created_at=now_naive,
                expires_at=expires_naive,
                revoked_at=None,
            )
        )

    binding = EvalCredentialBinding(
        id=cred_id,
        project_id=project_id,
        generation=generation,
        allowed_tools=tools,
        expires_at=expires_at,
    )
    with _eval_lock:
        _expired_eval_digests.discard(token_digest)
        _eval_bindings[token_digest] = (binding, time.monotonic() + ttl_seconds, False)
    return token, binding


def register_eval_token(
    token: str,
    project_id: str,
    generation: str | None = None,
    *,
    ttl_seconds: float = MAX_EVAL_TTL_SECONDS,
    allowed_tools: Sequence[str] | None = None,
    persist: bool = False,
    created_by: str | None = None,
) -> EvalCredentialBinding:
    """Bind an ephemeral evaluation bearer token or session marker.

    When ``persist=False`` (the default used by ``conversation_api`` to mark an
    online ``AgentCredential`` turn as evaluation traffic), only an in-memory
    marker is stored; it does not grant standalone eval credential auth.
    """
    tools = validate_eval_allowed_tools(allowed_tools)
    token_digest = digest(token)
    cred_id = f"eval-{uuid.uuid4().hex}"
    now = datetime.now(UTC)
    expires_at = now + timedelta(seconds=ttl_seconds)
    if persist and os.environ.get("DATAAGENT_DB_PATH"):
        with sessions().begin() as db:
            existing = db.get(EvalCredential, token_digest)
            if existing is None:
                db.add(
                    EvalCredential(
                        digest=token_digest,
                        id=cred_id,
                        project_id=project_id,
                        generation=generation,
                        allowed_tools=json.dumps(sorted(tools)),
                        created_by=created_by,
                        created_at=_naive_utc(now),
                        expires_at=_naive_utc(expires_at),
                        revoked_at=None,
                    )
                )
            else:
                cred_id = existing.id
                existing.project_id = project_id
                existing.generation = generation
                existing.allowed_tools = json.dumps(sorted(tools))
                existing.expires_at = _naive_utc(expires_at)
                existing.revoked_at = None
    binding = EvalCredentialBinding(
        id=cred_id,
        project_id=project_id,
        generation=generation,
        allowed_tools=tools,
        expires_at=expires_at,
    )
    with _eval_lock:
        _expired_eval_digests.discard(token_digest)
        _eval_bindings[token_digest] = (
            binding,
            time.monotonic() + ttl_seconds,
            not persist,
        )
    return binding


def unregister_eval_token(token_or_id: str) -> None:
    """Revoke an evaluation credential or marker by plaintext secret or credential id."""
    if not token_or_id:
        return
    token_digest = digest(token_or_id)
    removed_digests: set[str] = {token_digest}
    with _eval_lock:
        _eval_bindings.pop(token_digest, None)
        for cached_digest, (binding, _, _) in list(_eval_bindings.items()):
            if binding.id == token_or_id:
                _eval_bindings.pop(cached_digest, None)
                removed_digests.add(cached_digest)
        _expired_eval_digests.update(removed_digests)
    if os.environ.get("DATAAGENT_DB_PATH"):
        now = datetime.now(UTC).replace(tzinfo=None)
        try:
            with sessions().begin() as db:
                rows = (
                    db.query(EvalCredential)
                    .filter(
                        (EvalCredential.digest == token_digest)
                        | (EvalCredential.id == token_or_id)
                    )
                    .all()
                )
                for row in rows:
                    row.revoked_at = now
                    with _eval_lock:
                        _eval_bindings.pop(row.digest, None)
                        _expired_eval_digests.add(row.digest)
        except Exception:  # noqa: BLE001, S110 - DB may not be migrated in unit tests
            pass


def _load_persisted_eval_credential(
    token_digest: str,
) -> EvalCredentialBinding | None:
    if not os.environ.get("DATAAGENT_DB_PATH"):
        return None
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        with sessions()() as db:
            row = db.get(EvalCredential, token_digest)
            if row is None or row.revoked_at is not None:
                return None
            if _naive_utc(row.expires_at) <= now:
                return None
            raw_tools = json.loads(row.allowed_tools)
            tools = frozenset(raw_tools) & DEFAULT_EVAL_ALLOWED_TOOLS
            if not tools:
                return None
            return EvalCredentialBinding(
                id=row.id,
                project_id=row.project_id,
                generation=row.generation,
                allowed_tools=tools,
                expires_at=row.expires_at,
            )
    except Exception:  # noqa: BLE001 - table may not exist in pre-0057 DBs
        return None


def resolve_eval_credential(token: str | None) -> EvalCredentialBinding | None:
    """Return an active dedicated eval credential binding, or ``None``.

    Rejects session-only markers (used by ``eval-exec`` agent turns), expired
    credentials, and revoked credentials.  Persisted credentials are also
    re-checked against SQLite so cross-process revocation takes effect
    immediately.
    """
    if not token:
        return None
    token_digest = digest(token)
    with _eval_lock:
        if token_digest in _expired_eval_digests:
            return None
        cached = _eval_bindings.get(token_digest)
        if cached is not None:
            binding, deadline, marker_only = cached
            if deadline <= time.monotonic():
                _eval_bindings.pop(token_digest, None)
                _expired_eval_digests.add(token_digest)
                expired = True
            else:
                expired = False
        else:
            binding = None
            marker_only = False
            expired = False
    if expired:
        _mark_eval_row_revoked(token_digest)
        return None
    if binding is not None:
        if marker_only:
            return None
        persisted = _load_persisted_eval_credential(token_digest)
        if persisted is None:
            with _eval_lock:
                _eval_bindings.pop(token_digest, None)
                _expired_eval_digests.add(token_digest)
            return None
        return persisted
    return _load_persisted_eval_credential(token_digest)


def generation_bound_eval_credential(
    token: str | None, project_id: str
) -> EvalCredentialBinding:
    """Require an active, dedicated credential for this project's published sample."""
    from fastapi import HTTPException

    credential = resolve_eval_credential(token)
    if (
        credential is None
        or credential.project_id != project_id
        or not credential.generation
    ):
        raise HTTPException(403, "A generation-bound evaluation credential is required")
    return credential


def resolve_eval_binding(token: str | None) -> tuple[str, str | None] | None:
    """Return ``(project_id, generation)`` when ``token`` is an active eval token or marker."""
    if not token:
        return None
    token_digest = digest(token)
    with _eval_lock:
        if token_digest in _expired_eval_digests:
            return None
        cached = _eval_bindings.get(token_digest)
        if cached is not None:
            binding, deadline, marker_only = cached
            if deadline <= time.monotonic():
                _eval_bindings.pop(token_digest, None)
                _expired_eval_digests.add(token_digest)
                expired = True
            else:
                expired = False
        else:
            binding = None
            marker_only = False
            expired = False
    if expired:
        _mark_eval_row_revoked(token_digest)
        return None
    if binding is not None:
        if marker_only:
            return (binding.project_id, binding.generation)
        persisted = _load_persisted_eval_credential(token_digest)
        if persisted is None:
            with _eval_lock:
                _eval_bindings.pop(token_digest, None)
                _expired_eval_digests.add(token_digest)
            return None
        return (persisted.project_id, persisted.generation)
    persisted = _load_persisted_eval_credential(token_digest)
    if persisted is None:
        return None
    return (persisted.project_id, persisted.generation)


def current_project_context():
    from . import project_context

    return project_context.current_project(current_project_id())


def current_project_type() -> str:
    """Return the immutable type of the project resolved for this request."""
    from . import project_context
    from .project_types import WAREHOUSE

    project_id = current_project_id()
    if project_id == project_context.DEFAULT_PROJECT_ID:
        return WAREHOUSE
    return project_context.project_type(project_id)
