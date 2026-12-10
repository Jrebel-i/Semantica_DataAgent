import asyncio
import base64
import json
import logging
import math
import os
import re
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import Fernet
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials
from mcp.server.fastmcp import FastMCP
from neo4j import AsyncGraphDatabase
from pydantic import BaseModel, ConfigDict, Field
from pymilvus import MilvusClient
from sqlalchemy import and_, text, update

from . import (
    auto_apply_review,
    auto_build,
    change_impact_service,
    knowledge,
    migration_category_state,
    project_context,
    rerank_config,
    upload_extraction,
)
from .api_time import UtcDatetime
from .attachments import MAX_REQUEST_BYTES
from .auth import (
    Requester,
    admin,
    admin_requester,
    authenticate_mcp,
    bearer,
    current_requester,
    current_user,
)
from .build_queue import build_queue, recover_interrupted_builds
from .db import (
    Build,
    KnowledgeGeneration,
    MigrationGenerationState,
    Project,
    ProjectMember,
    Setting,
    User,
    generation_pointer,
    sessions,
)
from .document_coexistence import (
    MarkdownWriteLock,
    markdown_write_lock,
    reject_structured_markdown_write,
)
from .embedding_client import validate_settings
from .permissions import (
    DOCUMENT_EXTRACTION_RECOVER_PERMISSION,
    DOCUMENT_EXTRACTION_VIEW_PERMISSION,
    RELATIONSHIP_CARDINALITY_PERMISSION,
)
from .project_api import (
    _reverify_project_write_auth,
    project_permission_scope,
    project_scope,
    record_retrieval_change,
    resolve_project_scope,
)
from .project_audit import actor_name, record_project_audit
from .project_context import ProjectContext
from .scheduler import build_cron_scheduler, instance_pull_scheduler, scheduler
from .storage_errors import StorageUnavailable


@asynccontextmanager
async def lifespan(application):
    from .agent_sandbox import cleanup_orphans
    from .conversation_api import (
        cleanup_expired_sessions,
        recover_turn_work,
        stop_turn_work,
    )
    from .db import QueryAudit, QueryExecution
    from .permissions import sync_preset_roles

    with sessions().begin() as db:
        sync_preset_roles(db)
    await asyncio.to_thread(project_context.recover_projects)
    from .project_deletion import recover_project_deletions

    await asyncio.to_thread(recover_project_deletions)

    if os.environ.get("DATAAGENT_AGENT_MODE", "sandbox") != "local":
        await asyncio.to_thread(cleanup_orphans)
    with sessions().begin() as db:
        db.execute(
            update(QueryExecution)
            .where(QueryExecution.status == "running")
            .values(status="failed")
        )
        db.execute(
            update(QueryAudit)
            .where(QueryAudit.status == "running")
            .values(status="interrupted")
        )
    recover_turn_work()
    await asyncio.to_thread(cleanup_expired_sessions)

    async def cleanup_loop():
        while True:
            await asyncio.sleep(3600)
            try:
                await asyncio.to_thread(cleanup_expired_sessions)
            except Exception:
                import logging

                logging.getLogger(__name__).exception("Session cleanup failed")

    cleanup_task = asyncio.create_task(cleanup_loop())

    await asyncio.to_thread(recover_interrupted_builds)
    await asyncio.to_thread(upload_extraction.reconcile_interrupted_uploads)
    await asyncio.to_thread(knowledge.cleanup_interrupted_generations)
    await asyncio.to_thread(knowledge.cleanup_candidate_generations)
    from .corrections import recover_applying, recover_reverting
    from .discovery_runner import (
        discovery_dispatcher,
        recover_interrupted_discovery_runs,
    )
    from .evolution_runner import recover_interrupted_evolution_runs
    from .semantic_overrides import (
        migrate_legacy_metadata_overrides,
        migrate_legacy_override_files,
    )

    await asyncio.to_thread(recover_applying)
    await asyncio.to_thread(recover_reverting)
    await asyncio.to_thread(recover_interrupted_evolution_runs)
    await asyncio.to_thread(recover_interrupted_discovery_runs)
    await asyncio.to_thread(migrate_legacy_override_files)
    await asyncio.to_thread(migrate_legacy_metadata_overrides)
    from .pull_service import recover_pulls

    try:
        await asyncio.to_thread(recover_pulls)
    except Exception:  # retry recovery on the next startup
        import logging

        logging.getLogger(__name__).exception("Pull recovery failed")
    build_queue.start()
    auto_build.pending_build_scheduler.start()
    project_context.start_schedule()
    build_cron_scheduler.start()
    instance_pull_scheduler.start()
    from .discovery_scheduler import discovery_scheduler
    from .evolution_scheduler import evolution_scheduler

    evolution_scheduler.start()
    discovery_dispatcher.start()
    discovery_scheduler.start()
    extraction_stop = asyncio.Event()
    extraction_task = asyncio.create_task(upload_extraction.run_worker(extraction_stop))
    review_task = asyncio.create_task(auto_apply_review.run_worker(extraction_stop))
    server = create_mcp()
    application.state.mcp_app = server.streamable_http_app()
    async with server.session_manager.run():
        try:
            yield
        finally:
            await stop_turn_work()
            cleanup_task.cancel()
            await asyncio.gather(cleanup_task, return_exceptions=True)
            extraction_stop.set()
            await asyncio.gather(extraction_task, review_task)
            discovery_scheduler.stop()
            discovery_dispatcher.stop()
            evolution_scheduler.stop()
            instance_pull_scheduler.stop()
            build_cron_scheduler.stop()
            scheduler.stop()
            auto_build.pending_build_scheduler.stop()
            build_queue.stop()
            knowledge.close_readers()


class _RedactDownloadAccess(logging.Filter):
    """Keep bearer and share link paths out of uvicorn access logs."""

    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, path, version, status = record.args
            if isinstance(path, str):
                if "/download-link/" in path:
                    path = (
                        path.split("/download-link/", 1)[0]
                        + "/download-link/[redacted]"
                    )
                elif "/api/v1/shared/" in path:
                    path = (
                        path.split("/api/v1/shared/", 1)[0]
                        + "/api/v1/shared/[redacted]"
                    )
                elif re.match(r"^/+share/", path):
                    path = "/share/[redacted]"
                elif re.match(r"^/+api/v1/search\?", path):
                    path = "/api/v1/search?[redacted]"
                record.args = (client, method, path, version, status)
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactDownloadAccess())


app = FastAPI(
    title="Semantica DataAgent",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)


@app.middleware("http")
async def reject_oversized_attachment_request(request: Request, call_next):
    if request.url.path == "/api/v1/conversations/ask-with-attachments":
        length = request.headers.get("content-length")
        if length:
            try:
                too_large = int(length) > MAX_REQUEST_BYTES
            except ValueError:
                too_large = False
            if too_large:
                return JSONResponse(
                    {"detail": "一条消息的附件总大小不能超过 50MB"},
                    status_code=413,
                )
    return await call_next(request)


KEYS = (
    {
        "neo4j_uri",
        "neo4j_user",
        "neo4j_password",
        "milvus_uri",
        "embedding_url",
        "embedding_model",
        "session_retention_days",
        "embedding_concurrency",
        "embedding_timeout_seconds",
        "embedding_timeout_per_input_seconds",
        "embedding_retries",
        "embedding_backoff_seconds",
        "embedding_cache_max_mb",
        "build_concurrency",
        "assistant_agent",
        "assistant_provider_id",
        "assistant_model",
        "assistant_timeout_seconds",
        "assistant_agent_profiles",
        "langfuse_enabled",
        "langfuse_url",
        "langfuse_public_key",
        "langfuse_secret_key",
        "langfuse_capture_content",
        "dingtalk_default_role_id",
    }
    | {auto_build.DEBOUNCE_KEY, upload_extraction.RECOVERY_AGE_KEY}
    | set(project_context.PROJECT_SETTING_KEYS)
    | project_context.RETRIEVAL_SETTING_KEYS
    | set(rerank_config.RERANK_SETTING_KEYS)
    | set(auto_apply_review.SETTING_FIELDS)
)
SECRET = {"langfuse_secret_key", "neo4j_password"}


class SettingsUpdate(BaseModel):
    values: dict[str, str | None]


class Status(BaseModel):
    status: Literal["up", "down", "not_configured"]
    elapsed_ms: float


class TokenProject(BaseModel):
    model_config = {"extra": "forbid"}

    project_id: str
    role: Literal["admin", "member"]


class TokenCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200, pattern=r"\S")
    role: Literal["user", "admin"]
    projects: list[TokenProject] | None = None


class TokenProjectView(BaseModel):
    project_id: str
    role: Literal["admin", "member"]


class TokenInfo(BaseModel):
    id: str
    name: str
    role: Literal["user", "admin"]
    created_at: UtcDatetime
    last_used_at: UtcDatetime | None
    revoked: bool
    projects: list[TokenProjectView]

    model_config = {"from_attributes": True}


class TokenIssued(TokenInfo):
    token: str


def token_view(db, row: User) -> TokenInfo:
    projects = [
        TokenProjectView(project_id=member.project_id, role=member.role)
        for member in db.query(ProjectMember)
        .filter(ProjectMember.token_id == row.id)
        .order_by(ProjectMember.project_id)
        .all()
    ]
    return TokenInfo(
        id=row.id,
        name=row.name,
        role=row.role,
        created_at=row.created_at,
        last_used_at=row.last_used_at,
        revoked=row.status != "active",
        projects=projects,
    )


class EvalTokenCreate(BaseModel):
    project_id: str = Field(min_length=1, max_length=200)
    ttl_seconds: int = Field(default=86400, ge=1, le=86400)
    generation: str | None = Field(default=None, min_length=1, max_length=64)
    allowed_tools: list[str] | None = None


class EvalTokenIssued(BaseModel):
    id: str
    token: str
    project_id: str
    generation: str | None = None
    allowed_tools: list[str]
    expires_at: UtcDatetime


class EvalTokenRevoke(BaseModel):
    token: str = Field(min_length=1, max_length=256)


@app.post("/api/v1/eval-tokens", response_model=EvalTokenIssued, status_code=201)
def issue_eval_token(
    body: EvalTokenCreate,
    actor: Annotated[Requester, Depends(admin_requester)],
):
    from .mcp_context import issue_eval_credential, validate_eval_allowed_tools

    try:
        validate_eval_allowed_tools(body.allowed_tools)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if body.generation and not project_context.generation_is_built(
        body.project_id, body.generation
    ):
        raise HTTPException(404, "Generation not found")
    token, binding = issue_eval_credential(
        body.project_id,
        generation=body.generation,
        allowed_tools=body.allowed_tools,
        ttl_seconds=body.ttl_seconds,
        created_by=actor.id,
        require_project_exists=False,
    )
    assert binding.expires_at is not None
    return EvalTokenIssued(
        id=binding.id,
        token=token,
        project_id=binding.project_id,
        generation=binding.generation,
        allowed_tools=sorted(binding.allowed_tools),
        expires_at=binding.expires_at,
    )


@app.post("/api/v1/eval-tokens/revoke", status_code=204)
def revoke_eval_token(body: EvalTokenRevoke, _: Annotated[str, Depends(admin)]):
    from .mcp_context import unregister_eval_token

    unregister_eval_token(body.token)


@app.post("/api/v1/tokens", response_model=TokenIssued, status_code=201)
def create_token(
    body: TokenCreate,
    actor: Annotated[Requester, Depends(admin_requester)],
):
    from .user_api import AdminUserProjectInput, create_user_tx

    projects = (
        [
            AdminUserProjectInput(project_id=item.project_id, role=item.role)
            for item in body.projects
        ]
        if body.projects is not None
        else None
    )
    issued = create_user_tx(
        name=body.name,
        role=body.role,
        projects=projects,
        actor=actor,
    )
    return TokenIssued(
        id=issued.id,
        name=issued.name,
        role=issued.role,
        created_at=issued.created_at,
        last_used_at=issued.last_used_at,
        revoked=issued.status != "active",
        projects=[
            TokenProjectView(project_id=item.project_id, role=item.role)
            for item in issued.projects
        ],
        token=issued.token,
    )


@app.get("/api/v1/tokens", response_model=list[TokenInfo])
def list_tokens(_: Annotated[str, Depends(admin)]):
    with sessions()() as db:
        return [
            token_view(db, row)
            for row in db.query(User).order_by(User.created_at, User.id).all()
        ]


@app.delete("/api/v1/tokens/{token_id}", status_code=204)
def revoke_token(
    token_id: str,
    actor: Annotated[Requester, Depends(admin_requester)],
):
    from .user_api import disable_user_tx

    disable_user_tx(
        user_id=token_id,
        actor=actor,
        not_found_detail="Token not found",
        last_admin_detail="Cannot revoke the last active admin token",
    )


class MeView(BaseModel):
    role: Literal["user", "admin"]
    user_id: str
    name: str
    permissions: list[str]
    auth_method: Literal["token", "session"] = "token"
    avatar_url: str | None = None


@app.get("/api/v1/me", response_model=MeView)
def me(requester: Annotated[Requester, Depends(current_requester)]):
    from .permissions import platform_permissions

    with sessions()() as db:
        user = db.get(User, requester.id)
        return MeView(
            role=requester.role,
            user_id=requester.id,
            name=user.name,
            permissions=sorted(platform_permissions(db, requester.id)),
            auth_method="session"
            if requester.credential_type == "session"
            else "token",
            avatar_url=user.avatar_url,
        )


@app.get("/api/v1/assistant-defaults")
def assistant_defaults(
    _: Annotated[str, Depends(current_user)],
) -> dict[str, str | None]:
    from .ask_api import _configured
    from .db import AgentProfile

    result = {
        key: _configured(key)
        for key in ("assistant_agent", "assistant_provider_id", "assistant_model")
    }
    with sessions()() as db:
        row = db.get(Setting, "assistant_agent_profiles")
        result["assistant_agent_profiles"] = row.value if row else None
        sys_default = (
            db.query(AgentProfile)
            .filter(AgentProfile.is_system_default.is_(True))
            .first()
        )
        if (
            sys_default is not None
            and (sys_default.default_provider_id or sys_default.default_model)
            and (
                (
                    result["assistant_provider_id"] is None
                    and result["assistant_model"] is None
                )
                or (sys_default.version or 1) > 1
                or sys_default.id != "pi"
            )
        ):
            result["assistant_agent"] = sys_default.runner_id
            result["assistant_provider_id"] = sys_default.default_provider_id
            result["assistant_model"] = sys_default.default_model
    return result


def _scoped_settings_values(db, project_id: str) -> dict[str, str | None]:
    return {
        **{
            key: project_context.read_project_setting_value(db, project_id, key)
            for key in project_context.RETRIEVAL_SETTING_KEYS
        },
        project_context.PROPOSAL_SUPPRESSION_COOLDOWN_DAYS_KEY: str(
            project_context.read_proposal_suppression_cooldown_days(db, project_id)
        ),
    }


@app.exception_handler(project_context.RetrievalForbidden)
async def retrieval_forbidden(
    _request: Request, exc: project_context.RetrievalForbidden
):
    return JSONResponse(
        status_code=403,
        content={"code": "retrieval_mode_forbidden", "detail": str(exc)},
    )


@app.exception_handler(migration_category_state.NoReadableGeneration)
async def no_readable_generation(
    _request: Request, exc: migration_category_state.NoReadableGeneration
):
    return JSONResponse(status_code=503, content={"code": str(exc), "detail": str(exc)})


@app.get("/api/v1/settings")
def get_settings(
    request: Request, requester: Annotated[Requester, Depends(current_requester)]
) -> dict[str, str | None]:
    admin(requester)
    project = request.query_params.get("project")
    if project is not None:
        scope = resolve_project_scope(project, requester, allow_frozen=True)
        with sessions()() as db:
            return dict(_scoped_settings_values(db, scope.project_id))

    with sessions()() as db:
        values = {row.key: row.value for row in db.query(Setting).all()}
        values.update(_scoped_settings_values(db, project_context.DEFAULT_PROJECT_ID))
    if not values.get("neo4j_password") and project_context.neo4j_password(values):
        values["neo4j_password"] = "configured"
    return {
        key: ("configured" if key in values else None)
        if key in SECRET
        else values.get(key)
        for key in sorted(KEYS)
    }


def _has_enabled_warehouse_rerank(db) -> bool:
    projects = db.query(Project).filter(
        Project.type == "warehouse",
        Project.status != project_context.DELETING_STATUS,
    )
    return any(
        project_context.read_rerank_enabled(db, project.id) for project in projects
    )


def _prepare_rerank_settings_update(
    updates: dict[str, str | None],
) -> tuple[dict[str, str | None], bool] | None:
    """Validate merged rerank settings and probe when active warehouse projects enable rerank."""
    if not (set(updates) & rerank_config.RERANK_SETTING_KEYS):
        return None
    with sessions()() as db:
        existing_values = {row.key: row.value for row in db.query(Setting).all()}
        merged_values: dict[str, object] = dict(existing_values)
        for key, value in updates.items():
            if value is None or value == "":
                merged_values.pop(key, None)
            else:
                merged_values[key] = value
        try:
            rerank_config.validate_settings(merged_values)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        has_enabled_warehouse = _has_enabled_warehouse_rerank(db)
        new_url = merged_values.get(rerank_config.RERANK_URL_KEY)
        new_model = merged_values.get(rerank_config.RERANK_MODEL_KEY)
        endpoint_changed = any(
            merged_values.get(key) != existing_values.get(key)
            for key in rerank_config.RERANK_SETTING_KEYS
        )

    needs_probe = bool(new_url and new_model and endpoint_changed)
    if has_enabled_warehouse and needs_probe:
        try:
            probed_config = rerank_config.rerank_config_from_values(
                merged_values, require_configured=True
            )
            rerank_config.probe_rerank_endpoint(
                probed_config, project_id="platform-settings"
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except rerank_config.RerankProbeError as exc:
            raise HTTPException(
                status_code=exc.status_code, detail=exc.detail
            ) from None
    snapshot = {
        key: existing_values.get(key) for key in rerank_config.RERANK_SETTING_KEYS
    }
    return snapshot, needs_probe and not has_enabled_warehouse


@app.put("/api/v1/settings")
def put_settings(
    body: SettingsUpdate,
    request: Request,
    requester: Annotated[Requester, Depends(current_requester)],
) -> dict[str, str | None]:
    admin(requester)
    project = request.query_params.get("project")
    cooldown_key = project_context.PROPOSAL_SUPPRESSION_COOLDOWN_DAYS_KEY
    allowed_keys = (
        KEYS
        if project is None
        else {cooldown_key} | project_context.RETRIEVAL_SETTING_KEYS
    )
    if set(body.values) - allowed_keys:
        raise HTTPException(status_code=422, detail="Unknown setting")
    try:
        project_context.validate_retrieval_settings(body.values)
        validate_settings(body.values)
        rerank_config.validate_settings(body.values)
        project_context.parse_proposal_suppression_cooldown_days(
            body.values.get(cooldown_key)
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    from . import retrieval_history

    retrieval_updates = body.values.keys() & project_context.RETRIEVAL_SETTING_KEYS
    change = None
    if project is not None or retrieval_updates:
        scope = resolve_project_scope(
            project or project_context.DEFAULT_PROJECT_ID, requester
        )
        if retrieval_updates:
            change = retrieval_history.prepare(scope, body.values)
    if project is not None:
        with sessions().begin() as db:
            if retrieval_updates:
                db.execute(text("BEGIN IMMEDIATE"))
                record_retrieval_change(
                    db, scope.project_id, change, requester, body.values
                )
            for key, value in body.values.items():
                project_context.write_project_setting_value(
                    db,
                    scope.project_id,
                    key,
                    value or None,
                )
            db.flush()
            return dict(_scoped_settings_values(db, scope.project_id))

    profiles = body.values.get("assistant_agent_profiles")
    if profiles:
        try:
            parsed = json.loads(profiles)
            if not isinstance(parsed, dict) or any(
                not isinstance(name, str)
                or not isinstance(profile, dict)
                or set(profile) != {"providers", "default_provider", "default_model"}
                or not isinstance(profile["providers"], list)
                or any(not isinstance(value, str) for value in profile["providers"])
                or not isinstance(profile["default_provider"], str)
                or not isinstance(profile["default_model"], str)
                or (
                    profile["default_provider"]
                    and profile["default_provider"] not in profile["providers"]
                )
                for name, profile in parsed.items()
            ):
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=422, detail="Invalid agent profiles"
            ) from None
    limit = body.values.get(project_context.DIMENSION_VALUE_LIMIT_KEY)
    if limit and (
        not limit.isascii() or not limit.isdigit() or not 1 <= int(limit) <= 1000000
    ):
        raise HTTPException(status_code=422, detail="Invalid dimension value limit")
    interval = body.values.get(project_context.SCHEDULE_INTERVAL_KEY)
    if interval and (
        not interval.isascii()
        or not interval.isdigit()
        or not 0 <= int(interval) <= 604800
    ):
        raise HTTPException(status_code=422, detail="Invalid schedule interval")
    debounce = body.values.get(auto_build.DEBOUNCE_KEY)
    if debounce not in (None, ""):
        try:
            seconds = float(debounce)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=422, detail="Invalid auto build debounce"
            ) from None
        if not math.isfinite(seconds) or not 0 <= seconds <= 3600:
            raise HTTPException(status_code=422, detail="Invalid auto build debounce")
    recovery_age = body.values.get(upload_extraction.RECOVERY_AGE_KEY)
    if recovery_age not in (None, ""):
        try:
            upload_extraction.parse_recovery_age(recovery_age)
        except ValueError:
            raise HTTPException(
                status_code=422, detail="Invalid document extraction recovery age"
            ) from None
    concurrency = body.values.get("build_concurrency")
    if concurrency not in (None, "") and (
        not concurrency.isascii()
        or not concurrency.isdigit()
        or not 1 <= int(concurrency) <= 16
    ):
        raise HTTPException(status_code=422, detail="Invalid build concurrency")
    cache_mb = body.values.get("embedding_cache_max_mb")
    if cache_mb not in (None, ""):
        try:
            cache_size = float(cache_mb)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=422, detail="Invalid embedding_cache_max_mb"
            ) from None
        if not math.isfinite(cache_size) or not 0 <= cache_size <= 1000000:
            raise HTTPException(
                status_code=422, detail="Invalid embedding_cache_max_mb"
            )
    retention = body.values.get(project_context.GENERATION_RETENTION_KEY)
    if retention and (
        not retention.isascii()
        or not retention.isdigit()
        or not 1 <= int(retention) <= 100
    ):
        raise HTTPException(status_code=422, detail="Invalid generation retention")
    session_retention = body.values.get("session_retention_days")
    if session_retention and (
        not session_retention.isascii()
        or not session_retention.isdigit()
        or not 1 <= int(session_retention) <= 36500
    ):
        raise HTTPException(status_code=422, detail="Invalid session retention")
    generation = body.values.get(project_context.GENERATION_KEY)
    if generation and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", generation):
        raise HTTPException(status_code=422, detail="Invalid generation")
    if "dingtalk_default_role_id" in body.values:
        default_role_id = (body.values.get("dingtalk_default_role_id") or "").strip()
        if default_role_id:
            from .db import Role
            from .permissions import is_allowed_dingtalk_default_role

            with sessions()() as db:
                role_row = db.get(Role, default_role_id)
                if role_row is None:
                    raise HTTPException(
                        status_code=422, detail="指定的钉钉默认角色不存在"
                    )
                if not is_allowed_dingtalk_default_role(role_row):
                    raise HTTPException(
                        status_code=422,
                        detail="禁止将平台管理员或含管理权限的角色设为钉钉默认初始角色",
                    )
    timeout = body.values.get("assistant_timeout_seconds")
    if timeout:
        try:
            seconds = float(timeout)
        except ValueError:
            seconds = 0
        if not 0.1 <= seconds <= 3600:
            raise HTTPException(status_code=422, detail="Invalid assistant timeout")
    if body.values.get("langfuse_enabled") not in (None, "", "true", "false"):
        raise HTTPException(status_code=422, detail="Invalid Langfuse switch")
    if body.values.get("langfuse_capture_content") not in (None, "", "true", "false"):
        raise HTTPException(status_code=422, detail="Invalid Langfuse content switch")
    for key in ("neo4j_uri", "milvus_uri", "embedding_url", "langfuse_url"):
        value = body.values.get(key)
        if value:
            try:
                address = urlsplit(value)
                allowed = (
                    {"bolt", "bolt+s", "bolt+ssc", "neo4j", "neo4j+s", "neo4j+ssc"}
                    if key == "neo4j_uri"
                    else {"http", "https"}
                )
                if (
                    address.scheme not in allowed
                    or not address.hostname
                    or address.username is not None
                    or address.password is not None
                    or address.query
                    or address.fragment
                ):
                    raise ValueError("Invalid address")
            except ValueError:
                raise HTTPException(
                    status_code=422, detail="Invalid connection address"
                ) from None
    expected_rerank_snapshot = _prepare_rerank_settings_update(body.values)
    cipher = Fernet(os.environ["DATAAGENT_ENCRYPTION_KEY"].encode())
    with sessions().begin() as db:
        review_updates = body.values.keys() & auto_apply_review.SETTING_FIELDS.keys()
        if (
            retrieval_updates
            or review_updates
            or expected_rerank_snapshot is not None
            or project_context.GENERATION_KEY in body.values
        ):
            db.execute(text("BEGIN IMMEDIATE"))
        if review_updates:
            try:
                auto_apply_review.read_policy(db, body.values)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
        if project_context.GENERATION_KEY in body.values and generation_pointer(
            db, project_context.DEFAULT_PROJECT_ID
        ):
            raise HTTPException(
                status_code=409, detail="Use the generation switch endpoint"
            )
        if generation:
            existing = db.get(KnowledgeGeneration, generation)
            if existing is not None:
                access_error = project_context.generation_access_error(
                    existing, project_context.DEFAULT_PROJECT_ID
                )
                if access_error is not None:
                    raise HTTPException(status_code=409, detail=access_error)
        if expected_rerank_snapshot is not None:
            current_rerank_snapshot = {
                key: (row.value if (row := db.get(Setting, key)) is not None else None)
                for key in rerank_config.RERANK_SETTING_KEYS
            }
            snapshot, unprobed_change = expected_rerank_snapshot
            if current_rerank_snapshot != snapshot or (
                unprobed_change and _has_enabled_warehouse_rerank(db)
            ):
                raise HTTPException(
                    status_code=409,
                    detail="平台重排配置已并发变更，请重试",
                )
        if retrieval_updates:
            record_retrieval_change(
                db, project_context.DEFAULT_PROJECT_ID, change, requester, body.values
            )
        for key, value in body.values.items():
            if key in project_context.RETRIEVAL_SETTING_KEYS:
                project_context.write_project_setting_value(
                    db, project_context.DEFAULT_PROJECT_ID, key, value or None
                )
                continue
            row = db.get(Setting, key)
            if value is None or value == "":
                if row:
                    db.delete(row)
            else:
                stored = (
                    cipher.encrypt(value.encode()).decode() if key in SECRET else value
                )
                if row:
                    row.value = stored
                else:
                    db.add(Setting(key=key, value=stored))
    if project_context.SCHEDULE_INTERVAL_KEY in body.values:
        project_context.configure_schedule(int(interval) if interval else 0)
    return get_settings(request, requester)


async def check_neo4j(values: dict[str, str]):
    password = project_context.neo4j_password(values)
    async with (
        AsyncGraphDatabase.driver(
            values["neo4j_uri"],
            auth=(values["neo4j_user"], password),
            connection_timeout=2,
        ) as driver,
        driver.session() as session,
    ):
        result = await session.run("RETURN 1")
        await result.consume()


def check_milvus(uri: str):
    client = MilvusClient(uri=uri, timeout=2)
    try:
        client.list_collections(timeout=2)
    finally:
        client.close()


async def probe(name: str, values: dict[str, str]) -> Status:
    required = {
        "neo4j": ("neo4j_uri", "neo4j_user"),
        "milvus": ("milvus_uri",),
        "embedding": ("embedding_url",),
        "rerank": ("rerank_url",),
    }[name]
    if not all(values.get(key) for key in required) or (
        name == "neo4j"
        and not values.get("neo4j_password")
        and not project_context.neo4j_password(values)
    ):
        return Status(status="not_configured", elapsed_ms=0)
    start = time.monotonic()
    try:
        async with asyncio.timeout(3):
            if name == "neo4j":
                await check_neo4j(values)
            elif name == "milvus":
                await asyncio.to_thread(check_milvus, values["milvus_uri"])
            elif name == "rerank":
                base = values["rerank_url"].strip().rstrip("/")
                base = base.removesuffix("/rerank")
                async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
                    response = await client.get(base + "/health")
                    response.raise_for_status()
            else:
                async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
                    response = await client.get(
                        values["embedding_url"].rstrip("/") + "/health"
                    )
                    response.raise_for_status()
        status = "up"
    except Exception:  # noqa: BLE001 - each external probe must fail independently
        status = "down"
    return Status(status=status, elapsed_ms=round((time.monotonic() - start) * 1000, 2))


@app.get("/healthz")
async def health() -> dict[str, Status]:
    with sessions()() as db:
        values = {row.key: row.value for row in db.query(Setting).all()}
    names = ("neo4j", "milvus", "embedding", "rerank")
    results = await asyncio.gather(*(probe(name, values) for name in names))
    return dict(zip(names, results, strict=True))


class BuildLog(BaseModel):
    timestamp: UtcDatetime
    stage: str
    level: Literal["info", "error"]
    message: str


class StaleOverrideWarning(BaseModel):
    kind: str
    key: str
    reason: str


class BuildView(BaseModel):
    id: int
    project_id: str
    correction_proposal_id: str | None
    status: Literal["queued", "running", "succeeded", "failed", "cancelled"]
    started_at: UtcDatetime
    finished_at: UtcDatetime | None
    counts: dict[str, int]
    error: str | None
    parse_failures: list[dict[str, str]]
    stale_overrides: list[StaleOverrideWarning] = Field(default_factory=list)
    build_type: Literal["full", "incremental"]
    triggered_by: str | None
    source_commit: str | None
    generation: str | None
    live: bool
    go_live_settled: bool
    fallback_reason: str | None = None
    logs: list[BuildLog]


class BuildRequest(BaseModel):
    build_type: Literal["full", "incremental"] = "full"


def build_logs(value: str | None) -> list[BuildLog]:
    try:
        entries = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(entries, list):
        return []
    result = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("level") == "warning":
            # Incremental fallback persists warnings. The API exposes info and error.
            entry["level"] = "info"
        result.append(BuildLog.model_validate(entry))
    return result


def build_stale_overrides(value: str | None) -> list[StaleOverrideWarning]:
    try:
        entries = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(entries, list):
        return []
    return [
        StaleOverrideWarning.model_validate(entry)
        for entry in entries
        if isinstance(entry, dict)
    ]


def build_view(
    row: Build,
    *,
    serving_build_id: int | None,
    include_parse_failures: bool = True,
    include_logs: bool = True,
) -> BuildView:
    return BuildView(
        id=row.id,
        project_id=row.project_id or "default",
        correction_proposal_id=row.correction_proposal_id,
        status=row.status,
        started_at=row.started_at,
        finished_at=row.finished_at,
        counts=json.loads(row.counts),
        error=row.error,
        parse_failures=(
            json.loads(row.parse_failures or "[]") if include_parse_failures else []
        ),
        stale_overrides=build_stale_overrides(getattr(row, "stale_overrides", None)),
        build_type=row.build_type or "full",
        triggered_by=row.triggered_by,
        source_commit=row.source_commit,
        generation=row.generation,
        live=row.status == "succeeded" and row.id == serving_build_id,
        go_live_settled=row.go_live_settled,
        fallback_reason=getattr(row, "fallback_reason", None),
        logs=build_logs(row.logs) if include_logs else [],
    )


def _serving_build_id(db, project_id: str) -> int | None:
    pointer = generation_pointer(db, project_id)
    if pointer is None:
        return None
    generation = db.get(KnowledgeGeneration, pointer.generation)
    if generation is None or generation.project_id != project_id:
        return None
    return generation.build_id


class GenerationView(BaseModel):
    name: str
    current: bool
    created_at: UtcDatetime | None
    source_commit: str | None
    counts: dict[str, int]


class GenerationsView(BaseModel):
    generations: list[GenerationView]
    source_head: str | None
    behind: bool


@app.get("/api/v1/generations", response_model=GenerationsView)
def list_generations(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[ProjectContext, Depends(project_scope)],
):

    from .source_directory import git

    values = knowledge.settings(scope.project_id)
    project = project_context.from_values(values)
    head = None
    try:
        head = (
            git(project.source_directory, "rev-parse", "--verify", "HEAD")
            .decode()
            .strip()
        )
    except (KeyError, OSError, ValueError, RuntimeError):
        pass
    with sessions()() as db:
        pointer = generation_pointer(db, project.project_id)
        rows = (
            db.query(KnowledgeGeneration, Build)
            .outerjoin(
                Build,
                and_(
                    Build.id == KnowledgeGeneration.build_id,
                    Build.project_id == KnowledgeGeneration.project_id,
                    Build.generation == KnowledgeGeneration.name,
                ),
            )
            .filter(KnowledgeGeneration.project_id == project.project_id)
            .filter(KnowledgeGeneration.build_id.is_distinct_from(0))
            .order_by(KnowledgeGeneration.created_at.desc())
            .all()
        )
        result = []
        for row, build in rows:
            result.append(
                GenerationView(
                    name=row.name,
                    current=bool(pointer and row.name == pointer.generation),
                    created_at=row.created_at,
                    source_commit=build.source_commit if build else None,
                    counts=json.loads(build.counts) if build else {},
                )
            )
        current = next((row for row in result if row.current), None)
        return GenerationsView(
            generations=result,
            source_head=head,
            behind=bool(
                head
                and current
                and current.source_commit
                and head != current.source_commit
            ),
        )


def _generation_for_action(db, project_id: str, name: str) -> KnowledgeGeneration:
    row = db.get(KnowledgeGeneration, name)
    if row is None or row.project_id != project_id:
        raise HTTPException(404, "Generation not found")
    if row.deleting:
        raise HTTPException(409, "Generation is being deleted")
    return row


@app.post(
    "/api/v1/generations/{name}/switch",
    response_model=GenerationView,
    responses={
        401: {"description": "Authentication required"},
        403: {"description": "Knowledge publish permission required"},
        404: {"description": "Generation not found"},
        409: {"description": "Generation is not eligible"},
        503: {"description": "Storage unavailable"},
    },
)
def switch_generation(
    name: str,
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.publish"))
    ],
    requester: Annotated[Requester, Depends(current_requester)],
):
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        _reverify_project_write_auth(
            db, requester.id, scope.project_id, "knowledge.publish"
        )
        row = _generation_for_action(db, scope.project_id, name)
        build = project_context.successful_generation_build(db, row)
        if build is None:
            raise HTTPException(
                status_code=409, detail="Generation has no successful build"
            )
        states = migration_category_state.category_states(db, scope.project_id)
        exclusive = bool(migration_category_state.managed_categories(states))
        try:
            if not migration_category_state.eligible(
                db, scope.project_id, name, exclusive=exclusive
            ) or (
                exclusive
                and not migration_category_state.all_admitted(
                    db,
                    project_context.from_values(
                        project_context.normalize_values(
                            project_context._read_settings(db, scope.project_id)
                        ),
                        scope.project_id,
                    ),
                    name,
                    states,
                )
            ):
                raise HTTPException(409, "Generation is not eligible for this project")
            knowledge.go_live(db, scope.project_id, build, actor_id=requester.id)
        except StorageUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc
        return GenerationView(
            name=name,
            current=True,
            created_at=row.created_at,
            source_commit=build.source_commit,
            counts=json.loads(build.counts),
        )


class AbandonGeneration(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str | None = Field(default=None, min_length=1, max_length=4000)


@app.post(
    "/api/v1/generations/{name}/abandon",
    status_code=204,
    responses={
        401: {"description": "Authentication required"},
        403: {"description": "Knowledge publish permission required"},
        404: {"description": "Generation not found"},
        409: {"description": "Generation is current, deleting or already abandoned"},
    },
)
def abandon_generation(
    name: str,
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.publish"))
    ],
    requester: Annotated[Requester, Depends(current_requester)],
    body: AbandonGeneration | None = None,
):
    project_id = scope.project_id
    reason = body.reason if body else None
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        _reverify_project_write_auth(db, requester.id, project_id, "knowledge.publish")
        row = _generation_for_action(db, project_id, name)
        pointer = generation_pointer(db, project_id)
        if pointer is not None and pointer.generation == name:
            raise HTTPException(409, "The serving generation cannot be abandoned")
        state = db.get(MigrationGenerationState, (project_id, name))
        if state is not None and state.abandoned_at is not None:
            raise HTTPException(409, "Generation is already abandoned")
        if state is None:
            state = MigrationGenerationState(project_id=project_id, generation=name)
            db.add(state)
        state.abandoned_at = datetime.now(UTC)
        state.abandoned_by = requester.id
        state.abandon_reason = reason
        knowledge.discard_unpublished_generation(db, row, requester.id)
        record_project_audit(
            db,
            project_id=project_id,
            actor_id=requester.id,
            actor_name=actor_name(db, requester),
            action="migration_generation_abandoned",
            detail={"generation": name, "reason": reason},
        )


@app.post("/api/v1/builds", status_code=202, response_model=BuildView)
def start_build(
    scope: Annotated[ProjectContext, Depends(project_permission_scope("build.run"))],
    requester: Annotated[Requester, Depends(current_requester)],
    body: BuildRequest | None = None,
):
    build_type = body.build_type if body else "full"
    with sessions()() as db:
        user = db.get(User, requester.id)
        if user is None or user.status != "active":
            raise HTTPException(status_code=401, detail="Invalid token")
        token_name = user.name
    build_id = project_context.enqueue_build(
        build_type, token_name, project_id=scope.project_id, notify=False
    )
    with sessions()() as db:
        result = build_view(
            db.get(Build, build_id),
            serving_build_id=_serving_build_id(db, scope.project_id),
        )
    project_context.wake_build_queue()
    return result


@app.get("/api/v1/builds", response_model=list[BuildView])
def builds(
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[ProjectContext, Depends(project_scope)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    include_parse_failures: bool = False,
    include_logs: bool = False,
    correction_proposal_id: str | None = None,
):
    with sessions()() as db:
        query = db.query(Build).filter(Build.project_id == scope.project_id)
        if correction_proposal_id is not None:
            query = query.filter(Build.correction_proposal_id == correction_proposal_id)
        serving_build_id = _serving_build_id(db, scope.project_id)
        return [
            build_view(
                row,
                serving_build_id=serving_build_id,
                include_parse_failures=include_parse_failures,
                include_logs=include_logs,
            )
            for row in query.order_by(Build.id.desc()).limit(limit).all()
        ]


@app.get("/api/v1/builds/{build_id}", response_model=BuildView)
def build_detail(
    build_id: int,
    _: Annotated[str, Depends(current_user)],
    scope: Annotated[ProjectContext, Depends(project_scope)],
):
    with sessions()() as db:
        row = db.get(Build, build_id)
        if row is None or (row.project_id or "default") != scope.project_id:
            raise HTTPException(status_code=404, detail="Build not found")
        return build_view(row, serving_build_id=_serving_build_id(db, scope.project_id))


class CardinalityDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str = Field(min_length=1)
    cardinality: knowledge.KnownCardinality


class CardinalityBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    declarations: list[CardinalityDeclaration] = Field(min_length=1, max_length=100)


@app.get("/api/v1/relationships/cardinality")
def list_pending_relationship_cardinalities(
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_scope(RELATIONSHIP_CARDINALITY_PERMISSION)),
    ],
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
):
    return {
        "generation": scope.generation,
        "relationships": knowledge.pending_relationship_cardinalities(
            scope, offset, limit
        ),
    }


@app.post("/api/v1/relationships/cardinality")
def declare_cardinalities(
    body: CardinalityBatch,
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_scope(RELATIONSHIP_CARDINALITY_PERMISSION)),
    ],
):
    refs = [item.ref for item in body.declarations]
    if len(refs) != len(set(refs)):
        raise HTTPException(status_code=422, detail="Duplicate relationship refs")
    unresolved, conflicts = knowledge.declare_relationship_cardinalities(
        scope, [item.model_dump() for item in body.declarations]
    )
    if unresolved:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "relationship_ref_unresolved",
                "relationship_refs": unresolved,
            },
        )
    if conflicts:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "relationship_cardinality_already_confirmed",
                "relationship_refs": conflicts,
            },
        )
    return {"generation": scope.generation, "relationship_refs": refs}


class ImpactAcknowledge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    impact_run_id: int = Field(gt=0)
    reason_type: Literal["task_logic_changed", "schema_drift"]


@app.post("/api/v1/impact/entities/{entity_ref}/acknowledge")
def acknowledge_impact(
    entity_ref: str,
    body: ImpactAcknowledge,
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("impact.acknowledge"))
    ],
):
    return change_impact_service.acknowledge_stale_reason(
        scope.project_id,
        entity_ref,
        body.impact_run_id,
        body.reason_type,
    )


from . import table_api
from .concept_api import router as concept_router
from .dimension_api import lookup_dim_values as _lookup_dim_values
from .personal_settings import router as personal_settings_router
from .query_api import execute_query as _execute_query
from .query_api import propose_query as _propose_query
from .query_api import router as query_router
from .sample_api import DEFAULT_LIMIT as _SAMPLE_DEFAULT_LIMIT
from .sample_api import MAX_LIMIT as _SAMPLE_MAX_LIMIT
from .sample_api import sample_table_data as _sample_table_data
from .sql_validation import find_join_path as _find_join_path
from .sql_validation import validate_sql as _validate_sql
from .table_api import describe_tables as _describe_tables
from .table_api import router as table_router
from .table_api import search_knowledge as _search_knowledge

_DEFAULT_SEARCH_KNOWLEDGE = _search_knowledge
from .ontology_graph import router as ontology_graph_router
from .task_api import get_lineage as _get_lineage
from .task_api import read_task_sql as _read_task_sql
from .task_api import router as task_router

app.include_router(query_router)
app.include_router(personal_settings_router)
from .datasource_graph import router as datasource_graph_router

app.include_router(table_router)
app.include_router(datasource_graph_router)
app.include_router(concept_router)
app.include_router(task_router)
app.include_router(ontology_graph_router)

from .document_api import list_categories as _list_categories
from .document_api import list_documents as _list_documents
from .document_api import read_category_index as _read_category_index
from .document_api import read_document as _read_document
from .document_api import router as document_router

app.include_router(document_router)

from .skill_api import router as skill_router

app.include_router(skill_router)

from .agent_profile_api import router as agent_profile_router
from .agent_runner_api import router as agent_runner_router
from .assistant_catalog import router as assistant_catalog_router
from .provider_api import router as provider_router

app.include_router(provider_router)
app.include_router(agent_profile_router)
app.include_router(agent_runner_router)
app.include_router(assistant_catalog_router)

from .conversation_api import router as conversation_router

app.include_router(conversation_router)

from .attribution_api import router as attribution_router

app.include_router(attribution_router)

from .ask_api import ask_dataagent as _ask_dataagent
from .clarification import Questions
from .clarification import request_clarification as _request_clarification
from .corrections import Text as CorrectionText
from .corrections import propose_correction as _propose_correction
from .corrections import router as corrections_router

app.include_router(corrections_router)
app.include_router(auto_apply_review.router)
from .gaps import Text as GapText
from .gaps import report_knowledge_gap as _report_knowledge_gap
from .gaps import router as gaps_router

app.include_router(gaps_router)

from .project_api import router as projects_router

app.include_router(projects_router)

from .source_freeze import install_exception_handlers as install_source_freeze_handlers
from .source_freeze import router as source_freeze_router

app.include_router(source_freeze_router)
install_source_freeze_handlers(app)

from .eval_questions import router as eval_questions_router

app.include_router(eval_questions_router)

from .historical_tickets import router as historical_tickets_router

app.include_router(historical_tickets_router)

from .evolution_api import router as evolution_router

app.include_router(evolution_router)

from .discovery_api import router as discovery_router
from .pull_instances import PullView, pull_view
from .pull_instances import router as pull_instances_router
from .rerank_api import router as rerank_router

app.include_router(discovery_router)

from .coverage_api import router as coverage_router

app.include_router(coverage_router)
from .migration_api import router as migration_router

app.include_router(migration_router)
app.include_router(pull_instances_router)
app.include_router(rerank_router)
from .auth_api import router as auth_router
from .role_api import router as role_router
from .user_api import router as user_router

app.include_router(auth_router)
app.include_router(user_router)
app.include_router(role_router)


def _mcp_project_id() -> str:
    """Project bound to this MCP request by the transport middleware."""
    from .mcp_context import current_project_id

    return current_project_id()


def _mcp_project_arg() -> str | None:
    """Project argument that preserves the historical default-project calls."""
    project_id = _mcp_project_id()
    return None if project_id == project_context.DEFAULT_PROJECT_ID else project_id


def describe_tables(names: list[str]) -> list[dict]:
    """Describe tables in the caller's project, including fields and documents."""
    project_id = _mcp_project_arg()
    generation = project_context.read_generation(
        project_id or project_context.DEFAULT_PROJECT_ID
    )
    subject = project_context.mcp_retrieval_subject()
    return _describe_tables(
        names, project_id=project_id, subject=subject, generation=generation
    )


def search_knowledge(
    query: str,
    scope: knowledge.SearchScope,
    top_k: int = 5,
    category: str | None = None,
    mode: project_context.RetrievalMode | None = None,
) -> list[dict]:
    """Search one project's tables, fields, tasks, concepts, metrics and documents.

    The optional mode selects a sample in authenticated read-only evaluation.
    """
    from .mcp_context import (
        current_conversation_id,
        current_turn_id,
        record_search_meta,
    )
    from .mcp_contract import ToolInvalidInput
    from .retrieval_attribution import safe_record_search_hits

    project_id = _mcp_project_arg()
    try:
        if (
            _search_knowledge is _DEFAULT_SEARCH_KNOWLEDGE
            and table_api.search_knowledge is _DEFAULT_SEARCH_KNOWLEDGE
        ):
            result = table_api.search_knowledge_with_meta(
                query,
                scope,
                top_k,
                category,
                project_id=project_id,
                mode=mode,
                subject=project_context.mcp_retrieval_subject(),
            )
            record_search_meta(result)
            safe_record_search_hits(
                result,
                query=query,
                conversation_id=current_conversation_id(),
                turn_id=current_turn_id(),
            )
            return result.hits
        return _search_knowledge(
            query,
            scope,
            top_k,
            category,
            project_id=project_id,
        )
    except (ToolInvalidInput, project_context.RetrievalForbidden):
        raise
    except ValueError as exc:
        raise ToolInvalidInput(str(exc)) from exc


def lookup_dim_values(
    table: str, keyword: str, field: str | None = None, catalog: str | None = None
) -> list[dict]:
    """Look up indexed dimension values in the caller's project."""
    return _lookup_dim_values(
        table, keyword, field, project_id=_mcp_project_arg(), catalog=catalog
    )


def list_categories() -> list[dict]:
    """List knowledge categories in the caller's project."""
    return _list_categories(project_id=_mcp_project_arg(), include_coexistence=False)


def list_documents(category: str | None = None) -> list[dict]:
    """List current-generation documents by category for bounded retrieval, without content."""
    return _list_documents(category, project_id=_mcp_project_arg())


def read_category_index(category: str) -> dict:
    """Read one knowledge category's index document."""
    return _read_category_index(category, project_id=_mcp_project_arg())


def read_document(
    doc_id: str,
    section: str | None = None,
    section_ref: str | None = None,
    rev: str | None = None,
    evidence_token: str | None = None,
) -> dict:
    """Read a document, knowledge entry, or an immutable historical revision."""
    project_id = _mcp_project_arg()
    return _read_document(
        doc_id,
        section,
        project_id=project_id,
        section_ref=section_ref,
        rev=rev,
        evidence_token=evidence_token,
        subject=project_context.mcp_retrieval_subject(),
        include_coexistence=False,
        expected_purpose=project_context.read_purpose(
            project_id or project_context.DEFAULT_PROJECT_ID
        ),
    )


def read_concept(ref: str) -> dict:
    """Read a Concept's mappings, metrics, documents and evidence."""
    from .concept_api import get_concept_detail
    from .mcp_contract import ToolInvalidInput

    scope = project_context.from_values(knowledge.settings(_mcp_project_arg()))
    try:
        return get_concept_detail(
            scope, ref, subject=project_context.mcp_retrieval_subject()
        ).model_dump(mode="json")
    except LookupError as exc:
        raise ToolInvalidInput(str(exc)) from exc


def read_metric(ref: str) -> dict:
    """Read a Metric's definition, dependencies, grain and evidence."""
    from .concept_api import get_metric_detail
    from .mcp_contract import ToolInvalidInput

    scope = project_context.from_values(knowledge.settings(_mcp_project_arg()))
    try:
        return get_metric_detail(
            scope, ref, subject=project_context.mcp_retrieval_subject()
        ).model_dump(mode="json")
    except LookupError as exc:
        raise ToolInvalidInput(str(exc)) from exc


def get_lineage(
    table: str,
    direction: Literal["up", "down"] = "up",
    depth: int = 1,
    column: str | None = None,
) -> list[dict]:
    """Find table or field lineage in the caller's project."""
    return _get_lineage(
        table,
        direction,
        depth,
        column,
        project_id=_mcp_project_arg(),
    )


def read_task_sql(task_id: str) -> dict:
    """Read a task's SQL from the caller's project."""
    return _read_task_sql(task_id, project_id=_mcp_project_arg())


_SYNTAX_ONLY_DIALECT_NOTICE = "该方言仅用于语法检查，交付请使用 Doris SQL。"


def validate_sql(sql: str, dialect: Literal["hive", "spark", "doris"] = "hive") -> dict:
    """Validate SQL against the caller's project metadata.

    Hive and Spark are syntax-check dialects only. Delivery and execution
    always use Doris, so results for those dialects carry a ``dialect_notice``
    field explaining that. The existing status and issues fields are unchanged.
    """
    result = _validate_sql(sql, dialect, project_id=_mcp_project_arg())
    if dialect in ("hive", "spark"):
        result["dialect_notice"] = _SYNTAX_ONLY_DIALECT_NOTICE
    return result


def find_join_path(tables: list[str]) -> dict:
    """Find a join path between tables in the caller's project."""
    return _find_join_path(tables, project_id=_mcp_project_arg())


def request_clarification(questions: Questions) -> dict:
    """Ask the questioner to pick an evidence-backed interpretation."""
    return _request_clarification(questions, project_id=_mcp_project_arg())


def report_knowledge_gap(question: GapText, missing: GapText) -> dict:
    """Record missing knowledge in the caller's project."""
    _require_online_mcp()
    return _report_knowledge_gap(question, missing, project_id=_mcp_project_id())


def propose_correction(
    target: CorrectionText,
    patch: str,
    reason: CorrectionText,
    structured_patch: dict | str | None = None,
    target_kind: Literal["document", "override", "ossie"] | None = None,
) -> dict:
    """Propose a correction or structured semantic override in the caller's project."""
    _require_online_mcp()
    project_id = _mcp_project_id()
    result = _propose_correction(
        target,
        patch,
        reason,
        project_id=project_id,
        target_kind=target_kind,
        structured_patch=structured_patch,
    )

    if project_context.read_retrieval_mode(project_id) == "structured":
        return {
            key: result[key]
            for key in ("proposal_id", "proposal_ids", "status")
            if key in result
        }
    return result


async def ask_dataagent(question: str, conversation_id: str | None = None) -> dict:
    """Ask the configured online agent inside the resolved project."""
    _require_online_mcp()
    return await _ask_dataagent(question, conversation_id, project_id=_mcp_project_id())


async def sample_table_data(
    table: Annotated[str, Field(min_length=1)],
    columns: Annotated[list[str] | None, Field(default=None)] = None,
    limit: Annotated[
        int, Field(default=_SAMPLE_DEFAULT_LIMIT, ge=1, le=_SAMPLE_MAX_LIMIT)
    ] = _SAMPLE_DEFAULT_LIMIT,
) -> dict:
    """Return a few real rows from one table in the caller's project."""
    _require_online_mcp()
    return await _sample_table_data(
        table, columns, limit, project_id=_mcp_project_arg()
    )


async def propose_query(sql: str, metric_refs: list[str] | None = None) -> dict:
    """Propose a validated Doris SQL query for the questioner to confirm."""
    _require_online_mcp()
    return await _propose_query(
        sql, project_id=_mcp_project_arg(), metric_refs=metric_refs
    )


async def execute_query(
    sql: str | None = None,
    confirmation_id: str | None = None,
    metric_refs: list[str] | None = None,
) -> dict:
    """Plan SQL, then execute only after the user explicitly confirms the plan."""
    _require_online_mcp()
    return await _execute_query(
        sql, confirmation_id, project_id=_mcp_project_arg(), metric_refs=metric_refs
    )


def _require_online_mcp() -> None:
    from .mcp_context import evaluation_read_only
    from .mcp_contract import ToolInvalidInput

    if evaluation_read_only():
        raise ToolInvalidInput("该工具不适用于只读评测")


def create_mcp():
    server = FastMCP(
        "Semantica DataAgent",
        host=os.environ.get("DATAAGENT_LISTEN", "127.0.0.1:8000").rsplit(":", 1)[0],
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
    )
    server.tool()(describe_tables)
    server.tool()(search_knowledge)
    server.tool()(lookup_dim_values)
    server.tool()(list_categories)
    server.tool()(read_category_index)
    server.tool()(list_documents)
    server.tool()(read_document)
    server.tool()(read_concept)
    server.tool()(read_metric)
    server.tool()(get_lineage)
    server.tool()(read_task_sql)
    server.tool()(validate_sql)
    server.tool()(find_join_path)
    server.tool()(request_clarification)
    server.tool()(report_knowledge_gap)
    server.tool()(propose_correction)
    server.tool()(ask_dataagent)
    server.tool()(sample_table_data)
    server.tool()(propose_query)
    server.tool()(execute_query)

    from .skill import register_prompt

    register_prompt(server)

    def get_capabilities() -> dict:
        from importlib.metadata import version

        from .mcp_context import current_requester
        from .project_api import accessible_projects

        project_id = _mcp_project_id()
        values = (
            knowledge.settings()
            if project_id == project_context.DEFAULT_PROJECT_ID
            else knowledge.settings(project_id)
        )
        project = project_context.from_values(values, project_id)
        name, project_type = project.name, project.project_type
        try:
            with sessions()() as db:
                row = db.get(Project, project_id)
                if row is not None:
                    name, project_type = row.name, row.type
        except Exception:  # noqa: BLE001, S110 - metadata is advisory
            pass
        requester = current_requester()
        try:
            if requester.credential_type == "eval":
                with sessions()() as db:
                    bound = db.get(Project, project_id)
                projects = [bound] if bound is not None else []
            else:
                projects = accessible_projects(requester)
        except Exception:  # noqa: BLE001 - metadata must not break capabilities
            projects = []
        from .mcp_context import (
            _requester as _mcp_requester_var,
        )
        from .mcp_context import (
            current_allowed_tools,
            current_project_type,
        )
        from .permissions import (
            MCP_TOOL_PERMISSIONS,
            effective_mcp_tools,
            effective_permissions,
        )
        from .project_types import supports_tool

        try:
            project_type = current_project_type()
        except Exception:  # noqa: BLE001 - the capability guard fails closed
            project_type = None
        allowed_tools = current_allowed_tools()
        caller = _mcp_requester_var.get()
        is_eval_cred = caller is not None and caller.credential_type == "eval"
        caller_perms: frozenset[str] | None = None
        caller_mcp_tools: frozenset[str] | None = None
        if not is_eval_cred and caller is not None and project_type is not None:
            with sessions()() as db:
                caller_perms = effective_permissions(db, caller.id, project_id)
                caller_mcp_tools = effective_mcp_tools(db, caller.id, project_id)
        return {
            "application_version": version("semantica-dataagent"),
            "schema_version": "v1",
            "ranking_version": knowledge.RANKING_VERSION,
            "tools": sorted(
                tool.name
                for tool in server._tool_manager.list_tools()
                if project_type is not None
                and supports_tool(project_type, tool.name)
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
            ),
            "prompts": sorted(
                prompt.name for prompt in server._prompt_manager.list_prompts()
            ),
            "current_generation": project.generation,
            "project": {
                "id": project.project_id,
                "name": name,
                "type": project_type,
            },
            "projects": [
                {"id": row.id, "name": row.name, "type": row.type} for row in projects
            ],
        }

    server.tool()(get_capabilities)
    from .mcp_contract import install_contract

    install_contract(server)
    return server


def _audit_mcp_auth_rejection(
    credentials: HTTPAuthorizationCredentials | None,
    status_code: int,
    conversation_id: str | None = None,
    turn_id: str | None = None,
) -> None:
    """Audit pre-dispatch MCP auth rejections without reading the body."""
    try:
        from .query_api import audit_mcp_authentication_rejection

        audit_mcp_authentication_rejection(
            credentials,
            status_code,
            conversation_id=conversation_id,
            turn_id=turn_id,
        )
    except Exception:
        logging.getLogger(__name__).exception(
            "failed to audit an MCP authentication rejection"
        )


def _mcp_redirect_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> str:
    conversation_id = request.headers.get("x-dataagent-conversation-id")
    turn_id = request.headers.get("x-dataagent-turn-id")
    try:
        return authenticate_mcp(credentials, conversation_id, turn_id).role
    except HTTPException as exc:
        if exc.status_code in (401, 409):
            _audit_mcp_auth_rejection(
                credentials,
                exc.status_code,
                conversation_id=conversation_id,
                turn_id=turn_id,
            )
        raise


@app.api_route("/mcp", methods=["GET", "POST", "DELETE"], include_in_schema=False)
def mcp_redirect(_: Annotated[str, Depends(_mcp_redirect_user)]):
    return RedirectResponse("/mcp/", status_code=307)


class MCPAuthentication:
    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            request = Request(scope, receive)
            credentials = None
            try:
                credentials = await bearer(request)
                requester = await asyncio.to_thread(
                    authenticate_mcp,
                    credentials,
                    request.headers.get("x-dataagent-conversation-id"),
                    request.headers.get("x-dataagent-turn-id"),
                )
            except HTTPException as exc:
                if exc.status_code in (401, 409):
                    await asyncio.to_thread(
                        _audit_mcp_auth_rejection,
                        credentials,
                        exc.status_code,
                        request.headers.get("x-dataagent-conversation-id"),
                        request.headers.get("x-dataagent-turn-id"),
                    )
                await JSONResponse(
                    {"detail": exc.detail},
                    status_code=exc.status_code,
                    headers=exc.headers,
                )(scope, receive, send)
                return
            from .mcp_context import (
                CONVERSATION_HEADER,
                EVAL_HEADER,
                EVAL_MODE_QUERY,
                PROJECT_HEADER,
                PROJECT_QUERY,
                TURN_HEADER,
                bind_mcp_context,
                resolve_eval_binding,
                resolve_eval_credential,
            )
            from .mcp_contract import ToolInvalidInput
            from .mcp_project import resolve_mcp_project

            if requester.credential_type == "eval":
                query_project = request.query_params.get(PROJECT_QUERY)
                header_project = request.headers.get(PROJECT_HEADER)
                if (
                    query_project is not None
                    and header_project is not None
                    and query_project != header_project
                ):
                    project_id, project_error, project_error_status = (
                        None,
                        "请只提供一种项目选择",
                        None,
                    )
                else:
                    requested = (
                        query_project if query_project is not None else header_project
                    )
                    if requested is not None and requested != requester.project_id:
                        project_id, project_error, project_error_status = (
                            None,
                            "项目不存在",
                            404,
                        )
                    else:
                        project_id, project_error, project_error_status = (
                            requester.project_id,
                            None,
                            None,
                        )
                bound_generation = requester.generation
                effective_tools = requester.allowed_tools
                marker = request.headers.get(EVAL_HEADER)
                if marker is not None:
                    marker_cred = resolve_eval_credential(marker)
                    if marker_cred is None or marker_cred.generation is None:
                        await JSONResponse(
                            {"detail": "Invalid evaluation token"}, status_code=401
                        )(scope, receive, send)
                        return
                    if (
                        project_error
                        or marker_cred.project_id != requester.project_id
                        or (
                            bound_generation is not None
                            and bound_generation != marker_cred.generation
                        )
                    ):
                        await JSONResponse(
                            {"detail": "Generation not found"}, status_code=404
                        )(scope, receive, send)
                        return
                    bound_generation = marker_cred.generation
                    effective_tools = (
                        effective_tools & marker_cred.allowed_tools
                        if effective_tools is not None
                        else marker_cred.allowed_tools
                    )
                if (
                    bound_generation
                    and project_error is None
                    and not await asyncio.to_thread(
                        project_context.generation_is_built,
                        requester.project_id,
                        bound_generation,
                    )
                ):
                    await JSONResponse(
                        {"detail": "Generation not found"}, status_code=404
                    )(scope, receive, send)
                    return
                evaluation_mode = request.query_params.get(EVAL_MODE_QUERY)
                if evaluation_mode is not None and (
                    not bound_generation
                    or evaluation_mode not in project_context.RETRIEVAL_MODES
                ):
                    await JSONResponse(
                        {"detail": "Invalid generation-bound evaluation mode"},
                        status_code=422,
                    )(scope, receive, send)
                    return
                with (
                    bind_mcp_context(
                        requester,
                        project_id=project_id,
                        project_error=project_error,
                        project_error_status=project_error_status,
                        suppress_trajectory=True,
                        evaluation_read_only=True,
                        allowed_tools=effective_tools,
                        evaluation_mode=evaluation_mode,
                    ),
                    project_context.bind_evaluation_read(
                        requester.project_id,
                        bound_generation if project_error is None else None,
                    ),
                ):
                    await self.inner.state.mcp_app(scope, receive, send)
                return

            eval_binding = resolve_eval_binding(
                credentials.credentials if credentials else None
            )
            if eval_binding is not None:
                bound_project, bound_generation = eval_binding
                with (
                    bind_mcp_context(
                        requester,
                        request.headers.get(CONVERSATION_HEADER),
                        request.headers.get(TURN_HEADER),
                        project_id=bound_project,
                        suppress_trajectory=True,
                    ),
                    project_context.bind_evaluation_read(
                        bound_project, bound_generation
                    ),
                ):
                    await self.inner.state.mcp_app(scope, receive, send)
                return

            query_project = request.query_params.get(PROJECT_QUERY)
            header_project = request.headers.get(PROJECT_HEADER)
            if (
                query_project is not None
                and header_project is not None
                and query_project != header_project
            ):
                project_id, project_error, project_error_status = (
                    None,
                    "请只提供一种项目选择",
                    None,
                )
            else:
                requested = (
                    query_project if query_project is not None else header_project
                )
                try:
                    project_id = await asyncio.to_thread(
                        resolve_mcp_project,
                        requester,
                        requester.project_id,
                        requested,
                    )
                    project_error, project_error_status = None, None
                except ToolInvalidInput as exc:
                    project_id, project_error = None, str(exc)
                    project_error_status = getattr(exc, "status_code", None)

            marker = request.headers.get(EVAL_HEADER)
            if marker is not None:
                marker_cred = resolve_eval_credential(marker)
                if marker_cred is None or marker_cred.generation is None:
                    await JSONResponse(
                        {"detail": "Invalid evaluation token"}, status_code=401
                    )(scope, receive, send)
                    return
                bound_project, generation = (
                    marker_cred.project_id,
                    marker_cred.generation,
                )
                if (
                    project_error
                    or project_id != bound_project
                    or not await asyncio.to_thread(
                        project_context.generation_is_built, bound_project, generation
                    )
                ):
                    await JSONResponse(
                        {"detail": "Generation not found"}, status_code=404
                    )(scope, receive, send)
                    return
                with (
                    bind_mcp_context(
                        requester,
                        request.headers.get(CONVERSATION_HEADER),
                        request.headers.get(TURN_HEADER),
                        project_id=bound_project,
                        suppress_trajectory=True,
                        evaluation_read_only=True,
                        allowed_tools=marker_cred.allowed_tools,
                    ),
                    project_context.bind_generation(bound_project, generation),
                ):
                    await self.inner.state.mcp_app(scope, receive, send)
                return

            with bind_mcp_context(
                requester,
                request.headers.get(CONVERSATION_HEADER),
                request.headers.get(TURN_HEADER),
                project_id=project_id,
                project_error=project_error,
                project_error_status=project_error_status,
            ):
                await self.inner.state.mcp_app(scope, receive, send)
            return
        await self.inner.state.mcp_app(scope, receive, send)


app.mount("/mcp", MCPAuthentication(app))


class PluginView(BaseModel):
    category: str
    id: str
    version: str
    display_name: str
    parameters_schema: dict
    enabled: bool
    parameters: dict
    project_types: list[str] | None = None


class PluginUpdate(BaseModel):
    enabled: bool
    parameters: dict


class FilterRules(BaseModel):
    database_include: list[str] = []
    database_exclude: list[str] = []
    task_include: list[str] = []
    task_exclude: list[str] = []


@app.get("/api/v1/plugins", response_model=list[PluginView])
def list_plugins(_: Annotated[str, Depends(admin)]):
    from .plugins import configured
    from .project_types import source_project_types

    return [
        PluginView(
            category=category,
            id=plugin.id,
            version=plugin.version,
            display_name=plugin.display_name,
            parameters_schema=plugin.parameters_schema,
            enabled=enabled,
            parameters=parameters,
            project_types=(
                list(source_project_types(plugin)) if category == "source" else None
            ),
        )
        for category, plugin, enabled, parameters in configured()
    ]


@app.put("/api/v1/plugins/{category}/{plugin_id}", response_model=PluginView)
def update_plugin(
    category: str, plugin_id: str, body: PluginUpdate, _: Annotated[str, Depends(admin)]
):
    from jsonschema import Draft202012Validator

    from .plugins import discover

    if category == "trace_source":
        raise HTTPException(404, "Plugin not found")
    plugin = discover().get((category, plugin_id))
    if plugin is None:
        raise HTTPException(404, "Plugin not found")
    errors = sorted(
        Draft202012Validator(plugin.parameters_schema).iter_errors(body.parameters),
        key=lambda e: list(map(str, e.absolute_path)),
    )
    if errors:
        raise HTTPException(
            422,
            detail=[
                {"path": list(error.absolute_path), "message": error.message}
                for error in errors
            ],
        )
    parameters = dict(body.parameters)
    with sessions().begin() as db:
        project_context.upsert_plugin_config(
            db, category, plugin_id, body.enabled, parameters
        )
    return PluginView(
        category=category,
        id=plugin.id,
        version=plugin.version,
        display_name=plugin.display_name,
        parameters_schema=plugin.parameters_schema,
        enabled=body.enabled,
        parameters=parameters,
    )


@app.get("/api/v1/filters", response_model=FilterRules)
def read_filters(_: Annotated[str, Depends(admin)]):
    from .filters import get_filters

    return get_filters()


@app.put("/api/v1/filters", response_model=FilterRules)
def write_filters(body: FilterRules, _: Annotated[str, Depends(admin)]):
    with sessions().begin() as db:
        row = db.get(Setting, "ingestion_filters")
        if row is None:
            db.add(Setting(key="ingestion_filters", value=body.model_dump_json()))
        else:
            row.value = body.model_dump_json()
    return body


class SourceFileUpload(BaseModel):
    path: str
    content_base64: str


class SourceUpload(BaseModel):
    target: str | None = None
    category: str | None = None
    subfolder: str | None = None
    files: list[SourceFileUpload] = []
    archive_base64: str | None = None
    replace: bool = False
    append_only: bool = False
    knowledge_gap_id: str | None = None


class SourceCommit(BaseModel):
    commit: str | None
    skipped_generated: list[str] = []
    message: str | None = None


class SourceUploadConflict(BaseModel):
    detail: str | dict[str, Any]


class SourcePreview(BaseModel):
    category: str
    target: str
    added: list[str]
    overwritten: list[str]
    unchanged: list[str]
    deleted: list[str]
    counts: dict[str, int]
    truncated: bool
    write_lock: MarkdownWriteLock | None = None


class SourceContent(BaseModel):
    path: str
    content: str
    encoding: Literal["utf-8", "base64"]


class SourceHistory(BaseModel):
    commit: str
    author: str
    date: UtcDatetime
    message: str


class SourceDiff(BaseModel):
    diff: str


def source_path(project_id=None):
    value = project_context.source_directory_value(project_id)
    if value is None:
        raise HTTPException(422, "Source directory is not configured")
    return value


@contextmanager
def source_repository(project_id=None):
    from . import source_directory

    try:
        with source_directory.repository(source_path(project_id)) as root:
            yield root
    except (ValueError, OSError) as exc:
        raise HTTPException(422, str(exc)) from exc


def source_category_root(scope):
    config = project_context.plugin_config("source", "markdown", scope.project_id)
    return config[1].get("path", "knowledge") if config else "knowledge"


def source_upload_target(body, category_root):
    from . import source_directory as source

    if body.target is not None and (
        body.category is not None or body.subfolder is not None
    ):
        raise HTTPException(422, "Choose target or category, not both")
    if body.subfolder is not None and body.category is None:
        raise HTTPException(422, "Knowledge category is required")
    if body.target is not None:
        try:
            return source.relative(body.target), None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    if body.category is None:
        raise HTTPException(422, "Knowledge category is required")
    try:
        root = source.relative(category_root)
        category = source.category_path(body.category)
        target = root / category
        if body.subfolder is not None:
            target = target / source.subfolder_path(body.subfolder)
        return target, root / category
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def source_upload_files(body, target):
    from . import source_directory as source

    if body.archive_base64 is not None and body.files:
        raise HTTPException(422, "Choose files or an archive")
    try:
        if body.archive_base64 is not None:
            files = source.unpack_archive(source.decode(body.archive_base64))
            prefix = (body.category or target.name) + "/"
            if (
                files
                and all(name.startswith(prefix) for name in files)
                and (body.replace or body.category is not None)
            ):
                files = {name[len(prefix) :]: data for name, data in files.items()}
        else:
            if len(body.files) > source.MAX_FILES or sum(
                len(item.content_base64) for item in body.files
            ) > (source.MAX_BYTES + 2) // 3 * 4 + 4 * len(body.files):
                raise ValueError("Upload too large")
            files = {
                item.path: source.decode(item.content_base64) for item in body.files
            }
            if len(files) != len(body.files):
                raise ValueError("Duplicate path")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return files


def validate_source_gap(body, project_id):
    if body.knowledge_gap_id is None:
        return
    from .db import KnowledgeGap

    if not body.append_only:
        raise HTTPException(422, "Knowledge gap upload must be append-only")
    with sessions()() as db:
        gap = db.get(KnowledgeGap, body.knowledge_gap_id)
        if gap is None or gap.project_id != project_id or gap.status != "confirmed":
            raise HTTPException(422, "Confirmed knowledge gap not found in project")


@app.post(
    "/api/v1/source/upload",
    response_model=SourceCommit,
    response_model_exclude_unset=True,
    responses={
        409: {
            "description": "Source write conflicts with current authority or content",
            "model": SourceUploadConflict,
        }
    },
)
def upload_sources(
    body: SourceUpload,
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.edit"))
    ],
    requester: Annotated[Requester, Depends(current_requester)],
):
    from . import source_directory as source
    from .semantic_overrides import OVERRIDE_RELATIVE_PATH

    validate_source_gap(body, scope.project_id)
    category_root = source_category_root(scope)
    target, delete_root = source_upload_target(body, category_root)
    files = source_upload_files(body, target)
    from .historical_tickets import _tickets_rel_dir, check_ticket_benchmark_leakage

    ticket_dir = source.relative(_tickets_rel_dir(scope.project_id)[1])
    for name, data in files.items():
        try:
            path = target / source.relative(name)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if ticket_dir in path.parents:
            try:
                content = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise HTTPException(422, "历史工单必须使用 UTF-8 编码") from exc
            if check_ticket_benchmark_leakage(
                scope.project_id, content=content, title=path.stem
            ):
                raise HTTPException(409, "该工单与评测题集重合，禁止写入历史工单库")
    with sessions()() as db:
        user = db.get(User, requester.id)
        if user is None or user.status != "active":
            raise HTTPException(status_code=401, detail="Invalid token")
        author = user.name
    documents = {
        (target / source.relative(name)).as_posix(): data
        for name, data in files.items()
        if name.endswith(".md")
    }
    with source_repository(scope.project_id) as root:
        documents, skipped_generated = upload_extraction.filter_generated_upload(
            scope.project_id, documents, requester.id
        )
        if skipped_generated:
            skipped_paths = set(skipped_generated)
            kept_files = {
                name: data
                for name, data in files.items()
                if (target / source.relative(name)).as_posix() not in skipped_paths
            }
            if not kept_files:
                return SourceCommit(
                    commit=None,
                    skipped_generated=skipped_generated,
                    message="派生附件已跳过",
                )
            if body.replace:
                # A skipped upload must not overwrite or delete an existing file.
                for path in skipped_generated:
                    relative_path = source.relative(path)
                    existing = source.safe(root, relative_path)
                    if existing.is_file():
                        kept_files[relative_path.relative_to(target).as_posix()] = (
                            existing.read_bytes()
                        )
            files = kept_files
        paths = [target / source.relative(name) for name in files]
        if files:
            # The primitive guard below remains the enforcement point.  This
            # precheck only avoids writing an extraction journal for a write
            # that is already rejected, and runs after generated attachments
            # are skipped so an all-generated upload stays a successful no-op.
            from .source_freeze import guard_source_paths

            guard_source_paths(root, paths, operation="source_upload")
        reject_structured_markdown_write(
            root,
            source.relative(category_root),
            paths,
            replacing=(delete_root or target) if body.replace else None,
        )
        journal_prepared = False
        if documents:
            category_base = source.relative(category_root)
            suffix = (
                target.relative_to(category_base)
                if target.is_relative_to(category_base)
                else None
            )
            category = suffix.parts[0] if suffix and suffix.parts else target.name
            try:
                upload_extraction.reconcile_upload(root, scope.project_id)
                upload_extraction.prepare_upload(
                    root, scope.project_id, documents, requester.id, author, category
                )
                journal_prepared = True
            except Exception:
                logging.getLogger(__name__).exception(
                    "Could not prepare Markdown extraction for project %s",
                    scope.project_id,
                )
        commit = source.upload(
            root,
            target.as_posix(),
            files,
            body.replace,
            author,
            category_root,
            delete_root.as_posix() if delete_root else None,
            append_only=body.append_only,
        )
        if target.as_posix() == OVERRIDE_RELATIVE_PATH:
            from .corrections import reconcile_uploaded_revision_locks

            reconcile_uploaded_revision_locks(
                scope.project_id, root, commit, requester.id
            )
        if documents:
            try:
                if journal_prepared:
                    upload_extraction.reconcile_upload(root, scope.project_id, commit)
                else:
                    upload_extraction.record_upload(
                        scope.project_id, commit, documents, requester.id
                    )
            except Exception:
                logging.getLogger(__name__).exception(
                    "Could not register Markdown extraction for project %s",
                    scope.project_id,
                )
    try:
        auto_build.request_upload_build(scope.project_id, author, source_commit=commit)
    except Exception:
        logging.getLogger(__name__).exception(
            "Could not register automatic build for project %s", scope.project_id
        )
    if skipped_generated:
        return SourceCommit(
            commit=commit,
            skipped_generated=skipped_generated,
            message="派生附件已跳过",
        )
    return SourceCommit(commit=commit)


@app.get(
    "/api/v1/documents/extraction-jobs", response_model=list[upload_extraction.JobView]
)
def document_extraction_jobs(
    scope: Annotated[
        ProjectContext,
        Depends(
            project_permission_scope(
                DOCUMENT_EXTRACTION_VIEW_PERMISSION, allow_frozen=True
            )
        ),
    ],
    before: Annotated[int | None, Query(gt=0)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    source_commit: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
):
    return upload_extraction.list_jobs(
        scope.project_id, before, limit, source_commit=source_commit
    )


@app.post(
    "/api/v1/documents/extraction-jobs/recover",
    response_model=upload_extraction.RecoveryResult,
)
def recover_document_extraction_jobs(
    scope: Annotated[
        ProjectContext,
        Depends(project_permission_scope(DOCUMENT_EXTRACTION_RECOVER_PERMISSION)),
    ],
    age_hours: Annotated[
        float | None,
        Query(
            ge=0,
            le=upload_extraction.MAX_RECOVERY_AGE_HOURS,
            description="待处理任务的最小年龄（小时）。省略时使用系统配置，默认 24。",
        ),
    ] = None,
):
    return upload_extraction.recover(scope.project_id, age_hours=age_hours)


@app.post(
    "/api/v1/source/upload/preview",
    response_model=SourcePreview,
    responses={
        409: {
            "description": "Markdown write entry has retired",
            "model": SourceUploadConflict,
        }
    },
)
def preview_sources(
    body: SourceUpload,
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.edit"))
    ],
):
    from . import source_directory as source

    validate_source_gap(body, scope.project_id)
    category_root = source_category_root(scope)
    target, delete_root = source_upload_target(body, category_root)
    files = source_upload_files(body, target)
    try:
        with source.preview_repository(source_path(scope.project_id)) as root:
            result = source.preview(
                root,
                target.as_posix(),
                files,
                body.replace,
                category_root,
                delete_root.as_posix() if delete_root else None,
                append_only=body.append_only,
            )
            destinations = {
                target / source.relative(name): data for name, data in files.items()
            }
            _, skipped = upload_extraction.filter_generated_upload(
                scope.project_id,
                {
                    path.as_posix(): data
                    for path, data in destinations.items()
                    if path.suffix == ".md"
                },
                requester_id=None,
            )
            skipped_paths = set(skipped)
            paths = [
                path for path in destinations if path.as_posix() not in skipped_paths
            ]
            write_lock = None
            if paths:
                replacing = (delete_root or target) if body.replace else None
                write_lock = markdown_write_lock(
                    root, [*paths, replacing] if replacing else paths, scope.project_id
                )
                if write_lock is None:
                    reject_structured_markdown_write(
                        root, source.relative(category_root), paths, replacing=replacing
                    )
    except (ValueError, OSError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return SourcePreview(
        category=body.category if body.category is not None else target.name,
        target=target.as_posix(),
        write_lock=write_lock,
        **result,
    )


@app.get("/api/v1/source/files", response_model=list[str])
def source_files(
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.edit"))
    ],
    prefix: Annotated[list[str] | None, Query()] = None,
):
    from . import source_directory as source

    with source_repository(scope.project_id) as root:
        return source.list_files(root, prefixes=prefix or ())


@app.get("/api/v1/source/file", response_model=SourceContent)
def source_file(
    path: str,
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.edit"))
    ],
):
    from . import source_directory as source

    with source_repository(scope.project_id) as root:
        file = source.safe(root, source.relative(path))
        if not file.is_file():
            raise HTTPException(404, "Source file not found")
        raw = file.read_bytes()
        try:
            content = raw.decode("utf-8")
            if "\x00" in content:
                raise UnicodeDecodeError("utf-8", raw, 0, 1, "Binary content")
            encoding = "utf-8"
        except UnicodeDecodeError:
            content = base64.b64encode(raw).decode("ascii")
            encoding = "base64"
        return SourceContent(path=path, content=content, encoding=encoding)


@app.get("/api/v1/source/history", response_model=list[SourceHistory])
def source_history(
    path: str,
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.edit"))
    ],
):
    from . import source_directory as source

    with source_repository(scope.project_id) as root:
        return source.history(root, path)


@app.get("/api/v1/source/diff", response_model=SourceDiff)
def source_diff(
    path: str,
    before: str,
    after: str,
    scope: Annotated[
        ProjectContext, Depends(project_permission_scope("knowledge.edit"))
    ],
):
    from . import source_directory as source

    with source_repository(scope.project_id) as root:
        return SourceDiff(diff=source.diff(root, path, before, after))


def mount_frontend(application: FastAPI, directory):
    """Serve the built UI after all API and MCP routes have been registered."""
    from starlette.exceptions import HTTPException as StarletteHTTPException
    from starlette.staticfiles import StaticFiles

    class FrontendFiles(StaticFiles):
        async def get_response(self, path, scope):
            try:
                return await super().get_response(path, scope)
            except StarletteHTTPException as exc:
                headers = dict(scope.get("headers", []))
                accepts_html = b"text/html" in headers.get(b"accept", b"")
                if (
                    exc.status_code != 404
                    or not accepts_html
                    or path.startswith(("api/", "mcp/"))
                    or "." in path.rsplit("/", 1)[-1]
                ):
                    raise
                return await super().get_response("index.html", scope)

    application.mount(
        "/", FrontendFiles(directory=directory, html=True), name="frontend"
    )


@app.get("/api/v1/pulls", response_model=list[PullView])
def list_pulls(
    requester: Annotated[Requester, Depends(current_requester)],
    project: Annotated[str | None, Query()] = None,
):
    from sqlalchemy import func

    from .db import PullRecord
    from .project_api import accessible_projects, resolve_project_scope

    if project is not None:
        allowed_ids = [
            resolve_project_scope(project, requester, allow_frozen=True).project_id
        ]
    else:
        allowed_ids = [row.id for row in accessible_projects(requester)]
    if not allowed_ids:
        return []
    with sessions()() as db:
        rows = (
            db.query(PullRecord)
            .filter(
                func.coalesce(
                    PullRecord.project_id, project_context.DEFAULT_PROJECT_ID
                ).in_(allowed_ids)
            )
            .order_by(PullRecord.id.desc())
            .all()
        )
        return [pull_view(row) for row in rows]


if static_dir := os.environ.get("DATAAGENT_STATIC_DIR"):
    mount_frontend(app, static_dir)
