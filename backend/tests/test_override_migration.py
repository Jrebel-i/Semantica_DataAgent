import pytest

from semantica_dataagent import revisions, semantic_overrides


def test_migration_retry_preserves_entries_after_interruption(tmp_path, monkeypatch):
    source = semantic_overrides.legacy_override_file_path(tmp_path)
    source.parent.mkdir(parents=True)
    source.write_text(
        "version: 1\ntables:\n  orders:\n    database: shop\n    name: orders\n"
        "    comment: Orders\nconcepts:\n  revenue:\n    name: Revenue\n"
    )
    original = revisions._publish_head
    calls = 0

    def interrupt(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("interrupted")
        return original(*args, **kwargs)

    monkeypatch.setattr(revisions, "_publish_head", interrupt)
    with pytest.raises(OSError, match="interrupted"):
        semantic_overrides.migrate_override_file(tmp_path)
    monkeypatch.setattr(revisions, "_publish_head", original)
    report = semantic_overrides.migrate_override_file(tmp_path)
    assert report == {"before": 2, "after": 2, "differences": []}
    entries = list(revisions.active_entries(tmp_path, kind="overrides"))
    assert {(r.data["section"], r.data["key"]) for _, r in entries} == {
        ("tables", "orders"),
        ("concepts", "revenue"),
    }
    assert all(len(revisions.history(tmp_path, path)) == 1 for path, _ in entries)
    assert semantic_overrides.migrate_override_file(tmp_path) == report
    assert source.is_file()


def test_migrated_entries_can_be_read_with_stable_revision_identity(tmp_path):
    source = semantic_overrides.legacy_override_file_path(tmp_path)
    source.parent.mkdir(parents=True)
    source.write_text("version: 1\nconcepts:\n  revenue:\n    name: Revenue\n")
    semantic_overrides.migrate_override_file(tmp_path)

    document, entries = semantic_overrides.read_model_overrides(tmp_path)
    assert document["concepts"] == {"revenue": {"name": "Revenue"}}
    [entry] = entries
    assert entry.data["id"].startswith("override-")
    assert entry.supersedes_rev is None
    path = semantic_overrides.override_entry_path("concepts", "revenue")
    assert revisions.read(tmp_path, path, rev=entry.rev) == entry
