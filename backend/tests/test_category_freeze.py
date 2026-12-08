"""Acceptance tests for category freezes and the three write-guard primitives."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient


@pytest.fixture
def unbuilt_freeze_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    monkeypatch.setenv("DATAAGENT_AGENT_MODE", "local")
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize
    from semantica_dataagent.db import ProjectSetting, sessions

    token = initialize()
    headers = {"Authorization": f"Bearer {token}"}
    root = tmp_path / "sources"
    with TestClient(app) as client:
        configured = client.put(
            "/api/v1/settings",
            headers=headers,
            json={
                "values": {
                    "source_directory": str(root),
                    "ontology_auto_apply_enabled": "false",
                }
            },
        )
        assert configured.status_code == 200, configured.text
        with sessions().begin() as db:
            db.merge(
                ProjectSetting(project_id="default", key="auto_build", value="false")
            )
        yield client, headers, root


@pytest.fixture
def freeze_env(unbuilt_freeze_env, monkeypatch):
    from semantica_dataagent import migration_snapshots

    monkeypatch.setattr(migration_snapshots, "read_generation_units", lambda *_: [])
    return unbuilt_freeze_env


def _payload(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def _upload(client, headers, target, files, *, replace=False):
    return client.post(
        "/api/v1/source/upload",
        headers=headers,
        json={
            "target": target,
            "files": [
                {"path": name, "content_base64": _payload(data)}
                for name, data in files.items()
            ],
            "replace": replace,
        },
    )


def _head(root: Path) -> str:
    from semantica_dataagent.source_directory import consistent_read, git

    with consistent_read(root) as locked:
        return git(locked, "rev-parse", "HEAD").decode().strip()


def _freeze(client, headers, category, source_commit, *, entries=None):
    return client.post(
        f"/api/v1/projects/default/category-freezes/{category}/freeze",
        headers=headers,
        json={
            "source_commit": source_commit,
            "accepted_entries": entries or [],
        },
    )


def _unfreeze(client, headers, category):
    return client.post(
        f"/api/v1/projects/default/category-freezes/{category}/unfreeze",
        headers=headers,
    )


def _matrix(client, headers):
    response = client.get("/api/v1/projects/default/category-freezes", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _category(matrix, name):
    return next(item for item in matrix["categories"] if item["category"] == name)


def _submit_document(client, headers, path="knowledge/sales/a.md", patch="new\n"):
    return client.post(
        "/api/v1/corrections",
        headers=headers,
        json={
            "target": f"document:{path}",
            "target_kind": "document",
            "patch": patch,
            "reason": "冻结守卫测试",
        },
    )


def _patch_knowledge(monkeypatch):
    from semantica_dataagent import knowledge

    # Make document proposals resolve from the configured source path instead
    # of a graph generation, which this focused test does not build.
    monkeypatch.setattr(knowledge, "existing_refs", lambda refs, project_id=None: set())
    monkeypatch.setattr(knowledge, "read_graph", lambda values: object())
    monkeypatch.setattr(knowledge, "execute", lambda *args: [])


def test_missing_record_is_unfrozen_and_corrupt_record_fails_closed(
    freeze_env, monkeypatch
):
    from semantica_dataagent import source_freeze
    from semantica_dataagent.db import ProjectSetting, sessions

    client, headers, _root = freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "a\n"}).status_code == 200
    )
    assert (
        _upload(client, headers, "knowledge/metrics", {"m.md": "m\n"}).status_code
        == 200
    )

    matrix = _matrix(client, headers)
    assert matrix["frozen_categories"] == []
    assert {item["category"] for item in matrix["categories"]} == {"sales", "metrics"}
    assert all(
        item["state"] == "document_authority" and item["write_locked"] is False
        for item in matrix["categories"]
    )
    assert all(item["build"]["state"] == "unknown" for item in matrix["categories"])
    assert matrix["build"]["auto_build"] is False
    assert matrix["build"]["warning"] == "auto_build_disabled"

    # The fixture intentionally has no record yet, so create the corrupted one.
    with sessions().begin() as db:
        row = db.get(ProjectSetting, ("default", source_freeze.CATEGORY_FREEZE_KEY))
        if row is None:
            db.add(
                ProjectSetting(
                    project_id="default",
                    key=source_freeze.CATEGORY_FREEZE_KEY,
                    value="{not-json",
                )
            )
        else:
            row.value = "{not-json"

    blocked = _upload(client, headers, "knowledge/sales", {"b.md": "b\n"})
    assert blocked.status_code == 409, blocked.text
    detail = blocked.json()["detail"]
    assert detail["code"] == "category_freeze_record_invalid"
    assert detail["project_id"] == "default"
    assert detail["operation"] == "source_upload"
    assert detail["suggested_action"] == "repair_category_freeze_record"
    assert detail["message"]
    assert (
        client.get(
            "/api/v1/projects/default/category-freezes", headers=headers
        ).status_code
        == 409
    )

    with sessions().begin() as db:
        row = db.get(ProjectSetting, ("default", source_freeze.CATEGORY_FREEZE_KEY))
        assert row is not None
        row.value = '{"version":1,"categories":{"sales":{"state":"unknown"}}}'
    invalid_schema = _upload(client, headers, "knowledge/sales", {"b.md": "b\n"})
    assert invalid_schema.status_code == 409, invalid_schema.text
    assert invalid_schema.json()["detail"]["code"] == "category_freeze_record_invalid"
    assert (
        client.get(
            "/api/v1/projects/default/category-freezes", headers=headers
        ).status_code
        == 409
    )

    with sessions().begin() as db:
        db.delete(
            db.get(ProjectSetting, ("default", source_freeze.CATEGORY_FREEZE_KEY))
        )
    assert (
        _upload(client, headers, "knowledge/sales", {"b.md": "b\n"}).status_code == 200
    )


def test_freeze_binds_source_commit_and_recalculates_increment(freeze_env):
    client, headers, root = freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "one\n"}).status_code
        == 200
    )
    first = _head(root)

    frozen = _freeze(client, headers, "sales", first, entries=["document:sales/a.md"])
    assert frozen.status_code == 200, frozen.text
    body = frozen.json()
    assert body["state"] == "frozen"
    assert body["source_commit"] == first
    assert body["reviewed_source_commit"] == first
    assert body["accepted_entries"] == ["document:sales/a.md"]
    assert body["write_locked"] is True
    assert body["increment"]["recalculated"] is False
    assert body["increment"]["commit_count"] == 0
    assert body["document_tree"]
    assert body["frozen_at"].endswith("Z")
    assert body["build_at_freeze"]["generation"] is not None
    assert body["build_at_freeze"]["auto_build"] is False
    assert body["build_at_freeze"]["warning"] == "auto_build_disabled"

    matrix = _matrix(client, headers)
    assert _category(matrix, "sales")["source_commit"] == first
    assert matrix["frozen_categories"] == ["sales"]

    assert _unfreeze(client, headers, "sales").json()["state"] == "document_authority"
    repeated_unfreeze = _unfreeze(client, headers, "sales")
    assert repeated_unfreeze.status_code == 200
    assert repeated_unfreeze.json()["state"] == "document_authority"
    assert repeated_unfreeze.json()["write_locked"] is False
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "two\n"}).status_code
        == 200
    )
    second = _head(root)
    assert second != first

    recalculated = _freeze(client, headers, "sales", first)
    assert recalculated.status_code == 200, recalculated.text
    body = recalculated.json()
    assert body["source_commit"] == second
    assert body["reviewed_source_commit"] == first
    assert body["increment"]["recalculated"] is True
    assert body["increment"]["commit_count"] == 1
    assert body["increment"]["category_paths"] == ["knowledge/sales/a.md"]

    repeated = _freeze(client, headers, "sales", first)
    assert repeated.status_code == 200
    assert repeated.json()["frozen_at"] == body["frozen_at"]
    assert repeated.json()["source_commit"] == second


def test_refreeze_reports_source_advanced_after_freeze(freeze_env):
    client, headers, root = freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "one\n"}).status_code
        == 200
    )
    first = _head(root)
    assert _freeze(client, headers, "sales", first).status_code == 200

    assert (
        _upload(client, headers, "knowledge/metrics", {"m.md": "m\n"}).status_code
        == 200
    )
    advanced = _head(root)
    assert advanced != first

    repeated = _freeze(client, headers, "sales", first)
    assert repeated.status_code == 409, repeated.text
    assert repeated.json()["detail"] == {
        "code": "category_freeze_source_advanced",
        "category": "sales",
        "state": "frozen",
        "source_commit": first,
        "current_source_commit": advanced,
        "suggested_action": "unfreeze_category_first",
    }

    assert _unfreeze(client, headers, "sales").status_code == 200
    refreshed = _freeze(client, headers, "sales", first)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["source_commit"] == advanced
    assert refreshed.json()["increment"]["recalculated"] is True
    assert refreshed.json()["increment"]["commit_count"] == 1


def test_freeze_rejects_category_not_committed_in_head(freeze_env):
    client, headers, root = freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "one\n"}).status_code
        == 200
    )
    commit = _head(root)
    untracked = root / "knowledge" / "untracked"
    untracked.mkdir(parents=True)
    (untracked / "u.md").write_text("u\n", encoding="utf-8")

    frozen = _freeze(client, headers, "untracked", commit)
    assert frozen.status_code == 409, frozen.text
    assert "not committed" in frozen.json()["detail"]


def test_structured_authority_blocks_writes_until_explicit_transition(freeze_env):
    from semantica_dataagent import source_freeze
    from semantica_dataagent.db import ProjectSetting, sessions

    client, headers, root = freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "one\n"}).status_code
        == 200
    )
    commit = _head(root)
    assert _freeze(client, headers, "sales", commit).status_code == 200

    with sessions().begin() as db:
        row = db.get(ProjectSetting, ("default", source_freeze.CATEGORY_FREEZE_KEY))
        assert row is not None
        store = source_freeze._CategoryFreezeStore.model_validate_json(row.value)
        store.categories["sales"].state = "structured_authority"
        row.value = store.model_dump_json()

    matrix = _matrix(client, headers)
    assert _category(matrix, "sales")["state"] == "structured_authority"
    assert _category(matrix, "sales")["write_locked"] is True
    assert matrix["frozen_categories"] == ["sales"]
    assert (
        client.get(
            "/api/v1/source/file",
            headers=headers,
            params={"path": "knowledge/sales/a.md"},
        ).status_code
        == 200
    )

    blocked = _upload(client, headers, "knowledge/sales", {"a.md": "two\n"})
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"] == {
        "code": "category_structured_authority",
        "category": "sales",
        "state": "structured_authority",
        "source_commit": commit,
        "reviewed_source_commit": commit,
        "operation": "source_upload",
        "paths": ["knowledge/sales/a.md"],
        "suggested_action": "open_structured_authority_change_request",
    }

    unfreeze = _unfreeze(client, headers, "sales")
    assert unfreeze.status_code == 409, unfreeze.text
    assert unfreeze.json()["detail"]["code"] == "category_structured_authority"
    assert unfreeze.json()["detail"]["suggested_action"] == (
        "open_structured_authority_change_request"
    )


def test_frozen_write_rejection_has_complete_detail_and_reads_stay_open(freeze_env):
    from semantica_dataagent.source_directory import repository, upload

    client, headers, root = freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "one\n"}).status_code
        == 200
    )
    commit = _head(root)
    assert _freeze(client, headers, "sales", commit).status_code == 200

    blocked = _upload(client, headers, "knowledge/sales", {"a.md": "two\n"})
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"] == {
        "code": "category_frozen",
        "category": "sales",
        "state": "frozen",
        "source_commit": commit,
        "reviewed_source_commit": commit,
        "operation": "source_upload",
        "paths": ["knowledge/sales/a.md"],
        "suggested_action": "unfreeze_category",
    }

    replacement = _upload(
        client, headers, "knowledge/sales", {"c.md": "three\n"}, replace=True
    )
    assert replacement.status_code == 409
    assert replacement.json()["detail"]["paths"] == ["knowledge/sales/c.md"]

    from semantica_dataagent.source_freeze import CategoryFrozenError

    with repository(root) as locked, pytest.raises(CategoryFrozenError) as excinfo:
        upload(locked, "knowledge/sales", {"c.md": b"three\n"}, True, "admin")
    detail = excinfo.value.detail
    assert detail["code"] == "category_frozen"
    assert detail["paths"] == ["knowledge/sales/a.md", "knowledge/sales/c.md"]
    assert (root / "knowledge/sales/a.md").read_text() == "one\n"

    read = client.get(
        "/api/v1/source/file",
        headers=headers,
        params={"path": "knowledge/sales/a.md"},
    )
    assert read.status_code == 200, read.text
    assert read.json()["content"] == "one\n"
    preview = client.post(
        "/api/v1/source/upload/preview",
        headers=headers,
        json={
            "target": "knowledge/sales",
            "files": [{"path": "a.md", "content_base64": _payload("next\n")}],
        },
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["write_lock"] == {
        "code": "category_frozen",
        "source_commit": commit,
    }

    assert _unfreeze(client, headers, "sales").status_code == 200
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "next\n"}).status_code
        == 200
    )
    replaced = _upload(
        client, headers, "knowledge/sales", {"c.md": "replacement\n"}, replace=True
    )
    assert replaced.status_code == 200, replaced.text
    assert not (root / "knowledge/sales/a.md").exists()
    assert (root / "knowledge/sales/c.md").read_text() == "replacement\n"


def test_historical_ticket_post_patch_delete_are_guarded(freeze_env, monkeypatch):
    from semantica_dataagent import eval_questions

    monkeypatch.setattr(
        eval_questions,
        "validate_sql_if_available",
        lambda *args, **kwargs: (True, None),
    )
    client, headers, root = freeze_env
    created = client.post(
        "/api/v1/historical-tickets",
        headers=headers,
        json={
            "title": "冻结守卫历史工单",
            "caliber": "只统计中国区",
            "reference_sql": "SELECT COUNT(1) FROM dm.dm_freeze_tbl WHERE region = 'CN'",
            "dialect": "doris",
        },
    )
    assert created.status_code == 201, created.text
    slug = created.json()["slug"]
    commit = _head(root)
    assert _freeze(client, headers, "historical-tickets", commit).status_code == 200

    post = client.post(
        "/api/v1/historical-tickets",
        headers=headers,
        json={
            "title": "冻结后新增工单",
            "reference_sql": "SELECT COUNT(1) FROM dm.dm_other_tbl",
            "dialect": "doris",
        },
    )
    assert post.status_code == 409, post.text
    assert post.json()["detail"]["category"] == "historical-tickets"
    assert post.json()["detail"]["operation"] == "source_upload"
    assert post.json()["detail"]["source_commit"] == commit

    patched = client.patch(
        f"/api/v1/historical-tickets/{slug}",
        headers=headers,
        json={"caveats": "冻结后修改"},
    )
    assert patched.status_code == 409, patched.text
    assert patched.json()["detail"]["operation"] == "source_upload"

    deleted = client.delete(f"/api/v1/historical-tickets/{slug}", headers=headers)
    assert deleted.status_code == 409, deleted.text
    assert deleted.json()["detail"] == {
        "code": "category_frozen",
        "category": "historical-tickets",
        "state": "frozen",
        "source_commit": commit,
        "reviewed_source_commit": commit,
        "operation": "source_delete",
        "paths": [f"knowledge/historical-tickets/{slug}.md"],
        "suggested_action": "unfreeze_category",
    }

    listed = client.get("/api/v1/historical-tickets", headers=headers)
    assert listed.status_code == 200
    assert [item["slug"] for item in listed.json()["items"]] == [slug]
    assert listed.json().get("write_lock", {}).get("code") == "category_frozen"
    assert listed.json()["write_lock"]["source_commit"] == commit

    assert _unfreeze(client, headers, "historical-tickets").status_code == 200
    created_after_unfreeze = client.post(
        "/api/v1/historical-tickets",
        headers=headers,
        json={
            "title": "解冻后新增工单",
            "reference_sql": "SELECT COUNT(1) FROM dm.dm_after_unfreeze",
            "dialect": "doris",
        },
    )
    assert created_after_unfreeze.status_code == 201, created_after_unfreeze.text
    created_slug = created_after_unfreeze.json()["slug"]
    assert (
        client.patch(
            f"/api/v1/historical-tickets/{slug}",
            headers=headers,
            json={"caveats": "解冻后修改"},
        ).status_code
        == 200
    )
    assert (
        client.delete(f"/api/v1/historical-tickets/{slug}", headers=headers).status_code
        == 204
    )
    assert (
        client.delete(
            f"/api/v1/historical-tickets/{created_slug}", headers=headers
        ).status_code
        == 204
    )


def test_proposal_submit_reject_and_retry_stay_open_while_frozen(
    freeze_env, monkeypatch
):
    client, headers, root = freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "old\n"}).status_code
        == 200
    )
    assert (
        _upload(client, headers, "knowledge/sales", {"b.md": "old b\n"}).status_code
        == 200
    )
    _patch_knowledge(monkeypatch)
    commit = _head(root)
    assert _freeze(client, headers, "sales", commit).status_code == 200

    created = _submit_document(client, headers, patch="frozen draft\n")
    assert created.status_code == 201, created.text
    assert created.json()["status"] == "pending"
    assert created.json()["approval_tier"] == "manual"
    proposal_id = created.json()["id"]
    listed = client.get("/api/v1/corrections", headers=headers)
    detail = client.get(f"/api/v1/corrections/{proposal_id}", headers=headers)
    assert listed.status_code == detail.status_code == 200
    assert (
        listed.json()[0].get("write_lock")
        == detail.json().get("write_lock")
        == {
            "code": "category_frozen",
            "source_commit": commit,
        }
    )
    rejected = client.post(
        f"/api/v1/corrections/{created.json()['id']}/reject", headers=headers
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected"

    retried = _submit_document(
        client, headers, path="knowledge/sales/b.md", patch="frozen retry\n"
    )
    assert retried.status_code == 201, retried.text
    assert retried.json()["status"] == "pending"
    assert (root / "knowledge/sales/a.md").read_text() == "old\n"
    assert _head(root) == commit


def test_frozen_category_allows_all_generated_upload_noop(freeze_env, monkeypatch):
    from semantica_dataagent import knowledge

    client, headers, root = freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "a\n"}).status_code == 200
    )
    assert _freeze(client, headers, "sales", _head(root)).status_code == 200

    generated = b"generated body\n"
    digest = knowledge.canonical_markdown_hash(generated)
    monkeypatch.setattr(
        knowledge,
        "published_generated_origins",
        lambda project_id: {
            "origins": [
                {
                    "canonical_byte_hash": digest,
                    "source_key": "",
                    "derived_path": "",
                }
            ]
        },
    )
    preview = client.post(
        "/api/v1/source/upload/preview",
        headers=headers,
        json={
            "target": "knowledge/sales",
            "files": [
                {"path": "generated.md", "content_base64": _payload(generated.decode())}
            ],
        },
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["write_lock"] is None
    response = _upload(
        client,
        headers,
        "knowledge/sales",
        {"generated.md": generated.decode()},
    )
    assert response.status_code == 200, response.text
    assert response.json()["commit"] is None
    assert response.json()["skipped_generated"] == ["knowledge/sales/generated.md"]
    assert not (root / "knowledge/sales/generated.md").exists()


def test_correction_apply_revert_and_override_regression(freeze_env, monkeypatch):
    client, headers, root = freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "old\n"}).status_code
        == 200
    )
    _patch_knowledge(monkeypatch)
    created = _submit_document(client, headers)
    assert created.status_code == 201, created.text
    proposal_id = created.json()["id"]

    commit = _head(root)
    assert _freeze(client, headers, "sales", commit).status_code == 200
    blocked = client.post(f"/api/v1/corrections/{proposal_id}/approve", headers=headers)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"] == {
        "code": "category_frozen",
        "category": "sales",
        "state": "frozen",
        "source_commit": commit,
        "reviewed_source_commit": commit,
        "operation": "correction_apply",
        "paths": ["knowledge/sales/a.md"],
        "suggested_action": "unfreeze_category",
    }
    pending = client.get(f"/api/v1/corrections/{proposal_id}", headers=headers)
    assert pending.json()["status"] == "pending"

    assert _unfreeze(client, headers, "sales").status_code == 200
    approved = client.post(
        f"/api/v1/corrections/{proposal_id}/approve", headers=headers
    )
    assert approved.status_code == 200, approved.text
    assert (root / "knowledge/sales/a.md").read_text() == "new\n"

    revert_commit = _head(root)
    assert _freeze(client, headers, "sales", revert_commit).status_code == 200
    revert = client.post(f"/api/v1/corrections/{proposal_id}/revert", headers=headers)
    assert revert.status_code == 409, revert.text
    assert revert.json()["detail"] == {
        "code": "category_frozen",
        "category": "sales",
        "state": "frozen",
        "source_commit": revert_commit,
        "reviewed_source_commit": revert_commit,
        "operation": "correction_revert",
        "paths": ["knowledge/sales/a.md"],
        "suggested_action": "unfreeze_category",
    }
    still_approved = client.get(f"/api/v1/corrections/{proposal_id}", headers=headers)
    assert still_approved.json()["status"] == "approved"

    assert _unfreeze(client, headers, "sales").status_code == 200
    reverted = client.post(f"/api/v1/corrections/{proposal_id}/revert", headers=headers)
    assert reverted.status_code == 200, reverted.text
    assert (root / "knowledge/sales/a.md").read_text() == "old\n"

    # T9 regression: a frozen document category must not block structured
    # authority writes to model/overrides.
    frozen_again = _head(root)
    assert _freeze(client, headers, "sales", frozen_again).status_code == 200
    override = client.post(
        "/api/v1/corrections",
        headers=headers,
        json={
            "target": "concept:freeze_term",
            "reason": "冻结期间新增结构化术语",
            "structured_patch": {
                "version": 1,
                "concepts": {"freeze_term": {"name": "冻结术语"}},
            },
        },
    )
    assert override.status_code == 201, override.text
    override_id = override.json()["id"]
    applied = client.post(f"/api/v1/corrections/{override_id}/approve", headers=headers)
    assert applied.status_code == 200, applied.text
    assert applied.json()["status"] == "approved"
    from semantica_dataagent import revisions
    from semantica_dataagent.semantic_overrides import override_entry_path

    freeze_entry = revisions.read(root, override_entry_path("concepts", "freeze_term"))
    assert freeze_entry is not None
    assert freeze_entry.data["value"]["name"] == "冻结术语"

    uploaded_override = _upload(
        client,
        headers,
        "model/overrides",
        {
            "another.yaml": (
                "section: concepts\nkey: another_term\nvalue:\n  name: 另一个术语\n"
            )
        },
    )
    assert uploaded_override.status_code == 200, uploaded_override.text
    uploaded_entry = revisions.read(
        root, override_entry_path("concepts", "another_term")
    )
    assert uploaded_entry is not None
    assert uploaded_entry.data["value"]["name"] == "另一个术语"


def test_discovery_plan_approval_reports_frozen_proposals(freeze_env, monkeypatch):
    from semantica_dataagent import discovery_plans, project_context
    from semantica_dataagent.db import CorrectionProposal, sessions

    client, headers, root = freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "old\n"}).status_code
        == 200
    )
    _patch_knowledge(monkeypatch)
    created = _submit_document(client, headers)
    assert created.status_code == 201, created.text
    proposal_id = created.json()["id"]
    with sessions()() as db:
        generation = project_context._read_settings(db, "default").get(
            project_context.GENERATION_KEY, project_context.DEFAULT_PROJECT_ID
        )
    plan_id = discovery_plans.ensure_plan(
        "default", generation, "freeze-plan-event", "document:knowledge/sales/a.md"
    )
    with sessions().begin() as db:
        db.get(CorrectionProposal, proposal_id).plan_id = plan_id

    commit = _head(root)
    assert _freeze(client, headers, "sales", commit).status_code == 200
    blocked = client.post(f"/api/v1/discovery/plans/{plan_id}/approve", headers=headers)
    assert blocked.status_code == 200, blocked.text
    body = blocked.json()
    assert body["approved_ids"] == []
    assert body["errors"][proposal_id]["status_code"] == 409
    detail = body["errors"][proposal_id]["detail"]
    assert detail["code"] == "category_frozen"
    assert detail["operation"] == "correction_apply"
    assert detail["source_commit"] == commit
    assert (
        client.get(f"/api/v1/corrections/{proposal_id}", headers=headers).json()[
            "status"
        ]
        == "pending"
    )

    assert _unfreeze(client, headers, "sales").status_code == 200
    applied = client.post(f"/api/v1/discovery/plans/{plan_id}/approve", headers=headers)
    assert applied.status_code == 200, applied.text
    assert applied.json()["approved_ids"] == [proposal_id]


def test_frozen_repository_allows_build_retry(freeze_env, monkeypatch):
    from semantica_dataagent import project_context
    from semantica_dataagent.db import Build, sessions

    client, headers, root = freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "old\n"}).status_code
        == 200
    )
    commit = _head(root)
    assert _freeze(client, headers, "sales", commit).status_code == 200
    with sessions().begin() as db:
        failed = Build(
            project_id="default",
            status="failed",
            started_at=datetime.now(UTC).isoformat(),
            finished_at=datetime.now(UTC).isoformat(),
            counts="{}",
            error="candidate build failed",
            build_type="full",
            source_commit=commit,
        )
        db.add(failed)
        db.flush()
        failed_id = failed.id
    monkeypatch.setattr(
        project_context, "enqueue_build", lambda *args, **kwargs: failed_id
    )
    monkeypatch.setattr(project_context, "wake_build_queue", lambda: None)
    retry = client.post("/api/v1/builds", headers=headers, json={"build_type": "full"})
    assert retry.status_code == 202, retry.text
    assert retry.json()["status"] == "failed"
    matrix = _matrix(client, headers)
    assert matrix["build"]["state"] == "failed"
    assert matrix["build"]["retry_allowed"] is True
    assert matrix["build"]["error"] == "candidate build failed"


def test_cli_convert_entry_is_guarded_but_ossie_output_is_allowed(
    freeze_env, monkeypatch
):
    from semantica_dataagent import source_freeze
    from semantica_dataagent.dtb_ossie import DtbOssieResult, write_dtb_ossie_output

    client, headers, root = freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "a\n"}).status_code == 200
    )
    commit = _head(root)
    assert _freeze(client, headers, "sales", commit).status_code == 200
    result = DtbOssieResult(document={}, ossie_content="version: 1\n")

    allowed = write_dtb_ossie_output(result, root, ossie_path="ossie")
    assert allowed["ossie"].is_file()

    with pytest.raises(source_freeze.CategoryFrozenError) as excinfo:
        write_dtb_ossie_output(
            result,
            root,
            ossie_path="knowledge/sales",
            model_name="freeze_model",
        )
    assert excinfo.value.detail == {
        "code": "category_frozen",
        "category": "sales",
        "state": "frozen",
        "source_commit": commit,
        "reviewed_source_commit": commit,
        "operation": "convert_dtb_ossie",
        "paths": ["knowledge/sales/freeze_model.yaml"],
        "suggested_action": "unfreeze_category",
    }

    with pytest.raises(source_freeze.CategoryFrozenError) as subdir_info:
        write_dtb_ossie_output(
            result,
            root / "knowledge" / "sales",
            ossie_path="ossie",
            model_name="subdir_model",
        )
    assert subdir_info.value.detail["paths"] == [
        "knowledge/sales/ossie/subdir_model.yaml"
    ]
    assert not (root / "knowledge" / "sales" / "ossie").exists()

    assert _unfreeze(client, headers, "sales").status_code == 200
    unfrozen = write_dtb_ossie_output(
        result,
        root / "knowledge" / "sales",
        ossie_path="ossie",
        model_name="subdir_model",
    )
    assert unfrozen["ossie"].is_file()

    monkeypatch.chdir(root.parent)
    relative = write_dtb_ossie_output(result, Path("standalone-output"))
    assert (
        relative["ossie"].resolve()
        == (
            root.parent / "standalone-output" / "ossie" / "dtb_semantic_model.yaml"
        ).resolve()
    )


def test_interrupted_freeze_leaves_no_half_record(freeze_env, monkeypatch):
    from semantica_dataagent import source_freeze

    client, headers, root = freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "a\n"}).status_code == 200
    )
    commit = _head(root)
    original = source_freeze._save_store

    def interrupted(*args, **kwargs):
        raise RuntimeError("interrupted before commit")

    monkeypatch.setattr(source_freeze, "_save_store", interrupted)
    with pytest.raises(RuntimeError, match="interrupted before commit"):
        _freeze(client, headers, "sales", commit)

    matrix = _matrix(client, headers)
    assert _category(matrix, "sales")["state"] == "document_authority"
    assert matrix["frozen_categories"] == []

    monkeypatch.setattr(source_freeze, "_save_store", original)
    frozen = _freeze(client, headers, "sales", commit)
    assert frozen.status_code == 200, frozen.text
    assert frozen.json()["state"] == "frozen"


def test_category_write_lock_routes_automatic_correction_to_review(
    freeze_env, monkeypatch
):
    client, headers, root = freeze_env
    assert (
        _upload(client, headers, "knowledge/sales", {"a.md": "old\n"}).status_code
        == 200
    )
    _patch_knowledge(monkeypatch)
    assert _freeze(client, headers, "sales", _head(root)).status_code == 200
    created = client.post(
        "/api/v1/corrections",
        headers=headers,
        json={
            "target": "concept:sales_refund",
            "reason": "新增退款概念",
            "structured_patch": {"concepts": {"sales_refund": {"name": "退款"}}},
            "evidence": {"doc_ref": "document:sales/a.md"},
        },
    )
    assert created.status_code == 201, created.text
    result = created.json()
    assert result["status"] == "needs_review"
    assert result["batch_id"] is None
    assert result["commit_sha"] is None
    assert result["gate_report"]["auto_apply_decision"] == {
        "row": 2,
        "action": "needs_review",
        "reason": "category_write_locked",
    }


def test_manual_upload_cannot_change_or_replace_a_mapped_markdown(freeze_env):
    from semantica_dataagent import revisions, source_directory

    client, headers, root = freeze_env
    seeded = _upload(
        client, headers, "knowledge/model", {"orders/policy.md": "# 原始口径\n"}
    )
    assert seeded.status_code == 200, seeded.text
    with source_directory.repository(root) as locked:
        revisions.append_locked(
            locked,
            Path("model/knowledge/business/orders.yaml"),
            {
                "id": "orders",
                "rules": [{"id": "policy", "kind": "rule", "content": "结构化口径"}],
            },
            expected_rev=None,
            owner="approval",
        )

    for route in ("/api/v1/source/upload/preview", "/api/v1/source/upload"):
        for path, replace in (("orders/policy.md", False), ("other.md", True)):
            response = client.post(
                route,
                headers=headers,
                json={
                    "category": "model",
                    "files": [{"path": path, "content_base64": _payload("# 新口径\n")}],
                    "replace": replace,
                },
            )
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == "已结构化，修改走条目/纠错"
    assert (root / "knowledge/model/orders/policy.md").read_text() == "# 原始口径\n"
    assert (
        _upload(
            client, headers, "knowledge/model", {"other.md": "# 旧入口\n"}
        ).status_code
        == 200
    )
