"""Search degrades only when the Milvus collection does not exist."""

import logging

import pytest
from pymilvus.exceptions import ErrorCode, MilvusException
from semantica_dataagent import knowledge
from semantica_dataagent.storage_errors import StorageUnavailable

QUERY = "orders-quarantine-9f1c"
ITEM = {"ref": "table:shop.orders", "name": "orders"}
GRAPH_ITEM = {"ref": "field:shop.orders.id", "name": "id"}
COLLECTION = "sda_fixed"


def missing_collection(collection):
    return MilvusException(
        code=ErrorCode.COLLECTION_NOT_FOUND,
        message=f"collection not found[collection={collection}]",
    )


def prepare_search(monkeypatch, generation, uri, register_readable_generation):
    register_readable_generation(generation)
    monkeypatch.setattr(
        knowledge,
        "settings",
        lambda: {"knowledge_generation": generation, "milvus_uri": uri},
    )
    monkeypatch.setattr(knowledge, "embed", lambda *_: [[1.0, 0.0]])
    monkeypatch.setattr(
        knowledge.project_context, "generation_is_readable", lambda *_: True
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(knowledge, "collection_name", lambda _values: COLLECTION)

    def execute(_store, _query, params):
        if "seeds" in params:
            return [{"seed_ref": ITEM["ref"], "item": dict(GRAPH_ITEM)}]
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


def assert_degraded_results(results, caplog, generation):
    refs = [result["ref"] for result in results]
    assert ITEM["ref"] in refs
    assert GRAPH_ITEM["ref"] in refs
    lexical = next(result for result in results if result["ref"] == ITEM["ref"])
    assert lexical["name"] == ITEM["name"]
    assert "exact" in lexical["sources"]
    text = warning_text(caplog)
    assert COLLECTION in text
    assert generation in text
    assert QUERY not in text


@pytest.mark.parametrize("phase", ["load", "search"])
def test_missing_collection_degrades_only_vector_side(
    monkeypatch, caplog, phase, register_readable_generation
):
    generation = f"missing_at_{phase}"
    prepare_search(
        monkeypatch,
        generation,
        f"http://missing-{phase}:19530",
        register_readable_generation,
    )

    if phase == "load":

        class MissingCollectionClient:
            def __init__(self, **kwargs):
                pass

            def load_collection(self, name):
                raise missing_collection(name)

            def close(self):
                pass

        monkeypatch.setattr(knowledge, "MilvusClient", MissingCollectionClient)
    else:

        class MissingCollectionClient:
            def search(self, **kwargs):
                raise missing_collection(kwargs["collection_name"])

        monkeypatch.setattr(
            knowledge, "read_vectors", lambda _: MissingCollectionClient()
        )

    with caplog.at_level(logging.WARNING, logger=knowledge.__name__):
        results = knowledge.search(QUERY, "all", 10)

    assert_degraded_results(results, caplog, generation)


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (ErrorCode.COLLECTION_NOT_FOUND, "permission denied"),
        (7, "collection not found[collection=sda_fixed]"),
    ],
    ids=["missing-message", "missing-code"],
)
def test_other_milvus_errors_still_propagate(
    monkeypatch, code, message, register_readable_generation
):
    prepare_search(
        monkeypatch,
        "other_error",
        "http://other-error:19530",
        register_readable_generation,
    )

    class FailingVectors:
        def search(self, **kwargs):
            raise MilvusException(code=code, message=message)

    monkeypatch.setattr(knowledge, "read_vectors", lambda _: FailingVectors())

    with pytest.raises(MilvusException) as caught:
        knowledge.search(QUERY, "all", 10)

    assert type(caught.value) is MilvusException
    assert caught.value.code == code
    assert caught.value.message == message


def test_unreachable_milvus_still_raises_storage_unavailable(
    monkeypatch, register_readable_generation
):
    prepare_search(
        monkeypatch,
        "unreachable",
        "http://unreachable:19530",
        register_readable_generation,
    )

    class UnreachableClient:
        def __init__(self, **kwargs):
            raise ConnectionError("connect failed")

    monkeypatch.setattr(knowledge, "MilvusClient", UnreachableClient)

    with pytest.raises(StorageUnavailable) as caught:
        knowledge.search(QUERY, "all", 10)

    assert type(caught.value) is StorageUnavailable
    assert str(caught.value) == "Milvus storage is unavailable"


class CallableCodeException(MilvusException):
    @property
    def code(self):
        return lambda: ErrorCode.COLLECTION_NOT_FOUND


def test_collection_missing_accepts_callable_code(
    monkeypatch, caplog, register_readable_generation
):
    generation = "callable_code"
    prepare_search(
        monkeypatch,
        generation,
        "http://callable-code:19530",
        register_readable_generation,
    )

    class CallableCodeVectors:
        def search(self, **kwargs):
            raise CallableCodeException(
                message=f"collection not found[collection={kwargs['collection_name']}]"
            )

    monkeypatch.setattr(knowledge, "read_vectors", lambda _: CallableCodeVectors())

    with caplog.at_level(logging.WARNING, logger=knowledge.__name__):
        results = knowledge.search(QUERY, "all", 10)

    assert_degraded_results(results, caplog, generation)
