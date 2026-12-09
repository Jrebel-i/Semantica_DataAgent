"""Publication and read isolation for knowledge generations."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from semantica_dataagent import knowledge, project_context
from semantica_dataagent.app import app
from semantica_dataagent.cli import initialize
from semantica_dataagent.db import (
    Build,
    GenerationPointer,
    KnowledgeGeneration,
    Project,
    Setting,
    generation_pointer,
    sessions,
)
from semantica_dataagent.migration_category_state import NoReadableGeneration
from test_ossie_export import _make_fake_stores, _wire_fake_stores


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    token = initialize()
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        yield client


def _build(db, name=None, *, status="succeeded", project="default", build_type="full"):
    row = Build(
        project_id=project,
        generation=name,
        status=status,
        build_type=build_type,
        started_at=datetime.now(UTC).isoformat(),
        counts="{}",
    )
    db.add(row)
    db.flush()
    return row.id


def _foreign_project(db):
    db.add(Project(id="other", name="Other", type="warehouse", status="active"))


def _search(client):
    response = client.get("/api/v1/search", params={"query": "orders"})
    assert response.status_code == 200, response.text
    return response.json()


def _assert_unreadable(response):
    assert response.status_code == 503, response.text
    assert response.json()["code"] == "no_readable_generation"


@pytest.fixture
def graph_reads(monkeypatch):
    reads = []
    monkeypatch.setenv("DATAAGENT_NEO4J_AUTH", "fixture/fixture")

    class Graph:
        def execute_query(self, query, params):
            name = params.get("generation")
            if name is not None:
                reads.append(name)
            if "collect(properties(f)) AS fields" in query:
                return {
                    "success": True,
                    "records": [
                        {
                            "table": {
                                "database": "shop",
                                "name": "orders",
                                "ref": "table:shop.orders",
                                "comment": "",
                            },
                            "fields": [],
                        }
                    ],
                }
            if "queryNodes" in query:
                return {
                    "success": True,
                    "records": [
                        {
                            "source": "fulltext",
                            "item": {
                                "ref": "table:shop.orders",
                                "type": "table",
                                "name": "orders",
                                "table_ref": "table:shop.orders",
                            },
                        }
                    ],
                }
            return {"success": True, "records": []}

    class Vectors:
        def search(self, **_kwargs):
            return [[]]

    monkeypatch.setattr(knowledge, "_reader", lambda *_args: Graph())
    monkeypatch.setattr(knowledge, "read_vectors", lambda _values: Vectors())
    monkeypatch.setattr(knowledge, "embed", lambda *_args: [[1.0, 0.0]])
    with sessions().begin() as db:
        db.add_all(
            Setting(key=key, value="fixture") for key in ("neo4j_uri", "neo4j_user")
        )
    return reads


def test_foreign_setting_cannot_read_search_export_or_graph(client, graph_reads):
    with sessions().begin() as db:
        _foreign_project(db)
        build_id = _build(db, "shared", project="other")
        db.add(
            KnowledgeGeneration(name="shared", project_id="other", build_id=build_id)
        )
        db.add(Setting(key="knowledge_generation", value="shared"))
    _assert_unreadable(client.get("/api/v1/search", params={"query": "orders"}))
    assert client.get("/api/v1/projects/default/export/ossie").status_code == 409
    _assert_unreadable(client.get("/api/v1/tables"))
    assert graph_reads == []


def test_nondefault_colliding_pointer_cannot_read_other_project(client, graph_reads):
    with sessions().begin() as db:
        _foreign_project(db)
        build_id = _build(db, "shared")
        db.add(KnowledgeGeneration(name="shared", build_id=build_id))
        db.add(GenerationPointer(project_id="other", generation="shared"))
    with pytest.raises(NoReadableGeneration, match="no_readable_generation"):
        knowledge.search("orders", "all", 5, project_id="other")
    _assert_unreadable(client.get("/api/v1/tables", params={"project": "other"}))
    assert graph_reads == []


@pytest.mark.parametrize(
    "state, expected",
    [
        ("foreign", 404),
        ("deleting", 409),
        ("unbuilt", 409),
        ("candidate", 409),
        ("failed", 409),
        ("running", 409),
        ("queued", 409),
        ("cancelled", 409),
        ("missing_build", 409),
        ("wrong_build_project", 409),
        ("wrong_build_generation", 409),
        ("succeeded", 200),
    ],
)
def test_switch_requires_successful_matching_build(
    client, graph_reads, state, expected
):
    with sessions().begin() as db:
        _foreign_project(db)
        previous = _build(db, "previous")
        db.add(KnowledgeGeneration(name="previous", build_id=previous))
        db.add(GenerationPointer(project_id="default", generation="previous"))
        if state == "candidate":
            build_id = 0
        elif state == "unbuilt":
            build_id = None
        elif state == "missing_build":
            build_id = 100
        else:
            build_id = _build(
                db,
                "another" if state == "wrong_build_generation" else "target",
                project="other"
                if state in {"wrong_build_project", "foreign"}
                else "default",
                status=state
                if state in {"failed", "running", "queued", "cancelled"}
                else "succeeded",
            )
        db.add(
            KnowledgeGeneration(
                name="target",
                project_id="other" if state == "foreign" else "default",
                deleting=state == "deleting",
                build_id=build_id,
                created_at="2026-12-01T00:00:00Z",
            )
        )
    response = client.post("/api/v1/generations/target/switch")
    assert response.status_code == expected, response.text
    current = "target" if expected == 200 else "previous"
    assert _search(client)[0]["ref"] == "table:shop.orders"
    assert set(graph_reads) == {current}


@pytest.mark.parametrize(
    "state", ["unbuilt", "bootstrap", "failed", "candidate", "deleting"]
)
def test_invalid_current_generation_does_not_reach_storage(client, graph_reads, state):
    with sessions().begin() as db:
        build_id = {
            "unbuilt": None,
            "bootstrap": None,
            "failed": _build(db, "bad", status="failed"),
            "candidate": 0,
            "deleting": _build(db, "bad"),
        }[state]
        db.add(
            KnowledgeGeneration(
                name="bad",
                build_id=build_id,
                deleting=state == "deleting",
                created_at=None if state == "bootstrap" else "2026-12-01T00:00:00Z",
            )
        )
        db.add(GenerationPointer(project_id="default", generation="bad"))
    _assert_unreadable(client.get("/api/v1/search", params={"query": "orders"}))
    assert graph_reads == []
    with sessions()() as db:
        assert generation_pointer(db).generation == "bad"


@pytest.mark.parametrize(
    ("build_project", "build_generation"),
    [("other", "shared"), ("default", "different")],
)
def test_generation_listing_hides_mismatched_build_metadata(
    client, build_project, build_generation
):
    with sessions().begin() as db:
        _foreign_project(db)
        build_id = _build(db, build_generation, project=build_project)
        build = db.get(Build, build_id)
        build.source_commit = "foreign_commit"
        build.counts = '{"table": 42}'
        db.add(KnowledgeGeneration(name="shared", build_id=build_id))
    response = client.get("/api/v1/generations")
    assert response.status_code == 200, response.text
    assert response.json()["generations"] == [
        {
            "name": "shared",
            "current": False,
            "created_at": None,
            "source_commit": None,
            "counts": {},
        }
    ]


def test_legacy_shape_with_known_failed_build_is_unreadable(client, graph_reads):
    with sessions().begin() as db:
        _build(db, "legacy", status="failed")
        db.add(KnowledgeGeneration(name="legacy"))
        db.add(GenerationPointer(project_id="default", generation="legacy"))
        db.add(Setting(key="knowledge_generation", value="legacy"))
    _assert_unreadable(client.get("/api/v1/search", params={"query": "orders"}))
    assert graph_reads == []


@pytest.mark.parametrize("status", ["queued", "running", "failed"])
def test_legacy_generation_remains_readable_before_incremental_writes(
    client, graph_reads, status
):
    with sessions().begin() as db:
        db.add(KnowledgeGeneration(name="legacy"))
        db.add(GenerationPointer(generation="legacy"))
        db.add(Setting(key="knowledge_generation", value="legacy"))
        _build(db, "legacy", status=status, build_type="incremental")
    assert [hit["ref"] for hit in _search(client)] == ["table:shop.orders"]
    assert set(graph_reads) == {"legacy"}


def test_incremental_source_failure_keeps_legacy_generation_readable(
    client, graph_reads, tmp_path, monkeypatch
):
    with sessions().begin() as db:
        db.add(KnowledgeGeneration(name="legacy"))
        db.add(GenerationPointer(generation="legacy"))
        for key, value in {
            "knowledge_generation": "legacy",
            "source_directory": str(tmp_path),
            "embedding_url": "http://127.0.0.1:1",
            "milvus_uri": "http://127.0.0.1:1",
        }.items():
            db.add(Setting(key=key, value=value))
        build_id = _build(db, status="running", build_type="incremental")

    during = []

    def fail_sources(*_args):
        with sessions()() as db:
            during.append(db.get(Build, build_id).generation)
        during.append([hit["ref"] for hit in _search(client)])
        raise ValueError("injected source failure")

    monkeypatch.setattr(knowledge, "read_sources", fail_sources)
    knowledge.run_build(build_id)

    assert during == [None, ["table:shop.orders"]]
    with sessions()() as db:
        build = db.get(Build, build_id)
        assert build.status == "failed"
        assert build.error == "injected source failure"
        assert build.generation is None
        assert generation_pointer(db).generation == "legacy"
    assert [hit["ref"] for hit in _search(client)] == ["table:shop.orders"]
    assert set(graph_reads) == {"legacy"}


@pytest.mark.parametrize("build_type", ["full", "incremental"])
def test_legacy_generation_does_not_ignore_failure_with_possible_writes(
    client, graph_reads, build_type
):
    with sessions().begin() as db:
        db.add(KnowledgeGeneration(name="legacy"))
        db.add(GenerationPointer(generation="legacy"))
        db.add(Setting(key="knowledge_generation", value="legacy"))
        build_id = _build(db, "legacy", status="failed", build_type=build_type)
        db.get(Build, build_id).affected_files = "{}"
        _build(db, "legacy", status="failed", build_type="incremental")
    _assert_unreadable(client.get("/api/v1/search", params={"query": "orders"}))
    assert graph_reads == []


def test_document_discovery_skips_generation_deleted_before_graph_read(
    client, tmp_path, monkeypatch
):
    from semantica_dataagent.auth import Requester
    from semantica_dataagent.discovery_doc_source import run_document_source

    with sessions().begin() as db:
        build_id = _build(db, "current")
        db.add(KnowledgeGeneration(name="current", build_id=build_id))
        db.add(GenerationPointer(generation="current"))
        db.add(Setting(key="source_directory", value=str(tmp_path)))
    read_graph = knowledge.read_graph

    def mark_deleting_then_read(values):
        with sessions().begin() as db:
            db.get(KnowledgeGeneration, "current").deleting = True
        return read_graph(values)

    monkeypatch.setattr(knowledge, "read_graph", mark_deleting_then_read)
    result = run_document_source(
        "default",
        "fixture",
        Requester(id="fixture", role="admin", token=""),
        {"doc_source_categories": ["metrics"]},
        [],
        llm_fn=lambda _: pytest.fail("unexpected LLM call"),
    )
    assert result.message == "文档来源已跳过（缺少已构建的知识代）"
    assert result.errors == []


def test_cached_sql_snapshot_respects_generation_deletion(
    client, graph_reads, monkeypatch
):
    from semantica_dataagent import sql_validation

    monkeypatch.setattr(sql_validation, "_snapshot_cache", None)
    with sessions().begin() as db:
        build_id = _build(db, "current")
        db.add(KnowledgeGeneration(name="current", build_id=build_id))
        db.add(GenerationPointer(project_id="default", generation="current"))

    snapshot = sql_validation.load_snapshot()
    assert [table["name"] for table in snapshot.tables] == ["orders"]
    with sessions().begin() as db:
        db.get(KnowledgeGeneration, "current").deleting = True
    graph_reads.clear()
    with pytest.raises(NoReadableGeneration, match="no_readable_generation"):
        sql_validation.load_snapshot()
    assert graph_reads == []


def test_legacy_pointer_is_readable_but_cannot_be_switched_to(client, graph_reads):
    # Match the migrated default pointer and setting, with no build or creation date.
    with sessions().begin() as db:
        db.add_all(
            [KnowledgeGeneration(name="legacy"), KnowledgeGeneration(name="unused")]
        )
        db.add(GenerationPointer(project_id="default", generation="legacy"))
        db.add(Setting(key="knowledge_generation", value="legacy"))
    assert _search(client)[0]["ref"] == "table:shop.orders"
    assert set(graph_reads) == {"legacy"}
    assert client.post("/api/v1/generations/unused/switch").status_code == 409
    with sessions().begin() as db:
        db.get(KnowledgeGeneration, "legacy").deleting = True
    graph_reads.clear()
    _assert_unreadable(client.get("/api/v1/search", params={"query": "orders"}))
    assert graph_reads == []


@pytest.mark.parametrize("deleting", [False, True])
def test_settings_reject_foreign_or_deleting_registered_name(client, deleting):
    with sessions().begin() as db:
        _foreign_project(db)
        db.add(
            KnowledgeGeneration(
                name="reserved",
                project_id="default" if deleting else "other",
                deleting=deleting,
            )
        )
    response = client.put(
        "/api/v1/settings", json={"values": {"knowledge_generation": "reserved"}}
    )
    assert response.status_code == 409, response.text
    with sessions()() as db:
        assert db.get(Setting, "knowledge_generation") is None


def test_settings_accept_registered_readable_generation_without_pointer(client):
    with sessions().begin() as db:
        build_id = _build(db, "registered")
        db.add(KnowledgeGeneration(name="registered", build_id=build_id))
        assert generation_pointer(db) is None
    response = client.put(
        "/api/v1/settings", json={"values": {"knowledge_generation": "registered"}}
    )
    assert response.status_code == 200, response.text
    assert response.json()["knowledge_generation"] == "registered"
    with sessions()() as db:
        assert db.get(Setting, "knowledge_generation").value == "registered"


@pytest.mark.parametrize("state", ["foreign", "deleting", "failed", "missing_build"])
def test_eval_credential_rejects_unreadable_generation(client, state):
    with sessions().begin() as db:
        _foreign_project(db)
        project = "other" if state == "foreign" else "default"
        build_id = (
            100
            if state == "missing_build"
            else _build(
                db,
                "target",
                project=project,
                status="failed" if state == "failed" else "succeeded",
            )
        )
        db.add(
            KnowledgeGeneration(
                name="target",
                project_id=project,
                build_id=build_id,
                deleting=state == "deleting",
            )
        )
    response = client.post(
        "/api/v1/eval-tokens", json={"project_id": "default", "generation": "target"}
    )
    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "Generation not found"}


def test_build_does_not_initialize_foreign_generation_pointer(client):
    with sessions().begin() as db:
        _foreign_project(db)
        db.add(KnowledgeGeneration(name="reserved", project_id="other"))
        db.add(Setting(key="knowledge_generation", value="reserved"))
        build_id = _build(db, status="running")
    knowledge.run_build(build_id)
    with sessions()() as db:
        build = db.get(Build, build_id)
        assert build.status == "failed"
        assert "Generation belongs to another project" in build.error
        assert generation_pointer(db) is None


def test_candidate_is_readable_with_eval_credential(client, graph_reads):
    from semantica_dataagent.mcp_context import EVAL_HEADER

    with sessions().begin() as db:
        db.add(KnowledgeGeneration(name="candidate", build_id=0))
    _assert_unreadable(client.get("/api/v1/search", params={"query": "orders"}))
    issued = client.post(
        "/api/v1/eval-tokens",
        json={"project_id": "default", "generation": "candidate"},
    )
    assert issued.status_code == 201, issued.text
    response = client.post(
        "/mcp/",
        headers={
            "Accept": "application/json, text/event-stream",
            "Host": "localhost:8000",
            EVAL_HEADER: issued.json()["token"],
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "search_knowledge",
                "arguments": {"query": "orders", "scope": "all"},
            },
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert not result.get("isError"), result
    assert [hit["ref"] for hit in result["structuredContent"]["result"]] == [
        "table:shop.orders"
    ]
    assert set(graph_reads) == {"candidate"}


def test_first_build_publishes_readable_generation_and_failure_keeps_it(
    client, tmp_path, monkeypatch
):
    from semantica_dataagent import stages

    graph, vectors = _make_fake_stores()
    _wire_fake_stores(monkeypatch, graph, vectors)
    source = tmp_path / "source"
    warehouse = source / "warehouse"
    warehouse.mkdir(parents=True)
    warehouse.joinpath("tables.json").write_bytes(
        (Path(__file__).resolve().parents[2] / "samples/demo/tables.json").read_bytes()
    )
    response = client.put(
        "/api/v1/settings",
        json={
            "values": {
                "source_directory": str(source),
                "knowledge_generation": "seed",
                "neo4j_uri": "bolt://127.0.0.1:1",
                "neo4j_user": "fixture",
                "neo4j_password": "fixture",
                "embedding_url": "http://127.0.0.1:1",
                "milvus_uri": "http://127.0.0.1:1",
            }
        },
    )
    assert response.status_code == 200, response.text

    def run():
        with sessions().begin() as db:
            build_id = _build(db, status="running")
        knowledge.run_build(build_id)
        with sessions()() as db:
            build = db.get(Build, build_id)
            return build.status, build.generation, build.error

    with sessions()() as db:
        assert generation_pointer(db) is None
    status, name, error = run()
    assert status == "succeeded", error
    exported = client.get("/api/v1/projects/default/export/ossie")
    assert exported.status_code == 200, exported.text

    def fail(*_args):
        raise ValueError("injected stage failure")

    monkeypatch.setattr(stages, "STAGES", (fail,))
    monkeypatch.setattr(knowledge, "delete_generation_data", lambda _values: None)
    status, _, error = run()
    assert status == "failed" and "injected stage failure" in error
    assert project_context.current_project().generation == name
    assert client.get("/api/v1/projects/default/export/ossie").text == exported.text


def test_incremental_falls_back_when_previous_generation_is_unreadable(
    client, tmp_path, monkeypatch
):
    graph, vectors = _make_fake_stores()
    _wire_fake_stores(monkeypatch, graph, vectors)
    source = tmp_path / "source"
    warehouse = source / "warehouse"
    warehouse.mkdir(parents=True)
    warehouse.joinpath("tables.json").write_bytes(
        (Path(__file__).resolve().parents[2] / "samples/demo/tables.json").read_bytes()
    )
    with sessions().begin() as db:
        for key, value in {
            "source_directory": str(source),
            "neo4j_uri": "bolt://127.0.0.1:1",
            "neo4j_user": "fixture",
            "embedding_url": "http://127.0.0.1:1",
            "milvus_uri": "http://127.0.0.1:1",
        }.items():
            db.add(Setting(key=key, value=value))
        previous_id = _build(db, "previous")
        db.get(Build, previous_id).source_hashes = "{}"
        failed_id = _build(db, "previous", status="failed")
        db.add(KnowledgeGeneration(name="previous", build_id=failed_id))
        db.add(GenerationPointer(generation="previous"))
        build_id = _build(db, status="running", build_type="incremental")

    knowledge.run_build(build_id)

    with sessions()() as db:
        build = db.get(Build, build_id)
        assert build.status == "succeeded", build.error
        assert build.fallback_reason == "no_previous_full"
        assert build.build_type == "full"
        assert build.generation != "previous"
        assert generation_pointer(db).generation == build.generation
