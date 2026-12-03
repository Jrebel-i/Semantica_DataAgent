"""Tests for Ticket #513: pre-migration eval-token triage, offline migration, attribution verification, and rollback drill."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from semantica_dataagent import cli
from semantica_dataagent.db import (
    QueryAudit,
    RevokedCredentialDigest,
    digest,
    sessions,
)
from semantica_dataagent.legacy_migration import (
    LEGACY_ADMIN_EXPECTED_PERMISSIONS,
    LEGACY_MEMBER_EXPECTED_PERMISSIONS,
    OfflineMigrationError,
    apply_eval_triage,
    capture_pre_migration_snapshot,
    load_triage_manifest,
    restore_database_backup,
    run_offline_migration,
    verify_migrated_database,
    write_triage_manifest,
)
from semantica_dataagent.permissions import (
    effective_permissions,
    evaluate,
)


def _alembic_config(db_path: Path) -> Config:
    cfg = Config()
    cfg.set_main_option(
        "script_location",
        str(Path(cli.__file__).resolve().parent / "migrations"),
    )
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg


def _schema_version(db_path: Path) -> str | None:
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    return str(row[0]) if row else None


def _assert_single_alembic_head(cfg: Config) -> None:
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1, heads


def _current_alembic_head(cfg: Config) -> str:
    _assert_single_alembic_head(cfg)
    current_head = ScriptDirectory.from_config(cfg).get_current_head()
    assert current_head is not None
    return current_head


def _build_realistic_0054_fixture(tmp_path: Path, fernet_key: str) -> dict:
    """Create a realistic pre-0055 (revision 0054) SQLite DB + source git repo."""
    db_path = tmp_path / "legacy_0054.db"
    command.upgrade(_alembic_config(db_path), "0054")

    fernet = Fernet(fernet_key.encode())
    secrets_map = {
        "tok-admin-1": "secret-alice-admin-1",
        "tok-admin-2": "secret-alice-admin-2",
        "tok-bob-1": "secret-bob-active",
        "tok-bob-2": "secret-bob-revoked",
        "tok-human-evalname": "secret-human-eval-reviewer",
        "tok-eval-orphan-confirmed": "secret-eval-orphan-a1b2c3d4",
        "tok-eval-orphan-unconfirmed": "secret-eval-orphan-deadbeef",
    }

    with sqlite3.connect(db_path) as conn:
        # Projects: default (already seeded by 0027), plus sales (warehouse) and docs (document)
        conn.execute(
            "INSERT OR IGNORE INTO projects (id, name, type, status, created_at) "
            "VALUES ('default', '业务数据', 'warehouse', 'active', '2026-01-01 00:00:00')"
        )
        conn.execute(
            "INSERT INTO projects (id, name, type, status, created_at) "
            "VALUES ('sales', '销售数仓', 'warehouse', 'active', '2026-01-02 00:00:00')"
        )
        conn.execute(
            "INSERT INTO projects (id, name, type, status, created_at) "
            "VALUES ('docs', '平台文档', 'document', 'active', '2026-01-03 00:00:00')"
        )

        # Legacy tokens: same-name admins, same-name users (one revoked), human with eval-like name,
        # and two orphan eval tokens left by the old remove_token() PK bug
        legacy_tokens = [
            (
                digest(secrets_map["tok-admin-1"]),
                "Alice",
                "admin",
                "tok-admin-1",
                "2026-01-01 00:00:00",
                "2026-02-01 00:00:00",
                0,
            ),
            (
                digest(secrets_map["tok-admin-2"]),
                "Alice",
                "admin",
                "tok-admin-2",
                "2026-01-02 00:00:00",
                "2026-02-02 00:00:00",
                0,
            ),
            (
                digest(secrets_map["tok-bob-1"]),
                "Bob",
                "user",
                "tok-bob-1",
                "2026-01-03 00:00:00",
                "2026-02-03 00:00:00",
                0,
            ),
            (
                digest(secrets_map["tok-bob-2"]),
                "Bob",
                "user",
                "tok-bob-2",
                "2026-01-04 00:00:00",
                "2026-01-10 00:00:00",
                1,  # revoked human
            ),
            (
                digest(secrets_map["tok-human-evalname"]),
                "eval-reviewer",
                "user",
                "tok-human-evalname",
                "2026-01-05 00:00:00",
                "2026-02-04 00:00:00",
                0,
            ),
            (
                digest(secrets_map["tok-eval-orphan-confirmed"]),
                "eval-a1b2c3d4",
                "user",
                "tok-eval-orphan-confirmed",
                "2026-01-06 00:00:00",
                "2026-01-06 00:05:00",
                0,  # active orphan left by broken remove_token()
            ),
            (
                digest(secrets_map["tok-eval-orphan-unconfirmed"]),
                "eval-deadbeef",
                "user",
                "tok-eval-orphan-unconfirmed",
                "2026-01-07 00:00:00",
                None,
                0,  # active orphan left unconfirmed by admin
            ),
        ]
        conn.executemany(
            "INSERT INTO tokens (digest, name, role, id, created_at, last_used_at, revoked) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            legacy_tokens,
        )

        # Project memberships (note: orphan eval tokens have 0 project_members!)
        conn.executemany(
            "INSERT INTO project_members (project_id, token_id, role) VALUES (?, ?, ?)",
            [
                ("default", "tok-bob-1", "member"),
                ("sales", "tok-bob-1", "admin"),
                ("docs", "tok-bob-1", "member"),
                ("sales", "tok-bob-2", "member"),
                ("default", "tok-human-evalname", "member"),
            ],
        )

        # 1. Conversations + turns (including online and eval turns)
        conn.executemany(
            "INSERT INTO conversations "
            "(id, owner_id, project_id, title, agent, provider_id, model, created_at, updated_at, resumable) "
            "VALUES (?, ?, ?, ?, 'pi', 'prov-1', 'model-1', '2026-01-10', '2026-01-10', 1)",
            [
                ("conv-alice-1", "tok-admin-1", "default", "Alice-1 私密会话"),
                ("conv-alice-2", "tok-admin-2", "default", "Alice-2 私密会话"),
                ("conv-bob-1", "tok-bob-1", "default", "Bob 业务问数"),
                ("conv-human-eval", "tok-human-evalname", "default", "评审员人工会话"),
                (
                    "conv-eval-orphan",
                    "tok-eval-orphan-confirmed",
                    "default",
                    "评测残留会话",
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO turns "
            "(conversation_id, sequence, question, source, status, answer, sql, citations, started_at) "
            "VALUES (?, 1, ?, ?, 'completed', '回答', '[]', '[]', '2026-01-10')",
            [
                ("conv-alice-1", "Alice-1 问题", "online"),
                ("conv-alice-2", "Alice-2 问题", "online"),
                ("conv-bob-1", "Bob 问题", "online"),
                ("conv-human-eval", "人工复核问题", "online"),
                ("conv-eval-orphan", "评测问题", "eval"),
            ],
        )

        # 2. Conversation shares
        conn.execute(
            "INSERT INTO conversation_shares (id, conversation_id, owner_id, created_at) "
            "VALUES ('share-bob-1', 'conv-bob-1', 'tok-bob-1', '2026-01-11 00:00:00')"
        )

        # 3. Query executions & query audit (including eval orphan & scheduler audit)
        conn.execute(
            "INSERT INTO query_executions "
            "(id, owner_id, conversation_id, turn_id, plan_data, sql, status, row_count, elapsed_ms, created_at) "
            "VALUES ('qexec-bob-1', 'tok-bob-1', 'conv-bob-1', 3, '{\"project_id\":\"default\"}', "
            "'SELECT 1', 'succeeded', 1, 15, '2026-01-11 00:00:00')"
        )
        conn.executemany(
            "INSERT INTO query_audit (id, owner_id, sql, status, kind, project_id, elapsed_ms, created_at) "
            "VALUES (?, ?, 'SELECT 1', 'succeeded', ?, 'default', 12, '2026-01-11 00:00:00')",
            [
                ("qaudit-bob-1", "tok-bob-1", "query"),
                ("qaudit-eval-1", "tok-eval-orphan-confirmed", "mcp"),
                (
                    "qaudit-sched-1",
                    "discovery-scheduler",
                    "discovery_history_service_account",
                ),
            ],
        )

        # 4. User default agents
        conn.execute(
            "INSERT INTO user_agent_defaults (owner_id, agent_profile_id, provider_id, model, updated_at) "
            "VALUES ('tok-bob-1', 'prof-1', 'prov-1', 'model-1', '2026-01-12 00:00:00')"
        )

        # 5. Personal DTB tokens
        conn.executemany(
            "INSERT INTO personal_dtb_tokens (owner_id, encrypted_token) VALUES (?, ?)",
            [
                ("tok-bob-1", fernet.encrypt(b"bob-dtb-key").decode()),
                ("tok-human-evalname", fernet.encrypt(b"reviewer-dtb-key").decode()),
            ],
        )

        # 6. Skill secrets & skill audit
        conn.execute(
            "INSERT INTO skill_secrets (owner_id, project_id, skill_name, secret_name, ciphertext) "
            "VALUES ('tok-bob-1', 'default', 'my-skill', 'API_KEY', ?)",
            (fernet.encrypt(b"bob-skill-secret").decode(),),
        )
        conn.execute(
            "INSERT INTO skill_audit (actor_id, action, skill_name, created_at) "
            "VALUES ('tok-admin-1', 'upload', 'my-skill', '2026-01-12 00:00:00')"
        )

        # 7. Correction proposals & knowledge gaps
        conn.execute(
            "INSERT INTO correction_proposals "
            "(id, project_id, owner_id, target, patch, original, diff, reason, status, "
            "reviewer_id, reviewer_name, created_at) "
            "VALUES ('prop-1', 'default', 'tok-bob-1', 'document:k/a.md', 'new', 'old', 'diff', "
            "'口径更正', 'approved', 'tok-admin-1', 'Alice', '2026-01-13 00:00:00')"
        )
        conn.execute(
            "INSERT INTO knowledge_gaps "
            "(id, project_id, owner_id, question, missing, status, reviewer_id, reviewer_name, created_at) "
            "VALUES ('gap-1', 'default', 'tok-bob-1', '什么是GMV?', '缺少口径文档', 'confirmed', "
            "'tok-admin-1', 'Alice', '2026-01-13 00:00:00')"
        )

        # 8. Builds, pending upload builds, project audit
        conn.executemany(
            "INSERT INTO builds (project_id, status, started_at, finished_at, counts, triggered_by) "
            "VALUES (?, 'succeeded', '2026-01-14T00:00:00Z', '2026-01-14T00:01:00Z', '{}', ?)",
            [
                ("default", "Alice"),
                ("sales", "upload"),
                ("default", "schedule"),
            ],
        )
        conn.execute(
            "INSERT INTO project_pending_builds (project_id, due_at, requested_by, requested_at) "
            "VALUES ('sales', '2026-01-15T00:01:00Z', 'Bob', '2026-01-15T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO project_audit (project_id, actor_id, actor_name, action, detail, created_at) "
            "VALUES ('sales', 'tok-admin-1', 'Alice', 'member_add', '{\"token_id\":\"tok-bob-1\"}', '2026-01-14 00:00:00')"
        )

        # 9. Background runs (manual + scheduled)
        conn.executemany(
            "INSERT INTO discovery_runs (id, project_id, status, created_by, trigger_type, started_at, created_at) "
            "VALUES (?, 'sales', 'succeeded', ?, ?, '2026-01-15 00:00:00', '2026-01-15 00:00:00')",
            [
                ("disc-manual", "tok-bob-1", "manual"),
                ("disc-sched", None, "scheduled"),
            ],
        )
        conn.executemany(
            "INSERT INTO evolution_runs (id, project_id, status, created_by, trigger_type, started_at, created_at) "
            "VALUES (?, 'default', 'succeeded', ?, ?, '2026-01-15 00:00:00', '2026-01-15 00:00:00')",
            [
                ("evo-manual", "tok-admin-1", "manual"),
                ("evo-sched", None, "scheduled"),
            ],
        )
        conn.commit()

    # 10. Source upload Git repo authored by Alice and Bob
    source_repo = tmp_path / "source-repo"
    source_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=source_repo, check=True)
    for author, filename, content in (
        ("Alice", "a.md", "# Doc A\n"),
        ("Bob", "b.md", "# Doc B\n"),
    ):
        (source_repo / filename).write_text(content, encoding="utf-8")
        subprocess.run(["git", "add", filename], cwd=source_repo, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                f"user.name={author}",
                "-c",
                f"user.email={author.lower()}@example.com",
                "commit",
                "-qm",
                f"upload {filename}",
            ],
            cwd=source_repo,
            check=True,
        )

    return {
        "db_path": db_path,
        "source_repo": source_repo,
        "secrets": secrets_map,
    }


def test_triage_candidate_detection_treats_name_as_hint_only(tmp_path: Path):
    fernet_key = Fernet.generate_key().decode()
    fixture = _build_realistic_0054_fixture(tmp_path, fernet_key)
    command.upgrade(_alembic_config(fixture["db_path"]), "0058")
    db_path = fixture["db_path"]

    manifest_path = tmp_path / "triage.json"
    manifest = write_triage_manifest(db_path, manifest_path)
    assert manifest["source_db_revision"] == "0058"
    assert manifest["total_tokens"] == 7
    assert manifest["candidate_count"] == 3

    by_id = {c["token_id"]: c for c in manifest["candidates"]}
    assert set(by_id) == {
        "tok-eval-orphan-confirmed",
        "tok-eval-orphan-unconfirmed",
        "tok-human-evalname",
    }
    # All candidates default to unconfirmed so admin must confirm
    assert all(c["decision"] == "unconfirmed" for c in by_id.values())

    # Orphan eval token with eval-only turn gets eval suggestion
    orphan = by_id["tok-eval-orphan-confirmed"]
    assert "eval_temporary_name_pattern" in orphan["signals"]
    assert "no_project_members_orphan" in orphan["signals"]
    assert "eval_only_turns" in orphan["signals"]
    assert orphan["suggested_decision"] == "eval"

    # Human with eval-like name carries human evidence and suggests human
    human_eval = by_id["tok-human-evalname"]
    assert "eval_name_hint" in human_eval["signals"]
    assert "has_online_turns" in human_eval["signals"]
    assert "has_personal_settings" in human_eval["signals"]
    assert human_eval["suggested_decision"] == "human"

    # Same-name humans flagged explicitly as never-auto-merge
    same_names = {g["name"]: g for g in manifest["same_name_groups"]}
    assert sorted(same_names["Alice"]["token_ids"]) == ["tok-admin-1", "tok-admin-2"]
    assert sorted(same_names["Bob"]["token_ids"]) == ["tok-bob-1", "tok-bob-2"]
    assert same_names["Alice"]["merge_policy"] == "never_merge_auto"

    # Plaintext secrets never appear in manifest
    text = manifest_path.read_text(encoding="utf-8")
    for secret in fixture["secrets"].values():
        assert secret not in text

    # Round-trip load
    loaded = load_triage_manifest(manifest_path)
    assert loaded == {
        "tok-eval-orphan-confirmed": "unconfirmed",
        "tok-eval-orphan-unconfirmed": "unconfirmed",
        "tok-human-evalname": "unconfirmed",
    }


def test_offline_migration_isolated_drill_live_auth_legacy_permissions_and_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fernet_key = Fernet.generate_key().decode()
    fixture = _build_realistic_0054_fixture(tmp_path, fernet_key)
    command.upgrade(_alembic_config(fixture["db_path"]), "0058")
    source_db = fixture["db_path"]
    source_repo = fixture["source_repo"]
    secrets_map = fixture["secrets"]
    cfg = _alembic_config(source_db)
    current_head = _current_alembic_head(cfg)

    # Step 1: Generate triage manifest via CLI and simulate admin confirmation
    manifest_path = tmp_path / "triage.json"
    assert (
        cli.main(
            ["migrate-triage", "--db", str(source_db), "--output", str(manifest_path)]
        )
        == 0
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in manifest["candidates"]:
        if entry["token_id"] == "tok-eval-orphan-confirmed":
            entry["decision"] = "eval"
        elif entry["token_id"] == "tok-human-evalname":
            entry["decision"] = "human"
        # Leave tok-eval-orphan-unconfirmed as "unconfirmed"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    # Step 2: Rehearse on isolated copy via CLI — source DB must stay untouched at 0058
    isolated_db = tmp_path / "isolated_upgrade.db"
    isolated_backup = tmp_path / "isolated.bak"
    assert (
        cli.main(
            [
                "migrate-offline",
                "--db",
                str(source_db),
                "--isolated-copy",
                str(isolated_db),
                "--triage-manifest",
                str(manifest_path),
                "--backup",
                str(isolated_backup),
                "--source-dir",
                str(source_repo),
            ]
        )
        == 0
    )
    assert _schema_version(source_db) == "0058"
    assert _schema_version(isolated_backup) == "0058"
    assert _schema_version(isolated_db) == current_head

    # Read-only CLI verify passes on isolated copy
    assert (
        cli.main(
            [
                "migrate-verify",
                "--db",
                str(isolated_db),
                "--triage-manifest",
                str(manifest_path),
                "--source-dir",
                str(source_repo),
            ]
        )
        == 0
    )

    # Step 3: Write-drain check blocks migration when an active writer holds a lock
    blocker = sqlite3.connect(str(source_db), timeout=1.0, isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        with pytest.raises(OfflineMigrationError, match="write-drained"):
            run_offline_migration(
                source_db,
                triage_decisions=load_triage_manifest(manifest_path),
                source_dirs=[source_repo],
            )
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()
    assert _schema_version(source_db) == "0058"

    # Step 4: Execute offline production migration once write-drained
    prod_backup = tmp_path / "prod_0058.bak"
    result = run_offline_migration(
        source_db,
        triage_decisions=load_triage_manifest(manifest_path),
        backup_path=prod_backup,
        source_dirs=[source_repo],
    )
    assert result.before_revision == "0058"
    assert result.after_revision == current_head
    assert result.verification.ok
    assert result.triage_applied["eval"] == ["tok-eval-orphan-confirmed"]
    assert result.triage_applied["unconfirmed"] == ["tok-eval-orphan-unconfirmed"]

    # Step 5: Boot real FastAPI app on migrated DB and verify every live behavior
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(source_db))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", fernet_key)
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    from semantica_dataagent.app import app

    def h(tok: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {tok}"}

    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        # Same-name Alice admins are NOT merged and see isolated personal conversations
        me_a1 = c.get("/api/v1/me", headers=h(secrets_map["tok-admin-1"]))
        me_a2 = c.get("/api/v1/me", headers=h(secrets_map["tok-admin-2"]))
        assert me_a1.status_code == 200 and me_a2.status_code == 200
        assert me_a1.json()["user_id"] == "tok-admin-1"
        assert me_a2.json()["user_id"] == "tok-admin-2"
        assert me_a1.json()["name"] == me_a2.json()["name"] == "Alice"
        convs_a1 = [
            row["id"]
            for row in c.get(
                "/api/v1/conversations", headers=h(secrets_map["tok-admin-1"])
            ).json()
        ]
        convs_a2 = [
            row["id"]
            for row in c.get(
                "/api/v1/conversations", headers=h(secrets_map["tok-admin-2"])
            ).json()
        ]
        assert convs_a1 == ["conv-alice-1"]
        assert convs_a2 == ["conv-alice-2"]

        # Active Bob keeps original ID, conversations, personal DTB token, and shares
        me_bob = c.get("/api/v1/me", headers=h(secrets_map["tok-bob-1"]))
        assert me_bob.status_code == 200 and me_bob.json()["user_id"] == "tok-bob-1"
        bob_convs = c.get(
            "/api/v1/conversations", headers=h(secrets_map["tok-bob-1"])
        ).json()
        assert [row["id"] for row in bob_convs] == ["conv-bob-1"]
        assert (
            c.get("/api/v1/me/dtb-token", headers=h(secrets_map["tok-bob-1"])).json()[
                "configured"
            ]
            is True
        )

        # Revoked Bob migrated as disabled -> 401
        assert (
            c.get("/api/v1/me", headers=h(secrets_map["tok-bob-2"])).status_code == 401
        )

        # Human with eval-like name (confirmed human) stays active with personal settings intact
        me_he = c.get("/api/v1/me", headers=h(secrets_map["tok-human-evalname"]))
        assert (
            me_he.status_code == 200 and me_he.json()["user_id"] == "tok-human-evalname"
        )
        assert (
            c.get(
                "/api/v1/me/dtb-token", headers=h(secrets_map["tok-human-evalname"])
            ).json()["configured"]
            is True
        )

        # Unconfirmed candidate migrated as disabled -> 401, still reviewable/restorable in users
        assert (
            c.get(
                "/api/v1/me", headers=h(secrets_map["tok-eval-orphan-unconfirmed"])
            ).status_code
            == 401
        )
        unconfirmed_user = c.get(
            "/api/v1/admin/users/tok-eval-orphan-unconfirmed",
            headers=h(secrets_map["tok-admin-1"]),
        )
        assert unconfirmed_user.status_code == 200
        assert unconfirmed_user.json()["status"] == "disabled"

        # Confirmed eval orphan: removed from users, in revoked_credential_digests,
        # rejected 401 on REST & MCP with 401 attribution to original token_id
        assert (
            c.get(
                "/api/v1/admin/users/tok-eval-orphan-confirmed",
                headers=h(secrets_map["tok-admin-1"]),
            ).status_code
            == 404
        )
        assert (
            c.get(
                "/api/v1/me", headers=h(secrets_map["tok-eval-orphan-confirmed"])
            ).status_code
            == 401
        )
        mcp_rejected = c.post(
            "/mcp/",
            headers={
                **h(secrets_map["tok-eval-orphan-confirmed"]),
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert mcp_rejected.status_code == 401

        with sessions()() as db:
            revoked_rec = db.get(
                RevokedCredentialDigest,
                digest(secrets_map["tok-eval-orphan-confirmed"]),
            )
            assert revoked_rec is not None
            assert revoked_rec.user_id == "tok-eval-orphan-confirmed"
            audit_401 = (
                db.query(QueryAudit)
                .filter_by(owner_id="tok-eval-orphan-confirmed", status="rejected_401")
                .all()
            )
            assert len(audit_401) == 1

            # Legacy project roles preserve prior effective permissions
            bob_default_perms = effective_permissions(db, "tok-bob-1", "default")
            assert LEGACY_MEMBER_EXPECTED_PERMISSIONS <= bob_default_perms
            assert "member.manage" not in bob_default_perms
            assert evaluate(
                db, "tok-bob-1", "sql.execute", "default", project_type="warehouse"
            ).allowed
            assert evaluate(
                db, "tok-bob-1", "result.download", "default", project_type="warehouse"
            ).allowed
            assert evaluate(
                db,
                "tok-bob-1",
                "conversation.share",
                "default",
                project_type="warehouse",
            ).allowed
            # Project type gate still applies on document project
            doc_sql = evaluate(
                db, "tok-bob-1", "sql.execute", "docs", project_type="document"
            )
            assert not doc_sql.allowed and doc_sql.status_code == 422

            bob_sales_perms = effective_permissions(db, "tok-bob-1", "sales")
            assert LEGACY_ADMIN_EXPECTED_PERMISSIONS <= bob_sales_perms
            assert "user.manage" not in bob_sales_perms

        # Brand-new user created after migration gets ONLY preset defaults (no sql/download/share)
        new_member = c.post(
            "/api/v1/admin/users",
            headers=h(secrets_map["tok-admin-1"]),
            json={
                "name": "NewUser",
                "role": "user",
                "projects": [
                    {"project_id": "default", "role": "member"},
                    {"project_id": "sales", "role": "admin"},
                ],
            },
        )
        assert new_member.status_code == 201, new_member.text
        new_uid = new_member.json()["id"]
        with sessions()() as db:
            new_default_perms = effective_permissions(db, new_uid, "default")
            assert "project.read" in new_default_perms
            assert "sql.execute" not in new_default_perms
            assert "result.download" not in new_default_perms
            assert "conversation.share" not in new_default_perms
            new_sales_perms = effective_permissions(db, new_uid, "sales")
            assert "member.manage" in new_sales_perms
            assert "datasource.manage" not in new_sales_perms
            assert "sql.execute" not in new_sales_perms

        # Removing migrated member cleans up both preset and legacy compat bindings
        rm = c.delete(
            "/api/v1/projects/sales/members/tok-bob-1",
            headers=h(secrets_map["tok-admin-1"]),
        )
        assert rm.status_code == 204, rm.text
        with sessions()() as db:
            assert effective_permissions(db, "tok-bob-1", "sales") == frozenset()

    # Re-applying Alembic upgrade and triage is idempotent
    command.upgrade(_alembic_config(source_db), "head")
    apply_eval_triage(source_db, load_triage_manifest(manifest_path))


def test_offline_migration_rollback_drill_and_last_admin_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fernet_key = Fernet.generate_key().decode()
    fixture = _build_realistic_0054_fixture(tmp_path, fernet_key)
    command.upgrade(_alembic_config(fixture["db_path"]), "0058")
    db_path = fixture["db_path"]
    source_repo = fixture["source_repo"]
    baseline_before = capture_pre_migration_snapshot(db_path)
    cfg = _alembic_config(db_path)
    current_head = _current_alembic_head(cfg)

    # 1. Attempting to triage ALL active admins away aborts and rolls back automatically
    bad_decisions = {
        "tok-admin-1": "eval",
        "tok-admin-2": "unconfirmed",
    }
    backup_bad = tmp_path / "bad_admin.bak"
    with pytest.raises(OfflineMigrationError, match="active platform admin") as raised:
        run_offline_migration(
            db_path,
            triage_decisions=bad_decisions,
            backup_path=backup_bad,
            rollback_on_failure=True,
        )
    assert raised.value.rolled_back is True
    assert _schema_version(db_path) == "0058"
    assert capture_pre_migration_snapshot(db_path) == baseline_before

    # 2. Simulate post-migration verification failure (unresolved source repo author) -> auto-rollback
    rogue_repo = tmp_path / "rogue-source"
    rogue_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=rogue_repo, check=True)
    (rogue_repo / "x.md").write_text("# x\n", encoding="utf-8")
    subprocess.run(["git", "add", "x.md"], cwd=rogue_repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=UnknownGhostAuthor",
            "-c",
            "user.email=ghost@example.com",
            "commit",
            "-qm",
            "ghost upload",
        ],
        cwd=rogue_repo,
        check=True,
    )
    backup_fail = tmp_path / "verify_fail.bak"
    with pytest.raises(OfflineMigrationError, match="UnknownGhostAuthor") as raised:
        run_offline_migration(
            db_path,
            triage_decisions={"tok-eval-orphan-confirmed": "eval"},
            backup_path=backup_fail,
            rollback_on_failure=True,
            source_dirs=[rogue_repo],
        )
    assert raised.value.rolled_back is True
    assert raised.value.verification is not None
    assert not raised.value.verification.ok
    assert _schema_version(db_path) == "0058"
    assert capture_pre_migration_snapshot(db_path) == baseline_before

    # 3. Explicit CLI migrate-rollback restores a successfully migrated DB back to 0058
    backup_ok = tmp_path / "good_pre_0058.bak"
    ok_result = run_offline_migration(
        db_path,
        triage_decisions={
            "tok-eval-orphan-confirmed": "eval",
            "tok-human-evalname": "human",
        },
        backup_path=backup_ok,
        source_dirs=[source_repo],
    )
    assert ok_result.verification.ok
    assert _schema_version(db_path) == current_head

    assert (
        cli.main(["migrate-rollback", "--backup", str(backup_ok), "--db", str(db_path)])
        == 0
    )
    assert _schema_version(db_path) == "0058"
    assert capture_pre_migration_snapshot(db_path) == baseline_before
    # Confirm rollback restores the 0058 table set.
    with sqlite3.connect(db_path) as conn:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "users" in tables
        assert "eval_credentials" in tables
        assert "roles" in tables
        assert "tokens" in tables

    # Helper restore_database_backup rejects missing backup cleanly
    with pytest.raises(OfflineMigrationError):
        restore_database_backup(tmp_path / "nonexistent.bak", db_path)


def test_verify_migrated_database_detects_missing_revoked_digest_or_corrupted_attribution(
    tmp_path: Path,
):
    fernet_key = Fernet.generate_key().decode()
    fixture = _build_realistic_0054_fixture(tmp_path, fernet_key)
    command.upgrade(_alembic_config(fixture["db_path"]), "0058")
    db_path = fixture["db_path"]
    decisions = {
        "tok-eval-orphan-confirmed": "eval",
        "tok-human-evalname": "human",
    }
    baseline = capture_pre_migration_snapshot(db_path)
    result = run_offline_migration(
        db_path,
        triage_decisions=decisions,
        source_dirs=[fixture["source_repo"]],
    )
    ok = verify_migrated_database(
        db_path,
        baseline=baseline,
        decisions=result.decisions,
        source_dirs=[fixture["source_repo"]],
    )
    assert ok.ok

    # Tamper: delete revoked digest for confirmed eval token -> verification must catch it
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "DELETE FROM revoked_credential_digests WHERE user_id = 'tok-eval-orphan-confirmed'"
        )
        conn.commit()
    broken = verify_migrated_database(
        db_path,
        baseline=baseline,
        decisions=result.decisions,
        source_dirs=[fixture["source_repo"]],
    )
    assert not broken.ok
    assert not broken.checks["users_and_triage"]
    assert not broken.checks["attribution_integrity"]
