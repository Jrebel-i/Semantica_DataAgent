from semantica_dataagent import document_migration


def test_partition_documents_skips_existing_structured_entries():
    docs = [{"ref": "document:a/x.md"}, {"ref": "document:a/y.md", "coexistence": {"entries": ["knowledge:x"]}}]
    assert document_migration.partition_documents(docs) == (["document:a/x.md"], ["document:a/y.md"])
