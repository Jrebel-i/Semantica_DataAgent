"""Search degrades only when the Milvus collection does not exist."""

import logging

import pytest
from pymilvus.exceptions import MilvusException

from semantica_dataagent import knowledge
from semantica_dataagent.storage_errors import StorageUnavailable

QUERY = "orders-quarantine-9f1c"
ITEM = {"ref": "table:shop.orders", "name": "orders"}


def prepare_search(monkeypatch, generation, uri):
    monkeypatch.setattr(
        knowledge,
        "settings",
        lambda: {"knowledge_generation": generation, "milvus_uri": uri},
    )
    monkeypatch.setattr(knowledge, "embed", lambda *_: [[1.0, 0.0]])
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())

    def execute(_store, _query, params):
        if "seeds" in params:
            return []
        return [{"source": "exact", "item": dict(ITEM)}]

    monkeypatch.setattr(knowledge, "execute", execute)


def warning_text(caplog):
    records = [
        record
        for record in caplog.records
        if record.name == knowledge.__name__ and record.levelno == logging.WARNING
    ]
    assert records, "expected a degradation warning"
    return "\n".join(record.getMessage() for record in records)


def test_load_collection_missing_collection_degrades_to_lexical(monkeypatch, caplog):
    generation = "missing-at-load"
    collection = f"sda_{generation}"
    prepare_search(monkeypatch, generation, "http://missing-load:19530")

    class MissingCollectionClient:
        def __init__(self, **kwargs):
            pass

        def load_collection(self, name):
            raise MilvusException(
                code=100,
                message=f"collection not found[collection={name}]",
            )

        def close(self):
            pass

    monkeypatch.setattr(knowledge, "MilvusClient", MissingCollectionClient)

    with caplog.at_level(logging.WARNING, logger=knowledge.__name__):
        results = knowledge.search(QUERY, "all", 10)

    assert [result["ref"] for result in results] == [ITEM["ref"]]
    assert results[0]["name"] == ITEM["name"]
    assert "exact" in results[0]["sources"]
    text = warning_text(caplog)
    assert collection in text
    assert generation in text
    assert QUERY not in text


def test_search_missing_collection_degrades_to_lexical(monkeypatch, caplog):
    generation = "missing-at-search"
    collection = f"sda_{generation}"
    prepare_search(monkeypatch, generation, "http://missing-search:19530")

    class MissingCollectionVectors:
        def search(self, **kwargs):
            raise MilvusException(
                code=100,
                message=f"collection not found[collection={kwargs['collection_name']}]",
            )

    monkeypatch.setattr(knowledge, "read_vectors", lambda _: MissingCollectionVectors())

    with caplog.at_level(logging.WARNING, logger=knowledge.__name__):
        results = knowledge.search(QUERY, "all", 10)

    assert [result["ref"] for result in results] == [ITEM["ref"]]
    assert results[0]["name"] == ITEM["name"]
    assert "exact" in results[0]["sources"]
    text = warning_text(caplog)
    assert collection in text
    assert generation in text
    assert QUERY not in text


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (100, "permission denied"),
        (7, "collection not found[collection=sda_other-error]"),
    ],
    ids=["missing-message", "missing-code"],
)
def test_other_milvus_errors_still_propagate(monkeypatch, code, message):
    prepare_search(monkeypatch, "other-error", "http://other-error:19530")

    class FailingVectors:
        def search(self, **kwargs):
            raise MilvusException(code=code, message=message)

    monkeypatch.setattr(knowledge, "read_vectors", lambda _: FailingVectors())

    with pytest.raises(MilvusException) as caught:
        knowledge.search(QUERY, "all", 10)

    assert type(caught.value) is MilvusException
    assert caught.value.code == code
    assert caught.value.message == message


def test_unreachable_milvus_still_raises_storage_unavailable(monkeypatch):
    prepare_search(monkeypatch, "unreachable", "http://unreachable:19530")

    class UnreachableClient:
        def __init__(self, **kwargs):
            raise ConnectionError("connect failed")

    monkeypatch.setattr(knowledge, "MilvusClient", UnreachableClient)

    with pytest.raises(StorageUnavailable) as caught:
        knowledge.search(QUERY, "all", 10)

    assert type(caught.value) is StorageUnavailable
    assert str(caught.value) == "Milvus storage is unavailable"


def test_collection_missing_accepts_callable_code(monkeypatch, caplog):
    generation = "callable-code"
    prepare_search(monkeypatch, generation, "http://callable-code:19530")

    class CallableCodeVectors:
        def search(self, **kwargs):
            exc = MilvusException(
                message=f"collection not found[collection={kwargs['collection_name']}]"
            )
            exc._code = lambda: 100
            raise exc

    monkeypatch.setattr(knowledge, "read_vectors", lambda _: CallableCodeVectors())

    with caplog.at_level(logging.WARNING, logger=knowledge.__name__):
        results = knowledge.search(QUERY, "all", 10)

    assert [result["ref"] for result in results] == [ITEM["ref"]]
    assert generation in warning_text(caplog)
