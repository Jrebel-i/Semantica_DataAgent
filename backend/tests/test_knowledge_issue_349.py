"""Real-store snapshot recovery tests for #349. Opt in with I349_NEO4J_PASSWORD."""

import json
import os
import shutil
import signal
import subprocess
import sys
import traceback
import uuid
from pathlib import Path
from time import monotonic

NEO4J = "bolt://172.16.242.124:31611"
MILVUS = "http://172.16.242.124:31612"
EMBEDDING = "http://172.16.242.124:31613"
REPO = Path(__file__).resolve().parents[2]

if __name__ != "__main__":
    import pytest

    pytestmark = pytest.mark.extended_timeout(900)

PRE_COMMIT = (
    "before_accounting",
    "after_accounting",
    "table_entity",
    "table_vector_batch",
    "table_vectors",
    "table_done",
    "dimension_properties",
    "dimension_entity",
    "dimension_done",
    "document_edge",
    "document_done",
    "task_entity",
    "task_edge",
    "task_done",
    "reconcile_edge",
    "reconcile_done",
    "after_read_validation",
    "before_commit",
)


def _configure(root, seed):
    from semantica_dataagent import knowledge
    from semantica_dataagent.db import generation_pointer, sessions

    original = knowledge.settings

    def settings(project_id=None):
        values = original(project_id)
        with sessions()() as db:
            pointer = generation_pointer(db, "default")
        return {
            **values,
            "source_directory": str(root / "source"),
            "knowledge_generation": pointer.generation if pointer else seed,
            "neo4j_uri": NEO4J,
            "neo4j_user": "neo4j",
            "neo4j_password": os.environ["I349_NEO4J_PASSWORD"],
            "milvus_uri": MILVUS,
            "embedding_url": EMBEDDING,
            "embedding_model": "model/bge-small-zh-v1.5",
            "incremental_fallback_threshold": "1.0",
            "generation_retention": "3",
        }

    knowledge.settings = settings
    return knowledge


def _inject(knowledge, point):
    from functools import wraps

    from semantica_dataagent import relationships, stages
    from semantica_dataagent.db import KnowledgeGeneration
    from semantica_dataagent.stage_contract import StorageHandles
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    active_stage = ""

    def stop(at):
        if point == at:
            print(f"SIGKILL {at}", flush=True)
            os.kill(os.getpid(), signal.SIGKILL)

    execute = knowledge.execute
    insert_vectors = knowledge.MilvusStore.add_vectors
    read_vectors = knowledge.read_vectors
    add_vectors = StorageHandles.add_vectors
    reconcile = relationships.reconcile

    def execute_and_stop(store, query, parameters):
        result = execute(store, query, parameters)
        if (
            point == "before_accounting"
            and "RETURN f.ref AS ref" in query
            and active_stage == ""
        ):
            stop("before_accounting")
        if not parameters.get("rows") and "$rows" in query:
            return result
        for stage, fragment, at in (
            ("table", "CREATE (n:SDAEntity:SDATable)", "table_entity"),
            ("dimension", "SET f.dimension_count", "dimension_properties"),
            ("dimension", "CREATE (v:SDAEntity:SDADimensionValue)", "dimension_entity"),
            ("document", "CREATE (d)-[:HAS_CHUNK]", "document_edge"),
            ("task", "CREATE (t:SDAEntity:SDATask)", "task_entity"),
            ("task", "CREATE (a)-[r:DEPENDS_ON", "task_edge"),
            ("reconcile", "MERGE (t)-[:HAS_FIELD]", "reconcile_edge"),
        ):
            if active_stage == stage and fragment in query:
                stop(at)
        return result

    def insert_and_stop(store, *args, **kwargs):
        result = insert_vectors(store, *args, **kwargs)
        if active_stage == "table":
            stop("table_vector_batch")
        return result

    def read_and_stop(values):
        result = read_vectors(values)
        if active_stage == "reconcile":
            stop("after_read_validation")
        return result

    def vectors_and_stop(self, ids, texts, metadata):
        add_vectors(self, ids, texts, metadata)
        if active_stage == "table" and ids:
            stop("table_vectors")

    def stage_wrapper(stage):
        @wraps(stage)
        def run(*args):
            nonlocal active_stage
            active_stage = stage.__module__.split(".")[-1].removesuffix("_stage")
            result = stage(*args)
            stop(active_stage + "_done")
            if point == "double_failure" and active_stage == "dimension":
                print("injected snapshot failure", flush=True)
                raise RuntimeError("i349 injected snapshot failure")
            return result

        return run

    def reconcile_and_stop(*args):
        nonlocal active_stage
        active_stage = "reconcile"
        reconcile(*args)
        stop("reconcile_done")

    @event.listens_for(Session, "before_flush")
    def recognize_publication(session, flush_context, instances):
        # Looking up the pointer can autoflush the new generation before commit.
        if any(isinstance(row, KnowledgeGeneration) for row in session.new):
            session.info["i349_publication"] = True

    @event.listens_for(Session, "before_commit")
    def before_commit(session):
        if point == "before_commit":
            session.flush()
            if session.info.get("i349_publication"):
                stop("before_commit")

    @event.listens_for(Session, "after_commit")
    def after_commit(session):
        if session.info.pop("i349_publication", False):
            stop("after_commit")

    build_storage = knowledge.build_storage

    def open_snapshot(*args, **kwargs):
        stop("after_accounting")
        return build_storage(*args, **kwargs)

    knowledge.execute = execute_and_stop
    knowledge.MilvusStore.add_vectors = insert_and_stop
    knowledge.read_vectors = read_and_stop
    StorageHandles.add_vectors = vectors_and_stop
    knowledge.build_storage = open_snapshot
    stages.STAGES = [stage_wrapper(stage) for stage in stages.STAGES]
    relationships.reconcile = reconcile_and_stop


def _worker(root, seed, action, point):
    from semantica_dataagent.build_queue import recover_interrupted_builds
    from semantica_dataagent.cli import initialize
    from semantica_dataagent.db import Build, sessions

    knowledge = _configure(root, seed)
    if action == "init":
        initialize()
        return
    if action == "restart":
        recover_interrupted_builds()
        knowledge.cleanup_interrupted_generations()
        return

    with sessions().begin() as db:
        row = Build(build_type=action, status="running", started_at="", counts="{}")
        db.add(row)
        db.flush()
        build_id = row.id
    if point:
        _inject(knowledge, point)
    started = monotonic()
    knowledge.run_build(build_id)
    with sessions()() as db:
        build = db.get(Build, build_id)
        if point == "double_failure":
            assert build.status == "failed" and build.build_type == "full", build.error
            assert build.fallback_reason == "incremental_failed"
            assert "i349 injected snapshot failure" in build.error
        else:
            assert build.status == "succeeded", build.error
            assert build.build_type == action, build.fallback_reason
    print(f"{action}/{point or 'normal'}: {monotonic() - started:.3f}s", flush=True)


def _fork_worker():
    # This launcher imports only the standard library before forking.
    assert len(list(Path("/proc/self/task").iterdir())) == 1
    pid = os.fork()
    if pid == 0:
        try:
            root, seed, action, point = sys.argv[1:]
            _worker(Path(root), seed, action, point)
        except Exception:  # noqa: BLE001 - report worker failures to the test parent
            traceback.print_exc()
            os._exit(1)
        os._exit(0)
    _, wait_status = os.waitpid(pid, 0)
    status = os.waitstatus_to_exitcode(wait_status)
    if status == -signal.SIGKILL:
        return 128 + signal.SIGKILL
    return status


def _launch(root, seed, action, point=""):
    with subprocess.Popen(
        [sys.executable, __file__, str(root), seed, action, point],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    ) as child:
        try:
            output, _ = child.communicate(timeout=150)
        finally:
            if child.returncode is None:
                os.killpg(child.pid, signal.SIGKILL)
                child.communicate(timeout=10)
    expected = 128 + signal.SIGKILL if point and point != "double_failure" else 0
    assert child.returncode == expected, (point, child.returncode, output)
    if expected:
        assert f"SIGKILL {point}" in output, output
        print(f"recovered test process at {point}", flush=True)
    else:
        print(output.strip(), flush=True)
    return output


class _Stores:
    def __init__(self, seed):
        from neo4j import GraphDatabase
        from pymilvus import MilvusClient

        self.seed = seed
        self.graph = GraphDatabase.driver(
            NEO4J,
            auth=("neo4j", os.environ["I349_NEO4J_PASSWORD"]),
            connection_timeout=10,
        )
        self.vectors = MilvusClient(uri=MILVUS, timeout=15)

    def graph_query(self, query, **params):
        return self.graph.execute_query(query, **params).records

    def owned(self):
        graph = self.graph_query(
            "MATCH (n:SDAEntity) WHERE n.generation STARTS WITH $prefix "
            "RETURN DISTINCT n.generation AS generation",
            prefix=self.seed,
        )
        vectors = self.vectors.list_collections(timeout=15)
        return {row["generation"] for row in graph} | {
            name.removeprefix("sda_")
            for name in vectors
            if name.startswith("sda_" + self.seed)
        }

    def snapshot(self, generation, *, normalize=False):
        assert generation.startswith(self.seed)
        nodes = self.graph_query(
            "MATCH (n:SDAEntity {generation:$g}) "
            "RETURN labels(n) AS labels, properties(n) AS props",
            g=generation,
        )
        edges = self.graph_query(
            "MATCH (a:SDAEntity {generation:$g})-[r]->(b:SDAEntity {generation:$g}) "
            "RETURN coalesce(a.ref,a.name) AS src, type(r) AS type, "
            "coalesce(b.ref,b.name) AS dst, properties(r) AS props",
            g=generation,
        )
        collection = "sda_" + generation
        fields = self.vectors.describe_collection(collection, timeout=15)["fields"]
        vectors = self.vectors.query(
            collection,
            filter="",
            limit=1000,
            consistency_level="Strong",
            output_fields=[field["name"] for field in fields],
            timeout=15,
        )

        def remove_provenance(value):
            if isinstance(value, dict):
                return {
                    key: remove_provenance(item)
                    for key, item in value.items()
                    if key not in {"generation", "build_id"}
                }
            if isinstance(value, list):
                return [remove_provenance(item) for item in value]
            return value

        def canonical(rows):
            return sorted(
                json.dumps(remove_provenance(row) if normalize else row, sort_keys=True)
                for row in rows
            )

        assert nodes and edges and vectors
        assert len(vectors) < 1000, "vector snapshot was truncated"
        return (
            canonical(
                [{**row.data(), "labels": sorted(row["labels"])} for row in nodes]
            ),
            canonical([row.data() for row in edges]),
            canonical(vectors),
        )

    def cleanup(self):
        try:
            for generation in self.owned():
                assert generation.startswith(self.seed)
                self.graph_query(
                    "MATCH (n:SDAEntity {generation:$g}) DETACH DELETE n", g=generation
                )
                name = "sda_" + generation
                if self.vectors.has_collection(name, timeout=15):
                    self.vectors.drop_collection(name, timeout=15)
            assert not self.owned()
        finally:
            self.graph.close()
            self.vectors.close()


def _state(root):
    import sqlite3

    with sqlite3.connect(root / "app.db") as db:
        build = db.execute(
            "SELECT status, generation, affected_files FROM builds ORDER BY id DESC LIMIT 1"
        ).fetchone()
        pointer = db.execute("SELECT generation FROM generation_pointer").fetchone()[0]
    return pointer, *build


def _edit_source(source):
    changes = {
        "tables.json": ("comment", " i349 revised"),
        "fields.json": ("comment", " i349 revised"),
        "dimension_values.json": ("value", "_i349_revised"),
        "tasks.json": ("sql", " /* i349 revised */"),
    }
    for name, (key, suffix) in changes.items():
        path = source / name
        rows = json.loads(path.read_text())
        rows[0][key] = (rows[0].get(key) or "") + suffix
        path.write_text(json.dumps(rows, ensure_ascii=False))


def test_incremental_real_store_recovery(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet

    if not os.getenv("I349_NEO4J_PASSWORD"):
        pytest.skip("opt in with the test namespace credential")
    seed = "i349_" + uuid.uuid4().hex[:12]
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv(
        "DATAAGENT_EMBEDDING_CACHE_PATH", str(tmp_path / "embeddings.db")
    )
    source = tmp_path / "source"
    shutil.copytree(REPO / "samples/demo", source)
    stores = _Stores(seed)
    try:
        assert not stores.owned()
        _launch(tmp_path, seed, "init")
        _launch(tmp_path, seed, "full")
        old = _state(tmp_path)[0]
        original = stores.snapshot(old)
        _edit_source(source)

        for point in PRE_COMMIT:
            _launch(tmp_path, seed, "incremental", point)
            pointer, status, attempted, _ = _state(tmp_path)
            assert (pointer, status) == (old, "running"), point
            assert stores.snapshot(old) == original, point
            _launch(tmp_path, seed, "restart")
            assert _state(tmp_path)[:2] == (old, "failed"), point
            assert stores.owned() == {old}, (point, attempted)
            assert stores.snapshot(old) == original, point

        output = _launch(tmp_path, seed, "incremental", "double_failure")
        assert output.count("injected snapshot failure") == 2
        assert _state(tmp_path)[:2] == (old, "failed")
        assert stores.owned() == {old}
        assert stores.snapshot(old) == original

        _launch(tmp_path, seed, "incremental", "after_commit")
        current, status, attempted, affected = _state(tmp_path)
        assert status == "succeeded" and current == attempted and current != old
        changed = json.loads(affected)
        assert any(key.startswith("table:") for key in changed["entities"])
        assert stores.snapshot(old) == original
        published = stores.snapshot(current)
        for _ in range(2):
            _launch(tmp_path, seed, "restart")
            assert _state(tmp_path)[:3] == (current, "succeeded", current)
            assert stores.owned() == {old, current}
            assert stores.snapshot(current) == published

        _launch(tmp_path, seed, "full")
        full = _state(tmp_path)[0]
        assert full != current
        assert stores.snapshot(current, normalize=True) == stores.snapshot(
            full, normalize=True
        )
    finally:
        stores.cleanup()


if __name__ == "__main__":
    sys.exit(_fork_worker())
