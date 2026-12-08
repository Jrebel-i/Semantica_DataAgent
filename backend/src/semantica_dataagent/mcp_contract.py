"""Common validation, pagination and error handling for registered MCP tools."""

import asyncio
import base64
import functools
import hashlib
import json
import logging
import re

import httpx
import jsonschema
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, ListToolsRequest, TextContent
from neo4j.exceptions import DatabaseUnavailable, ServiceUnavailable, SessionExpired
from pymilvus.exceptions import (
    ConnectError,
    ConnectionNotExistException,
    MilvusUnavailableException,
)
from semantica.utils.exceptions import ProcessingError

from .embedding_client import EmbeddingError
from .storage_errors import StorageUnavailable

PAGE_ITEMS = 25
PAGE_CHARS = 12000
_VALID_CURSOR_MODES = ("items", "chars")
_VALID_RERANK_STATUSES = ("off", "skipped", "applied", "fallback")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CURSOR_PRECHECK_ERROR_MESSAGE = "游标已失效或不匹配，请移除 cursor，从第一页重新检索"
_CURSOR_POSTCHECK_ERROR_MESSAGE = "检索结果已变化，请移除 cursor，从第一页重新检索"
_CURSOR_NEXT_ACTION = "Remove cursor and rerun search_knowledge from page 1"


def canonical_json(obj) -> str:
    """Serialize an object deterministically for hashing and pagination."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _legacy_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _paginate_value(
    value, offset: int, serialize
) -> tuple[dict | None, bool, int, str, str | None]:
    """Slice list or stringified payload into one MCP page."""
    oversized_item = isinstance(value, list) and any(
        len(serialize(item)) > PAGE_CHARS for item in value
    )
    if isinstance(value, list) and not oversized_item:
        page = value[offset : offset + PAGE_ITEMS]
        next_offset = offset + len(page)
        while len(page) > 1 and len(serialize(page)) > PAGE_CHARS:
            page.pop()
            next_offset -= 1
        return {"result": page}, next_offset < len(value), next_offset, "items", None
    raw = serialize(value)
    if len(raw) > PAGE_CHARS or offset:
        fragment = raw[offset : offset + PAGE_CHARS]
        next_offset = offset + len(fragment)
        return (
            {"result_fragment": fragment},
            next_offset < len(raw),
            next_offset,
            "chars",
            raw,
        )
    return None, False, offset, "chars", raw


def _decode_warehouse_docs_cursor(
    cursor: str, project_id: str, fingerprint: str
) -> dict:
    raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TypeError("Invalid cursor payload")
    version = data.get("v")
    if type(version) is not int or version != 2:
        raise ValueError("Unsupported cursor version")
    if data.get("project_id") != project_id:
        raise ValueError("Cursor project mismatch")
    if data.get("fingerprint") != fingerprint:
        raise ValueError("Cursor fingerprint mismatch")
    if data.get("mode") not in _VALID_CURSOR_MODES:
        raise ValueError("Invalid cursor mode")
    offset = data.get("offset")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValueError("Invalid cursor offset")
    if not isinstance(data.get("generation"), str) or not isinstance(
        data.get("policy_fingerprint"), str
    ):
        raise TypeError("Invalid cursor metadata")
    if data.get("rerank_status") not in _VALID_RERANK_STATUSES:
        raise ValueError("Invalid cursor rerank_status")
    payload_sha256 = data.get("payload_sha256")
    if not isinstance(payload_sha256, str) or not _SHA256_RE.fullmatch(payload_sha256):
        raise ValueError("Invalid cursor payload_sha256")
    return data


def _encode_warehouse_docs_cursor(
    *,
    project_id: str,
    fingerprint: str,
    offset: int,
    mode: str,
    generation: str,
    policy_fingerprint: str,
    rerank_status: str,
    payload_sha256: str,
) -> str:
    payload = {
        "v": 2,
        "project_id": project_id,
        "fingerprint": fingerprint,
        "offset": offset,
        "mode": mode,
        "generation": generation,
        "policy_fingerprint": policy_fingerprint,
        "rerank_status": rerank_status,
        "payload_sha256": payload_sha256,
    }
    return base64.urlsafe_b64encode(canonical_json(payload).encode("utf-8")).decode(
        "ascii"
    )


def _validate_warehouse_docs_post_search(
    cursor_data: dict,
    meta,
    project_id: str,
    mode: str,
    payload_sha256: str,
    offset: int,
    item_count: int,
    char_count: int,
) -> bool:
    if meta is None:
        return False
    if (
        meta.project_id != project_id
        or meta.generation != cursor_data["generation"]
        or meta.policy_fingerprint != cursor_data["policy_fingerprint"]
        or meta.rerank_status != cursor_data["rerank_status"]
        or mode != cursor_data["mode"]
        or payload_sha256 != cursor_data["payload_sha256"]
    ):
        return False
    limit = item_count if mode == "items" else char_count
    return 0 <= offset < limit


def _audit_bound_project_rejection() -> None:
    """Audit a tool call rejected by the project error bound by the transport."""
    from .mcp_context import current_project_error_status, current_requester

    status_code = current_project_error_status()
    if status_code is None:
        return
    try:
        from .query_api import audit_mcp_project_rejection

        audit_mcp_project_rejection(current_requester().id, status_code)
    except Exception:
        logging.getLogger(__name__).exception(
            "failed to audit an MCP project rejection"
        )


class ToolUnavailable(Exception):
    """A retryable tool failure that carries resumable state for the caller."""

    def __init__(self, message: str, *, next_action: str | None = None, **details):
        super().__init__(message)
        self.next_action = next_action
        self.details = details


class ToolInvalidInput(ValueError):
    """A request the caller can fix, with a message safe to return verbatim."""


def error(code, message, retryable, next_action, **details):
    body = {
        "code": code,
        "message": message,
        "retryable": retryable,
        "next_action": next_action,
        **details,
    }
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(body))],
        structuredContent=body,
        isError=True,
    )


def classify_error(exc):
    # FastMCP and Semantica wrap errors; inspect only their known wrappers.
    while isinstance(exc, (ToolError, ProcessingError)):
        cause = exc.__cause__ or exc.__context__
        if cause is None or cause is exc:
            break
        exc = cause
    if isinstance(exc, ToolUnavailable):
        return error(
            "unavailable",
            str(exc),
            True,
            exc.next_action or "Retry the call, reusing conversation_id when present",
            **exc.details,
        )
    from .migration_category_state import NO_READABLE_GENERATION, NoReadableGeneration
    from .project_context import RetrievalForbidden

    if isinstance(exc, NoReadableGeneration):
        return error(
            NO_READABLE_GENERATION,
            "No readable generation",
            True,
            "Restore a readable project generation and retry",
        )

    if isinstance(exc, RetrievalForbidden):
        return error(
            "retrieval_mode_forbidden",
            str(exc),
            False,
            "Use structured results and their evidence pointers",
        )
    if isinstance(exc, ToolInvalidInput):
        return error(
            "invalid_input",
            str(exc),
            False,
            "Check the tool parameters and allowed values",
        )
    if isinstance(exc, EmbeddingError):
        # Retries exhausted (cause present) mean the service stayed unreachable.
        # A 4xx or missing configuration raises directly and is a request/config
        # failure, which must not be reported as retryable.
        if exc.__cause__ is not None:
            return error(
                "unavailable",
                "A required service is unavailable",
                True,
                "Check service connectivity and retry",
            )
        return error(
            "internal_error",
            "The tool could not complete the request",
            False,
            "Contact the service administrator",
        )
    if isinstance(
        exc,
        (
            httpx.ConnectError,
            httpx.TimeoutException,
            ServiceUnavailable,
            SessionExpired,
            DatabaseUnavailable,
            ConnectError,
            ConnectionNotExistException,
            MilvusUnavailableException,
            StorageUnavailable,
            ConnectionError,
            TimeoutError,
        ),
    ):
        return error(
            "unavailable",
            "A required service is unavailable",
            True,
            "Check service connectivity and retry",
        )
    if isinstance(exc, ValueError):
        return error(
            "invalid_input",
            "Invalid tool arguments",
            False,
            "Check the tool parameters and allowed values",
        )
    return error(
        "internal_error",
        "The tool could not complete the request",
        False,
        "Contact the service administrator",
    )


def install_contract(server):
    from .db import sessions
    from .mcp_context import (
        DEFAULT_EVAL_ALLOWED_TOOLS,
        _requester,
        bind_search_meta_slot,
        current_allowed_tools,
        current_project_id,
        current_project_type,
    )
    from .permissions import (
        MCP_TOOL_PERMISSIONS,
        effective_mcp_tools,
        effective_permissions,
        evaluate,
        register_mcp_tools,
    )
    from .project_types import ensure_tool_supported, supports_tool
    from .telemetry import register_tool_names

    def _caller_permissions(user_id: str, project_id: str) -> frozenset[str]:
        with sessions()() as db:
            return effective_permissions(db, user_id, project_id)

    def _caller_mcp_tools(user_id: str, project_id: str) -> frozenset[str]:
        with sessions()() as db:
            return effective_mcp_tools(db, user_id, project_id)

    def _verify_live_agent_credential(caller, project_id: str) -> None:
        from .db import AgentCredential, Project, Turn, User, digest
        from .project_context import ARCHIVED_DETAIL, FROZEN_STATUSES

        with sessions()() as db:
            scoped = db.get(AgentCredential, digest(caller.token))
            if (
                scoped is None
                or scoped.owner_id != caller.id
                or scoped.project_id != project_id
            ):
                from .query_api import _audit_mcp_rejection

                with sessions().begin() as audit_db:
                    _audit_mcp_rejection(
                        audit_db, caller.id, 401, "agent_credential_invalid"
                    )
                raise ToolInvalidInput("Invalid token")
            project = db.get(Project, scoped.project_id)
            if project is None:
                raise ToolInvalidInput("Project not found")
            if project.status in FROZEN_STATUSES:
                raise ToolInvalidInput(ARCHIVED_DETAIL)
            turn = db.get(Turn, scoped.turn_id)
            owner = db.get(User, scoped.owner_id)
            if (
                turn is None
                or turn.status != "running"
                or turn.conversation_id != scoped.conversation_id
                or owner is None
                or owner.status != "active"
                or owner.credential_version != scoped.credential_version
            ):
                from .query_api import _audit_mcp_rejection

                with sessions().begin() as audit_db:
                    _audit_mcp_rejection(
                        audit_db, caller.id, 401, "agent_credential_revoked"
                    )
                raise ToolInvalidInput("Invalid token")
            if "project.read" not in effective_permissions(
                db, owner.id, scoped.project_id
            ):
                from .query_api import _audit_mcp_rejection

                with sessions().begin() as audit_db:
                    _audit_mcp_rejection(
                        audit_db, caller.id, 403, "agent_project_access"
                    )
                raise ToolInvalidInput("Project not found")

    def _check_tool_permission(
        tool_name: str, user_id: str, project_id: str, project_type: str
    ) -> None:
        perm = MCP_TOOL_PERMISSIONS.get(tool_name)
        with sessions()() as db:
            if perm is not None:
                decision = evaluate(
                    db,
                    user_id,
                    perm,
                    project_id,
                    project_type=project_type,
                )
                if not decision.allowed:
                    if decision.status_code == 403:
                        from .query_api import _audit_mcp_rejection

                        with sessions().begin() as audit_db:
                            _audit_mcp_rejection(
                                audit_db, user_id, 403, "tool_permission"
                            )
                    raise ToolInvalidInput(decision.reason)
            allowed_mcp = effective_mcp_tools(db, user_id, project_id)
            if tool_name not in allowed_mcp:
                from .query_api import _audit_mcp_rejection

                with sessions().begin() as audit_db:
                    _audit_mcp_rejection(audit_db, user_id, 403, "tool_permission")
                raise ToolInvalidInput("Permission required")

    tools = {tool.name: tool for tool in server._tool_manager.list_tools()}
    register_tool_names(tools)
    register_mcp_tools(tools)
    for tool in tools.values():
        tool.parameters["additionalProperties"] = False
        tool.parameters.setdefault("properties", {})["cursor"] = {"type": "string"}
        schema = tool.output_schema
        if (
            tool.fn_metadata.wrap_output
            and schema is not None
            and schema["properties"]["result"].get("type") == "array"
        ):
            # FastMCP validates the full list before this contract slices it.
            # Advertise both page shapes while retaining the original item schema.
            schema["anyOf"] = [
                {"required": schema.pop("required")},
                {"required": ["result_fragment"]},
            ]
            schema["properties"].update(
                result_fragment={"type": "string"},
                truncated={"type": "boolean"},
                next_cursor={"type": "string"},
            )
        if not tool.is_async:
            sync_fn = tool.fn

            @functools.wraps(sync_fn)
            async def _offloaded(*args, _fn=sync_fn, **kwargs):
                return await asyncio.to_thread(_fn, *args, **kwargs)

            tool.fn = _offloaded
            tool.is_async = True

    original_list_tools = server._mcp_server.request_handlers[ListToolsRequest]

    async def list_tools(request):
        result = await original_list_tools(request)
        try:
            project_type = await asyncio.to_thread(current_project_type)
            project_id = await asyncio.to_thread(current_project_id)
        except Exception:  # noqa: BLE001 - the capability guard fails closed
            project_type = None
            project_id = None
        allowed_tools = current_allowed_tools()
        caller = _requester.get()
        is_eval_cred = caller is not None and caller.credential_type == "eval"
        caller_perms: frozenset[str] | None = None
        caller_mcp_tools: frozenset[str] | None = None
        agent_invalid = False
        if (
            not is_eval_cred
            and caller is not None
            and project_type is not None
            and project_id is not None
        ):
            if caller.credential_type == "agent":
                try:
                    await asyncio.to_thread(
                        _verify_live_agent_credential, caller, project_id
                    )
                except Exception:  # noqa: BLE001 - fail closed when agent credential is invalid
                    agent_invalid = True
            if not agent_invalid:
                try:
                    caller_perms = await asyncio.to_thread(
                        _caller_permissions, caller.id, project_id
                    )
                    caller_mcp_tools = await asyncio.to_thread(
                        _caller_mcp_tools, caller.id, project_id
                    )
                except Exception:  # noqa: BLE001 - fail closed when permissions cannot be checked
                    caller_perms = frozenset()
                    caller_mcp_tools = frozenset()
        result.root.tools = (
            []
            if project_type is None or agent_invalid
            else [
                tool
                for tool in result.root.tools
                if supports_tool(project_type, tool.name)
                and (allowed_tools is None or tool.name in allowed_tools)
                and (
                    is_eval_cred
                    or caller_perms is None
                    or MCP_TOOL_PERMISSIONS.get(tool.name) is None
                    or MCP_TOOL_PERMISSIONS[tool.name] in caller_perms
                )
                and (
                    is_eval_cred
                    or caller_mcp_tools is None
                    or tool.name in caller_mcp_tools
                )
            ]
        )
        return result

    server._mcp_server.request_handlers[ListToolsRequest] = list_tools

    async def call_impl(name, arguments):
        tool = tools.get(name)
        if tool is None:
            return error(
                "invalid_input", "Unknown tool", False, "Check available tools"
            )
        try:
            project_type = await asyncio.to_thread(current_project_type)
            ensure_tool_supported(project_type, name)
            allowed_tools = current_allowed_tools()
            if allowed_tools is not None and name not in allowed_tools:
                if name not in DEFAULT_EVAL_ALLOWED_TOOLS:
                    raise ToolInvalidInput("该工具不适用于只读评测")
                raise ToolInvalidInput("当前评测凭据未授权调用此工具")
            is_warehouse_docs_search = (
                name == "search_knowledge"
                and project_type == "warehouse"
                and isinstance(arguments, dict)
                and arguments.get("scope") == "docs"
            )
            caller = _requester.get()
            is_eval_cred = caller is not None and caller.credential_type == "eval"
            project_id = (
                await asyncio.to_thread(current_project_id)
                if is_warehouse_docs_search or (caller is not None and not is_eval_cred)
                else None
            )
            if caller is not None and not is_eval_cred and project_id is not None:
                if caller.credential_type == "agent":
                    await asyncio.to_thread(
                        _verify_live_agent_credential, caller, project_id
                    )
                await asyncio.to_thread(
                    _check_tool_permission, name, caller.id, project_id, project_type
                )
        except (ToolInvalidInput, LookupError, ValueError) as exc:
            await asyncio.to_thread(_audit_bound_project_rejection)
            return classify_error(exc)
        try:
            jsonschema.validate(arguments, tool.parameters)
            args = dict(arguments)
            if name == "search_knowledge":
                from .mcp_context import evaluation_read_only
                from .project_context import current_project

                if not evaluation_read_only():
                    args.pop("mode", None)
                if (
                    project_type == "warehouse"
                    and not is_warehouse_docs_search
                    and caller is not None
                ):
                    project_id = current_project_id()
                    project = await asyncio.to_thread(current_project, project_id)
                    is_warehouse_docs_search = (
                        project.search_mode_before_gate(args.get("mode")) == "docs"
                    )
            cursor = args.pop("cursor", None)
            if name == "execute_query" and cursor is not None:
                raise ValueError("Query execution does not support cursors")
            fingerprint = hashlib.sha256(
                json.dumps([name, args], sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()
            offset = 0
            cursor_data = None
            if is_warehouse_docs_search:
                if cursor is not None:
                    try:
                        cursor_data = _decode_warehouse_docs_cursor(
                            cursor, project_id, fingerprint
                        )
                    except (ValueError, KeyError, TypeError, UnicodeError):
                        return error(
                            "invalid_input",
                            _CURSOR_PRECHECK_ERROR_MESSAGE,
                            False,
                            _CURSOR_NEXT_ACTION,
                        )
                    offset = cursor_data["offset"]
            elif cursor:
                data = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
                if not isinstance(data, dict):
                    raise TypeError("Invalid cursor")
                if "v" in data or "project_id" in data:
                    return error(
                        "invalid_input",
                        _CURSOR_PRECHECK_ERROR_MESSAGE,
                        False,
                        _CURSOR_NEXT_ACTION,
                    )
                offset_value = data["offset"]
                cursor_fingerprint = data["fingerprint"]
                if (
                    not isinstance(cursor_fingerprint, str)
                    or re.fullmatch(r"[0-9a-f]{64}", cursor_fingerprint) is None
                    or isinstance(offset_value, bool)
                    or not isinstance(offset_value, int)
                    or offset_value < 0
                ):
                    raise ValueError("Invalid cursor")
                if cursor_fingerprint != fingerprint:
                    if name == "describe_tables":
                        message = "cursor 与当前参数不一致，请去掉 cursor 重新调用"
                        return error(
                            "invalid_input", message, False, "请去掉 cursor 重新调用"
                        )
                    raise ValueError("Invalid cursor")
                offset = offset_value
        except (
            jsonschema.ValidationError,
            ValueError,
            KeyError,
            TypeError,
            UnicodeError,
        ) as exc:
            message = "Invalid tool arguments or cursor"
            if name == "propose_query":
                if isinstance(exc, jsonschema.ValidationError):
                    path = ".".join(str(part) for part in exc.absolute_path)
                    message = (
                        "propose_query 参数不合法"
                        + (f": {path}" if path else "")
                        + f": {exc.message}"
                    )
                else:
                    message = f"propose_query 参数不合法: {exc}"
            return error(
                "invalid_input",
                message,
                False,
                "Check the tool schema and cursor",
            )
        try:
            if is_warehouse_docs_search:
                with bind_search_meta_slot() as meta_slot:
                    result = await server.call_tool(name, args)
                meta = meta_slot.meta
            else:
                result = await server.call_tool(name, args)
                meta = None
            if isinstance(result, tuple):
                structured = result[1]
            elif (
                isinstance(result, list)
                and len(result) == 1
                and isinstance(result[0], TextContent)
            ):
                structured = json.loads(result[0].text)
            else:
                structured = result
            if name == "execute_query" and isinstance(structured, dict):
                return CallToolResult(
                    content=result[0] if isinstance(result, tuple) else result,
                    structuredContent=structured,
                )
            value = (
                structured.get("result", structured)
                if isinstance(structured, dict)
                else structured
            )
            if is_warehouse_docs_search:
                raw_canonical = canonical_json(value)
                payload_sha256 = hashlib.sha256(
                    raw_canonical.encode("utf-8")
                ).hexdigest()
                oversized_item = isinstance(value, list) and any(
                    len(canonical_json(item)) > PAGE_CHARS for item in value
                )
                mode = (
                    "items"
                    if isinstance(value, list) and not oversized_item
                    else "chars"
                )
                if cursor_data is not None and not _validate_warehouse_docs_post_search(
                    cursor_data,
                    meta,
                    project_id,
                    mode,
                    payload_sha256,
                    offset,
                    len(value) if isinstance(value, list) else 0,
                    len(raw_canonical),
                ):
                    return error(
                        "invalid_input",
                        _CURSOR_POSTCHECK_ERROR_MESSAGE,
                        False,
                        _CURSOR_NEXT_ACTION,
                    )
                body, truncated, next_offset, _, _ = _paginate_value(
                    value, offset, canonical_json
                )
            else:
                body, truncated, next_offset, _, _ = _paginate_value(
                    value, offset, _legacy_json
                )
            if body is None:
                if isinstance(result, tuple):
                    return CallToolResult(
                        content=result[0], structuredContent=result[1]
                    )
                if isinstance(result, list) and isinstance(structured, dict):
                    return CallToolResult(content=result, structuredContent=structured)
                return result
            if truncated:
                body["truncated"] = True
                if is_warehouse_docs_search:
                    if meta is None:
                        return error(
                            "internal_error",
                            "The tool could not complete the request",
                            False,
                            "Contact the service administrator",
                        )
                    body["next_cursor"] = _encode_warehouse_docs_cursor(
                        project_id=project_id,
                        fingerprint=fingerprint,
                        offset=next_offset,
                        mode=mode,
                        generation=meta.generation,
                        policy_fingerprint=meta.policy_fingerprint,
                        rerank_status=meta.rerank_status,
                        payload_sha256=payload_sha256,
                    )
                else:
                    body["next_cursor"] = base64.urlsafe_b64encode(
                        json.dumps(
                            {"fingerprint": fingerprint, "offset": next_offset}
                        ).encode()
                    ).decode()
            return CallToolResult(
                content=[
                    TextContent(type="text", text=json.dumps(body, ensure_ascii=False))
                ],
                structuredContent=body,
            )
        except Exception as exc:  # noqa: BLE001 - sanitize failures at the boundary
            return classify_error(exc)

    @server._mcp_server.call_tool(validate_input=False)
    async def call(name, arguments):
        import time
        import uuid
        from datetime import UTC, datetime

        from .crypto import decrypt
        from .db import Conversation, Provider, Turn, User, sessions
        from .mcp_context import (
            current_conversation_id,
            current_project_id,
            current_requester,
            current_suppress_trajectory,
            current_turn_id,
        )
        from .telemetry import UNKNOWN_TOOL_NAME, submit, trace_id

        started = datetime.now(UTC)
        clock = time.monotonic()
        result = await call_impl(name, arguments)
        trusted_name = name if name in tools else UNKNOWN_TOOL_NAME

        def _record_telemetry() -> None:
            if current_suppress_trajectory():
                return
            requester = current_requester()
            conversation_id = current_conversation_id()
            supplied_turn = current_turn_id()
            active_turn = None
            token_name = ""
            provider_secret = ""
            personal_secret = ""
            project_id: str | None = None
            try:
                project_id = current_project_id()
            except ToolInvalidInput:
                project_id = None
            with sessions()() as db:
                from .personal_settings import decrypt_user_llm_key

                owner = db.get(User, requester.id)
                token_name = owner.name if owner else ""
                if (
                    conversation_id
                    and supplied_turn
                    and supplied_turn.isascii()
                    and supplied_turn.isdecimal()
                ):
                    conversation = db.get(Conversation, conversation_id)
                    if conversation and conversation.owner_id == requester.id:
                        project_id = project_id or conversation.project_id
                        provider = db.get(Provider, conversation.provider_id)
                        if provider and provider.api_key:
                            provider_secret = decrypt(provider.api_key)
                        active_turn = (
                            db.query(Turn)
                            .filter_by(
                                id=int(supplied_turn),
                                conversation_id=conversation_id,
                                status="running",
                            )
                            .first()
                        )
                        if active_turn:
                            if active_turn.source == "eval":
                                return
                            personal_secret = (
                                decrypt_user_llm_key(db, conversation.owner_id) or ""
                            )
                            active_turn = active_turn.id
            secrets = (requester.token, provider_secret, personal_secret)
            data = (
                result.structuredContent
                if hasattr(result, "structuredContent")
                else result
            )
            is_error = bool(getattr(result, "isError", False))
            current_trace = (
                trace_id(conversation_id, active_turn)
                if active_turn
                else uuid.uuid4().hex
            )
            if not active_turn:
                trace_meta = {
                    "source": "local",
                    "token_name": token_name,
                    "traceId": current_trace,
                }
                if project_id is not None:
                    trace_meta["project_id"] = project_id
                submit(
                    "trace-create",
                    {
                        "id": current_trace,
                        "name": "local-mcp",
                        "metadata": trace_meta,
                    },
                    secrets,
                )
            span_meta: dict = {
                "duration_ms": int((time.monotonic() - clock) * 1000),
                "traceId": current_trace,
            }
            if project_id is not None:
                span_meta["project_id"] = project_id
            submit(
                "span-create",
                {
                    "id": uuid.uuid4().hex[:16],
                    "traceId": current_trace,
                    "name": trusted_name,
                    "startTime": started.isoformat(),
                    "endTime": datetime.now(UTC).isoformat(),
                    "input": arguments,
                    "output": data,
                    "is_error": is_error,
                    "status": "error" if is_error else "ok",
                    "metadata": span_meta,
                },
                secrets,
            )

        try:
            await asyncio.to_thread(_record_telemetry)
        except Exception:  # noqa: BLE001 - reporting must never change a tool result
            import logging

            logging.getLogger(__name__).warning("MCP telemetry failed")
        return result
