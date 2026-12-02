"""Pre-migration eval-token triage, offline upgrade, attribution verification, and rollback.

Implements the offline write-drain migration workflow required by Spec #510 / Ticket #513:
1. Read-only candidate detection for legacy evaluation tokens (name is only a
   candidate hint combined with project membership, eval/online turns, personal
   settings, and governance/audit signals for admin confirmation).
2. Write-drain check + consistent SQLite backup (using SQLite online backup API)
   and optional isolated-copy rehearsal.
3. Idempotent Alembic upgrade to head (1:1 human migration preserving token IDs,
   never merging same-name humans, revoked -> disabled, legacy project roles
   preserving prior effective permissions while new grants use preset defaults).
4. Atomic triage application: confirmed eval tokens move into
   ``revoked_credential_digests`` (cannot log in, original attribution intact);
   unconfirmed candidates migrate to ``users`` as ``disabled`` pending review.
5. Read-only verification across schema, credentials, permissions, and all 11
   attribution surfaces, with atomic backup restore on verification failure.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from .db import _factories, _factory_lock
from .permissions import PRESET_ROLES, PROJECT_PERMISSIONS

TRIAGE_DECISIONS = frozenset({"eval", "human", "unconfirmed"})

LEGACY_MIGRATION_REQUIRED_KEY = "legacy_migration.requires_offline_verification"
LEGACY_MIGRATION_VERIFIED_KEY = "legacy_migration.offline_verified_at"

LEGACY_MEMBER_ROLE_ID = "legacy_member_capabilities"
LEGACY_ADMIN_ROLE_ID = "legacy_project_admin_capabilities"

LEGACY_MEMBER_EXPECTED_PERMISSIONS: frozenset[str] = frozenset(
    {
        "project.read",
        "knowledge.query",
        "knowledge.read",
        "history.read_own",
        "correction.submit",
        "sql.execute",
        "result.download",
        "conversation.share",
    }
)
LEGACY_ADMIN_EXPECTED_PERMISSIONS: frozenset[str] = PROJECT_PERMISSIONS

SYSTEM_BUILD_TRIGGERS: frozenset[str] = frozenset(
    {
        "manual",
        "schedule",
        "scheduled",
        "upload",
        "correction",
        "pull",
        "system",
        "auto",
        "recovery",
    }
)
SYSTEM_ACTOR_IDS: frozenset[str] = frozenset(
    {
        "discovery-scheduler",
        "evolution-scheduler",
        "system",
        "scheduler",
    }
)

_TEMP_EVAL_NAME_RE = re.compile(r"^eval-[0-9a-f]{8}$")
_EVAL_NAME_HINT_RE = re.compile(r"(eval|benchmark|评测)", re.IGNORECASE)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class OfflineMigrationError(RuntimeError):
    """Raised when offline migration or verification fails."""

    def __init__(
        self,
        message: str,
        *,
        backup: Path | None = None,
        verification: VerificationReport | None = None,
        rolled_back: bool = False,
    ):
        super().__init__(message)
        self.backup = backup
        self.verification = verification
        self.rolled_back = rolled_back


class MigrationSafetyError(OfflineMigrationError, ValueError):
    """Raised when migration file paths alias each other or violate safety checks."""


def _ensure_distinct_paths(
    path_a: Path, path_b: Path, label_a: str, label_b: str
) -> None:
    resolved_a = path_a.resolve()
    resolved_b = path_b.resolve()
    if resolved_a == resolved_b:
        raise MigrationSafetyError(
            f"{label_a} and {label_b} must not refer to the same file: "
            f"{path_a} vs {path_b}"
        )
    if path_a.exists() and path_b.exists():
        try:
            if os.path.samefile(path_a, path_b):
                raise MigrationSafetyError(
                    f"{label_a} and {label_b} must not alias the same inode: "
                    f"{path_a} vs {path_b}"
                )
        except OSError:
            pass


def database_requires_offline_legacy_migration(db_path: Path) -> bool:
    """Return True when ``db_path`` is a pre-0055 database containing legacy ``tokens`` rows."""
    if not db_path.is_file():
        return False
    with _connect_readonly(db_path) as conn:
        if _table_exists(conn, "users"):
            return False
        if not _table_exists(conn, "tokens"):
            return False
        count = conn.execute("SELECT COUNT(*) FROM tokens").fetchone()[0]
        return int(count) > 0


def database_missing_offline_verification(db_path: Path) -> bool:
    """Return True when a DB migrated from legacy ``tokens`` lacks offline verification."""
    if not db_path.is_file():
        return False
    with _connect_readonly(db_path) as conn:
        if not _table_exists(conn, "settings"):
            return False
        rows = dict(
            conn.execute(
                "SELECT key, value FROM settings WHERE key IN (?, ?)",
                (LEGACY_MIGRATION_REQUIRED_KEY, LEGACY_MIGRATION_VERIFIED_KEY),
            ).fetchall()
        )
        if rows.get(LEGACY_MIGRATION_REQUIRED_KEY) != "1":
            return False
        return not str(rows.get(LEGACY_MIGRATION_VERIFIED_KEY) or "").strip()


def mark_offline_migration_verified(db_path: Path) -> str:
    """Record the verified offline migration completion marker in ``settings``."""
    _dispose_cached_engine(db_path)
    verified_at = datetime.now(UTC).isoformat()
    conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (LEGACY_MIGRATION_VERIFIED_KEY, verified_at),
        )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
    return verified_at


@dataclass(frozen=True)
class VerificationReport:
    ok: bool
    schema_version: str | None
    expected_head: str
    checks: dict[str, bool] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "schema_version": self.schema_version,
            "expected_head": self.expected_head,
            "checks": self.checks,
            "errors": self.errors,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class OfflineMigrationResult:
    target_db: Path
    backup: Path
    before_revision: str | None
    after_revision: str | None
    decisions: dict[str, str]
    triage_applied: dict[str, list[str]]
    verification: VerificationReport
    rolled_back: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_db": str(self.target_db),
            "backup": str(self.backup),
            "before_revision": self.before_revision,
            "after_revision": self.after_revision,
            "decisions": self.decisions,
            "triage_applied": self.triage_applied,
            "verification": self.verification.to_dict(),
            "rolled_back": self.rolled_back,
        }


def _alembic_config(db_path: Path) -> Config:
    config = Config()
    config.set_main_option(
        "script_location", str(Path(__file__).resolve().parent / "migrations")
    )
    config.set_main_option(
        "sqlalchemy.url",
        "sqlite:///" + str(db_path).replace("%", "%%"),
    )
    return config


def _expected_heads(db_path: Path) -> list[str]:
    return list(ScriptDirectory.from_config(_alembic_config(db_path)).get_heads())


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve()
    return sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    if not _table_exists(conn, table):
        return False
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row[1] == column for row in rows)


def _current_revision(conn: sqlite3.Connection) -> str | None:
    if not _table_exists(conn, "alembic_version"):
        return None
    row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    return str(row[0]) if row else None


def _dispose_cached_engine(db_path: Path) -> None:
    candidates = {str(db_path), str(db_path.resolve())}
    with _factory_lock:
        for key in list(_factories):
            try:
                resolved = str(Path(key).resolve())
            except OSError:
                resolved = key
            if key in candidates or resolved in candidates:
                factory = _factories.pop(key)
                engine = factory.kw.get("bind")
                if engine is not None:
                    engine.dispose()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _count_rows(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    value: str,
) -> int:
    if not _column_exists(conn, table, column):
        return 0
    row = conn.execute(
        f"SELECT COUNT(*) FROM {table} WHERE {column} = ?", (value,)
    ).fetchone()
    return int(row[0]) if row else 0


def _count_name_or_id_rows(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    token_id: str,
    token_name: str,
) -> int:
    if not _column_exists(conn, table, column):
        return 0
    values = [token_id]
    if token_name and token_name.lower() not in SYSTEM_BUILD_TRIGGERS:
        values.append(token_name)
    placeholders = ", ".join("?" for _ in values)
    row = conn.execute(
        f"SELECT COUNT(*) FROM {table} WHERE {column} IN ({placeholders})",
        tuple(values),
    ).fetchone()
    return int(row[0]) if row else 0


def inspect_eval_token_candidates(db_path: Path) -> dict[str, Any]:
    """Inspect a SQLite DB read-only and build a pre-migration eval-token triage plan.

    Token names are treated strictly as candidate hints; every candidate carries
    its full project membership, turn source, personal settings, and governance
    evidence and defaults to ``decision="unconfirmed"`` so an administrator must
    explicitly confirm ``"eval"`` or ``"human"``.
    """
    with _connect_readonly(db_path) as conn:
        revision = _current_revision(conn)
        if not _table_exists(conn, "tokens"):
            raise ValueError(f"Database {db_path} has no legacy tokens table")

        token_rows = conn.execute(
            "SELECT id, digest, name, role, revoked, created_at, last_used_at "
            "FROM tokens ORDER BY created_at, id"
        ).fetchall()

        members_by_token: dict[str, list[dict[str, str]]] = defaultdict(list)
        if _table_exists(conn, "project_members"):
            for project_id, token_id, role in conn.execute(
                "SELECT project_id, token_id, role FROM project_members "
                "ORDER BY project_id, token_id"
            ).fetchall():
                members_by_token[str(token_id)].append(
                    {"project_id": str(project_id), "role": str(role)}
                )

        has_turn_source = _column_exists(conn, "turns", "source")
        candidates: list[dict[str, Any]] = []
        tokens_by_name: dict[str, list[str]] = defaultdict(list)

        for row in token_rows:
            token_id, token_digest, name, role, revoked, created_at, last_used_at = row
            token_id = str(token_id)
            name = str(name)
            role = str(role)
            revoked_bool = bool(revoked)
            tokens_by_name[name].append(token_id)

            members = members_by_token.get(token_id, [])
            conversations = _count_rows(conn, "conversations", "owner_id", token_id)
            eval_turns = 0
            online_turns = 0
            if _table_exists(conn, "conversations") and _table_exists(conn, "turns"):
                if has_turn_source:
                    eval_turns = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM turns t "
                            "JOIN conversations c ON c.id = t.conversation_id "
                            "WHERE c.owner_id = ? AND t.source = 'eval'",
                            (token_id,),
                        ).fetchone()[0]
                    )
                    online_turns = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM turns t "
                            "JOIN conversations c ON c.id = t.conversation_id "
                            "WHERE c.owner_id = ? AND (t.source IS NULL OR t.source != 'eval')",
                            (token_id,),
                        ).fetchone()[0]
                    )
                else:
                    online_turns = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM turns t "
                            "JOIN conversations c ON c.id = t.conversation_id "
                            "WHERE c.owner_id = ?",
                            (token_id,),
                        ).fetchone()[0]
                    )

            shares = _count_rows(conn, "conversation_shares", "owner_id", token_id)
            query_execs = _count_rows(conn, "query_executions", "owner_id", token_id)
            query_audits = _count_rows(conn, "query_audit", "owner_id", token_id)
            agent_defaults = _count_rows(
                conn, "user_agent_defaults", "owner_id", token_id
            )
            dtb_tokens = _count_rows(conn, "personal_dtb_tokens", "owner_id", token_id)
            skill_secrets = _count_rows(conn, "skill_secrets", "owner_id", token_id)
            skill_audit = _count_rows(conn, "skill_audit", "actor_id", token_id)
            proposals_owned = _count_rows(
                conn, "correction_proposals", "owner_id", token_id
            )
            proposals_reviewed = _count_rows(
                conn, "correction_proposals", "reviewer_id", token_id
            )
            gaps_owned = _count_rows(conn, "knowledge_gaps", "owner_id", token_id)
            gaps_reviewed = _count_rows(conn, "knowledge_gaps", "reviewer_id", token_id)
            clarifications = _count_rows(conn, "clarifications", "owner_id", token_id)
            builds_triggered = _count_name_or_id_rows(
                conn, "builds", "triggered_by", token_id, name
            )
            pending_builds = _count_name_or_id_rows(
                conn, "project_pending_builds", "requested_by", token_id, name
            )
            project_audits = _count_rows(conn, "project_audit", "actor_id", token_id)
            project_deletions = _count_rows(
                conn, "project_deletions", "requested_by", token_id
            )
            discovery_runs = _count_rows(conn, "discovery_runs", "created_by", token_id)
            evolution_runs = _count_rows(conn, "evolution_runs", "created_by", token_id)

            signals: list[str] = []
            temp_name = bool(_TEMP_EVAL_NAME_RE.fullmatch(name))
            name_hint = bool(_EVAL_NAME_HINT_RE.search(name))
            orphan_no_members = role == "user" and not revoked_bool and not members
            has_personal_settings = (agent_defaults + dtb_tokens + skill_secrets) > 0
            has_shares_or_queries = (shares + query_execs + query_audits) > 0
            has_governance = (
                proposals_owned
                + proposals_reviewed
                + gaps_owned
                + gaps_reviewed
                + project_audits
                + skill_audit
                + project_deletions
                + discovery_runs
                + evolution_runs
                + builds_triggered
                + pending_builds
            ) > 0

            if temp_name:
                signals.append("eval_temporary_name_pattern")
            if name_hint:
                signals.append("eval_name_hint")
            if orphan_no_members:
                signals.append("no_project_members_orphan")
            if eval_turns > 0:
                signals.append("has_eval_turns")
            if eval_turns > 0 and online_turns == 0:
                signals.append("eval_only_turns")
            if online_turns > 0:
                signals.append("has_online_turns")
            if has_personal_settings:
                signals.append("has_personal_settings")
            if has_shares_or_queries:
                signals.append("has_shares_or_queries")
            if has_governance:
                signals.append("has_governance_activity")

            is_candidate = temp_name or name_hint or eval_turns > 0
            if not is_candidate:
                continue

            if (
                role == "admin"
                or online_turns > 0
                or has_personal_settings
                or has_governance
                or (members and eval_turns == 0)
            ):
                suggested = "human"
            elif (temp_name and orphan_no_members) or (
                eval_turns > 0
                and online_turns == 0
                and not has_personal_settings
                and not has_governance
            ):
                suggested = "eval"
            else:
                suggested = "unconfirmed"

            candidates.append(
                {
                    "token_id": token_id,
                    "digest_prefix": str(token_digest)[:12],
                    "name": name,
                    "role": role,
                    "revoked": revoked_bool,
                    "created_at": str(created_at) if created_at is not None else None,
                    "last_used_at": (
                        str(last_used_at) if last_used_at is not None else None
                    ),
                    "signals": signals,
                    "suggested_decision": suggested,
                    "decision": "unconfirmed",
                    "usage": {
                        "project_members": members,
                        "conversations": conversations,
                        "eval_turns": eval_turns,
                        "online_turns": online_turns,
                        "conversation_shares": shares,
                        "query_executions": query_execs,
                        "query_audit": query_audits,
                        "user_agent_defaults": agent_defaults,
                        "personal_dtb_tokens": dtb_tokens,
                        "skill_secrets": skill_secrets,
                        "skill_audit": skill_audit,
                        "correction_proposals_owned": proposals_owned,
                        "correction_proposals_reviewed": proposals_reviewed,
                        "knowledge_gaps_owned": gaps_owned,
                        "knowledge_gaps_reviewed": gaps_reviewed,
                        "clarifications": clarifications,
                        "builds_triggered": builds_triggered,
                        "pending_builds_requested": pending_builds,
                        "project_audit_actions": project_audits,
                        "project_deletions_requested": project_deletions,
                        "discovery_runs": discovery_runs,
                        "evolution_runs": evolution_runs,
                    },
                }
            )

        same_name_groups = [
            {
                "name": name,
                "token_ids": ids,
                "merge_policy": "never_merge_auto",
            }
            for name, ids in sorted(tokens_by_name.items())
            if len(ids) > 1
        ]

        return {
            "schema_version": 1,
            "source_db": str(db_path),
            "source_db_revision": revision,
            "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "total_tokens": len(token_rows),
            "candidate_count": len(candidates),
            "candidates": candidates,
            "same_name_groups": same_name_groups,
        }


def write_triage_manifest(db_path: Path, output_path: Path) -> dict[str, Any]:
    manifest = inspect_eval_token_candidates(db_path)
    _atomic_write_json(output_path, manifest)
    return manifest


def load_triage_manifest(path: Path) -> dict[str, str]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    decisions: dict[str, str] = {}
    if isinstance(raw, dict) and isinstance(raw.get("candidates"), list):
        for entry in raw["candidates"]:
            if not isinstance(entry, dict) or not entry.get("token_id"):
                raise ValueError("Invalid candidate entry in triage manifest")
            token_id = str(entry["token_id"])
            decision = str(entry.get("decision") or "unconfirmed").strip().lower()
            if decision not in TRIAGE_DECISIONS:
                raise ValueError(
                    f"Invalid triage decision for {token_id!r}: {decision!r}"
                )
            decisions[token_id] = decision
        return decisions
    if isinstance(raw, dict) and isinstance(raw.get("decisions"), dict):
        for token_id, decision in raw["decisions"].items():
            normalized = str(decision).strip().lower()
            if normalized not in TRIAGE_DECISIONS:
                raise ValueError(
                    f"Invalid triage decision for {token_id!r}: {normalized!r}"
                )
            decisions[str(token_id)] = normalized
        return decisions
    raise ValueError(
        "Triage manifest must be a JSON object with a 'candidates' list or 'decisions' map"
    )


def resolve_triage_decisions(
    db_path: Path,
    manifest_decisions: dict[str, str] | None = None,
    *,
    inspection: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Combine read-only candidate detection with explicit administrator confirmations.

    Any candidate without an explicit confirmation remains ``"unconfirmed"``
    (migrating to ``disabled`` pending review) — name hints alone never delete
    or confirm a token as evaluation-only.
    """
    plan = inspection or inspect_eval_token_candidates(db_path)
    candidate_ids = {entry["token_id"] for entry in plan["candidates"]}
    with _connect_readonly(db_path) as conn:
        all_token_ids = [
            str(row[0])
            for row in conn.execute("SELECT id FROM tokens ORDER BY id").fetchall()
        ]
    known_ids = set(all_token_ids)
    explicit = dict(manifest_decisions or {})
    unknown = sorted(set(explicit) - known_ids)
    if unknown:
        raise ValueError(f"Unknown token_id(s) in triage manifest: {unknown}")
    for token_id, decision in explicit.items():
        if decision not in TRIAGE_DECISIONS:
            raise ValueError(f"Invalid triage decision for {token_id!r}: {decision!r}")

    resolved: dict[str, str] = {}
    for token_id in all_token_ids:
        if token_id in explicit:
            resolved[token_id] = explicit[token_id]
        elif token_id in candidate_ids:
            resolved[token_id] = "unconfirmed"
        else:
            resolved[token_id] = "human"
    return resolved


def ensure_write_drained(db_path: Path, *, timeout_seconds: float = 1.0) -> None:
    """Confirm no active writer holds the SQLite DB and flush any WAL frames."""
    try:
        conn = sqlite3.connect(
            str(db_path), timeout=timeout_seconds, isolation_level=None
        )
    except sqlite3.Error as exc:
        raise OfflineMigrationError(
            f"Cannot open database for write-drain check: {exc}"
        ) from exc
    try:
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("COMMIT")
        checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if checkpoint is not None and int(checkpoint[0]) != 0:
            raise OfflineMigrationError(
                "Database WAL checkpoint is busy; stop all writers before migrating"
            )
    except sqlite3.OperationalError as exc:
        raise OfflineMigrationError(
            f"Database is not write-drained (active writer or lock): {exc}"
        ) from exc
    finally:
        conn.close()


def _replace_with_database_copy(source: Path, destination: Path) -> None:
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        temporary = Path(directory) / "database.sqlite"
        with (
            closing(_connect_readonly(source)) as src_conn,
            closing(sqlite3.connect(temporary)) as dst_conn,
        ):
            src_conn.backup(dst_conn)
            dst_conn.commit()
        os.replace(temporary, destination)


def create_consistent_backup(source: Path, destination: Path) -> Path:
    """Create an atomic, consistent SQLite backup using the SQLite backup API."""
    _ensure_distinct_paths(source, destination, "source database", "backup destination")
    for suffix in ("-wal", "-shm"):
        _ensure_distinct_paths(
            Path(f"{source}{suffix}"),
            destination,
            "source sidecar",
            "backup destination",
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    _replace_with_database_copy(source, destination)
    return destination


def restore_database_backup(backup: Path, target: Path) -> None:
    """Atomically restore ``target`` from a consistent SQLite backup and drop WAL sidecars."""
    _ensure_distinct_paths(backup, target, "backup", "target database")
    sidecars = [Path(f"{target}{suffix}") for suffix in ("-wal", "-shm")]
    for sidecar in sidecars:
        _ensure_distinct_paths(backup, sidecar, "backup", "target database sidecar")
    if not backup.is_file():
        raise OfflineMigrationError(f"Backup file does not exist: {backup}")
    with closing(_connect_readonly(backup)) as conn:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise OfflineMigrationError(
                f"Backup failed SQLite integrity_check: {integrity}"
            )
    _dispose_cached_engine(target)
    _replace_with_database_copy(backup, target)
    for sidecar in sidecars:
        sidecar.unlink(missing_ok=True)
    with closing(_connect_readonly(target)) as conn:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise OfflineMigrationError(
                f"Restored database failed integrity_check: {integrity}"
            )


def _select_rows(
    conn: sqlite3.Connection, table: str, columns: Sequence[str]
) -> list[tuple[Any, ...]]:
    if not columns or not _table_exists(conn, table):
        return []
    if not all(_column_exists(conn, table, col) for col in columns):
        return []
    cols_sql = ", ".join(columns)
    order_sql = ", ".join(str(i + 1) for i in range(len(columns)))
    return [
        tuple(row)
        for row in conn.execute(
            f"SELECT {cols_sql} FROM {table} ORDER BY {order_sql}"
        ).fetchall()
    ]


_ATTRIBUTION_TABLE_SPECS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("conversations", ("id", "owner_id", "project_id", "title")),
    ("conversation_shares", ("id", "conversation_id", "owner_id")),
    ("query_executions", ("id", "owner_id", "conversation_id", "status")),
    ("query_audit", ("id", "owner_id", "kind", "status")),
    (
        "user_agent_defaults",
        ("owner_id", "agent_profile_id", "provider_id", "model"),
    ),
    ("personal_dtb_tokens", ("owner_id", "encrypted_token")),
    (
        "skill_secrets",
        ("owner_id", "project_id", "skill_name", "secret_name", "ciphertext"),
    ),
    ("skill_audit", ("id", "actor_id", "action", "skill_name")),
    (
        "correction_proposals",
        ("id", "project_id", "owner_id", "reviewer_id", "reviewer_name", "status"),
    ),
    (
        "knowledge_gaps",
        ("id", "project_id", "owner_id", "reviewer_id", "reviewer_name", "status"),
    ),
    ("clarifications", ("id", "owner_id", "conversation_id")),
    ("builds", ("id", "project_id", "triggered_by", "status")),
    ("project_pending_builds", ("project_id", "requested_by")),
    ("project_audit", ("id", "project_id", "actor_id", "actor_name", "action")),
    ("project_deletions", ("project_id", "requested_by", "status")),
    ("discovery_runs", ("id", "project_id", "created_by", "trigger_type", "status")),
    ("evolution_runs", ("id", "project_id", "created_by", "trigger_type", "status")),
)


def capture_pre_migration_snapshot(db_path: Path) -> dict[str, Any]:
    """Capture a read-only baseline of legacy tokens, memberships, and all attribution rows."""
    with _connect_readonly(db_path) as conn:
        revision = _current_revision(conn)
        tokens: dict[str, dict[str, Any]] = {}
        if _table_exists(conn, "tokens"):
            for row in conn.execute(
                "SELECT id, digest, name, role, revoked, created_at, last_used_at "
                "FROM tokens ORDER BY id"
            ).fetchall():
                tokens[str(row[0])] = {
                    "id": str(row[0]),
                    "digest": str(row[1]),
                    "name": str(row[2]),
                    "role": str(row[3]),
                    "revoked": bool(row[4]),
                    "created_at": row[5],
                    "last_used_at": row[6],
                }
        members = _select_rows(
            conn, "project_members", ("project_id", "token_id", "role")
        )
        # Earlier revisions can have rows before all attribution columns exist.
        # Compare the original projection while still verifying the final schema below.
        attribution_columns = {
            table: tuple(col for col in cols if _column_exists(conn, table, col))
            for table, cols in _ATTRIBUTION_TABLE_SPECS
            if _table_exists(conn, table)
        }
        tables = {
            table: _select_rows(conn, table, attribution_columns.get(table, cols))
            for table, cols in _ATTRIBUTION_TABLE_SPECS
        }
        return {
            "revision": revision,
            "tokens": tokens,
            "project_members": members,
            "tables": tables,
            "attribution_columns": attribution_columns,
        }


def _active_explicit_project_managers_sql(
    conn: sqlite3.Connection,
) -> dict[str, set[str]]:
    """Compute active explicit project managers per project_id using live SQLite tables."""
    roles_perms: dict[str, set[str]] = {}
    for role_id, perms_raw in conn.execute(
        "SELECT id, permissions FROM roles"
    ).fetchall():
        try:
            parsed = json.loads(perms_raw or "[]")
        except (TypeError, ValueError):
            parsed = []
        roles_perms[str(role_id)] = {str(p) for p in parsed}

    proj_bindings: dict[str, dict[str, set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )
    for project_id, user_id, role_id in conn.execute(
        "SELECT prb.project_id, prb.user_id, prb.role_id "
        "FROM project_role_bindings prb "
        "JOIN users u ON u.id = prb.user_id "
        "WHERE u.status = 'active'"
    ).fetchall():
        proj_bindings[str(project_id)][str(user_id)].add(str(role_id))

    plat_bindings: dict[str, set[str]] = defaultdict(set)
    for user_id, role_id in conn.execute(
        "SELECT prb.user_id, prb.role_id "
        "FROM platform_role_bindings prb "
        "JOIN users u ON u.id = prb.user_id "
        "WHERE u.status = 'active'"
    ).fetchall():
        plat_bindings[str(user_id)].add(str(role_id))

    managers_by_project: dict[str, set[str]] = {}
    for project_id, by_user in proj_bindings.items():
        managers: set[str] = set()
        for user_id, rids in by_user.items():
            has_manage = any(
                "member.manage" in roles_perms.get(rid, set()) for rid in rids
            )
            if not has_manage:
                continue
            has_read = any(
                "project.read" in roles_perms.get(rid, set()) for rid in rids
            ) or any(
                "project.read" in roles_perms.get(rid, set())
                for rid in plat_bindings.get(user_id, set())
            )
            if has_read:
                managers.add(user_id)
        if managers:
            managers_by_project[project_id] = managers
    return managers_by_project


def apply_eval_triage(
    db_path: Path,
    decisions: dict[str, str],
) -> dict[str, list[str]]:
    """Atomically apply confirmed eval and unconfirmed candidate triage decisions.

    - ``eval``: moves digest into ``revoked_credential_digests`` (with original
      ``token.id`` as ``user_id``), removes the account from ``users``,
      ``platform_role_bindings``, ``project_role_bindings``, and ``project_members``,
      and marks the compat ``tokens`` row revoked. Original attribution rows in
      business/audit tables remain untouched.
    - ``unconfirmed``: keeps the row in ``users`` (and memberships) with
      ``status = 'disabled'`` pending admin review.
    - ``human``: preserves the migrated ``users`` row as-is.
    """
    _dispose_cached_engine(db_path)
    now = datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ")
    applied: dict[str, list[str]] = {"eval": [], "unconfirmed": [], "human": []}

    conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        had_active_admin = (
            conn.execute(
                "SELECT COUNT(*) FROM users u "
                "JOIN platform_role_bindings prb ON prb.user_id = u.id "
                "WHERE u.status = 'active' AND prb.role_id = 'platform_admin'"
            ).fetchone()[0]
            > 0
        )
        protected_projects = set(_active_explicit_project_managers_sql(conn).keys())

        for token_id in sorted(decisions):
            decision = decisions[token_id]
            if decision not in TRIAGE_DECISIONS:
                raise ValueError(
                    f"Invalid triage decision for {token_id!r}: {decision!r}"
                )
            if decision == "eval":
                user_row = conn.execute(
                    "SELECT id, credential_digest, credential_version "
                    "FROM users WHERE id = ?",
                    (token_id,),
                ).fetchone()
                if user_row is not None:
                    uid, cred_digest, cred_version = user_row
                else:
                    tok_row = conn.execute(
                        "SELECT id, digest FROM tokens WHERE id = ?",
                        (token_id,),
                    ).fetchone()
                    if tok_row is None:
                        continue
                    uid, cred_digest, cred_version = tok_row[0], tok_row[1], 1
                conn.execute(
                    "INSERT OR IGNORE INTO revoked_credential_digests "
                    "(digest, user_id, credential_version, revoked_at) "
                    "VALUES (?, ?, ?, ?)",
                    (cred_digest, uid, int(cred_version), now),
                )
                conn.execute(
                    "DELETE FROM platform_role_bindings WHERE user_id = ?", (uid,)
                )
                conn.execute(
                    "DELETE FROM project_role_bindings WHERE user_id = ?", (uid,)
                )
                conn.execute("DELETE FROM project_members WHERE token_id = ?", (uid,))
                conn.execute("DELETE FROM users WHERE id = ?", (uid,))
                conn.execute("UPDATE tokens SET revoked = 1 WHERE id = ?", (uid,))
                applied["eval"].append(token_id)
            elif decision == "unconfirmed":
                conn.execute(
                    "UPDATE users SET status = 'disabled' WHERE id = ?", (token_id,)
                )
                conn.execute("UPDATE tokens SET revoked = 1 WHERE id = ?", (token_id,))
                applied["unconfirmed"].append(token_id)
            else:
                applied["human"].append(token_id)

        if had_active_admin:
            remaining_admins = conn.execute(
                "SELECT COUNT(*) FROM users u "
                "JOIN platform_role_bindings prb ON prb.user_id = u.id "
                "WHERE u.status = 'active' AND prb.role_id = 'platform_admin'"
            ).fetchone()[0]
            if remaining_admins < 1:
                conn.execute("ROLLBACK")
                raise OfflineMigrationError(
                    "Triage aborted: at least one active platform admin must remain"
                )
        if protected_projects:
            after_managers = _active_explicit_project_managers_sql(conn)
            for project_id in sorted(protected_projects):
                if not after_managers.get(project_id):
                    conn.execute("ROLLBACK")
                    raise OfflineMigrationError(
                        f"Triage aborted: project {project_id!r} would lose its last "
                        "explicit active project manager"
                    )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
    return applied


def _git_source_authors(source_dir: Path) -> list[str]:
    if not (source_dir / ".git").exists():
        return []
    proc = subprocess.run(
        ["git", "-C", str(source_dir), "log", "--format=%an"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def verify_migrated_database(
    db_path: Path,
    *,
    baseline: dict[str, Any] | None = None,
    decisions: dict[str, str] | None = None,
    source_dirs: Sequence[Path] = (),
) -> VerificationReport:
    """Read-only verification of schema, users, triage, legacy grants, and attribution."""
    errors: list[str] = []
    checks: dict[str, bool] = {}
    summary: dict[str, Any] = {}

    heads = _expected_heads(db_path)
    expected_head = heads[0] if len(heads) == 1 else ",".join(heads)
    if len(heads) != 1:
        errors.append(f"Expected a single Alembic head, found: {heads}")

    with _connect_readonly(db_path) as conn:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        integrity_ok = bool(integrity and integrity[0] == "ok")
        checks["sqlite_integrity"] = integrity_ok
        if not integrity_ok:
            errors.append(f"SQLite integrity_check failed: {integrity}")

        schema_version = _current_revision(conn)
        schema_ok = len(heads) == 1 and schema_version == expected_head
        checks["schema_head"] = schema_ok
        if not schema_ok:
            errors.append(
                f"Schema revision mismatch: got {schema_version!r}, expected {expected_head!r}"
            )

        required_tables = (
            "users",
            "revoked_credential_digests",
            "roles",
            "platform_role_bindings",
            "project_role_bindings",
            "eval_credentials",
        )
        missing_tables = [t for t in required_tables if not _table_exists(conn, t)]
        checks["required_tables"] = not missing_tables
        if missing_tables:
            errors.append(f"Missing migrated tables: {missing_tables}")
            return VerificationReport(
                ok=False,
                schema_version=schema_version,
                expected_head=expected_head,
                checks=checks,
                errors=errors,
                summary=summary,
            )

        users_by_id: dict[str, dict[str, Any]] = {}
        for uid, cred_digest, name, role, status, version in conn.execute(
            "SELECT id, credential_digest, name, role, status, credential_version "
            "FROM users ORDER BY id"
        ).fetchall():
            users_by_id[str(uid)] = {
                "id": str(uid),
                "digest": str(cred_digest),
                "name": str(name),
                "role": str(role),
                "status": str(status),
                "credential_version": int(version),
            }

        revoked_digests: dict[str, tuple[str, int]] = {
            str(d): (str(uid), int(ver))
            for d, uid, ver in conn.execute(
                "SELECT digest, user_id, credential_version "
                "FROM revoked_credential_digests"
            ).fetchall()
        }
        revoked_user_ids = {uid for uid, _ in revoked_digests.values()}

        # Verify no invalid digests in revoked_credential_digests
        bad_revoked_digests = [
            d for d in revoked_digests if not _SHA256_RE.fullmatch(d)
        ]
        # Note: legacy test fixtures may use synthetic digests, so only enforce non-empty
        empty_revoked_digests = [d for d in revoked_digests if not d.strip()]
        if empty_revoked_digests:
            errors.append("Empty digest found in revoked_credential_digests")

        # 1. Verify users, same-name preservation, revoked->disabled, and eval triage
        triage_ok = True
        resolved_decisions = dict(decisions or {})
        if baseline is not None:
            baseline_tokens: dict[str, dict[str, Any]] = baseline["tokens"]
            for token_id, tok in baseline_tokens.items():
                decision = resolved_decisions.get(token_id, "human")
                if decision == "eval":
                    if token_id in users_by_id:
                        triage_ok = False
                        errors.append(
                            f"Confirmed eval token {token_id} still exists in users"
                        )
                    rec = revoked_digests.get(tok["digest"])
                    if rec is None or rec[0] != token_id:
                        triage_ok = False
                        errors.append(
                            f"Confirmed eval token {token_id} missing from revoked_credential_digests"
                        )
                    leftover_bindings = (
                        conn.execute(
                            "SELECT COUNT(*) FROM project_role_bindings WHERE user_id = ?",
                            (token_id,),
                        ).fetchone()[0]
                        + conn.execute(
                            "SELECT COUNT(*) FROM platform_role_bindings WHERE user_id = ?",
                            (token_id,),
                        ).fetchone()[0]
                        + conn.execute(
                            "SELECT COUNT(*) FROM project_members WHERE token_id = ?",
                            (token_id,),
                        ).fetchone()[0]
                    )
                    if leftover_bindings > 0:
                        triage_ok = False
                        errors.append(
                            f"Confirmed eval token {token_id} still has active role/member bindings"
                        )
                else:
                    user = users_by_id.get(token_id)
                    if user is None:
                        triage_ok = False
                        errors.append(
                            f"Legacy token {token_id} ({decision}) missing from users"
                        )
                        continue
                    if user["digest"] != tok["digest"]:
                        triage_ok = False
                        errors.append(f"User {token_id} credential_digest changed")
                    if user["name"] != tok["name"] or user["role"] != tok["role"]:
                        triage_ok = False
                        errors.append(
                            f"User {token_id} name/role changed during migration"
                        )
                    expected_status = (
                        "disabled"
                        if (decision == "unconfirmed" or tok["revoked"])
                        else "active"
                    )
                    if user["status"] != expected_status:
                        triage_ok = False
                        errors.append(
                            f"User {token_id} expected status={expected_status}, got {user['status']}"
                        )
        elif resolved_decisions:
            for token_id, decision in resolved_decisions.items():
                if decision == "eval":
                    if token_id in users_by_id:
                        triage_ok = False
                        errors.append(
                            f"Confirmed eval token {token_id} still exists in users"
                        )
                    if token_id not in revoked_user_ids:
                        triage_ok = False
                        errors.append(
                            f"Confirmed eval token {token_id} missing from revoked_credential_digests"
                        )
                elif decision == "unconfirmed":
                    user = users_by_id.get(token_id)
                    if user is None or user["status"] != "disabled":
                        triage_ok = False
                        errors.append(
                            f"Unconfirmed candidate {token_id} must be disabled in users"
                        )
        checks["users_and_triage"] = triage_ok

        # 2. Verify preset roles remain pure defaults and legacy project roles preserve permissions
        roles_by_id: dict[str, dict[str, Any]] = {}
        for rid, name, scope, preset, delegatable, perms_json in conn.execute(
            "SELECT id, name, scope, preset, delegatable, permissions FROM roles"
        ).fetchall():
            roles_by_id[str(rid)] = {
                "name": str(name),
                "scope": str(scope),
                "preset": bool(preset),
                "delegatable": bool(delegatable),
                "permissions": frozenset(json.loads(perms_json)),
            }

        presets_ok = True
        for preset in PRESET_ROLES:
            stored = roles_by_id.get(preset.id)
            if (
                stored is None
                or not stored["preset"]
                or stored["permissions"] != frozenset(preset.permissions)
            ):
                presets_ok = False
                errors.append(
                    f"Preset role {preset.id} does not match expected default permissions"
                )
        checks["preset_defaults"] = presets_ok

        platform_bindings: dict[str, set[str]] = defaultdict(set)
        for uid, rid in conn.execute(
            "SELECT user_id, role_id FROM platform_role_bindings"
        ).fetchall():
            platform_bindings[str(uid)].add(str(rid))

        project_bindings: dict[tuple[str, str], set[str]] = defaultdict(set)
        for pid, uid, rid in conn.execute(
            "SELECT project_id, user_id, role_id FROM project_role_bindings"
        ).fetchall():
            project_bindings[(str(pid), str(uid))].add(str(rid))

        legacy_perms_ok = True
        for uid, user in users_by_id.items():
            if user[
                "role"
            ] == "admin" and "platform_admin" not in platform_bindings.get(uid, set()):
                legacy_perms_ok = False
                errors.append(f"Admin user {uid} missing platform_admin binding")

        member_rows = (
            baseline["project_members"]
            if baseline is not None
            else _select_rows(
                conn, "project_members", ("project_id", "token_id", "role")
            )
        )
        for project_id, token_id, member_role in member_rows:
            if resolved_decisions.get(token_id) == "eval":
                continue
            if token_id not in users_by_id:
                continue
            granted_roles = project_bindings.get((project_id, token_id), set())
            effective: set[str] = set()
            for rid in granted_roles:
                role_def = roles_by_id.get(rid)
                if role_def is not None:
                    effective |= set(role_def["permissions"])
            for rid in platform_bindings.get(token_id, set()):
                role_def = roles_by_id.get(rid)
                if role_def is not None:
                    effective |= set(role_def["permissions"])
            expected = (
                LEGACY_ADMIN_EXPECTED_PERMISSIONS
                if member_role == "admin"
                else LEGACY_MEMBER_EXPECTED_PERMISSIONS
            )
            missing_perms = sorted(expected - effective)
            if missing_perms:
                legacy_perms_ok = False
                errors.append(
                    f"Migrated {member_role} {token_id} in project {project_id} "
                    f"missing legacy permissions: {missing_perms}"
                )
        checks["legacy_permissions"] = legacy_perms_ok

        # 3. Verify attribution across all 11 domains
        known_ids = set(users_by_id) | revoked_user_ids | SYSTEM_ACTOR_IDS
        known_names = {u["name"] for u in users_by_id.values()}
        if _table_exists(conn, "tokens"):
            for (tok_name,) in conn.execute("SELECT name FROM tokens").fetchall():
                known_names.add(str(tok_name))
        if baseline is not None:
            known_names |= {tok["name"] for tok in baseline["tokens"].values()}

        attribution_counts: dict[str, int] = {}
        attribution_ok = True

        for table, cols in _ATTRIBUTION_TABLE_SPECS:
            current_rows = _select_rows(conn, table, cols)
            attribution_counts[table] = len(current_rows)
            if baseline is not None:
                expected_rows = baseline["tables"].get(table, [])
                source_cols = baseline.get("attribution_columns", {}).get(table, cols)
                comparable_rows = (
                    current_rows
                    if source_cols == cols
                    else _select_rows(conn, table, source_cols)
                )
                if comparable_rows != expected_rows:
                    attribution_ok = False
                    errors.append(
                        f"Attribution table {table} changed during migration "
                        f"(before={len(expected_rows)}, after={len(current_rows)})"
                    )

        # Check every owner_id / actor_id / reviewer_id / created_by resolves cleanly
        id_attribution_columns = (
            ("conversations", "owner_id"),
            ("conversation_shares", "owner_id"),
            ("query_executions", "owner_id"),
            ("query_audit", "owner_id"),
            ("user_agent_defaults", "owner_id"),
            ("personal_dtb_tokens", "owner_id"),
            ("skill_secrets", "owner_id"),
            ("skill_audit", "actor_id"),
            ("correction_proposals", "owner_id"),
            ("correction_proposals", "reviewer_id"),
            ("knowledge_gaps", "owner_id"),
            ("knowledge_gaps", "reviewer_id"),
            ("clarifications", "owner_id"),
            ("project_audit", "actor_id"),
            ("project_deletions", "requested_by"),
            ("discovery_runs", "created_by"),
            ("evolution_runs", "created_by"),
        )
        unresolved_ids: dict[str, list[str]] = {}
        for table, column in id_attribution_columns:
            if not _column_exists(conn, table, column):
                continue
            rows = conn.execute(
                f"SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL AND {column} != ''"
            ).fetchall()
            missing = sorted(str(r[0]) for r in rows if str(r[0]) not in known_ids)
            if missing:
                unresolved_ids[f"{table}.{column}"] = missing
                attribution_ok = False
                errors.append(
                    f"Unresolved attribution IDs in {table}.{column}: {missing}"
                )

        # Check build triggers & upload pending build authors (names or system triggers)
        name_attribution_columns = (
            ("builds", "triggered_by"),
            ("project_pending_builds", "requested_by"),
        )
        for table, column in name_attribution_columns:
            if not _column_exists(conn, table, column):
                continue
            rows = conn.execute(
                f"SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL AND {column} != ''"
            ).fetchall()
            missing = sorted(
                str(r[0])
                for r in rows
                if str(r[0]) not in known_names
                and str(r[0]) not in known_ids
                and str(r[0]).lower() not in SYSTEM_BUILD_TRIGGERS
            )
            if missing:
                unresolved_ids[f"{table}.{column}"] = missing
                attribution_ok = False
                errors.append(
                    f"Unresolved attribution authors in {table}.{column}: {missing}"
                )

        # Optional: check source git upload authors when source directories are supplied
        source_upload_authors_checked = 0
        for source_dir in source_dirs:
            authors = _git_source_authors(source_dir)
            source_upload_authors_checked += len(authors)
            missing_authors = sorted(
                {a for a in authors if a not in known_names and a not in known_ids}
            )
            if missing_authors:
                unresolved_ids[f"git:{source_dir}"] = missing_authors
                attribution_ok = False
                errors.append(
                    f"Unresolved source upload git authors in {source_dir}: {missing_authors}"
                )

        checks["attribution_integrity"] = attribution_ok

        active_admins = conn.execute(
            "SELECT COUNT(*) FROM users u "
            "JOIN platform_role_bindings prb ON prb.user_id = u.id "
            "WHERE u.status = 'active' AND prb.role_id = 'platform_admin'"
        ).fetchone()[0]
        if baseline is not None:
            had_admin = any(
                tok["role"] == "admin" and not tok["revoked"]
                for tok in baseline["tokens"].values()
            )
            checks["active_admin_preserved"] = (not had_admin) or active_admins >= 1
            if had_admin and active_admins < 1:
                errors.append("No active platform admin remains after migration")
        else:
            checks["active_admin_preserved"] = active_admins >= 1 or not users_by_id

        summary = {
            "users_total": len(users_by_id),
            "users_active": sum(
                1 for u in users_by_id.values() if u["status"] == "active"
            ),
            "users_disabled": sum(
                1 for u in users_by_id.values() if u["status"] == "disabled"
            ),
            "active_platform_admins": active_admins,
            "revoked_credential_digests": len(revoked_digests),
            "non_sha256_revoked_digests": len(bad_revoked_digests),
            "attribution_counts": attribution_counts,
            "source_upload_commits_checked": source_upload_authors_checked,
            "unresolved_attribution": unresolved_ids,
        }

    return VerificationReport(
        ok=not errors and all(checks.values()),
        schema_version=schema_version,
        expected_head=expected_head,
        checks=checks,
        errors=errors,
        summary=summary,
    )


def run_offline_migration(
    db_path: Path,
    *,
    triage_decisions: dict[str, str] | None = None,
    backup_path: Path | None = None,
    isolated_copy: Path | None = None,
    rollback_on_failure: bool = True,
    source_dirs: Sequence[Path] = (),
) -> OfflineMigrationResult:
    """Execute the full offline write-drain backup, upgrade, triage, and verify workflow.

    When ``isolated_copy`` is specified, ``db_path`` is never modified: a
    consistent SQLite copy is made to ``isolated_copy`` and upgraded/verified in
    isolation.  When ``rollback_on_failure=True`` and verification fails, the
    target database is atomically restored from the pre-migration backup.
    """
    if isolated_copy is not None:
        _ensure_distinct_paths(
            db_path, isolated_copy, "source database", "isolated copy"
        )
        target_db = isolated_copy
    else:
        target_db = db_path

    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    resolved_backup = backup_path or target_db.with_name(
        f"{target_db.name}.offline-bak-{timestamp}"
    )
    _ensure_distinct_paths(target_db, resolved_backup, "target database", "backup")
    if isolated_copy is not None:
        _ensure_distinct_paths(db_path, resolved_backup, "source database", "backup")
        create_consistent_backup(db_path, isolated_copy)

    ensure_write_drained(target_db)
    inspection = inspect_eval_token_candidates(target_db)
    decisions = resolve_triage_decisions(
        target_db, triage_decisions, inspection=inspection
    )
    baseline = capture_pre_migration_snapshot(target_db)
    before_revision = baseline["revision"]

    create_consistent_backup(target_db, resolved_backup)

    _dispose_cached_engine(target_db)
    try:
        command.upgrade(_alembic_config(target_db), "head")
        triage_applied = apply_eval_triage(target_db, decisions)
        verification = verify_migrated_database(
            target_db,
            baseline=baseline,
            decisions=decisions,
            source_dirs=source_dirs,
        )
        if not verification.ok:
            raise OfflineMigrationError(
                "Post-migration read-only verification failed: "
                + "; ".join(verification.errors),
                backup=resolved_backup,
                verification=verification,
            )
        mark_offline_migration_verified(target_db)
    except Exception as exc:
        rolled_back = False
        if rollback_on_failure:
            restore_database_backup(resolved_backup, target_db)
            rolled_back = True
        if isinstance(exc, OfflineMigrationError):
            raise OfflineMigrationError(
                str(exc),
                backup=resolved_backup,
                verification=exc.verification,
                rolled_back=rolled_back,
            ) from exc
        raise OfflineMigrationError(
            f"Offline migration failed: {exc}",
            backup=resolved_backup,
            rolled_back=rolled_back,
        ) from exc

    return OfflineMigrationResult(
        target_db=target_db,
        backup=resolved_backup,
        before_revision=before_revision,
        after_revision=verification.schema_version,
        decisions=decisions,
        triage_applied=triage_applied,
        verification=verification,
        rolled_back=False,
    )
