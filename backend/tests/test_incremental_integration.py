"""Incremental build through HTTP against uniquely isolated real test stores."""

import base64
import json
import os
import time
import uuid
from pathlib import Path

import pytest
from conftest import cleanup_test_generations
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from neo4j import GraphDatabase
from pymilvus import MilvusClient

NEEDED = (
    "TEST_NEO4J_URI",
    "TEST_NEO4J_USER",
    "TEST_NEO4J_PASSWORD",
    "TEST_MILVUS_URI",
    "TEST_EMBEDDING_URL",
)
pytestmark = pytest.mark.skipif(
    not all(os.getenv(x) for x in NEEDED),
    reason="set all TEST_* test storage variables",
)


@pytest.fixture(autouse=True)
def configure_neo4j_auth(monkeypatch):
    user = os.environ["TEST_NEO4J_USER"]
    password = os.environ["TEST_NEO4J_PASSWORD"]
    monkeypatch.setenv("DATAAGENT_NEO4J_AUTH", f"{user}/{password}")


def current_generation(client):
    response = client.get("/api/v1/generations")
    assert response.status_code == 200, response.text
    (current,) = [
        item["name"] for item in response.json()["generations"] if item["current"]
    ]
    return current


def published_generation(client, previous):
    current = current_generation(client)
    assert current != previous
    return current


def task_state(driver, generation):
    rows, _, _ = driver.execute_query(
        "MATCH (t:SDATask {generation:$generation}) RETURN t.name AS name, t.sql AS sql, t.build_id AS build_id",
        generation=generation,
    )
    return {row["name"]: (row["sql"], row["build_id"]) for row in rows}


def disable_auto_build(client):
    response = client.put(
        "/api/v1/projects/default/auto-build", json={"enabled": False}
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"enabled": False}


# This test runs 15 sequential builds, including fallback cases.
@pytest.mark.extended_timeout(600)
def test_incremental_build_preserves_other_documents_and_removes_deleted(
    tmp_path, monkeypatch
):
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    generation = "test_" + uuid.uuid4().hex
    source = tmp_path / "source"
    source.mkdir()
    sample = Path(__file__).resolve().parents[2] / "samples/demo"
    tables = json.loads((sample / "tables.json").read_text())
    fields = json.loads((sample / "fields.json").read_text())
    table = next(
        row for row in tables if row["database"] == "shop" and row["name"] == "orders"
    )
    selected_fields = [
        row for row in fields if row["database"] == "shop" and row["table"] == "orders"
    ][:1]
    channel = next(
        row for row in tables if row["database"] == "shop" and row["name"] == "channels"
    )
    upstream = {"database": "staging", "name": "orders", "comment": ""}
    channel_field = next(
        row
        for row in fields
        if row["database"] == "shop"
        and row["table"] == "channels"
        and row["name"] == "id"
    )
    dimensions = [
        row
        for row in json.loads((sample / "dimension_values.json").read_text())
        if row["database"] == "shop"
        and row["table"] == "channels"
        and row["field"] == "id"
    ]
    lineage = json.loads((sample / "lineage.json").read_text())[:1]
    warehouse = source / "warehouse"
    warehouse.mkdir()
    (warehouse / "tables.json").write_text(json.dumps([table, channel, upstream]))
    (warehouse / "fields.json").write_text(
        json.dumps(selected_fields + [channel_field])
    )
    (warehouse / "dimension_values.json").write_text(json.dumps(dimensions))
    (warehouse / "lineage.json").write_text(json.dumps(lineage))
    docs = source / "knowledge/metrics"
    docs.mkdir(parents=True)
    generated_dir = source / "knowledge/unindexed"
    generated_dir.mkdir(parents=True)
    (generated_dir / "draft.md").write_bytes(
        (sample / "knowledge/unindexed/draft.md").read_bytes()
    )
    for filename in ("index.md", "sales.md", "orders.md"):
        (docs / filename).write_bytes(
            (sample / "knowledge/metrics" / filename).read_bytes()
        )
    (docs / "dictionaries").mkdir()
    (docs / "dictionaries/shop.orders.md").write_bytes(
        (sample / "knowledge/operations/dictionaries/shop.orders.md").read_bytes()
    )
    token = initialize()
    headers = {"Authorization": "Bearer " + token}
    driver = GraphDatabase.driver(
        os.environ["TEST_NEO4J_URI"],
        auth=(os.environ["TEST_NEO4J_USER"], os.environ["TEST_NEO4J_PASSWORD"]),
    )
    vectors = MilvusClient(uri=os.environ["TEST_MILVUS_URI"])
    collection = "sda_" + generation
    try:
        with TestClient(app, headers=headers, raise_server_exceptions=False) as client:
            disable_auto_build(client)
            values = {
                "neo4j_uri": os.environ["TEST_NEO4J_URI"],
                "neo4j_user": os.environ["TEST_NEO4J_USER"],
                "milvus_uri": os.environ["TEST_MILVUS_URI"],
                "embedding_url": os.environ["TEST_EMBEDDING_URL"],
                "embedding_model": os.environ["TEST_EMBEDDING_MODEL"],
                "source_directory": str(source),
                "knowledge_generation": generation,
            }
            assert (
                client.put("/api/v1/settings", json={"values": values}).status_code
                == 200
            )

            def wait_build(build_id):
                deadline = time.monotonic() + 900
                while time.monotonic() < deadline:
                    response = client.get("/api/v1/builds/" + str(build_id))
                    assert response.status_code == 200, response.text
                    build = response.json()
                    if build["status"] in {"succeeded", "failed", "cancelled"}:
                        return build
                    time.sleep(0.1)
                raise AssertionError(f"Build {build_id} did not finish: {build}")

            def build(kind):
                nonlocal generation, collection
                result = client.post("/api/v1/builds", json={"build_type": kind})
                assert result.status_code == 202, result.text
                build = wait_build(result.json()["id"])
                assert build["status"] == "succeeded", build.get("error")
                assert build["build_type"] == kind, build.get("fallback_reason")
                generation = published_generation(client, generation)
                collection = "sda_" + generation
                return build

            first = build("full")

            def document_state(path):
                rows, _, _ = driver.execute_query(
                    "MATCH (d:SDADocument {generation:$generation, source_file:$source}) OPTIONAL MATCH (d)-[:HAS_CHUNK]->(c:SDAChunk {generation:$generation}) RETURN d.ref AS ref, d.content AS content, d.build_id AS build_id, collect(c.ref) AS chunks",
                    generation=generation,
                    source=path,
                )
                if not rows:
                    return None
                (row,) = rows
                return {**dict(row), "chunks": sorted(row["chunks"])}

            a = "knowledge/metrics/sales.md"
            b = "knowledge/metrics/orders.md"
            before_a, before_b = document_state(a), document_state(b)
            assert before_a and before_b and before_a["chunks"] and before_b["chunks"]
            assert before_a["build_id"] == before_b["build_id"] == first["id"]
            before_vector = vectors.get(
                collection_name=collection,
                ids=before_b["chunks"],
                output_fields=["metadata"],
            )
            assert len(before_vector) == len(before_b["chunks"])
            assert all(hit["metadata"]["source_file"] == b for hit in before_vector)
            assert all(
                hit["metadata"]["build_id"] == first["id"]
                and hit["metadata"]["generation"] == generation
                for hit in before_vector
            )

            def upload(files, replace=False, target="knowledge/metrics"):
                payload = [
                    {"path": name, "content_base64": base64.b64encode(content).decode()}
                    for name, content in files.items()
                ]
                response = client.post(
                    "/api/v1/source/upload",
                    json={
                        "target": target,
                        "files": payload,
                        "replace": replace,
                    },
                )
                assert response.status_code == 200, response.text

            upload(
                {"sales.md": (docs / "sales.md").read_bytes() + b"\nnew paragraph\n"}
            )
            second = build("incremental")
            assert second["counts"]["changed"] == 1
            after_a = document_state(a)
            assert after_a["build_id"] == second["id"]
            assert after_a["ref"] == before_a["ref"]
            assert after_a["content"] == before_a["content"] + "\nnew paragraph\n"
            assert document_state(b) == {**before_b, "build_id": second["id"]}
            after_vector = vectors.get(
                collection_name=collection,
                ids=before_b["chunks"],
                output_fields=["metadata"],
            )
            assert {hit["id"]: hit["metadata"] for hit in after_vector} == {
                hit["id"]: {
                    **hit["metadata"],
                    "build_id": second["id"],
                    "generation": generation,
                }
                for hit in before_vector
            }
            upload(
                {
                    "index.md": (docs / "index.md").read_bytes(),
                    "sales.md": (docs / "sales.md").read_bytes(),
                    "dictionaries/shop.orders.md": (
                        docs / "dictionaries/shop.orders.md"
                    ).read_bytes(),
                },
                replace=True,
            )
            third = build("incremental")
            assert third["counts"]["deleted"] == 1
            assert document_state(b) is None
            assert (
                vectors.get(
                    collection_name=collection,
                    ids=before_b["chunks"],
                    output_fields=["metadata"],
                )
                == []
            )
            assert first["triggered_by"] == "initial admin"
            assert second["source_commit"]
            original_draft = (generated_dir / "draft.md").read_bytes()
            upload(
                {"draft.md": original_draft + b"\nnew draft\n"},
                target="knowledge/unindexed",
            )
            draft_build = build("incremental")
            assert draft_build["counts"]["changed"] == 1
            rows, _, _ = driver.execute_query(
                "MATCH (d:SDADocument {generation:$generation, path:'index.md', category:'unindexed'}) RETURN d.source_file AS source_file, d.generated AS generated",
                generation=generation,
            )
            assert (
                rows[0]["source_file"] == "knowledge/unindexed/draft.md"
                and rows[0]["generated"]
            )

            def relations():
                rows, _, _ = driver.execute_query(
                    "MATCH (t:SDATable {generation:$generation, database:'shop', name:'orders'}) OPTIONAL MATCH (t)-[:HAS_FIELD]->(f:SDAField) OPTIONAL MATCH (t)-[:HAS_DOCUMENT]->(d:SDADocument) OPTIONAL MATCH (t)<-[:DEPENDS_ON]-(u:SDATable) RETURN count(DISTINCT f) AS fields, count(DISTINCT d) AS docs, count(DISTINCT u) AS upstream",
                    generation=generation,
                )
                return dict(rows[0]) if rows else None

            def dimension_link():
                rows, _, _ = driver.execute_query(
                    "MATCH (:SDAField {generation:$generation, database:'shop', table:'channels', name:'id'})-[:HAS_VALUE]->(v:SDADimensionValue) RETURN count(v) AS count",
                    generation=generation,
                )
                return rows[0]["count"]

            assert relations() == {"fields": 1, "docs": 1, "upstream": 1}
            assert dimension_link() == len(dimensions)
            changed = [
                {**table, "comment": table["comment"] + " changed"},
                channel,
                upstream,
            ]
            upload({"tables.json": json.dumps(changed).encode()}, target="warehouse")
            build("incremental")
            assert relations() == {"fields": 1, "docs": 1, "upstream": 1}
            assert dimension_link() == len(dimensions)

            def dimension_values():
                rows, _, _ = driver.execute_query(
                    "MATCH (v:SDADimensionValue {generation:$generation, database:'shop', table:'channels'}) RETURN v.ref AS ref, v.value AS value, v.build_id AS build_id",
                    generation=generation,
                )
                return {row["ref"]: (row["value"], row["build_id"]) for row in rows}

            original_dimension = dimension_values()
            assert len(original_dimension) == len(dimensions)
            changed_fields = [
                {
                    **selected_fields[0],
                    "comment": selected_fields[0]["comment"] + " changed",
                },
                {**channel_field, "comment": channel_field["comment"] + " changed"},
            ]
            upload(
                {"fields.json": json.dumps(changed_fields).encode()}, target="warehouse"
            )
            fields_build = build("incremental")
            assert relations() == {"fields": 1, "docs": 1, "upstream": 1}
            assert dimension_link() == len(dimensions)
            assert dimension_values() == {
                ref: (value, fields_build["id"])
                for ref, (value, _) in original_dimension.items()
            }
            upload(
                {"dimension_values.json": json.dumps(dimensions[:1]).encode()},
                target="warehouse",
            )
            build("incremental")
            assert dimension_link() == 1
            upload(
                {
                    "tables.json": json.dumps([channel, upstream]).encode(),
                    "fields.json": json.dumps([changed_fields[1]]).encode(),
                },
                target="warehouse",
            )
            build("incremental")
            assert relations() == {"fields": 0, "docs": 0, "upstream": 0}
            rows, _, _ = driver.execute_query(
                "MATCH (t:SDATable {generation:$generation, database:'shop', name:'orders'}) RETURN count(t) AS count",
                generation=generation,
            )
            assert rows[0]["count"] == 0
            assert dimension_link() == 1

            from semantica_dataagent import knowledge

            original_embed = knowledge.embed

            def fail_embedding(values, texts, stats=None):
                raise RuntimeError("Injected embedding failure")

            upload(
                {"sales.md": (docs / "sales.md").read_bytes() + b"\nfailed update\n"}
            )
            monkeypatch.setattr(knowledge, "embed", fail_embedding)
            response = client.post("/api/v1/builds", json={"build_type": "incremental"})
            assert response.status_code == 202, response.text
            failed = wait_build(response.json()["id"])
            assert failed["status"] == "failed"
            assert "Injected embedding failure" in failed["error"]
            assert failed["fallback_reason"] == "incremental_failed"
            assert any(
                log["level"] == "info"
                and "falling back to full build" in log["message"]
                for log in failed["logs"]
            )
            assert current_generation(client) == generation
            monkeypatch.setattr(knowledge, "embed", original_embed)
            upload(
                {
                    "sales.md": (sample / "knowledge/metrics/sales.md").read_bytes()
                    + b"\nnew paragraph\n"
                }
            )
            recovered = build("incremental")
            assert recovered["counts"]["changed"] == 0
            assert document_state(a)["build_id"] == recovered["id"]
            refs = document_state(a)["chunks"]
            assert len(
                vectors.get(
                    collection_name=collection, ids=refs, output_fields=["metadata"]
                )
            ) == len(refs)
            upload(
                {"sales.md": (docs / "sales.md").read_bytes() + b"\nrollback failure\n"}
            )
            monkeypatch.setattr(knowledge, "embed", fail_embedding)
            result = client.post("/api/v1/builds", json={"build_type": "incremental"})
            assert result.status_code == 202, result.text
            failed = wait_build(result.json()["id"])
            assert failed["status"] == "failed"
            assert "Injected embedding failure" in failed["error"]
            assert current_generation(client) == generation
            monkeypatch.setattr(knowledge, "embed", original_embed)
            upload(
                {
                    "sales.md": (sample / "knowledge/metrics/sales.md").read_bytes()
                    + b"\nnew paragraph\n"
                }
            )
            recovered = build("incremental")
            assert recovered["counts"]["changed"] == 0
            assert document_state(a)["build_id"] == recovered["id"]

            missing, _, _ = driver.execute_query(
                "MATCH (n:SDAEntity {generation:$generation}) WHERE n.source_file IS NULL RETURN count(n) AS missing",
                generation=generation,
            )
            assert missing[0]["missing"] == 0
            before_noop = document_state(a)
            empty_build = build("incremental")
            assert (
                empty_build["counts"]["added"]
                == empty_build["counts"]["changed"]
                == empty_build["counts"]["deleted"]
                == 0
            )
            for kind in (
                "table",
                "field",
                "task",
                "lineage",
                "dimension_value",
                "document",
                "chunk",
                "category",
            ):
                assert empty_build["counts"][kind] == recovered["counts"][kind], kind
            assert document_state(a) == {**before_noop, "build_id": empty_build["id"]}
            categories = client.get("/api/v1/categories").json()
            assert sorted(item["name"] for item in categories) == [
                "metrics",
                "unindexed",
            ]
            assert all(item["documents"] for item in categories)
            upload(
                {
                    "tables.json": json.dumps(changed).encode(),
                    "fields.json": json.dumps(changed_fields).encode(),
                },
                target="warehouse",
            )
            rebuild = build("full")
            assert rebuild["build_type"] == "full"
            assert document_state(a)["build_id"] == rebuild["id"]
            assert dimension_link() == 1
            assert (
                client.put(
                    "/api/v1/settings", json={"values": {"dimension_value_limit": "2"}}
                ).status_code
                == 200
            )
            fallback_full = client.post(
                "/api/v1/builds", json={"build_type": "incremental"}
            )
            fallback_full = wait_build(fallback_full.json()["id"])
            assert (
                fallback_full["status"] == "succeeded"
                and fallback_full["build_type"] == "full"
                and fallback_full["fallback_reason"] == "config_changed"
            )
            generation = published_generation(client, generation)
            assert document_state(a)["build_id"] == fallback_full["id"]

    finally:
        try:
            cleanup_test_generations(driver, vectors, generation)
        finally:
            driver.close()
            vectors.close()


def test_incremental_build_rebuilds_only_changed_task_and_edges(tmp_path, monkeypatch):
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    generation = "test_" + uuid.uuid4().hex
    source = tmp_path / "source"
    tables = [
        {"database": database, "name": name, "comment": ""}
        for database, name in (
            ("raw", "a"),
            ("raw", "b"),
            ("raw", "c"),
            ("shop", "a"),
            ("shop", "b"),
        )
    ]
    task_a = source / "warehouse" / "task_a"
    task_b = source / "warehouse" / "task_b"
    task_a.mkdir(parents=True)
    task_b.mkdir(parents=True)
    (source / "warehouse" / "tables.json").write_text(json.dumps(tables))
    (task_a / "tasks.json").write_text(
        json.dumps(
            [
                {
                    "name": "load_a",
                    "type": "hive",
                    "sql": "INSERT INTO shop.a SELECT * FROM raw.a",
                }
            ]
        )
    )
    (task_b / "tasks.json").write_text(
        json.dumps(
            [
                {
                    "name": "load_b",
                    "type": "hive",
                    "sql": "INSERT INTO shop.b SELECT * FROM raw.b",
                }
            ]
        )
    )
    token = initialize()
    headers = {"Authorization": "Bearer " + token}
    driver = GraphDatabase.driver(
        os.environ["TEST_NEO4J_URI"],
        auth=(os.environ["TEST_NEO4J_USER"], os.environ["TEST_NEO4J_PASSWORD"]),
    )
    vectors = MilvusClient(uri=os.environ["TEST_MILVUS_URI"])
    try:
        with TestClient(app, headers=headers) as client:
            values = {
                "neo4j_uri": os.environ["TEST_NEO4J_URI"],
                "neo4j_user": os.environ["TEST_NEO4J_USER"],
                "milvus_uri": os.environ["TEST_MILVUS_URI"],
                "embedding_url": os.environ["TEST_EMBEDDING_URL"],
                "embedding_model": os.environ["TEST_EMBEDDING_MODEL"],
                "source_directory": str(source),
                "knowledge_generation": generation,
            }
            assert (
                client.put("/api/v1/settings", json={"values": values}).status_code
                == 200
            )

            def build(kind):
                nonlocal generation
                result = client.post("/api/v1/builds", json={"build_type": kind})
                assert result.status_code == 202, result.text
                deadline = time.monotonic() + 900
                while time.monotonic() < deadline:
                    record = client.get(
                        "/api/v1/builds/" + str(result.json()["id"])
                    ).json()
                    if record["status"] in {"succeeded", "failed", "cancelled"}:
                        break
                    time.sleep(0.2)
                assert record["status"] == "succeeded", record.get("error")
                assert record["build_type"] == kind, record.get("fallback_reason")
                generation = published_generation(client, generation)
                return record

            def edges():
                rows, _, _ = driver.execute_query(
                    "MATCH (u:SDALineageTable {generation:$generation})-[r:DEPENDS_ON]->(d:SDALineageTable {generation:$generation}) RETURN u.name AS upstream, d.name AS downstream, r.build_id AS build_id",
                    generation=generation,
                )
                return {
                    (row["upstream"], row["downstream"]): row["build_id"]
                    for row in rows
                }

            first = build("full")
            assert task_state(driver, generation) == {
                "load_a": ("INSERT INTO shop.a SELECT * FROM raw.a", first["id"]),
                "load_b": ("INSERT INTO shop.b SELECT * FROM raw.b", first["id"]),
            }
            assert edges() == {
                ("raw.a", "shop.a"): first["id"],
                ("raw.b", "shop.b"): first["id"],
            }
            (task_a / "tasks.json").write_text(
                json.dumps(
                    [
                        {
                            "name": "load_a",
                            "type": "hive",
                            "sql": "INSERT INTO shop.a SELECT * FROM raw.c",
                        }
                    ]
                )
            )
            second = build("incremental")
            assert (
                second["counts"]["added"],
                second["counts"]["changed"],
                second["counts"]["deleted"],
            ) == (0, 1, 0)
            assert second["counts"]["task"] == 2
            assert second["counts"]["lineage"] == 2
            assert task_state(driver, generation) == {
                "load_a": ("INSERT INTO shop.a SELECT * FROM raw.c", second["id"]),
                "load_b": ("INSERT INTO shop.b SELECT * FROM raw.b", second["id"]),
            }
            assert edges() == {
                ("raw.c", "shop.a"): second["id"],
                ("raw.b", "shop.b"): second["id"],
            }
    finally:
        try:
            cleanup_test_generations(driver, vectors, generation)
        finally:
            driver.close()
            vectors.close()


def test_incremental_build_refreshes_fulltext_and_vector_search(tmp_path, monkeypatch):
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize
    from semantica_dataagent.table_api import search_knowledge

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    generation = "test_" + uuid.uuid4().hex
    source = tmp_path / "source"
    docs = source / "knowledge/metrics"
    docs.mkdir(parents=True)
    warehouse = source / "warehouse"
    warehouse.mkdir()
    (warehouse / "tables.json").write_text(
        json.dumps([{"database": "shop", "name": "orders", "comment": ""}])
    )
    old_token, new_token = "zinnamon", "quokkadyne"
    (docs / "sales.md").write_text(
        f"# Sales\n\nThe {old_token} metric counts orders.\n"
    )
    token = initialize()
    headers = {"Authorization": "Bearer " + token}
    driver = GraphDatabase.driver(
        os.environ["TEST_NEO4J_URI"],
        auth=(os.environ["TEST_NEO4J_USER"], os.environ["TEST_NEO4J_PASSWORD"]),
    )
    vectors = MilvusClient(uri=os.environ["TEST_MILVUS_URI"])
    collection = "sda_" + generation
    try:
        with TestClient(app, headers=headers) as client:
            disable_auto_build(client)
            values = {
                "neo4j_uri": os.environ["TEST_NEO4J_URI"],
                "neo4j_user": os.environ["TEST_NEO4J_USER"],
                "milvus_uri": os.environ["TEST_MILVUS_URI"],
                "embedding_url": os.environ["TEST_EMBEDDING_URL"],
                "embedding_model": os.environ["TEST_EMBEDDING_MODEL"],
                "source_directory": str(source),
                "knowledge_generation": generation,
            }
            assert (
                client.put("/api/v1/settings", json={"values": values}).status_code
                == 200
            )

            def build(kind):
                nonlocal generation, collection
                result = client.post("/api/v1/builds", json={"build_type": kind})
                assert result.status_code == 202, result.text
                deadline = time.monotonic() + 900
                while time.monotonic() < deadline:
                    record = client.get(
                        "/api/v1/builds/" + str(result.json()["id"])
                    ).json()
                    if record["status"] in {"succeeded", "failed", "cancelled"}:
                        break
                    time.sleep(0.1)
                assert record["status"] == "succeeded", record.get("error")
                if kind == "full":
                    from semantica_dataagent.knowledge import settings

                    generation = settings()["knowledge_generation"]
                    collection = "sda_" + generation
                return record

            build("full")
            before = search_knowledge(old_token, "docs", 10)
            assert any(old_token in (hit.get("content") or "") for hit in before)

            content = f"# Sales\n\nThe {new_token} metric counts returns.\n"
            uploaded = client.post(
                "/api/v1/source/upload",
                json={
                    "target": "knowledge/metrics",
                    "files": [
                        {
                            "path": "sales.md",
                            "content_base64": base64.b64encode(
                                content.encode()
                            ).decode(),
                        }
                    ],
                },
            )
            assert uploaded.status_code == 200, uploaded.text
            second = build("incremental")
            assert second["counts"]["changed"] == 1

            after = search_knowledge(new_token, "docs", 10)
            hit = next(hit for hit in after if new_token in (hit.get("content") or ""))
            assert "fulltext" in hit["sources"]
            assert "vector" in hit["sources"]
            stale = search_knowledge(old_token, "docs", 10)
            assert not any(old_token in (hit.get("content") or "") for hit in stale)
    finally:
        try:
            cleanup_test_generations(driver, vectors, generation)
        finally:
            driver.close()
            vectors.close()


def test_dtb_incremental_rebuilds_tasks_from_the_task_file_only(tmp_path, monkeypatch):
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize
    from semantica_dataagent.dtb_ossie import convert_dtb_to_ossie

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    generation = "test_" + uuid.uuid4().hex
    source = tmp_path / "source"
    converted = convert_dtb_to_ossie(
        Path(__file__).parent / "fixtures/dtb_source",
        snapshot_path="dtb",
        dimensions_path="dimensions",
        model_name="air_model",
    )
    (source / "ossie" / "dtb_inst").mkdir(parents=True)
    (source / "ossie" / "dtb_inst" / "air_model.yaml").write_text(
        converted.ossie_content, encoding="utf-8"
    )
    (source / "pulls" / "dtb_inst").mkdir(parents=True)
    task_file = source / "pulls" / "dtb_inst" / "tasks.json"
    tasks_payload = list(converted.tasks)
    task_file.write_text(
        json.dumps(tasks_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    target_task = next(
        item for item in tasks_payload if item["name"] == "air_orders_spark"
    )
    original_tasks = {item["name"]: item["sql"] for item in tasks_payload}
    target_task["sql"] = (
        "INSERT OVERWRITE TABLE dwd.air_orders_d SELECT * FROM ods.air_orders_raw_v2"
    )
    token = initialize()
    headers = {"Authorization": "Bearer " + token}
    driver = GraphDatabase.driver(
        os.environ["TEST_NEO4J_URI"],
        auth=(os.environ["TEST_NEO4J_USER"], os.environ["TEST_NEO4J_PASSWORD"]),
    )
    vectors = MilvusClient(uri=os.environ["TEST_MILVUS_URI"])
    try:
        with TestClient(app, headers=headers) as client:
            values = {
                "neo4j_uri": os.environ["TEST_NEO4J_URI"],
                "neo4j_user": os.environ["TEST_NEO4J_USER"],
                "milvus_uri": os.environ["TEST_MILVUS_URI"],
                "embedding_url": os.environ["TEST_EMBEDDING_URL"],
                "embedding_model": os.environ["TEST_EMBEDDING_MODEL"],
                "source_directory": str(source),
                "knowledge_generation": generation,
            }
            assert (
                client.put("/api/v1/settings", json={"values": values}).status_code
                == 200
            )
            assert (
                client.put(
                    "/api/v1/plugins/source/ossie",
                    json={"enabled": True, "parameters": {}},
                ).status_code
                == 200
            )
            assert (
                client.put(
                    "/api/v1/plugins/parser/dtb",
                    json={"enabled": True, "parameters": {}},
                ).status_code
                == 200
            )

            def build(kind):
                nonlocal generation
                result = client.post("/api/v1/builds", json={"build_type": kind})
                assert result.status_code == 202, result.text
                deadline = time.monotonic() + 900
                while time.monotonic() < deadline:
                    record = client.get(
                        "/api/v1/builds/" + str(result.json()["id"])
                    ).json()
                    if record["status"] in {"succeeded", "failed", "cancelled"}:
                        break
                    time.sleep(0.2)
                assert record["status"] == "succeeded", record.get("error")
                assert record["build_type"] == kind, record.get("fallback_reason")
                generation = published_generation(client, generation)
                return record

            def tables(build_id):
                rows, _, _ = driver.execute_query(
                    "MATCH (t:SDATable {generation:$generation}) RETURN properties(t) AS table",
                    generation=generation,
                )
                tables = {}
                for row in rows:
                    table = row["table"]
                    assert table.pop("build_id") == build_id
                    assert table.pop("generation") == generation
                    tables[table["ref"]] = table
                return tables

            first = build("full")
            tables_before = tables(first["id"])
            assert any(
                table["name"] == "air_orders_d" for table in tables_before.values()
            )
            assert task_state(driver, generation) == {
                name: (sql, first["id"]) for name, sql in original_tasks.items()
            }

            task_file.write_text(
                json.dumps(tasks_payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            second = build("incremental")
            assert (
                second["counts"]["added"],
                second["counts"]["changed"],
                second["counts"]["deleted"],
            ) == (0, 1, 0)
            assert second["counts"]["table"] == len(tables_before)
            assert tables(second["id"]) == tables_before
            assert task_state(driver, generation) == {
                item["name"]: (item["sql"], second["id"]) for item in tasks_payload
            }
    finally:
        try:
            cleanup_test_generations(driver, vectors, generation)
        finally:
            driver.close()
            vectors.close()
