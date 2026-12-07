import pytest

from semantica_dataagent import document_stage, knowledge
from semantica_dataagent.canonical import Record
from semantica_dataagent.stage_contract import StorageHandles


def test_section_path_is_embedded_once_and_chunk_keeps_its_source_lines(monkeypatch):
    source = "背景说明。\n\n# 支付成功率\n\n## 排除规则\n\n排除内部测试订单。\n"
    records = [
        Record(
            "document",
            {"path": "definition.md", "category": "metrics", "content": source},
            "metrics/definition.md",
        )
    ]
    calls, rows, vectors = [], [], []

    class Graph:
        def execute_query(self, query, params):
            if "CREATE (p:SDAEntity:SDAChunk)" in query:
                rows.extend(params["rows"])
            return {"success": True, "records": []}

    class Vectors:
        def add_vectors(self, embeddings, *, ids, metadata):
            vectors.extend(zip(ids, embeddings, metadata, strict=True))

    def embed(_settings, texts, _stats):
        calls.append(texts)
        return [[float(i)] for i, _ in enumerate(texts)]

    monkeypatch.setattr(knowledge, "embed", embed)
    storage = StorageHandles("test", Graph(), Vectors(), {})
    storage.precompute_vectors(document_stage.vector_texts(records))
    document_stage.write(records, "test", storage)

    assert calls == [
        [
            "背景说明。",
            "支付成功率\n# 支付成功率",
            "支付成功率 / 排除规则\n## 排除规则",
            "支付成功率 / 排除规则\n排除内部测试订单。",
        ]
    ]
    _, vector, metadata = vectors[-1]
    assert vector == [3.0]
    assert metadata["section"] == rows[-1]["section"] == "支付成功率 / 排除规则"
    assert metadata["content"] == rows[-1]["content"] == source.splitlines()[6]
    assert (metadata["start_line"], metadata["end_line"]) == (7, 7)


def test_document_stage_publishes_sections_and_maps_chunks_to_duplicate_instances():
    source = "# 同名\n甲\n# 同名\n乙\n"
    record = Record(
        "document",
        {"path": "example.md", "category": "metrics", "content": source},
        "metrics/example.md",
    )
    sections, chunks = [], []

    class Graph:
        def execute_query(self, query, params):
            if "HAS_SECTION" in query:
                assert params["generation"] == "next"
                sections.extend(params["rows"])
            if "HAS_CHUNK" in query:
                chunks.extend(params["rows"])
            return {"success": True, "records": []}

    class Vectors:
        def add_vectors(self, embeddings, *, ids, metadata):
            pass

    storage = StorageHandles("next", Graph(), Vectors(), {})
    storage._precomputed_vectors = {
        text: [1.0] for text in document_stage.vector_texts([record])
    }
    counts = document_stage.write([record], "next", storage).counts
    assert counts.get("section") == 2
    assert [
        (r["section_path"], r["section_ordinal"], r["line_start"], r["line_end"])
        for r in sections
    ] == [(["同名"], 1, 1, 2), (["同名"], 2, 3, 4)]
    assert [r["section_ref"] for r in chunks] == [
        sections[0]["ref"],
        sections[1]["ref"],
    ]


@pytest.mark.parametrize("previous", [None, "old"])
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("", [([], 1, 1, 0)]),
        ("prelude\n", [([], 1, 1, 1)]),
        ("# A\nx\n# A\ny", [(["A"], 1, 1, 2), (["A"], 2, 3, 4)]),
    ],
)
def test_section_snapshot_rows_across_deletion_and_recreation(
    previous, content, expected
):
    record = Record(
        "document",
        {"path": "definition.md", "category": "metrics", "content": content},
        "metrics/definition.md",
    )
    published = {}

    class Graph:
        def execute_query(self, query, params):
            if "HAS_SECTION" in query:
                assert params["previous_generation"] == previous
                published[params["generation"]] = params["rows"]
            return {"success": True, "records": []}

    class Vectors:
        def add_vectors(self, embeddings, *, ids, metadata):
            pass

    for generation, records in (
        ("first", [record]),
        ("deleted", []),
        ("recreated", [record]),
    ):
        storage = StorageHandles(
            generation, Graph(), Vectors(), {}, previous_generation=previous
        )
        storage._precomputed_vectors = {
            text: [1.0] for text in document_stage.vector_texts(records)
        }
        document_stage.write(records, generation, storage)

    assert published["deleted"] == []
    assert published["recreated"] == published["first"]
    assert [
        (
            row["section_path"],
            row["section_ordinal"],
            row["line_start"],
            row["line_end"],
        )
        for row in published["recreated"]
    ] == expected


def test_document_rows_and_chunks_carry_entry_identity():
    from semantica_dataagent.knowledge_refs import entries_from_data

    item = {
        "id": "orders/policy",
        "rev": "a" * 32,
        "ref": "knowledge:orders/policy@" + "a" * 32,
        "state": {
            "lifecycle": "active",
            "credibility": "verified",
            "review": {"status": "none"},
        },
        "document_ref": "document:model/orders/policy.md",
    }
    record = Record(
        "document",
        {
            "path": "orders/policy.md",
            "category": "model",
            "content": "# rule: policy\n\n正文",
            "knowledge": [item],
        },
        "model/knowledge/business/orders.yaml",
    )
    documents, chunks = [], []

    class Graph:
        def execute_query(self, query, params):
            if "CREATE (d:SDAEntity:SDADocument)" in query:
                documents.extend(params["rows"])
            if "CREATE (p:SDAEntity:SDAChunk)" in query:
                chunks.extend(params["rows"])
            return {"success": True, "records": []}

    class Vectors:
        def add_vectors(self, embeddings, *, ids, metadata):
            pass

    storage = StorageHandles("test", Graph(), Vectors(), {})
    storage._precomputed_vectors = {
        text: [1.0] for text in document_stage.vector_texts([record])
    }
    document_stage.write([record], "test", storage)

    [document] = documents
    assert document["knowledge"].startswith("[{")
    assert document["knowledge_ref"] == item["ref"]
    assert document["knowledge_refs"] == [item["ref"]]
    assert chunks
    for chunk in chunks:
        assert entries_from_data(chunk) == [item]
        assert chunk["knowledge_ref"] == item["ref"]
        assert chunk["knowledge_refs"] == [item["ref"]]
