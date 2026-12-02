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
