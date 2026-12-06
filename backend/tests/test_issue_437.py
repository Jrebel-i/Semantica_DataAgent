"""Fulltext index migration reached through table writes and knowledge search."""

import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from semantica_dataagent import knowledge, table_stage
from semantica_dataagent.canonical import Record
from semantica_dataagent.stage_contract import StorageHandles

V1 = "sda_knowledge"
V2 = "sda_knowledge_v2"
V3 = "sda_knowledge_v3"
TABLE = Record("table", {"database": "shop", "name": "orders", "comment": "refund"})


class Graph:
    def __init__(self, crash=None):
        self.indexes = {V1: "ONLINE"}
        self.routes = set()
        self.drain_pending = False
        self.crash = crash
        self.read_indexes = []
        self.ddl = {}
        self.legacy_transactions = []
        self.draining = []

    def execute_query(self, query, params):
        rows = []
        if query.startswith("CREATE FULLTEXT INDEX"):
            index = query.split()[3]
            self.ddl[index] = query
            if "IF NOT EXISTS" not in query and index in self.indexes:
                raise AssertionError(f"index {index} already exists")
            self.indexes.setdefault(index, "POPULATING")
        elif query.startswith("CALL db.awaitIndex"):
            index = params.get("index") or re.search(r"'([^']+)'", query)[1]
            if index == V3:
                self._interrupt("await")
            assert index in self.indexes, f"cannot await missing index {index}"
            self.indexes[index] = "ONLINE"
        elif query.startswith("MERGE"):
            index = params["index"]
            assert self.indexes[index] == "ONLINE"
            if index == V3:
                self._interrupt("switch")
                if V3 not in self.routes:
                    self.drain_pending = True
                rows = [{"drain_pending": self.drain_pending}]
            self.routes.add(index)
        elif query.startswith("SHOW TRANSACTIONS"):
            self._interrupt("drain")
            if "currentQuery" in query:
                rows = [{"transactionId": tx} for tx in self.legacy_transactions]
            else:
                self.draining.extend(params["pending"])
                self.legacy_transactions.clear()
        elif "REMOVE route.drain_pending" in query:
            assert not self.legacy_transactions
            self.drain_pending = False
        elif query.startswith("DROP INDEX"):
            pytest.fail(f"upgrade must preserve the compatibility window: {query}")
        elif "db.index.fulltext.queryNodes" in query:
            index = next((name for name in (V3, V2) if name in self.routes), V1)
            self.read_indexes.append(index)
            assert self.indexes.get(index) == "ONLINE", f"{index} is unavailable"
            rows = [{"source": "fulltext", "item": {"ref": "table:shop.orders"}}]
        return {"success": True, "records": rows}

    def _interrupt(self, step):
        if self.crash is not None:
            self.crash(step, self)


@pytest.fixture
def stores(monkeypatch):
    graph = Graph()
    vectors = SimpleNamespace(
        add_vectors=lambda *a, **kw: None, search=lambda **kw: [[]]
    )
    monkeypatch.setattr(knowledge, "settings", lambda: {"knowledge_generation": "g"})
    monkeypatch.setattr(
        knowledge.project_context, "generation_is_readable", lambda *_: True
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: graph)
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: vectors)
    monkeypatch.setattr(knowledge, "embed", lambda *_: [[1.0, 0.0]])
    return graph, vectors


def _build(stores):
    graph, vectors = stores
    table_stage.write([TABLE], "g", StorageHandles("g", graph, vectors, {}))


def _assert_search(graph, index):
    before = knowledge.round_trip_counts()["neo4j"]
    hits = knowledge.search("refund", "tables", 1)
    assert [hit["ref"] for hit in hits] == ["table:shop.orders"]
    assert graph.read_indexes[-1] == index
    assert knowledge.round_trip_counts()["neo4j"] - before == 2


def test_build_upgrades_shared_fulltext_index(stores):
    graph, _ = stores
    _assert_search(graph, V1)

    _build(stores)

    assert graph.indexes == {V1: "ONLINE", V2: "ONLINE", V3: "ONLINE"}
    assert "SDAMetricDefinition" not in graph.ddl[V2]
    assert "SDAConcept" in graph.ddl[V3]
    assert "SDAMetricDefinition" in graph.ddl[V3]
    assert "n.expression" in graph.ddl[V3]
    assert "n.synonyms" in graph.ddl[V3]
    assert "n.section" in graph.ddl[V3]
    _assert_search(graph, V3)


def test_new_store_builds_both_online_routes(stores):
    graph, _ = stores
    graph.indexes.clear()

    _build(stores)

    assert graph.indexes == {V2: "ONLINE", V3: "ONLINE"}
    _assert_search(graph, V3)


def test_upgraded_store_keeps_previous_routes_available(stores):
    graph, _ = stores
    _build(stores)
    _build(stores)

    assert graph.indexes == {V1: "ONLINE", V2: "ONLINE", V3: "ONLINE"}
    assert graph.routes == {V2, V3}
    graph.routes.remove(V3)
    _assert_search(graph, V2)


def test_cutover_drains_old_readers(stores):
    graph, _ = stores
    graph.legacy_transactions = ["neo4j-transaction-1"]

    _build(stores)

    assert graph.draining == ["neo4j-transaction-1"]
    assert not graph.drain_pending
    _assert_search(graph, V3)


@pytest.mark.parametrize(
    ("interrupt_before", "state", "read_index"),
    [("await", "POPULATING", V2), ("switch", "ONLINE", V2), ("drain", "ONLINE", V3)],
    ids=["created-v3", "v3-online-before-switch", "switched-before-drain"],
)
def test_restart_finishes_upgrade(
    stores, tmp_path, interrupt_before, state, read_index
):
    graph, _ = stores
    committed = tmp_path / "committed.json"
    result = subprocess.run(
        [sys.executable, __file__, str(committed), interrupt_before],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == -signal.SIGKILL, (
        result.stderr or "build missed crash point"
    )
    graph.indexes, routes, graph.drain_pending = json.loads(committed.read_text())
    graph.routes = set(routes)
    assert graph.indexes == {V1: "ONLINE", V2: "ONLINE", V3: state}
    _assert_search(graph, read_index)

    _build(stores)

    assert graph.indexes == {V1: "ONLINE", V2: "ONLINE", V3: "ONLINE"}
    assert not graph.drain_pending
    _assert_search(graph, V3)


if __name__ == "__main__":
    committed_path = Path(sys.argv[1])
    crash_point = sys.argv[2]

    def crash(step, graph):
        if step == crash_point:
            committed_path.write_text(
                json.dumps([graph.indexes, sorted(graph.routes), graph.drain_pending])
            )
            os.kill(os.getpid(), signal.SIGKILL)

    knowledge.embed = lambda *_: [[1.0, 0.0]]
    _build((Graph(crash), SimpleNamespace(add_vectors=lambda *a, **kw: None)))
