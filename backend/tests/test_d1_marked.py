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
