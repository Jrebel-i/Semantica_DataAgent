from semantica_dataagent import document_migration


def test_partition_documents_skips_existing_structured_entries():
    docs = [{"ref": "document:a/x.md"}, {"ref": "document:a/y.md", "coexistence": {"entries": ["knowledge:x"]}}]
    assert document_migration.partition_documents(docs) == (["document:a/x.md"], ["document:a/y.md"])


def test_closure_depth_and_limit(monkeypatch):
    def read(ref, **kwargs):
        n = int(ref.split('/')[-1].split('.')[0])
        return {"ref": ref, "category": "a", "path": f"{n}.md", "content": f"[[{n + 1}.md]]"}
    monkeypatch.setattr(document_migration.document_api, "read_document", read)
    docs, truncated = document_migration.resolve_closure(["document:a/0.md"], "p")
    assert len(docs) == 6
    assert truncated


def test_associate_catalog_matches_table_and_field_names(monkeypatch):
    monkeypatch.setattr(document_migration.knowledge, "describe", lambda **kw: [
        {"ref": "table:db.orders", "name": "orders", "fields": [{"name": "customer_id"}]},
        {"ref": "table:db.other", "name": "other", "fields": []},
    ])
    result = document_migration.associate_catalog([{"content": "customer_id"}], "p")
    assert [x["name"] for x in result] == ["orders"]


def test_candidate_selection_never_uses_pointer():
    import pytest
    with pytest.raises(ValueError, match="candidate"):
        document_migration.select_candidate("active", ["active"])
    assert document_migration.select_candidate("active", ["active", "candidate"]) == "candidate"
