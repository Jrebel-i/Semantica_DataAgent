import json
from dataclasses import asdict
from pathlib import Path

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


def test_read_document_returns_structured_reference_for_current_entry(
    tmp_path, monkeypatch
):
    from semantica_dataagent import document_api, revisions

    root = tmp_path / "source"
    root.mkdir()
    entry = Path("model/knowledge/business/orders.yaml")
    revision = revisions.append(
        root,
        entry,
        {
            "id": "orders",
            "rules": [{"id": "policy", "kind": "rule", "content": "原文"}],
        },
        expected_rev=None,
        owner="approval",
    )
    document = "document:model/orders/policy.md"
    knowledge_ref = f"knowledge:orders/policy@{revision.rev}"
    item = {
        "id": "orders/policy",
        "rev": revision.rev,
        "ref": knowledge_ref,
        "state": {
            "lifecycle": "active",
            "credibility": "verified",
            "review": {"status": "none"},
        },
        "document_ref": document,
    }
    row = {
        "doc": {
            "ref": document,
            "category": "model",
            "path": "orders/policy.md",
            "content": "# rule: policy\n\n原文",
            "knowledge": json.dumps([item], ensure_ascii=False),
        },
        "sections": [],
    }

    def execute(_graph, _query, params):
        assert params["ref"] == knowledge_ref
        assert params["knowledge_ref"] == knowledge_ref
        return [row]

    monkeypatch.setattr(
        document_api.knowledge,
        "settings",
        lambda: {
            "knowledge_generation": "test",
            "source_directory": str(root),
        },
    )
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(document_api.knowledge, "execute", execute)
    assert document_api.read_document(knowledge_ref) == {
        "ref": knowledge_ref,
        "category": "model",
        "path": "orders/policy.md",
        "content": "# rule: policy\n\n原文",
        "start_line": 1,
        "end_line": 3,
        "generated": False,
        "doc_ref": document,
        "knowledge": [item],
        "knowledge_refs": [knowledge_ref],
        "knowledge_ref": knowledge_ref,
        "state": item["state"],
        "sections": [],
    }


def test_read_document_restores_retired_entry_from_source_with_status(
    tmp_path, monkeypatch
):
    from semantica_dataagent import document_api, revisions
    from semantica_dataagent.markdown import section_instances

    root = tmp_path / "source"
    root.mkdir()
    entry = Path("model/knowledge/business/orders.yaml")
    first = revisions.append(
        root,
        entry,
        {
            "id": "orders",
            "rules": [{"id": "policy", "kind": "rule", "content": "旧版"}],
        },
        expected_rev=None,
        owner="approval",
    )
    revisions.append(
        root,
        entry,
        {
            "id": "orders",
            "rules": [{"id": "policy", "kind": "rule", "content": "新版"}],
        },
        expected_rev=first.rev,
        owner="approval",
    )
    old_ref = f"knowledge:orders/policy@{first.rev}"
    monkeypatch.setattr(
        document_api.knowledge,
        "settings",
        lambda: {
            "knowledge_generation": "test",
            "source_directory": str(root),
        },
    )
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(document_api.knowledge, "execute", lambda *_: [])
    result = document_api.read_document(old_ref)
    assert result["ref"] == old_ref
    assert result["doc_ref"] == "document:model/orders/policy.md"
    assert (result["category"], result["path"]) == ("model", "orders/policy.md")
    assert result["content"] == "# rule: policy\n\n旧版"
    assert result["knowledge_ref"] == old_ref
    assert result["knowledge_refs"] == [old_ref]
    assert result["state"]["lifecycle"] == "retired"
    assert result["knowledge"] == [
        {
            "ref": old_ref,
            "id": "orders/policy",
            "rev": first.rev,
            "content": "# rule: policy\n\n旧版",
            "document_ref": "document:model/orders/policy.md",
            "state": {
                "lifecycle": "retired",
                "credibility": "verified",
                "review": {"status": "none"},
            },
            "retired": True,
            "source": entry.as_posix(),
        }
    ]
    [section] = section_instances(
        "document:model/orders/policy.md", "# rule: policy\n\n旧版"
    )
    assert result["sections"] == [
        {
            **asdict(section),
            "ref": section.ref,
            "section_path": list(section.section_path),
        }
    ]
    document_api.DocumentView.model_validate(result)


def test_read_document_restores_deleted_override_without_a_document_anchor(
    tmp_path, monkeypatch
):
    from override_fixtures import seed_override_entries_locked

    from semantica_dataagent import document_api, revisions

    root = tmp_path / "source"
    seed_override_entries_locked(
        root,
        {
            "version": 1,
            "tables": {
                "shop.orders": {
                    "database": "shop",
                    "name": "orders",
                    "comment": "已审",
                }
            },
        },
    )
    [(path, first)] = list(revisions.active_entries(root, kind="overrides"))
    revisions.append(
        root,
        path,
        {**first.data, "deleted": True},
        expected_rev=first.rev,
        owner="overrides_adapter",
    )
    reference = f"knowledge:{path.stem}"
    monkeypatch.setattr(
        document_api.knowledge,
        "settings",
        lambda: {
            "knowledge_generation": "test",
            "source_directory": str(root),
        },
    )
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(document_api.knowledge, "execute", lambda *_: [])
    result = document_api.read_document(reference)
    assert result["ref"] == reference
    assert "doc_ref" not in result
    assert (result["category"], result["path"]) == ("model", path.as_posix()[6:])
    assert result["state"]["lifecycle"] == "retired"
    assert result["knowledge"][0]["retired"] is True
    assert result["knowledge"][0]["source"] == path.as_posix()


def test_read_document_by_legacy_anchor_returns_its_structured_identity(
    tmp_path, monkeypatch
):
    from semantica_dataagent import document_api

    document = "document:model/orders/policy.md"
    item = {
        "id": "orders/policy",
        "rev": "a" * 32,
        "ref": "knowledge:orders/policy@" + "a" * 32,
        "state": {
            "lifecycle": "active",
            "credibility": "verified",
            "review": {"status": "none"},
        },
        "document_ref": document,
    }

    def execute(_graph, _query, params):
        assert params["ref"] == document
        assert params["knowledge_ref"] == ""
        return [
            {
                "doc": {
                    "ref": document,
                    "category": "model",
                    "path": "orders/policy.md",
                    "content": "# rule: policy\n\n原文",
                    "knowledge": json.dumps([item], ensure_ascii=False),
                },
                "sections": [],
            }
        ]

    monkeypatch.setattr(
        document_api.knowledge,
        "settings",
        lambda: {"knowledge_generation": "test", "source_directory": str(tmp_path)},
    )
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(document_api.knowledge, "execute", execute)
    assert document_api.read_document(document) == {
        "ref": document,
        "category": "model",
        "path": "orders/policy.md",
        "content": "# rule: policy\n\n原文",
        "start_line": 1,
        "end_line": 3,
        "generated": False,
        "doc_ref": document,
        "knowledge": [item],
        "knowledge_refs": [item["ref"]],
        "knowledge_ref": item["ref"],
        "state": item["state"],
        "sections": [],
    }
