import pytest
from semantica_dataagent import document_migration


def test_partition_documents_skips_existing_structured_entries():
    docs = [
        {"ref": "document:a/x.md"},
        {"ref": "document:a/y.md", "coexistence": {"entries": ["knowledge:x"]}},
    ]
    assert document_migration.partition_documents(docs) == (
        ["document:a/x.md"],
        ["document:a/y.md"],
    )


def test_closure_depth_and_limit(monkeypatch):
    def read(ref, **kwargs):
        n = int(ref.split("/")[-1].split(".")[0])
        return {
            "ref": ref,
            "category": "a",
            "path": f"{n}.md",
            "content": f"[[{n + 1}.md]]",
        }

    monkeypatch.setattr(document_migration.document_api, "read_document", read)
    docs, truncated = document_migration.resolve_closure(["document:a/0.md"], "p")
    assert len(docs) == 6
    assert truncated


def test_associate_catalog_matches_table_and_field_names(monkeypatch):
    monkeypatch.setattr(
        document_migration.knowledge,
        "describe",
        lambda **kw: [
            {
                "ref": "table:db.orders",
                "name": "orders",
                "fields": [{"name": "customer_id"}],
            },
            {"ref": "table:db.other", "name": "other", "fields": []},
        ],
    )
    result = document_migration.associate_catalog([{"content": "customer_id"}], "p")
    assert [x["name"] for x in result] == ["orders"]


def test_model_observations_require_quotes_from_target(monkeypatch):
    monkeypatch.setattr(
        document_migration.knowledge_synthesizer,
        "invoke_llm_json",
        lambda *args: {"statements": ["Orders exclude test accounts."]},
    )
    target = {
        "ref": "document:a/x.md",
        "category": "a",
        "content": "Orders exclude test accounts.",
    }
    unit = document_migration.extract_observations(target, [], [], {})
    assert unit.observations[0]["evidence"]["statement"] == target["content"]
    assert unit.observations[0]["disposition"] == "deferred"


def test_task_inserts_obligations_into_its_own_snapshot(tmp_path, monkeypatch):
    import json

    from semantica_dataagent import coverage
    from semantica_dataagent.db import (
        Base,
        DiscoveryRun,
        GenerationPointer,
        MigrationManifest,
        MigrationObligation,
        sessions,
    )
    from semantica_dataagent.migration_snapshots import freeze_snapshot
    from sqlalchemy import select, text

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "task.db"))
    Base.metadata.create_all(sessions().kw["bind"])

    def unexpected_coverage_write(*args, **kwargs):
        pytest.fail("A document migration task wrote to generation coverage")

    monkeypatch.setattr(coverage, "record_unit", unexpected_coverage_write)
    monkeypatch.setattr(
        document_migration, "authorize_background_initiator", lambda *a, **kw: None
    )
    doc = {
        "ref": "document:sales/orders.md",
        "category": "sales",
        "content": "Use paid amount.",
    }
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        generation_snapshot = freeze_snapshot(
            db, "default", "active", ["sales"], [], [], "u"
        )
        generation_snapshot_id = generation_snapshot.snapshot_id
        db.add(GenerationPointer(project_id="default", generation="active"))
        db.add(
            DiscoveryRun(
                id="task",
                trigger_type="document_migration",
                created_by="u",
                config_snapshot=json.dumps({"targets": [doc["ref"]]}),
            )
        )

    monkeypatch.setattr(document_migration.knowledge, "describe", lambda **kw: [])
    monkeypatch.setattr(
        document_migration.knowledge_synthesizer,
        "resolve_llm_provider",
        lambda *a, **kw: {},
    )
    monkeypatch.setattr(
        document_migration.knowledge_synthesizer,
        "invoke_llm_json",
        lambda *a: {"statements": [doc["content"]]},
    )
    document_migration.execute_task("task", [doc], "active")
    with sessions()() as db:
        snapshot = db.get(MigrationManifest, "task")
        assert (snapshot.source_type, snapshot.run_id, snapshot.state) == (
            "document_migration",
            "task",
            "scanned",
        )
        assert db.get(MigrationManifest, generation_snapshot_id).state == "frozen"
        obligation = db.scalars(select(MigrationObligation)).one()
        assert (
            obligation.snapshot_id,
            obligation.origin_snapshot,
            obligation.status,
        ) == ("task", "task", "unsettled")


def test_task_status_is_project_scoped(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from semantica_dataagent import migration_api
    from semantica_dataagent.db import Base, DiscoveryRun, sessions

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "status.db"))
    Base.metadata.create_all(sessions().kw["bind"])
    monkeypatch.setattr(
        migration_api,
        "_resolve_project_context",
        lambda project_id, *a, **kw: SimpleNamespace(project_id=project_id),
    )
    monkeypatch.setattr(
        migration_api, "require_project_permission", lambda *a, **kw: None
    )
    app = FastAPI()
    app.include_router(migration_api.router)
    app.dependency_overrides[migration_api.read_only_requester] = lambda: None
    with sessions().begin() as db:
        db.add(
            DiscoveryRun(
                id="test",
                project_id="p",
                trigger_type="document_migration",
                candidates_recalled=3,
                candidates_passed=1,
            )
        )
        db.add(DiscoveryRun(id="discovery", project_id="p"))
    client = TestClient(app)

    response = client.get("/api/v1/projects/p/migrate-documents/test")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "running"
    assert response.json()["progress"] == {"processed": 1, "total": 3}
    assert (
        client.get("/api/v1/projects/other/migrate-documents/test").status_code == 404
    )
    assert (
        client.get("/api/v1/projects/p/migrate-documents/discovery").status_code == 404
    )
