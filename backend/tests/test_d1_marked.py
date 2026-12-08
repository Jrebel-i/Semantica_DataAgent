from semantica_dataagent import document_stage
from semantica_dataagent.canonical import Record
from semantica_dataagent.stage_contract import StorageHandles


def test_chunk_and_vector_inherit_generated():
    records = [
        Record(
            "document",
            {
                "path": f"{flag}.md",
                "category": "model",
                "content": "正文",
                "generated": flag,
            },
            f"model/{flag}.md",
        )
        for flag in (False, True)
    ]
    chunks, vectors = [], []

    class Graph:
        def execute_query(self, query, params):
            if "CREATE (p:SDAEntity:SDAChunk)" in query:
                chunks.extend(params["rows"])
            return {"success": True, "records": []}

    class Vectors:
        def add_vectors(self, embeddings, *, ids, metadata):
            vectors.extend(metadata)

    storage = StorageHandles("test", Graph(), Vectors(), {})
    storage._precomputed_vectors = {
        text: [1.0] for text in document_stage.vector_texts(records)
    }
    document_stage.write(records, "test", storage)
    assert [row.get("generated") for row in chunks] == [False, True]
    assert [row.get("generated") for row in vectors] == [False, True]


def test_missing_generated_in_either_write_prevents_marking():
    class Graph:
        def execute_query(self, query, params):
            return {"success": True, "records": []}

    class Vectors:
        def add_vectors(self, embeddings, *, ids, metadata):
            pass

    def write(chunk, metadata):
        storage = StorageHandles("test", Graph(), Vectors(), {})
        storage._precomputed_vectors = {"text": [1.0]}
        storage.execute(
            "UNWIND $rows AS row CREATE (p:SDAEntity:SDAChunk) SET p = row",
            {"rows": [chunk]},
        )
        storage.add_vectors(["a"], ["text"], [metadata])
        return storage.d1_marked()

    assert write({"generated": False}, {"scope": "docs", "generated": False}) is True
    assert write({}, {"scope": "docs", "generated": False}) is False
    assert write({"generated": False}, {"scope": "docs"}) is False


def check_real_storage_and_incremental(ctx):
    import base64
    import sqlite3
    import time

    from neo4j import GraphDatabase
    from pymilvus import MilvusClient

    driver = GraphDatabase.driver(
        ctx.config.neo4j_uri, auth=(ctx.config.neo4j_user, ctx.runtime.password)
    )
    vectors = MilvusClient(uri=ctx.config.milvus_uri)
    try:

        def verify(generation):
            with sqlite3.connect(ctx.runtime.db_path) as db:
                marked = db.execute(
                    "SELECT d1_marked FROM knowledge_generations WHERE name = ?",
                    (generation,),
                ).fetchone()
            assert marked == (1,)
            rows, _, _ = driver.execute_query(
                "MATCH (d:SDADocument {generation:$generation})-[:HAS_CHUNK]->(c:SDAChunk {generation:$generation}) RETURN c.ref AS ref, c.generated AS generated, d.generated AS parent",
                generation=generation,
            )
            assert rows and all(
                isinstance(row["generated"], bool) and row["generated"] == row["parent"]
                for row in rows
            )
            entries = vectors.get(
                collection_name="sda_" + generation,
                ids=[row["ref"] for row in rows],
                output_fields=["metadata"],
            )
            assert len(entries) == len(rows)
            expected = {row["ref"]: row["generated"] for row in rows}
            assert all(
                entry["metadata"].get("generated") is expected[entry["id"]]
                for entry in entries
            )
            return len(rows)

        full_count = verify(ctx.generation)
        content = (
            ctx.source_dir / "knowledge/metrics/sales.md"
        ).read_bytes() + b"\nD1 check.\n"
        response = ctx.rest.post(
            "/api/v1/source/upload",
            json={
                "target": "knowledge/metrics",
                "files": [
                    {
                        "path": "sales.md",
                        "content_base64": base64.b64encode(content).decode(),
                    }
                ],
            },
        )
        response.raise_for_status()
        response = ctx.rest.post("/api/v1/builds", json={"build_type": "incremental"})
        response.raise_for_status()
        build_id = response.json()["id"]
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            build = ctx.rest.get(f"/api/v1/builds/{build_id}").json()
            if build["status"] not in {"running", "queued"}:
                break
            time.sleep(1)
        assert build["status"] == "succeeded", build
        assert build["build_type"] == "incremental", build
        response = ctx.rest.get("/api/v1/generations")
        response.raise_for_status()
        generation = next(
            row["name"] for row in response.json()["generations"] if row["current"]
        )
        assert generation != ctx.generation
        return {
            "full_chunks": full_count,
            "incremental_chunks": verify(generation),
            "both_marked": True,
        }
    finally:
        driver.close()
        vectors.close()


def test_existing_generation_defaults_to_false_after_migration(tmp_path):
    import sqlite3
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from semantica_dataagent import cli

    path = tmp_path / "old.db"
    cfg = Config()
    cfg.set_main_option(
        "script_location", str(Path(cli.__file__).resolve().parent / "migrations")
    )
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    command.upgrade(cfg, "0082")
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO knowledge_generations (name, project_id, deleting) VALUES ('old', 'default', 0)"
        )
    command.upgrade(cfg, "0085")
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT d1_marked FROM knowledge_generations WHERE name = 'old'"
        ).fetchone() == (0,)
