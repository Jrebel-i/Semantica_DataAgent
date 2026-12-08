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
