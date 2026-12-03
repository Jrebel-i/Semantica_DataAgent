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
TABLE = Record("table", {"database": "shop", "name": "orders", "comment": "refund"})


class Graph:
    def __init__(self, crash=None):
        self.indexes = {V1: "ONLINE"}
        self.route = None
        self.crash = crash
        self.read_indexes = []
        self.dropped = []
        self.create_v2 = ""
        self.legacy_transactions = []
        self.draining = []

    def execute_query(self, query, params):
        rows = []
        if query.startswith("CREATE FULLTEXT INDEX"):
            index = query.split()[3]
            if index == V2:
                self.create_v2 = query
            if "IF NOT EXISTS" not in query and index in self.indexes:
                raise AssertionError(f"index {index} already exists")
            self.indexes.setdefault(index, "POPULATING")
        elif query.startswith("CALL db.awaitIndex"):
            self._interrupt("await")
            index = params.get("index") or re.search(r"'([^']+)'", query)[1]
            assert index in self.indexes, f"cannot await missing index {index}"
            self.indexes[index] = "ONLINE"
        elif query.startswith("MERGE"):
            self._interrupt("switch")
            assert self.indexes[V2] == "ONLINE"
            self.route = V2
        elif query.startswith("SHOW FULLTEXT INDEXES"):
            rows = [
                {"name": name, "state": state}
                for name, state in self.indexes.items()
                if name == V1
            ]
        elif query.startswith("SHOW TRANSACTIONS"):
            if "currentQuery" in query:
                rows = [{"transactionId": tx} for tx in self.legacy_transactions]
            else:
                self.draining.extend(params["pending"])
                self.legacy_transactions.clear()
        elif query.startswith("DROP INDEX"):
            self._interrupt("drop")
            assert not self.legacy_transactions, "V1 dropped with an active reader"
            index = query.split()[2]
            self.dropped.append(index)
            self.indexes.pop(index, None)
        elif "db.index.fulltext.queryNodes" in query:
            index = params.get("knowledge_v1", V1)
            if "SDAKnowledgeIndex" in query and self.route == params["knowledge_v2"]:
                index = self.route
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

    assert graph.indexes == {V2: "ONLINE"}
    assert "SDAConcept" in graph.create_v2
    assert "n.synonyms" in graph.create_v2
    assert "n.section" in graph.create_v2
    _assert_search(graph, V2)


def test_new_store_builds_v2_directly(stores):
    graph, _ = stores
    graph.indexes.clear()

    _build(stores)

    assert graph.indexes == {V2: "ONLINE"}
    assert graph.dropped == []
    _assert_search(graph, V2)


def test_upgraded_store_builds_again_without_deleting_any_index(stores):
    graph, _ = stores
    _build(stores)

    _build(stores)

    assert graph.indexes == {V2: "ONLINE"}
    assert graph.dropped == [V1]
    _assert_search(graph, V2)


def test_drop_waits_for_queries_that_could_have_selected_v1(stores):
    graph, _ = stores
    graph.legacy_transactions = ["neo4j-transaction-1"]

    _build(stores)

    assert graph.draining == ["neo4j-transaction-1"]
    assert graph.dropped == [V1]
    _assert_search(graph, V2)


@pytest.mark.parametrize(
    ("interrupt_before", "state", "read_index"),
    [("await", "POPULATING", V1), ("switch", "ONLINE", V1), ("drop", "ONLINE", V2)],
    ids=["created-v2", "v2-online-before-switch", "switched-before-drop"],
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
    graph.indexes, graph.route = json.loads(committed.read_text())
    assert graph.indexes == {V1: "ONLINE", V2: state}
    _assert_search(graph, read_index)

    _build(stores)

    assert graph.indexes == {V2: "ONLINE"}
    _assert_search(graph, V2)


if __name__ == "__main__":
    committed_path = Path(sys.argv[1])
    crash_point = sys.argv[2]

    def crash(step, graph):
        if step == crash_point:
            committed_path.write_text(json.dumps([graph.indexes, graph.route]))
            os.kill(os.getpid(), signal.SIGKILL)

    knowledge.embed = lambda *_: [[1.0, 0.0]]
    _build((Graph(crash), SimpleNamespace(add_vectors=lambda *a, **kw: None)))
