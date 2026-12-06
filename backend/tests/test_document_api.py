from dataclasses import asdict

import pytest

from semantica_dataagent.markdown import section_instances


def test_read_section_instance_uses_parser_ranges_and_original_table(monkeypatch):
    from semantica_dataagent import app, document_api

    assert app.document_router is document_api.router
    ref = "document:test/table.md"
    table = "| 字段 | 描述 |\n| --- | --- |\n" + "\n".join(
        f"| 字段{i} | {'说明' * 40}\u2028备注 |" for i in range(35)
    )
    content = (
        f"# 指标 / A\r\n{table.replace(chr(10), chr(13) + chr(10))}\r\n# 指标 / A\r\n尾"
    )
    instances = section_instances(ref, content)
    rows = [
        {"ref": s.ref, **asdict(s), "section_path": list(s.section_path)}
        for s in instances
    ]

    def execute(_graph, _query, params):
        assert params["ref"] == ref
        return [
            {
                "doc": {
                    "ref": ref,
                    "category": "test",
                    "path": "table.md",
                    "content": content,
                },
                "sections": [
                    row
                    for row in rows
                    if params.get("section_ref") in (None, row["ref"])
                ],
            }
        ]

    monkeypatch.setattr(
        document_api.knowledge, "settings", lambda: {"knowledge_generation": "test"}
    )
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(document_api.knowledge, "execute", execute)
    full = document_api.read_document(ref)
    assert full.get("sections") == rows
    assert (full["content"], full["start_line"], full["end_line"]) == (
        content.replace("\r\n", "\n"),
        1,
        instances[-1].line_end,
    )
    for instance, row, body in zip(
        instances, rows, [f"# 指标 / A\n{table}", "# 指标 / A\n尾"], strict=True
    ):
        assert document_api.read_document(ref, section_ref=instance.ref) == {
            "ref": ref,
            "category": "test",
            "path": "table.md",
            "generated": False,
            "content": body,
            "start_line": instance.line_start,
            "end_line": instance.line_end,
            "sections": [row],
        }
    with pytest.raises(ValueError, match="Section instance not found"):
        document_api.read_document(ref, section_ref="section:absent")
    legacy = document_api.read_document(ref, "指标 / A")
    assert legacy["content"] == f"# 指标 / A\n{table}".replace("\u2028", "\n")
