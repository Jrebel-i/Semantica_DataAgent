import argparse
import asyncio
import os
import secrets
import sqlite3
import sys
import tempfile
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from cryptography.fernet import Fernet
from sqlalchemy import create_engine

from .auth import hash_password
from .db import User, digest, sessions


class MigrationError(RuntimeError):
    """A database migration could not be completed safely."""


@dataclass(frozen=True)
class MigrationResult:
    path: Path
    before: str | None
    after: str
    backup: Path | None


def _migration_config() -> Config:
    config = Config()
    config.set_main_option(
        "script_location", os.path.join(os.path.dirname(__file__), "migrations")
    )
    config.set_main_option(
        "sqlalchemy.url",
        "sqlite:///" + os.environ["DATAAGENT_DB_PATH"].replace("%", "%%"),
    )
    return config


def _schema_version(config: Config) -> str | None:
    engine = create_engine(config.get_main_option("sqlalchemy.url"))
    try:
        with engine.connect() as connection:
            return MigrationContext.configure(connection).get_current_revision()
    finally:
        engine.dispose()


def _migration_failure(
    path: Path, current: str | None, target: str | None, reason: Exception
) -> MigrationError:
    return MigrationError(
        f"database migration failed for {path}: "
        f"current version: {current or 'unknown'}, "
        f"target version: {target or 'unknown'}, reason: {reason}"
    )


def _backup_database(path: Path) -> Path:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    destination = path.with_name(f"{path.name}.bak-{timestamp}")
    temporary = path.with_name(f".{destination.name}.tmp")
    try:
        with sqlite3.connect(path) as source, sqlite3.connect(temporary) as target:
            source.backup(target)
        os.replace(temporary, destination)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    backups = sorted(path.parent.glob(f"{path.name}.bak-*"))
    for old in backups[:-3]:
        old.unlink()
    return destination


def _check_offline_legacy_migration_gate(path: Path) -> None:
    from .legacy_migration import (
        UNSUPPORTED_CREDENTIAL_SCHEMA,
        database_has_unsupported_credential_schema,
    )

    if database_has_unsupported_credential_schema(path):
        raise MigrationError(f"database {path}: {UNSUPPORTED_CREDENTIAL_SCHEMA}")


def _check_legacy_migration_verified_for_serve(path: Path) -> None:
    from .legacy_migration import database_missing_offline_verification

    if database_missing_offline_verification(path):
        raise MigrationError(
            f"database {path} was upgraded from legacy pre-0055 tokens without "
            "completing verified offline triage; run "
            "`semantica-dataagent migrate-triage` and "
            "`semantica-dataagent migrate-offline` before starting the server"
        )


def migrate_database() -> MigrationResult:
    path = Path(os.environ["DATAAGENT_DB_PATH"])
    config = _migration_config()
    target = ScriptDirectory.from_config(config).get_current_head()
    try:
        before = _schema_version(config)
    except Exception as exc:
        raise _migration_failure(path, None, target, exc) from exc

    print(f"database: {path}", flush=True)
    print(f"version before: {before or '<empty>'}", flush=True)
    if before == target:
        print(f"version after: {target}", flush=True)
        return MigrationResult(path, before, target, None)

    _check_offline_legacy_migration_gate(path)

    try:
        backup = _backup_database(path)
    except Exception as exc:
        raise _migration_failure(path, before, target, exc) from exc
    print(f"backup: {backup}", flush=True)

    try:
        command.upgrade(config, "head")
        after = _schema_version(config)
    except Exception as exc:
        try:
            failed_at = _schema_version(config)
        except Exception:  # noqa: BLE001 - preserve the migration error
            failed_at = before
        raise _migration_failure(path, failed_at, target, exc) from exc
    print(f"version after: {after or '<empty>'}", flush=True)
    return MigrationResult(path, before, after or "", backup)


def _validate_admin_password(password: str) -> str:
    if len(password) < 8 or not password.strip():
        raise ValueError("Admin password must be at least 8 characters")
    return hash_password(password)


def set_admin_password(password: str, username: str = "admin") -> None:
    clean_username = username.strip() or "admin"
    password_hash = _validate_admin_password(password)
    with sessions().begin() as db:
        user = db.query(User).filter(User.username == clean_username).first()
        if user is None and clean_username == "admin":
            user = (
                db.query(User)
                .filter(User.role == "admin", User.status == "active")
                .order_by(User.created_at.asc())
                .first()
            )
        if user is None or user.status != "active" or user.role != "admin":
            raise RuntimeError(
                "Admin user not found; run `semantica-dataagent init` first"
            )
        if user.username is None:
            user.username = clean_username
        user.password_hash = password_hash


def initialize() -> str:
    Fernet(os.environ["DATAAGENT_ENCRYPTION_KEY"].encode())
    path = Path(os.environ["DATAAGENT_DB_PATH"])
    _check_offline_legacy_migration_gate(path)
    config = _migration_config()
    command.upgrade(config, "head")
    env_password = os.environ.get("DATAAGENT_ADMIN_PASSWORD")
    password_hash = _validate_admin_password(env_password) if env_password else None
    with sessions().begin() as db:
        if db.query(User).first():
            raise RuntimeError("Database already has a token")
        token = secrets.token_urlsafe(32)
        now = datetime.now(UTC)
        user = User(
            credential_digest=digest(token),
            name="initial admin",
            username="admin",
            password_hash=password_hash,
            role="admin",
            status="active",
            credential_version=1,
            issued_at=now,
            last_used_at=None,
            created_at=now,
        )
        db.add(user)
    return token


def _serve() -> None:
    import uvicorn

    host, port = os.environ.get("DATAAGENT_LISTEN", "127.0.0.1:8000").rsplit(":", 1)
    uvicorn.run("semantica_dataagent.app:app", host=host, port=int(port))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="semantica-dataagent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="create the database and initial admin token")
    set_admin_pw = commands.add_parser(
        "set-admin-password", help="set or reset the admin login password"
    )
    set_admin_pw.add_argument(
        "--password",
        help="new admin password (or set DATAAGENT_ADMIN_PASSWORD)",
    )
    set_admin_pw.add_argument(
        "--username",
        default="admin",
        help="admin username (default: admin)",
    )
    commands.add_parser(
        "migrate", help="upgrade the database schema and print before/after versions"
    )
    commands.add_parser("serve", help="serve the REST and MCP application")
    evaluate = commands.add_parser(
        "eval", help="evaluate a YAML question set in retrieval or agent mode"
    )
    evaluate.add_argument("--questions", required=True, type=Path)
    evaluate.add_argument(
        "--report",
        required=True,
        type=Path,
        help="report prefix; writes <prefix>.md and <prefix>.json",
    )
    evaluate.add_argument(
        "--agent",
        choices=("pi",),
        help="run the online agent instead of the retrieval-only evaluation",
    )
    evaluate.add_argument("--model", help="provider model id; required with --agent")
    evaluate.add_argument(
        "--top-k", type=int, default=5, help="number of retrieval hits to score"
    )
    evaluate.add_argument(
        "--project",
        help="project id for retrieval, SQL validation and agent MCP requests; "
        "omitted keeps the existing default-project behaviour",
    )
    evaluate.add_argument("--generation", help="read a built knowledge generation")
    campaign = evaluate.add_mutually_exclusive_group()
    campaign.add_argument("--freeze-proposal", action="append", metavar="ID")
    campaign.add_argument("--baseline", type=Path, help="frozen baseline directory")
    evaluate.add_argument(
        "--build-id", type=int, help="target successful build for --baseline"
    )
    evaluate.add_argument(
        "--provider-id",
        help="provider id from the application database (agent mode)",
    )
    evaluate.add_argument(
        "--provider-url",
        help="provider base URL (agent mode; default env DATAAGENT_EVAL_PROVIDER_URL "
        "or TEST_PI_BASE_URL)",
    )
    evaluate.add_argument(
        "--provider-type",
        help="provider API type (agent mode; default anthropic-messages)",
    )
    evaluate.add_argument("--mcp-url", help="MCP streamable HTTP URL")
    evaluate.add_argument(
        "--workspace",
        type=Path,
        help="agent workspace directory (agent mode); a temporary directory is used "
        "when omitted",
    )
    evaluate.add_argument(
        "--agent-timeout",
        type=float,
        default=600.0,
        help="per-question agent timeout in seconds",
    )
    execution = commands.add_parser("eval-exec", help="evaluate query execution")
    execution.add_argument("--questions", required=True, type=Path)
    execution.add_argument("--report", required=True, type=Path)
    execution.add_argument("--base-url", required=True)
    execution.add_argument(
        "--token",
        required=True,
        help="environment variable containing the application token",
    )
    execution.add_argument("--agent", required=True, choices=("pi", "claude", "codex"))
    execution.add_argument("--provider-id", required=True)
    execution.add_argument("--model", required=True)
    from .project_context import RETRIEVAL_MODES

    execution.add_argument(
        "--retrieval-mode",
        choices=(*RETRIEVAL_MODES, "paired"),
        help="sample a retrieval mode or run all three modes in a paired evaluation",
    )
    execution.add_argument(
        "--generation",
        help="candidate generation for paired double-read; the published generation "
        "enables a same-generation rerun self-check",
    )
    execution.add_argument(
        "--docs-questions",
        type=Path,
        action="append",
        default=[],
        help="include an approved passage annotation YAML in mode sampling",
    )
    execution.add_argument("--only")
    execution.add_argument("--project")
    execution.add_argument("--max-queries", type=int, default=40)
    execution.add_argument(
        "--skip-reference",
        action="store_true",
        help="skip executing reference SQL; required with --collect-unconfirmed",
    )
    execution.add_argument(
        "--collect-unconfirmed",
        "--collect-only",
        dest="collect_unconfirmed",
        action="store_true",
        help="collect trajectories for answer_confirmed=false questions; requires "
        "--skip-reference and never counts toward accuracy, consistency, or the "
        "comparable-question denominator",
    )
    execution.add_argument(
        "--web-url",
        help="external browser origin used for conversation links, for example "
        "https://dataagent.example.com; path prefixes are rejected because the UI "
        "serves /chat/<id> at the site root; no link is emitted when omitted",
    )
    execution.add_argument(
        "--split",
        choices=("dev", "holdout", "all"),
        help="SQL question split (default: holdout for mode sampling, otherwise dev)",
    )
    execution.add_argument(
        "--repeat",
        type=int,
        help="independent conversations per question (default: 3 for mode sampling, otherwise 1)",
    )
    execution.add_argument(
        "--expected-categories",
        help="comma-separated categories expected in the question set; "
        "categories with zero questions are reported as coverage gaps",
    )
    split = commands.add_parser(
        "eval-split", help="write a reproducible stratified dev/holdout split"
    )
    split.add_argument("--questions", required=True, type=Path)
    split.add_argument("--seed", type=int, default=235)
    split.add_argument("--dev-size", type=int)
    split.add_argument("--holdout-size", type=int)
    split.add_argument("--holdout-ratio", type=float, default=0.3)
    report = commands.add_parser(
        "eval-report",
        help="merge verified failure categories or evidence-backed collect-only "
        "observations into an eval-exec report",
    )
    report.add_argument("--report", required=True, type=Path)
    report.add_argument(
        "--categories",
        required=True,
        type=Path,
        help="YAML mapping/object list; collect-only entries accept an optional "
        "evidence string and are reported as unverified human observations",
    )
    report.add_argument(
        "--web-url",
        help="external browser origin used to add or refresh conversation links; "
        "path prefixes are rejected because the UI serves /chat/<id> at the site root",
    )
    eval_docs_cmd = commands.add_parser(
        "eval-docs",
        help="evaluate docs passage retrieval baseline against annotated passage anchors",
    )
    eval_docs_cmd.add_argument("--questions", required=True, type=Path)
    eval_docs_cmd.add_argument(
        "--report",
        required=True,
        type=Path,
        help="report prefix; writes <prefix>.md and <prefix>.json",
    )
    eval_docs_cmd.add_argument(
        "--project",
        help="project id override (default: project declared in annotation YAML)",
    )
    eval_docs_cmd.add_argument(
        "--generation",
        help="knowledge generation override (default: generation declared in annotation YAML)",
    )
    eval_docs_cmd.add_argument(
        "--top-k",
        type=int,
        default=5,
        help="default top_k for questions without per-question top_k (default: 5)",
    )
    eval_docs_cmd.add_argument(
        "--candidates",
        type=Path,
        help="replay against a frozen candidates JSON/YAML snapshot instead of live retrieval",
    )
    eval_docs_cmd.add_argument(
        "--save-candidates",
        type=Path,
        help="save evaluated candidates as a frozen JSON snapshot for paired #485 replay",
    )
    eval_docs_cmd.add_argument(
        "--strict-content-hash",
        action="store_true",
        help="require retrieved passage content_hash to match the annotation anchor to count as a hit",
    )
    eval_docs_cmp = commands.add_parser(
        "eval-docs-compare",
        help="run paired baseline-vs-rerank comparison on frozen docs candidates",
    )
    eval_docs_cmp.add_argument("--questions", required=True, type=Path)
    eval_docs_cmp.add_argument(
        "--candidates",
        required=True,
        type=Path,
        help="frozen candidates JSON/YAML snapshot to evaluate baseline and rerank on",
    )
    eval_docs_cmp.add_argument(
        "--report",
        required=True,
        type=Path,
        help="report prefix; writes <prefix>.md and <prefix>.json",
    )
    eval_docs_cmp.add_argument("--project", help="project id override")
    eval_docs_cmp.add_argument("--generation", help="knowledge generation override")
    eval_docs_cmp.add_argument("--top-k", type=int, default=5)
    eval_docs_cmp.add_argument(
        "--key-questions", help="comma-separated key question ids"
    )
    eval_docs_cmp.add_argument(
        "--rerank-url", required=True, help="rerank service base URL"
    )
    eval_docs_cmp.add_argument(
        "--rerank-model", required=True, help="rerank model identifier"
    )
    eval_docs_cmp.add_argument("--timeout", type=float, default=10.0)
    eval_docs_cmp.add_argument("--concurrency", type=int, default=2)
    eval_docs_cmp.add_argument("--max-candidates", type=int, default=30)
    eval_docs_cmp.add_argument("--query-max-tokens", type=int, default=256)
    eval_docs_cmp.add_argument("--passage-max-tokens", type=int, default=512)
    eval_docs_cmp.add_argument("--batch-max-tokens", type=int, default=8192)
    eval_docs_cmp.add_argument("--strict-content-hash", action="store_true")
    eval_docs_cmp.add_argument("--non-target-questions", type=Path)
    eval_docs_cmp.add_argument("--non-target-candidates", type=Path)
    eval_docs_cmp.add_argument(
        "--exact-table-status",
        choices=("pass", "fail", "not_run"),
        default="not_run",
        help="exact table lookup regression status",
    )
    eval_docs_cmp.add_argument(
        "--exact-table-note", help="exact table regression summary note"
    )
    eval_docs_cmp.add_argument("--min-hit5-delta", type=float, default=0.0)
    eval_docs_cmp.add_argument("--max-p95-ms", type=float)
    eval_docs_cmp.add_argument(
        "--p95-metric",
        choices=("model_http", "end_to_end"),
        default="model_http",
        help="latency metric enforced by --max-p95-ms (default: model_http)",
    )
    eval_docs_cmp.add_argument("--max-fallback-rate", type=float)
    eval_docs_cmp.add_argument(
        "--require-key-questions-pass",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    export_ossie_cmd = commands.add_parser(
        "export-ossie",
        help="export the current knowledge generation as an Apache Ossie model",
    )
    export_ossie_cmd.add_argument(
        "--project",
        default="default",
        help="project id to export (default: default)",
    )
    export_ossie_cmd.add_argument(
        "--database",
        help="optional database name filter",
    )
    export_ossie_cmd.add_argument(
        "--format",
        choices=("yaml", "json"),
        default="yaml",
        help="output serialization format (default: yaml)",
    )
    export_ossie_cmd.add_argument(
        "-o",
        "--output",
        type=Path,
        help="write output atomically to a file instead of stdout",
    )
    convert_cmd = commands.add_parser(
        "convert-dtb-ossie",
        help="convert a DTB snapshot directory into an Apache Ossie model and hybrid dimensions",
    )
    convert_cmd.add_argument(
        "--source-dir",
        required=True,
        type=Path,
        help="input directory holding dtb snapshot and optional dimensions",
    )
    convert_cmd.add_argument(
        "--output-dir",
        required=True,
        type=Path,
        help="target project source directory to write ossie/ and optional dimension_values.json",
    )
    convert_cmd.add_argument(
        "--snapshot-path",
        default="dtb",
        help="snapshot directory relative to --source-dir (default: dtb)",
    )
    convert_cmd.add_argument(
        "--snapshot",
        help="exact snapshot subdirectory name (default: latest)",
    )
    convert_cmd.add_argument(
        "--dimensions-path",
        default="dimensions",
        help="dimensions directory relative to --source-dir (default: dimensions)",
    )
    convert_cmd.add_argument(
        "--dimension-row-limit",
        type=int,
        default=50000,
        help="maximum rows read per dimension table (default: 50000)",
    )
    convert_cmd.add_argument(
        "--ossie-path",
        default="ossie",
        help="target ossie subdirectory under --output-dir (default: ossie)",
    )
    convert_cmd.add_argument(
        "--model-name",
        default="dtb_semantic_model",
        help="semantic model name and filename stem (default: dtb_semantic_model)",
    )
    convert_cmd.add_argument(
        "--format",
        choices=("yaml", "json"),
        default="yaml",
        help="output serialization format (default: yaml)",
    )
    convert_cmd.add_argument(
        "--low-cardinality-limit",
        type=int,
        default=20,
        help="threshold below/equal which dimension values inline into Ossie ai_context (default: 20)",
    )
    convert_cmd.add_argument(
        "--sample-limit",
        type=int,
        default=5,
        help="maximum sample values appended to high-cardinality field ai_context (default: 5)",
    )
    convert_cmd.add_argument(
        "--database",
        help="optional database name filter",
    )
    convert_cmd.add_argument(
        "--catalog-prefix",
        help="optional catalog prefix for dataset sources",
    )
    convert_cmd.add_argument(
        "--task-namespace",
        help="optional namespace prefix for emitted canonical task names",
    )
    triage_cmd = commands.add_parser(
        "migrate-triage",
        help="read-only scan of legacy tokens to generate an eval-token triage manifest",
    )
    triage_cmd.add_argument(
        "--db",
        type=Path,
        help="SQLite database path (defaults to DATAAGENT_DB_PATH)",
    )
    triage_cmd.add_argument(
        "-o",
        "--output",
        type=Path,
        help="write triage JSON manifest atomically to a file instead of stdout",
    )
    offline_cmd = commands.add_parser(
        "migrate-offline",
        help="run write-drained backup, Alembic upgrade, eval triage, and read-only verification",
    )
    offline_cmd.add_argument(
        "--db",
        type=Path,
        help="source SQLite database path (defaults to DATAAGENT_DB_PATH)",
    )
    offline_cmd.add_argument(
        "--triage-manifest",
        type=Path,
        help="administrator-confirmed JSON triage manifest",
    )
    offline_cmd.add_argument(
        "--backup",
        type=Path,
        help="explicit consistent SQLite backup output path",
    )
    offline_cmd.add_argument(
        "--isolated-copy",
        type=Path,
        help="rehearse upgrade and verification on an isolated copy without modifying --db",
    )
    offline_cmd.add_argument(
        "--rollback-on-failure",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="automatically restore from backup if upgrade or verification fails (default: true)",
    )
    offline_cmd.add_argument(
        "--source-dir",
        action="append",
        type=Path,
        default=[],
        help="optional Git source directory to verify upload author attribution (repeatable)",
    )
    verify_cmd = commands.add_parser(
        "migrate-verify",
        help="run read-only post-migration verification of users, permissions, and attribution",
    )
    verify_cmd.add_argument(
        "--db",
        type=Path,
        help="SQLite database path to verify read-only (defaults to DATAAGENT_DB_PATH)",
    )
    verify_cmd.add_argument(
        "--triage-manifest",
        type=Path,
        help="optional JSON triage manifest to check eval/unconfirmed decisions against",
    )
    verify_cmd.add_argument(
        "--source-dir",
        action="append",
        type=Path,
        default=[],
        help="optional Git source directory to verify upload author attribution (repeatable)",
    )
    rollback_cmd = commands.add_parser(
        "migrate-rollback",
        help="atomically restore a database from a consistent pre-migration SQLite backup",
    )
    rollback_cmd.add_argument(
        "--backup",
        required=True,
        type=Path,
        help="path to the consistent pre-migration SQLite backup",
    )
    rollback_cmd.add_argument(
        "--db",
        type=Path,
        help="target SQLite database path to restore (defaults to DATAAGENT_DB_PATH)",
    )
    return parser


def _provider(args, model: str):
    from .eval import default_mcp_url, provider_from_environment
    from .provider_api import provider_config

    if args.provider_id:
        from .db import Provider, sessions

        with sessions()() as db:
            row = db.get(Provider, args.provider_id)
            if row is None:
                raise SystemExit(f"provider not found: {args.provider_id}")
            provider = provider_config(row)
    else:
        provider = provider_from_environment(model)
    if args.provider_url:
        provider.base_url = args.provider_url.rstrip("/")
    if args.provider_type:
        provider.type = args.provider_type
    return provider, default_mcp_url()


def _run_eval(args: argparse.Namespace) -> int:
    from . import project_context
    from .eval import load_questions, write_reports
    from .eval_freeze import FreezeError, run_frozen_evaluation

    if not 1 <= args.top_k <= 100:
        raise SystemExit("--top-k must be between 1 and 100")
    if args.agent and not args.model:
        raise SystemExit("--model is required with --agent")
    try:
        if getattr(args, "freeze_proposal", None) or getattr(args, "baseline", None):
            return run_frozen_evaluation(args, _evaluate_questions, _provider)
        if getattr(args, "build_id", None) is not None:
            raise FreezeError("--build-id requires --baseline")
        generation = getattr(args, "generation", None)
        project = args.project or project_context.DEFAULT_PROJECT_ID
        if generation and not project_context.generation_is_built(project, generation):
            raise FreezeError("generation is unavailable for this project")
        questions = load_questions(args.questions)
        report = _evaluate_questions(args, questions, generation)
        markdown, payload = write_reports(report, args.report)
    except FreezeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    metrics = report["metrics"]
    print(
        "eval "
        f"mode={report['mode']} questions={metrics['questions']} "
        f"table_recall@5={metrics['table_recall_at_5']:.3f} "
        f"validate_sql_pass_rate={metrics['validate_sql_pass_rate']:.3f}"
    )
    print(f"report markdown: {markdown}")
    print(f"report json: {payload}")
    return 0


def _evaluate_questions(args, questions, generation=None, *, provider_and_url=None):
    from .project_context import DEFAULT_PROJECT_ID, bind_generation, current_project

    project = getattr(args, "project", None) or DEFAULT_PROJECT_ID
    if (
        args.agent
        and not generation
        and any(getattr(question, "split", None) == "holdout" for question in questions)
    ):
        generation = current_project(project).generation
    binding = bind_generation(project, generation) if generation else nullcontext()
    with binding:
        return _score_questions(args, questions, generation, provider_and_url)


def _score_questions(args, questions, generation, provider_and_url):
    from .eval import (
        _mcp_url_with_project,
        cleanup_workspace,
        collect_agent_answers,
        generation_eval_token,
        issue_eval_credential,
        remote_eval_credential,
        revoke_eval_credential,
        run_evaluation,
    )

    project = getattr(args, "project", None)
    from .project_context import DEFAULT_PROJECT_ID, project_type
    from .sql_validation import validate_sql
    from .table_api import search_knowledge

    if not args.agent:
        report = run_evaluation(
            questions,
            retrieve=lambda text: search_knowledge(
                text, "tables", args.top_k, None, project_id=project
            ),
            validate=lambda sql, dialect: validate_sql(sql, dialect, project),
            top_k=args.top_k,
            mode="retrieval",
            source=args.questions,
            include_holdout_details=bool(
                getattr(args, "freeze_proposal", None)
                or getattr(args, "baseline", None)
            ),
        )
    else:
        provider, mcp_url = provider_and_url or _provider(args, args.model)
        if args.mcp_url:
            mcp_url = args.mcp_url
        mcp_url = _mcp_url_with_project(mcp_url, project)
        target_project = project or DEFAULT_PROJECT_ID
        marker = (
            generation_eval_token(mcp_url, target_project, generation)
            if generation
            else nullcontext()
        )
        token = os.environ.get("DATAAGENT_EVAL_MCP_TOKEN")
        credential_id: str | None = None
        remote_cred = nullcontext()
        if not token:
            if os.environ.get("DATAAGENT_DB_PATH"):
                try:
                    token, credential_id = issue_eval_credential(
                        project, generation=generation
                    )
                except ValueError as exc:
                    raise SystemExit(str(exc)) from None
            elif os.environ.get("DATAAGENT_EVAL_ADMIN_TOKEN"):
                remote_cred = remote_eval_credential(
                    mcp_url, target_project, generation=generation
                )
            else:
                raise SystemExit(
                    "DATAAGENT_DB_PATH or DATAAGENT_EVAL_ADMIN_TOKEN is required "
                    "to create a scoped evaluation MCP credential"
                )
        created_workspace = args.workspace is None or any(
            getattr(question, "split", None) == "holdout" for question in questions
        )
        workspace = None
        try:
            workspace = (
                Path(
                    tempfile.mkdtemp(
                        prefix="dataagent-eval-", dir=os.environ.get("TMPDIR")
                    )
                )
                if created_workspace
                else args.workspace
            )
            with marker as eval_token, remote_cred as remote_token:
                effective_token = token or remote_token
                marker_kwargs = (
                    {
                        "mcp_eval_token": eval_token,
                        "project_type": project_type(project),
                    }
                    if eval_token
                    else {}
                )
                answers, texts, errors, clarifications = asyncio.run(
                    collect_agent_answers(
                        questions,
                        agent=args.agent,
                        model=args.model,
                        provider=provider,
                        mcp_url=mcp_url,
                        mcp_token=effective_token,
                        workspace=workspace,
                        timeout=args.agent_timeout,
                        **marker_kwargs,
                    )
                )
            report = run_evaluation(
                questions,
                retrieve=lambda text: search_knowledge(
                    text, "tables", args.top_k, None, project_id=project
                ),
                validate=lambda sql, dialect: validate_sql(sql, dialect, project),
                top_k=args.top_k,
                mode="agent",
                answers=lambda question: answers.get(question.id, []),
                answer_texts=lambda question: (
                    texts.get(question.id, "")
                    + (" 需要澄清" if clarifications.get(question.id) else "")
                ),
                answer_errors=lambda question: errors.get(question.id),
                source=args.questions,
                include_holdout_details=bool(
                    getattr(args, "freeze_proposal", None)
                    or getattr(args, "baseline", None)
                ),
            )
        finally:
            if credential_id is not None:
                revoke_eval_credential(credential_id)
            if created_workspace and workspace is not None:
                cleanup_workspace(workspace)

    return report


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "init":
        print(initialize())
        return 0
    if args.command == "set-admin-password":
        password = (
            args.password
            if args.password is not None
            else os.environ.get("DATAAGENT_ADMIN_PASSWORD")
        )
        if not password:
            print(
                "set-admin-password failed: --password or DATAAGENT_ADMIN_PASSWORD is required",
                file=sys.stderr,
            )
            return 1
        try:
            set_admin_password(password, username=args.username)
        except (ValueError, RuntimeError) as exc:
            print(f"set-admin-password failed: {exc}", file=sys.stderr)
            return 1
        print("Admin password updated.")
        return 0
    if args.command == "migrate":
        try:
            migrate_database()
        except MigrationError as exc:
            print(f"migrate aborted: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "serve":
        try:
            migrate_database()
            _check_legacy_migration_verified_for_serve(
                Path(os.environ["DATAAGENT_DB_PATH"])
            )
        except MigrationError as exc:
            print(f"serve aborted: {exc}", file=sys.stderr)
            return 1
        _serve()
        return 0
    if args.command == "eval-exec":
        from .eval_exec import run_cli

        return run_cli(args)
    if args.command == "eval-split":
        from .eval import run_split

        return run_split(args)
    if args.command == "eval-report":
        from .eval_exec import run_report

        return run_report(args)
    if args.command == "eval-docs":
        from .eval_docs import run_cli

        return run_cli(args)
    if args.command == "eval-docs-compare":
        from .eval_docs_compare import run_compare_cli

        return run_compare_cli(args)
    if args.command == "export-ossie":
        from sqlalchemy.exc import SQLAlchemyError

        from .ossie_export import OssieExportError, export_ossie, write_ossie_file
        from .project_context import ProjectNotFound
        from .storage_errors import StorageUnavailable

        try:
            content = export_ossie(
                project_id=args.project,
                format=args.format,
                database=args.database,
            )
            if args.output is not None:
                write_ossie_file(args.output, content)
            else:
                sys.stdout.write(content)
                sys.stdout.flush()
        except (
            OssieExportError,
            ProjectNotFound,
            StorageUnavailable,
            ValueError,
            OSError,
            KeyError,
            SQLAlchemyError,
        ) as exc:
            print(f"export-ossie failed: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "convert-dtb-ossie":
        from .dtb_ossie import convert_dtb_to_ossie, write_dtb_ossie_output
        from .source_freeze import CategoryFrozenError

        try:
            result = convert_dtb_to_ossie(
                args.source_dir,
                snapshot_path=args.snapshot_path,
                snapshot=args.snapshot,
                dimensions_path=args.dimensions_path,
                dimension_row_limit=args.dimension_row_limit,
                model_name=args.model_name,
                format=args.format,
                low_cardinality_limit=args.low_cardinality_limit,
                sample_limit=args.sample_limit,
                database=args.database,
                catalog_prefix=args.catalog_prefix,
                task_namespace=args.task_namespace,
            )
            written = write_dtb_ossie_output(
                result,
                args.output_dir,
                ossie_path=args.ossie_path,
                model_name=args.model_name,
                format=args.format,
            )
        except (ValueError, OSError, CategoryFrozenError) as exc:
            print(f"convert-dtb-ossie failed: {exc}", file=sys.stderr)
            return 1
        stats = result.stats
        print(
            f"convert-dtb-ossie datasets={stats.get('datasets', 0)} "
            f"relationships={stats.get('relationships', 0)} "
            f"primary_keys={stats.get('primary_keys', 0)} "
            f"dimension_values={stats.get('dimension_values', 0)} "
            f"tasks={len(result.tasks)} "
            f"ossie={written['ossie']}"
        )
        return 0
    if args.command == "migrate-triage":
        import json

        from .legacy_migration import (
            inspect_eval_token_candidates,
            write_triage_manifest,
        )

        db_path = args.db or (
            Path(os.environ["DATAAGENT_DB_PATH"])
            if os.environ.get("DATAAGENT_DB_PATH")
            else None
        )
        if db_path is None:
            print(
                "migrate-triage failed: --db or DATAAGENT_DB_PATH is required",
                file=sys.stderr,
            )
            return 1
        try:
            if args.output is not None:
                manifest = write_triage_manifest(db_path, args.output)
            else:
                manifest = inspect_eval_token_candidates(db_path)
                sys.stdout.write(
                    json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)
                    + "\n"
                )
                sys.stdout.flush()
        except (ValueError, OSError, sqlite3.Error) as exc:
            print(f"migrate-triage failed: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "migrate-offline":
        import json

        from .legacy_migration import (
            OfflineMigrationError,
            load_triage_manifest,
            run_offline_migration,
        )

        db_path = args.db or (
            Path(os.environ["DATAAGENT_DB_PATH"])
            if os.environ.get("DATAAGENT_DB_PATH")
            else None
        )
        if db_path is None:
            print(
                "migrate-offline failed: --db or DATAAGENT_DB_PATH is required",
                file=sys.stderr,
            )
            return 1
        try:
            decisions = (
                load_triage_manifest(args.triage_manifest)
                if args.triage_manifest is not None
                else None
            )
            result = run_offline_migration(
                db_path,
                triage_decisions=decisions,
                backup_path=args.backup,
                isolated_copy=args.isolated_copy,
                rollback_on_failure=args.rollback_on_failure,
                source_dirs=args.source_dir,
            )
        except (OfflineMigrationError, ValueError, OSError, sqlite3.Error) as exc:
            print(f"migrate-offline failed: {exc}", file=sys.stderr)
            return 1
        sys.stdout.write(
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2, sort_keys=True)
            + "\n"
        )
        sys.stdout.flush()
        return 0
    if args.command == "migrate-verify":
        import json

        from .legacy_migration import (
            load_triage_manifest,
            verify_migrated_database,
        )

        db_path = args.db or (
            Path(os.environ["DATAAGENT_DB_PATH"])
            if os.environ.get("DATAAGENT_DB_PATH")
            else None
        )
        if db_path is None:
            print(
                "migrate-verify failed: --db or DATAAGENT_DB_PATH is required",
                file=sys.stderr,
            )
            return 1
        try:
            decisions = (
                load_triage_manifest(args.triage_manifest)
                if args.triage_manifest is not None
                else None
            )
            report = verify_migrated_database(
                db_path,
                decisions=decisions,
                source_dirs=args.source_dir,
            )
        except (ValueError, OSError, sqlite3.Error) as exc:
            print(f"migrate-verify failed: {exc}", file=sys.stderr)
            return 1
        sys.stdout.write(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True)
            + "\n"
        )
        sys.stdout.flush()
        return 0 if report.ok else 1
    if args.command == "migrate-rollback":
        from .legacy_migration import OfflineMigrationError, restore_database_backup

        db_path = args.db or (
            Path(os.environ["DATAAGENT_DB_PATH"])
            if os.environ.get("DATAAGENT_DB_PATH")
            else None
        )
        if db_path is None:
            print(
                "migrate-rollback failed: --db or DATAAGENT_DB_PATH is required",
                file=sys.stderr,
            )
            return 1
        try:
            restore_database_backup(args.backup, db_path)
        except (OfflineMigrationError, OSError, sqlite3.Error) as exc:
            print(f"migrate-rollback failed: {exc}", file=sys.stderr)
            return 1
        print(f"restored {db_path} from {args.backup}")
        return 0
    return _run_eval(args)
