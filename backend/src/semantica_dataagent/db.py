import hashlib
import os
import uuid
from datetime import UTC, datetime
from threading import Lock

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    UniqueConstraint,
    create_engine,
    event,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from .api_time import UtcDatetime


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    credential_digest: Mapped[str] = mapped_column(unique=True, nullable=False)
    name: Mapped[str] = mapped_column(nullable=False)
    role: Mapped[str] = mapped_column(
        default="user", server_default="user", nullable=False
    )
    status: Mapped[str] = mapped_column(
        default="active", server_default="active", nullable=False
    )
    credential_version: Mapped[int] = mapped_column(
        default=1, server_default="1", nullable=False
    )
    issued_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC), nullable=False
    )
    last_used_at: Mapped[datetime | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC), nullable=False
    )
    dingtalk_union_id: Mapped[str | None] = mapped_column(
        unique=True, nullable=True, default=None
    )
    dingtalk_open_id: Mapped[str | None] = mapped_column(nullable=True, default=None)
    dingtalk_corp_id: Mapped[str | None] = mapped_column(nullable=True, default=None)
    email: Mapped[str | None] = mapped_column(nullable=True, default=None)
    avatar_url: Mapped[str | None] = mapped_column(nullable=True, default=None)
    username: Mapped[str | None] = mapped_column(
        unique=True, nullable=True, default=None
    )
    password_hash: Mapped[str | None] = mapped_column(nullable=True, default=None)


class UserSession(Base):
    """Web login sessions issued by OAuth providers such as DingTalk."""

    __tablename__ = "user_sessions"
    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    user_id: Mapped[str] = mapped_column(index=True, nullable=False)
    token_digest: Mapped[str] = mapped_column(unique=True, nullable=False)
    credential_version: Mapped[int] = mapped_column(
        default=1, server_default="1", nullable=False
    )
    auth_method: Mapped[str] = mapped_column(
        default="dingtalk", server_default="dingtalk", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(index=True, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(nullable=True)


class OAuthState(Base):
    """Short-lived CSRF state tokens for OAuth authorization flows."""

    __tablename__ = "oauth_states"
    state: Mapped[str] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(
        default="dingtalk", server_default="dingtalk", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(index=True, nullable=False)


class McpServiceAccount(Base):
    """User self-generated Service Account credentials for MCP access."""

    __tablename__ = "mcp_service_accounts"
    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    user_id: Mapped[str] = mapped_column(index=True, nullable=False)
    name: Mapped[str] = mapped_column(nullable=False)
    token_digest: Mapped[str] = mapped_column(unique=True, nullable=False)
    token_prefix: Mapped[str] = mapped_column(nullable=False)
    masked_preview: Mapped[str | None] = mapped_column(nullable=True, default=None)
    status: Mapped[str] = mapped_column(
        default="active", server_default="active", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC), nullable=False
    )
    last_used_at: Mapped[datetime | None] = mapped_column(nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(nullable=True)


class RevokedCredentialDigest(Base):
    """Replaced login credential digests kept solely for 401 audit attribution."""

    __tablename__ = "revoked_credential_digests"
    digest: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(index=True, nullable=False)
    credential_version: Mapped[int] = mapped_column(nullable=False)
    revoked_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC), index=True, nullable=False
    )


class Role(Base):
    __tablename__ = "roles"
    id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(unique=True)
    scope: Mapped[str]  # "platform" | "project"
    preset: Mapped[bool] = mapped_column(default=False, server_default="0")
    delegatable: Mapped[bool] = mapped_column(default=False, server_default="0")
    permissions: Mapped[str] = mapped_column(default="[]", server_default="[]")
    mcp_tools: Mapped[str | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class PlatformRoleBinding(Base):
    __tablename__ = "platform_role_bindings"
    user_id: Mapped[str] = mapped_column(primary_key=True)
    role_id: Mapped[str] = mapped_column(primary_key=True)
    granted_by: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class ProjectRoleBinding(Base):
    """Project-scoped grants; ``project_id`` is part of the NOT NULL primary key."""

    __tablename__ = "project_role_bindings"
    project_id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(primary_key=True)
    role_id: Mapped[str] = mapped_column(primary_key=True)
    granted_by: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    type: Mapped[str]
    status: Mapped[str] = mapped_column(default="active", server_default="active")
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class ProjectMember(Base):
    __tablename__ = "project_members"
    project_id: Mapped[str] = mapped_column(primary_key=True)
    token_id: Mapped[str] = mapped_column(primary_key=True)
    role: Mapped[str]


class ProjectSetting(Base):
    __tablename__ = "project_settings"
    project_id: Mapped[str] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str]


class ProjectPendingBuild(Base):
    __tablename__ = "project_pending_builds"
    project_id: Mapped[str] = mapped_column(primary_key=True)
    due_at: Mapped[str]
    requested_by: Mapped[str]
    requested_at: Mapped[str]
    correction_batch_id: Mapped[str | None]
    upload_requested: Mapped[bool] = mapped_column(default=True, server_default="1")


class ProjectAudit(Base):
    __tablename__ = "project_audit"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(index=True)
    actor_id: Mapped[str]
    actor_name: Mapped[str]
    action: Mapped[str]
    detail: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class UserAudit(Base):
    __tablename__ = "user_audit"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    actor_id: Mapped[str]
    target_user_id: Mapped[str] = mapped_column(index=True)
    action: Mapped[str]
    detail: Mapped[str] = mapped_column(default="{}")
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC), index=True
    )


class CatalogSkill(Base):
    __tablename__ = "catalog_skills"
    name: Mapped[str] = mapped_column(primary_key=True)
    description: Mapped[str]
    metadata_json: Mapped[str]
    archive: Mapped[bytes] = mapped_column(LargeBinary)
    enabled: Mapped[bool]
    generation: Mapped[str] = mapped_column(default=lambda: uuid.uuid4().hex)


class SkillSecret(Base):
    __tablename__ = "skill_secrets"
    owner_id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(primary_key=True)
    skill_name: Mapped[str] = mapped_column(primary_key=True)
    secret_name: Mapped[str] = mapped_column(primary_key=True)
    ciphertext: Mapped[str]


class SkillAudit(Base):
    __tablename__ = "skill_audit"
    id: Mapped[int] = mapped_column(primary_key=True)
    actor_id: Mapped[str]
    action: Mapped[str]
    skill_name: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class CatalogSkillProject(Base):
    __tablename__ = "catalog_skill_projects"
    skill_name: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(primary_key=True)


class ProjectDeletion(Base):
    """Durable progress for a multi-step permanent project deletion."""

    __tablename__ = "project_deletions"
    project_id: Mapped[str] = mapped_column(primary_key=True)
    project_name: Mapped[str]
    status: Mapped[str] = mapped_column(default="deleting")
    step: Mapped[str] = mapped_column(default="begin")
    steps: Mapped[str] = mapped_column(default="[]", server_default="[]")
    error: Mapped[str | None]
    requested_by: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class AgentCredential(Base):
    __tablename__ = "agent_credentials"
    digest: Mapped[str] = mapped_column(primary_key=True)
    owner_id: Mapped[str]
    conversation_id: Mapped[str]
    turn_id: Mapped[int]
    project_id: Mapped[str] = mapped_column(default="default", server_default="default")
    credential_version: Mapped[int] = mapped_column(
        default=1, server_default="1", nullable=False
    )


class EvalCredential(Base):
    """Scoped, TTL-limited, project- and tool-bound evaluation credential.

    Stored separately from ``users`` and ``tokens`` so evaluation runs never
    create human accounts and cannot authenticate on workbench/REST logins.
    """

    __tablename__ = "eval_credentials"
    digest: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(unique=True, nullable=False)
    project_id: Mapped[str] = mapped_column(index=True, nullable=False)
    generation: Mapped[str | None] = mapped_column(nullable=True)
    allowed_tools: Mapped[str] = mapped_column(nullable=False)
    created_by: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        default=lambda: datetime.now(UTC), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(index=True, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(nullable=True)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str]


_factories = {}
_factory_lock = Lock()
_stale_factories = []


def _reset_after_fork() -> None:
    """Give the child fresh locks and engines instead of the parent's state.

    A forked child inherits locks held by unrelated parent threads.  Reusing the
    parent's SQLAlchemy pool can therefore wait forever on a mutex that no
    thread in the child will ever release.  Keep the old engines referenced so
    their connections are not finalized in the child, and build a new engine on
    the first ``sessions()`` call.
    """
    global _factory_lock
    _factory_lock = Lock()
    _stale_factories.extend(_factories.values())
    _factories.clear()


os.register_at_fork(after_in_child=_reset_after_fork)


def _configure_sqlite_engine(engine, path: str) -> None:
    """Apply busy timeout, normal sync, and persistent WAL mode to SQLite engines."""

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

    if path != ":memory:" and not path.startswith("file:"):
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            conn.commit()


def _sessions_for_path(path: str):
    with _factory_lock:
        if path not in _factories:
            engine = create_engine(f"sqlite:///{path}", connect_args={"timeout": 30})
            _configure_sqlite_engine(engine, path)
            _factories[path] = sessionmaker(engine)
        return _factories[path]


def sessions():
    return _sessions_for_path(os.environ["DATAAGENT_DB_PATH"])


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Build(Base):
    __tablename__ = "builds"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(default="default", server_default="default")
    status: Mapped[str]
    started_at: Mapped[str]
    finished_at: Mapped[str | None]
    counts: Mapped[str]
    error: Mapped[str | None]
    parse_failures: Mapped[str] = mapped_column(default="[]", server_default="[]")
    logs: Mapped[str | None]
    build_type: Mapped[str | None]
    correction_proposal_id: Mapped[str | None]
    triggered_by: Mapped[str | None]
    source_commit: Mapped[str | None]
    generation: Mapped[str | None]
    source_hashes: Mapped[str | None]
    config_hash: Mapped[str | None]
    affected_files: Mapped[str | None]
    dimension_tables: Mapped[str | None]
    generated_files: Mapped[str | None]
    source_manifest: Mapped[str | None]
    pending_auto_reviews: Mapped[dict[str, str] | None] = mapped_column(
        JSON(none_as_null=True)
    )
    go_live_settled: Mapped[bool] = mapped_column(
        default=True, server_default=text("1")
    )
    generated_origin_manifest: Mapped[str | None]
    document_changes: Mapped[str | None]
    stale_overrides: Mapped[str] = mapped_column(default="[]", server_default="[]")
    entity_hashes: Mapped[str | None]
    fallback_reason: Mapped[str | None]


class PluginConfig(Base):
    __tablename__ = "plugin_config"
    project_id: Mapped[str] = mapped_column(
        primary_key=True, default="default", server_default="default"
    )
    category: Mapped[str] = mapped_column(primary_key=True)
    plugin_id: Mapped[str] = mapped_column(primary_key=True)
    enabled: Mapped[bool]
    parameters: Mapped[str]


class Provider(Base):
    __tablename__ = "providers"
    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    name: Mapped[str]
    type: Mapped[str]
    base_url: Mapped[str]
    api_key: Mapped[str | None]
    models: Mapped[str]
    model_capabilities: Mapped[str | None]
    catalog_models: Mapped[str | None]
    catalog_fetched_at: Mapped[datetime | None]
    catalog_status: Mapped[str | None]
    catalog_error: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class AgentProfile(Base):
    __tablename__ = "agent_profiles"
    __table_args__ = (
        Index(
            "uq_agent_profiles_system_default",
            "is_system_default",
            unique=True,
            sqlite_where=text("is_system_default = 1"),
        ),
    )

    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    name: Mapped[str] = mapped_column(unique=True)
    runner_id: Mapped[str]
    enabled: Mapped[bool] = mapped_column(default=True, server_default="1")
    is_system_default: Mapped[bool] = mapped_column(default=False, server_default="0")
    default_provider_id: Mapped[str | None]
    default_model: Mapped[str | None]
    provider_models: Mapped[str] = mapped_column(default="{}", server_default="{}")
    pending_verification_models: Mapped[str] = mapped_column(
        default="{}", server_default="{}"
    )
    version: Mapped[int] = mapped_column(default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class UserAgentDefault(Base):
    __tablename__ = "user_agent_defaults"

    owner_id: Mapped[str] = mapped_column(primary_key=True)
    agent_profile_id: Mapped[str] = mapped_column(primary_key=True)
    provider_id: Mapped[str]
    model: Mapped[str]
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class AgentRunnerRecord(Base):
    __tablename__ = "agent_runners"

    id: Mapped[str] = mapped_column(primary_key=True)
    display_name: Mapped[str]
    npm_package: Mapped[str]
    package_version: Mapped[str]
    executable: Mapped[str]
    adapter_id: Mapped[str]
    status_override: Mapped[str | None]
    builtin: Mapped[bool] = mapped_column(default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class Conversation(Base):
    __tablename__ = "conversations"
    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    owner_id: Mapped[str]
    project_id: Mapped[str] = mapped_column(default="default", server_default="default")
    title: Mapped[str]
    agent: Mapped[str]
    agent_profile_id: Mapped[str | None]
    provider_id: Mapped[str]
    model: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    resumable: Mapped[bool] = mapped_column(default=True, server_default="1")
    pinned_at: Mapped[datetime | None]
    archived_at: Mapped[datetime | None]


class ConversationShare(Base):
    """Public read-only share link for a single conversation."""

    __tablename__ = "conversation_shares"
    __table_args__ = (
        Index(
            "ix_conversation_shares_conversation_id",
            "conversation_id",
            unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    conversation_id: Mapped[str]
    owner_id: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class Turn(Base):
    __tablename__ = "turns"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[str]
    provider_id: Mapped[str | None]
    model: Mapped[str | None]
    effort: Mapped[str | None]
    sequence: Mapped[int]
    question: Mapped[str]
    skill_name: Mapped[str | None] = mapped_column(default=None)
    source: Mapped[str | None] = mapped_column(default=None)
    attachments: Mapped[str] = mapped_column(default="[]", server_default="[]")
    status: Mapped[str]
    answer: Mapped[str]
    sql: Mapped[str]
    citations: Mapped[str]
    error: Mapped[str | None]
    started_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    finished_at: Mapped[datetime | None]


class TurnEvent(Base):
    __tablename__ = "turn_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    turn_id: Mapped[int]
    seq: Mapped[int]
    type: Mapped[str]
    data: Mapped[str]


class KnowledgeRetrievalHit(Base):
    """One retrieved hit, grouped by the search that produced it."""

    __tablename__ = "knowledge_retrieval_hits"
    __table_args__ = (
        Index(
            "ix_knowledge_retrieval_hits_turn",
            "project_id",
            "conversation_id",
            "turn_id",
        ),
        Index(
            "ix_knowledge_retrieval_hits_entry",
            "project_id",
            "generation",
            "hit_ref",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    search_id: Mapped[str]
    project_id: Mapped[str]
    generation: Mapped[str]
    conversation_id: Mapped[str]
    turn_id: Mapped[int]
    query_sha256: Mapped[str]
    rank: Mapped[int]
    hit_ref: Mapped[str]
    score: Mapped[float]
    sources: Mapped[str]
    knowledge_refs: Mapped[str] = mapped_column(default="[]", server_default="[]")
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class KnowledgeAnswerCitation(Base):
    """A knowledge revision actually cited by a completed answer."""

    __tablename__ = "knowledge_answer_citations"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "generation",
            "conversation_id",
            "turn_id",
            "ref",
            name="uq_knowledge_answer_citations_turn_ref",
        ),
        Index(
            "ix_knowledge_answer_citations_entry",
            "project_id",
            "generation",
            "entry_id",
            "rev",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[str]
    generation: Mapped[str]
    conversation_id: Mapped[str]
    turn_id: Mapped[int]
    entry_id: Mapped[str]
    rev: Mapped[str]
    ref: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class KnowledgeGeneration(Base):
    __tablename__ = "knowledge_generations"
    name: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(default="default", server_default="default")
    build_id: Mapped[int | None]
    created_at: Mapped[str | None]
    deleting: Mapped[bool] = mapped_column(default=False, server_default="0")
    d1_marked: Mapped[bool] = mapped_column(default=False, server_default="0")


class GenerationPointer(Base):
    __tablename__ = "generation_pointer"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(default="default", server_default="default")
    generation: Mapped[str]


def generation_pointer(db, project_id: str = "default"):
    return (
        db.query(GenerationPointer)
        .filter(GenerationPointer.project_id == project_id)
        .first()
    )


class Clarification(Base):
    __tablename__ = "clarifications"
    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    owner_id: Mapped[str]
    conversation_id: Mapped[str | None]
    questions: Mapped[str]
    status: Mapped[str] = mapped_column(default="pending")
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class KnowledgeGap(Base):
    __tablename__ = "knowledge_gaps"
    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    project_id: Mapped[str] = mapped_column(default="default", server_default="default")
    owner_id: Mapped[str]
    question: Mapped[str]
    missing: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    status: Mapped[str] = mapped_column(default="pending", server_default="pending")
    reviewed_at: Mapped[datetime | None]
    reviewer_id: Mapped[str | None]
    reviewer_name: Mapped[str | None]


class DiscoveryPlan(Base):
    __tablename__ = "discovery_plans"
    __table_args__ = (
        Index(
            "ix_discovery_plans_project_document",
            "project_id",
            "document_ref",
            "generation",
        ),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str]
    event_id: Mapped[str]
    generation: Mapped[str]
    document_ref: Mapped[str]


class DiscoveryPlanDecision(Base):
    __tablename__ = "discovery_plan_decisions"
    plan_id: Mapped[str] = mapped_column(
        ForeignKey("discovery_plans.id", ondelete="CASCADE"), primary_key=True
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    gate_report: Mapped[dict] = mapped_column(JSON)


class CoverageScan(Base):
    """A complete observation of one reconciliation input in a generation."""

    __tablename__ = "coverage_scans"
    project_id: Mapped[str] = mapped_column(primary_key=True)
    generation: Mapped[str] = mapped_column(primary_key=True)
    doc_ref: Mapped[str] = mapped_column(primary_key=True)
    unit_ref: Mapped[str] = mapped_column(primary_key=True)
    observed_at_ns: Mapped[int] = mapped_column(default=0, server_default="0")
    complete: Mapped[bool] = mapped_column(default=True, server_default="1")
    manifest_version: Mapped[int | None]


class CoverageStatement(Base):
    __tablename__ = "coverage_statements"
    project_id: Mapped[str] = mapped_column(primary_key=True)
    generation: Mapped[str] = mapped_column(primary_key=True)
    doc_ref: Mapped[str] = mapped_column(primary_key=True)
    unit_ref: Mapped[str] = mapped_column(primary_key=True)
    statement_key: Mapped[str] = mapped_column(primary_key=True)
    category: Mapped[str]
    disposition: Mapped[str]
    evidence: Mapped[dict] = mapped_column(JSON)


class CorrectionProposal(Base):
    __tablename__ = "correction_proposals"
    __table_args__ = (
        Index("ix_correction_proposals_project_plan", "project_id", "plan_id"),
        Index(
            "uq_correction_proposals_doc_target",
            "project_id",
            "doc_ref",
            "section_ref",
            "target_key",
            unique=True,
            sqlite_where=text(
                "doc_ref IS NOT NULL AND section_ref IS NOT NULL "
                "AND status IN ('pending','applying','reverting')"
            ),
        ),
    )
    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    project_id: Mapped[str] = mapped_column(default="default", server_default="default")
    owner_id: Mapped[str]
    conversation_id: Mapped[str | None]
    knowledge_gap_id: Mapped[str | None]
    source: Mapped[str] = mapped_column(default="manual", server_default="manual")
    target_kind: Mapped[str] = mapped_column(
        default="document", server_default="document"
    )
    # Document-source idempotency identity: (project_id, doc_ref, section_ref,
    # target_key) is unique among live proposals.  Other sources leave these NULL.
    doc_ref: Mapped[str | None]
    section_ref: Mapped[str | None]
    target_key: Mapped[str | None]
    target: Mapped[str]
    patch: Mapped[str]
    original: Mapped[str]
    diff: Mapped[str]
    reason: Mapped[str]
    status: Mapped[str] = mapped_column(default="pending")
    approval_tier: Mapped[str] = mapped_column(
        default="manual", server_default="manual"
    )
    auto_applied: Mapped[bool] = mapped_column(default=False, server_default="0")
    approval_origin: Mapped[str | None]
    batch_id: Mapped[str | None] = mapped_column(index=True)
    plan_id: Mapped[str | None]
    original_patch: Mapped[str | None]
    structured_patch: Mapped[str | None]
    expected_digest: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    gate_report: Mapped[str | None]
    source_directory: Mapped[str | None]
    source_path: Mapped[str | None]
    reviewer_name: Mapped[str | None]
    commit_sha: Mapped[str | None]
    revert_commit_sha: Mapped[str | None]
    reviewer_id: Mapped[str | None]
    reviewed_at: Mapped[datetime | None]
    reverted_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class CorrectionBatchBuild(Base):
    __tablename__ = "correction_batch_builds"
    batch_id: Mapped[str] = mapped_column(primary_key=True)
    build_id: Mapped[int] = mapped_column(
        ForeignKey("builds.id", ondelete="CASCADE"), index=True
    )
    proposal_ids: Mapped[list[str]] = mapped_column(JSON)


class MetadataOverride(Base):
    __tablename__ = "metadata_overrides"
    project_id: Mapped[str] = mapped_column(
        primary_key=True, default="default", server_default="default"
    )
    target: Mapped[str] = mapped_column(primary_key=True)
    comment: Mapped[str]


# 命名历史遗留，实际语义是「个人 AI Gov Dev Key」（配合 Gov 网关 X-Agent-Key）。
class PersonalDtbToken(Base):
    __tablename__ = "personal_dtb_tokens"
    owner_id: Mapped[str] = mapped_column(primary_key=True)
    encrypted_token: Mapped[str]


class PersonalLlmKey(Base):
    __tablename__ = "personal_llm_keys"
    owner_id: Mapped[str] = mapped_column(primary_key=True)
    encrypted_key: Mapped[str]
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class PersonalEnvVar(Base):
    __tablename__ = "personal_env_vars"
    owner_id: Mapped[str] = mapped_column(primary_key=True)
    var_name: Mapped[str] = mapped_column(primary_key=True)
    encrypted_value: Mapped[str]
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class QueryExecution(Base):
    __tablename__ = "query_executions"
    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    owner_id: Mapped[str]
    conversation_id: Mapped[str | None]
    turn_id: Mapped[int | None]
    plan_data: Mapped[str | None]
    sql: Mapped[str]
    status: Mapped[str]
    rows: Mapped[str | None]
    query_key: Mapped[str | None]
    row_count: Mapped[int | None]
    elapsed_ms: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class QueryPlanBinding(Base):
    __tablename__ = "query_plan_bindings"
    __table_args__ = (
        Index("ix_query_plan_bindings_metric_version", "metric_ref", "version"),
    )

    query_id: Mapped[str] = mapped_column(
        ForeignKey("query_executions.id", ondelete="CASCADE"), primary_key=True
    )
    metric_ref: Mapped[str] = mapped_column(primary_key=True)
    version: Mapped[str]
    binding_source: Mapped[str]
    metric_snapshot: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class QueryAudit(Base):
    __tablename__ = "query_audit"
    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    owner_id: Mapped[str]
    sql: Mapped[str]
    status: Mapped[str]
    kind: Mapped[str] = mapped_column(default="query", server_default="query")
    project_id: Mapped[str | None]
    run_id: Mapped[str | None]
    trigger_type: Mapped[str | None]
    execution_failure: Mapped[dict[str, str] | None] = mapped_column(
        JSON(none_as_null=True)
    )
    row_count: Mapped[int | None]
    elapsed_ms: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class PullRecord(Base):
    __tablename__ = "pull_records"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(default="default", server_default="default")
    instance_id: Mapped[str | None]
    plugin_id: Mapped[str | None]
    trigger_type: Mapped[str] = mapped_column(default="manual", server_default="manual")
    status: Mapped[str]
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]
    tables: Mapped[int] = mapped_column(default=0)
    tasks: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None]
    skipped_reason: Mapped[str | None]
    warnings: Mapped[str] = mapped_column(default="[]", server_default="[]")
    commit: Mapped[str | None]
    build_id: Mapped[int | None]
    source_directory: Mapped[str | None]
    operation_id: Mapped[str | None]
    impact_snapshot: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class ChangeImpactRun(Base):
    __tablename__ = "change_impact_runs"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "instance_id",
            "base_commit",
            "head_commit",
            name="uq_change_impact_run_commits",
        ),
        CheckConstraint(
            "status IN ('pending', 'diffing', 'analyzing', 'proposing', 'completed', 'failed')",
            name="ck_change_impact_run_status",
        ),
        Index("ix_change_impact_runs_status", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[str]
    instance_id: Mapped[str]
    base_commit: Mapped[str]
    head_commit: Mapped[str]
    status: Mapped[str] = mapped_column(default="pending", server_default="pending")
    pre_change_snapshot_ref: Mapped[str | None]
    pre_change_dependencies: Mapped[list[dict] | None] = mapped_column(
        JSON(none_as_null=True)
    )
    analysis_result: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    created_at: Mapped[UtcDatetime] = mapped_column(
        DateTime, default=lambda: datetime.now(UTC)
    )
    finished_at: Mapped[UtcDatetime | None] = mapped_column(DateTime)

    def transition_to(self, status: str) -> None:
        allowed = {
            "pending": {"diffing", "failed"},
            "diffing": {"analyzing", "failed"},
            "analyzing": {"proposing", "failed"},
            "proposing": {"completed", "failed"},
            "failed": {"pending"},
        }
        if status not in allowed.get(self.status, ()):
            raise ValueError(
                f"Invalid impact run transition: {self.status} -> {status}"
            )
        self.status = status
        self.finished_at = (
            datetime.now(UTC) if status in {"completed", "failed"} else None
        )


class EntityHealthStatus(Base):
    __tablename__ = "entity_health_status"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'stale', 'pending_analysis')",
            name="ck_entity_health_status",
        ),
        CheckConstraint(
            "severity IN ('breaking', 'semantic_drift')",
            name="ck_entity_health_severity",
        ),
    )

    project_id: Mapped[str] = mapped_column(primary_key=True)
    entity_ref: Mapped[str] = mapped_column(primary_key=True)
    status: Mapped[str] = mapped_column(default="active", server_default="active")
    severity: Mapped[str | None]
    stale_reason: Mapped[str | None]
    impact_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("change_impact_runs.id")
    )
    repair_proposal_id: Mapped[str | None]


class EntityHealthStaleReason(Base):
    __tablename__ = "entity_health_stale_reasons"
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "entity_ref"],
            ["entity_health_status.project_id", "entity_health_status.entity_ref"],
        ),
    )

    project_id: Mapped[str] = mapped_column(primary_key=True)
    entity_ref: Mapped[str] = mapped_column(primary_key=True)
    impact_run_id: Mapped[int] = mapped_column(
        ForeignKey("change_impact_runs.id"), primary_key=True
    )
    reason_type: Mapped[str] = mapped_column(primary_key=True)
    broken_ref: Mapped[str] = mapped_column(primary_key=True)


class ProjectPullInstance(Base):
    """Per-project configured puller instance with isolated namespace and schedule."""

    __tablename__ = "project_pull_instances"
    __table_args__ = (Index("ix_project_pull_instances_project", "project_id"),)

    project_id: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    plugin_id: Mapped[str]
    display_name: Mapped[str]
    enabled: Mapped[bool] = mapped_column(default=True, server_default="1")
    parameters: Mapped[str] = mapped_column(default="{}", server_default="{}")
    encrypted_secrets: Mapped[str] = mapped_column(default="{}", server_default="{}")
    schedule_cron: Mapped[str | None]
    timezone: Mapped[str] = mapped_column(
        default="Asia/Shanghai", server_default="Asia/Shanghai"
    )
    catalog_prefix: Mapped[str | None]
    task_namespace: Mapped[str | None]
    drop_threshold: Mapped[float] = mapped_column(default=0.5, server_default="0.5")
    last_table_count: Mapped[int | None]
    last_triggered_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class ProjectEvolutionConfig(Base):
    """Per-project trace source, schedule, and watermark configuration."""

    __tablename__ = "project_evolution_configs"

    project_id: Mapped[str] = mapped_column(primary_key=True)
    enabled: Mapped[bool] = mapped_column(default=False, server_default="0")
    trace_source_plugin: Mapped[str | None]
    trace_source_parameters: Mapped[str] = mapped_column(
        default="{}", server_default="{}"
    )
    trace_source_encrypted_secrets: Mapped[str] = mapped_column(
        default="{}", server_default="{}"
    )
    schedule_cron: Mapped[str | None]
    timezone: Mapped[str] = mapped_column(
        default="Asia/Shanghai", server_default="Asia/Shanghai"
    )
    last_trace_timestamp: Mapped[datetime | None]
    provider_id: Mapped[str | None]
    model: Mapped[str | None]
    last_triggered_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class ProjectDiscoveryConfig(Base):
    """Per-project cold-start discovery schedule."""

    __tablename__ = "project_discovery_configs"

    project_id: Mapped[str] = mapped_column(primary_key=True)
    enabled: Mapped[bool] = mapped_column(default=False, server_default="0")
    schedule_cron: Mapped[str | None]
    timezone: Mapped[str] = mapped_column(
        default="Asia/Shanghai", server_default="Asia/Shanghai"
    )
    last_triggered_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class EvolutionCheckpoint(Base):
    """Per-project trajectory checkpoint advanced only on accepted evolution runs."""

    __tablename__ = "evolution_checkpoints"

    project_id: Mapped[str] = mapped_column(primary_key=True)
    checkpoint_trajectory_id: Mapped[int | None]
    checkpoint_at: Mapped[datetime | None]
    last_run_id: Mapped[str | None]
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class EvolutionRun(Base):
    """Persisted state machine record for one autonomous or manual evolution run."""

    __tablename__ = "evolution_runs"
    __table_args__ = (
        Index(
            "ix_evolution_runs_project_created",
            "project_id",
            "created_at",
        ),
    )

    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    project_id: Mapped[str] = mapped_column(default="default", server_default="default")
    trigger_type: Mapped[str] = mapped_column(default="manual", server_default="manual")
    status: Mapped[str] = mapped_column(default="running", server_default="running")
    checkpoint_before_trajectory_id: Mapped[int | None]
    checkpoint_after_trajectory_id: Mapped[int | None]
    frozen_max_trajectory_id: Mapped[int | None]
    diagnosis_trajectory_ids: Mapped[str] = mapped_column(
        default="[]", server_default="[]"
    )
    reserve_trajectory_ids: Mapped[str] = mapped_column(
        default="[]", server_default="[]"
    )
    signal_summary: Mapped[str] = mapped_column(default="{}", server_default="{}")
    max_rounds: Mapped[int] = mapped_column(default=3, server_default="3")
    max_eval_cases: Mapped[int] = mapped_column(default=20, server_default="20")
    rounds_completed: Mapped[int] = mapped_column(default=0, server_default="0")
    stop_reason: Mapped[str | None]
    error: Mapped[str | None]
    proposal_id: Mapped[str | None]
    created_by: Mapped[str | None]
    started_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    finished_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class EvolutionRound(Base):
    """Single-hypothesis round record within an evolution run."""

    __tablename__ = "evolution_rounds"
    __table_args__ = (
        Index(
            "ix_evolution_rounds_run_round",
            "run_id",
            "round_number",
        ),
        Index(
            "ix_evolution_rounds_project",
            "project_id",
        ),
    )

    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    run_id: Mapped[str]
    project_id: Mapped[str] = mapped_column(default="default", server_default="default")
    round_number: Mapped[int]
    signal_kind: Mapped[str]
    hypothesis: Mapped[str]
    evidence_trajectory_ids: Mapped[str] = mapped_column(
        default="[]", server_default="[]"
    )
    target: Mapped[str] = mapped_column(default="", server_default="")
    target_kind: Mapped[str] = mapped_column(
        default="override", server_default="override"
    )
    candidate_change: Mapped[str] = mapped_column(default="{}", server_default="{}")
    l1_gate_report: Mapped[str | None]
    l2_gate_report: Mapped[str | None]
    decision: Mapped[str] = mapped_column(default="running", server_default="running")
    reject_reason: Mapped[str | None]
    proposal_id: Mapped[str | None]
    started_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    finished_at: Mapped[datetime | None]


DOCUMENT_MIGRATION_SOURCE = "document_migration"


class DocumentMigrationRun(Base):
    __tablename__ = "document_migration_runs"
    __table_args__ = (
        Index(
            "ix_document_migration_runs_project_created",
            "project_id",
            text("created_at_ns DESC"),
        ),
    )
    task_id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str]
    generation: Mapped[str | None]
    status: Mapped[str]
    created_at_ns: Mapped[int] = mapped_column(BigInteger)
    updated_at_ns: Mapped[int] = mapped_column(BigInteger)
    roots_json: Mapped[str]
    closure_json: Mapped[str]
    total: Mapped[int]
    processed: Mapped[int] = mapped_column(default=0, server_default="0")
    failed_json: Mapped[str] = mapped_column(default="[]", server_default="[]")
    config_snapshot_json: Mapped[str]


class DiscoveryRun(Base):
    """Offline cold-start knowledge discovery run state and aggregate metrics (#304)."""

    __tablename__ = "discovery_runs"
    __table_args__ = (
        Index(
            "ix_discovery_runs_project_created",
            "project_id",
            "created_at",
        ),
    )

    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    project_id: Mapped[str] = mapped_column(default="default", server_default="default")
    status: Mapped[str] = mapped_column(default="running", server_default="running")
    mine_query_history: Mapped[bool] = mapped_column(default=True, server_default="1")
    probe_relationships: Mapped[bool] = mapped_column(default=True, server_default="1")
    seed_eval_drafts: Mapped[bool] = mapped_column(default=False, server_default="0")
    config_snapshot: Mapped[str] = mapped_column(default="{}", server_default="{}")
    queries_fetched: Mapped[int] = mapped_column(default=0, server_default="0")
    templates_clustered: Mapped[int] = mapped_column(default=0, server_default="0")
    candidates_recalled: Mapped[int] = mapped_column(default=0, server_default="0")
    candidates_probed: Mapped[int] = mapped_column(default=0, server_default="0")
    candidates_passed: Mapped[int] = mapped_column(default=0, server_default="0")
    candidates_skipped: Mapped[int] = mapped_column(default=0, server_default="0")
    candidates_failed: Mapped[int] = mapped_column(default=0, server_default="0")
    proposals_created: Mapped[int] = mapped_column(default=0, server_default="0")
    eval_drafts_created: Mapped[int] = mapped_column(default=0, server_default="0")
    error: Mapped[str | None]
    created_by: Mapped[str | None]
    trigger_type: Mapped[str] = mapped_column(default="manual", server_default="manual")
    started_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    finished_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class DiscoveryCandidate(Base):
    """Aggregated candidate outcome record produced by a discovery run (#304)."""

    __tablename__ = "discovery_candidates"
    __table_args__ = (
        Index(
            "ix_discovery_candidates_run_created",
            "run_id",
            "created_at",
        ),
        Index(
            "ix_discovery_candidates_project",
            "project_id",
        ),
    )

    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    run_id: Mapped[str]
    project_id: Mapped[str] = mapped_column(default="default", server_default="default")
    candidate_kind: Mapped[str]
    target: Mapped[str] = mapped_column(default="", server_default="")
    evidence_json: Mapped[str] = mapped_column(default="{}", server_default="{}")
    decision: Mapped[str]
    reason: Mapped[str | None]
    proposal_id: Mapped[str | None]
    eval_question_id: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class DocumentExtractionJob(Base):
    __tablename__ = "document_extraction_jobs"
    __table_args__ = (
        UniqueConstraint("project_id", "event_key", "doc_path"),
        CheckConstraint(
            "status IN ('pending','queued','running','succeeded','failed','skipped')"
        ),
        CheckConstraint("change_type IN ('A','M','R','D')"),
        Index("ix_document_extraction_jobs_status_project", "status", "project_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[str]
    source_commit: Mapped[str | None]
    build_id: Mapped[int | None]
    event_key: Mapped[str]
    doc_path: Mapped[str]
    change_type: Mapped[str] = mapped_column(default="A", server_default="A")
    old_doc_path: Mapped[str | None]
    document_sha256: Mapped[str]
    status: Mapped[str]
    requester_id: Mapped[str]
    build_requested: Mapped[bool] = mapped_column(default=False, server_default="0")
    batch_id: Mapped[str | None]
    generation: Mapped[str | None]
    cursor: Mapped[str | None]
    model_batches: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]
    message: Mapped[str | None]


class DocumentExtractionWatermark(Base):
    __tablename__ = "document_extraction_watermarks"

    project_id: Mapped[str] = mapped_column(primary_key=True)
    doc_path: Mapped[str] = mapped_column(primary_key=True)
    chunk_ref: Mapped[str] = mapped_column(primary_key=True)
    section: Mapped[str]
    chunk_sha256: Mapped[str]
    content_version: Mapped[str]
    disposition: Mapped[list[dict]] = mapped_column(JSON)


class ConflictRecord(Base):
    """One side-by-side source claim for a semantic target key."""

    __tablename__ = "conflict_records"
    __table_args__ = (
        CheckConstraint("status IN ('open','adjudicated','superseded')"),
        UniqueConstraint("project_id", "fingerprint"),
        Index("ix_conflict_records_project_status", "project_id", "status"),
        Index("ix_conflict_records_project_target", "project_id", "target_key"),
    )

    id: Mapped[str] = mapped_column(primary_key=True, default=lambda: uuid.uuid4().hex)
    project_id: Mapped[str]
    fingerprint: Mapped[str]
    target_key: Mapped[str]
    category: Mapped[str | None]
    doc_ref: Mapped[str]
    section_ref: Mapped[str | None]
    content_version: Mapped[str | None]
    statement: Mapped[str]
    source_quote: Mapped[str]
    status: Mapped[str] = mapped_column(default="open", server_default="open")
    adjudicated_by: Mapped[str | None]
    adjudication_note: Mapped[str | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))


class MigrationManifest(Base):
    __tablename__ = "migration_manifests"
    __table_args__ = (
        Index(
            "uq_migration_active_generation",
            "project_id",
            "generation",
            unique=True,
            sqlite_where=text(
                "source_type IS NULL AND state NOT IN ('superseded', 'abandoned')"
            ),
        ),
    )

    snapshot_id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str]
    generation: Mapped[str]
    source_type: Mapped[str | None]
    snapshot_hash: Mapped[str]
    parent_snapshot: Mapped[str | None]
    snapshot_at_ns: Mapped[int]
    categories: Mapped[list] = mapped_column(JSON)
    exclusions: Mapped[list] = mapped_column(JSON)
    observation_watermarks: Mapped[dict[str, int] | None] = mapped_column(JSON)
    run_id: Mapped[str]
    created_by: Mapped[str]
    state: Mapped[str]
    admitted_at: Mapped[datetime | None]
    superseded_at: Mapped[datetime | None]


class MigrationUnit(Base):
    __tablename__ = "migration_units"
    __table_args__ = (
        Index(
            "uq_migration_no_unit",
            "project_id",
            "snapshot_id",
            "category",
            "doc_ref",
            unique=True,
            sqlite_where=text("kind = 'no_unit' AND unit_ref IS NULL"),
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[str]
    snapshot_id: Mapped[str] = mapped_column(
        ForeignKey("migration_manifests.snapshot_id", ondelete="CASCADE")
    )
    category: Mapped[str]
    doc_ref: Mapped[str]
    unit_ref: Mapped[str | None]
    kind: Mapped[str]
    fingerprint: Mapped[str]
    scan_state: Mapped[str]
    observed_at_ns: Mapped[int | None]
    observations: Mapped[list[dict] | None] = mapped_column(JSON)


class MigrationObligation(Base):
    __tablename__ = "migration_obligations"
    project_id: Mapped[str] = mapped_column(primary_key=True)
    snapshot_id: Mapped[str] = mapped_column(primary_key=True)
    doc_ref: Mapped[str] = mapped_column(primary_key=True)
    obligation_key: Mapped[str] = mapped_column(primary_key=True)
    origin_snapshot: Mapped[str]
    category: Mapped[str | None]
    status: Mapped[str]
    resolved_by: Mapped[str | None]


class MigrationAdjudication(Base):
    __tablename__ = "migration_adjudications"
    __table_args__ = (
        CheckConstraint(
            "kind NOT IN ('revoked', 'merged', 'non_semantic') OR obligation_key IS NOT NULL",
            name="ck_migration_terminal_obligation_key",
        ),
        Index(
            "uq_migration_active_adjudication",
            "project_id",
            "doc_ref",
            "obligation_key",
            unique=True,
            sqlite_where=text(
                "active = 1 AND scope = 'project' AND kind IN ('revoked', 'merged', 'non_semantic')"
            ),
        ),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    project_id: Mapped[str]
    snapshot_id: Mapped[str | None]
    category: Mapped[str]
    kind: Mapped[str]
    doc_ref: Mapped[str]
    obligation_key: Mapped[str | None]
    unit_ref: Mapped[str | None]
    reviewer_id: Mapped[str]
    reason: Mapped[str]
    created_at: Mapped[datetime]
    scope: Mapped[str]
    active: Mapped[bool]


class MigrationGenerationState(Base):
    __tablename__ = "migration_generation_state"
    project_id: Mapped[str] = mapped_column(primary_key=True)
    generation: Mapped[str] = mapped_column(primary_key=True)
    abandoned_at: Mapped[datetime | None]
    abandoned_by: Mapped[str | None]
    abandon_reason: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(default=lambda: datetime.now(UTC))
