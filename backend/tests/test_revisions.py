from pathlib import Path

import yaml

from semantica_dataagent.canonical import CanonicalAdapter

ENTRY = Path("model/knowledge/business/orders.yaml")


def test_registered_writer_can_append_while_repository_is_locked(tmp_path):
    from semantica_dataagent import revisions, source_directory

    with source_directory.repository(tmp_path) as root:
        result = revisions.append_locked(
            root, ENTRY, payload("locked"), expected_rev=None, owner="approval"
        )
    assert revisions.read(tmp_path, ENTRY) == result


def test_override_entry_revision_chain(tmp_path):
    from semantica_dataagent import revisions

    path = Path("model/overrides/orders.yaml")
    initial = {
        "id": "orders",
        "section": "tables",
        "key": "shop.orders",
        "value": {"database": "shop", "name": "orders", "comment": "first"},
    }
    first = revisions.append(
        tmp_path, path, initial, expected_rev=None, owner="overrides_adapter"
    )
    changed = {**initial, "value": {**initial["value"], "comment": "second"}}
    second = revisions.append(
        tmp_path, path, changed, expected_rev=first.rev, owner="overrides_adapter"
    )
    assert revisions.history(tmp_path, path) == [first, second]
    assert second.supersedes_rev == first.rev
    assert revisions.read(tmp_path, path).data == changed
    assert revisions.read(tmp_path, path, rev=first.rev).data == initial
    CanonicalAdapter().read(tmp_path, {})


def payload(content):
    return {
        "id": "orders",
        "rules": [{"id": "policy", "kind": "rule", "content": content}],
    }


def test_legacy_entry_history_and_rollback(tmp_path):
    from semantica_dataagent import revisions

    legacy = tmp_path / ENTRY
    legacy.parent.mkdir(parents=True)
    original = yaml.safe_dump(payload("initial")).encode()
    legacy.write_bytes(original)

    first = revisions.append(
        tmp_path, ENTRY, payload("first"), expected_rev=None, owner="approval"
    )
    second = revisions.append(
        tmp_path, ENTRY, payload("second"), expected_rev=first.rev, owner="approval"
    )
    initial = revisions.history(tmp_path, ENTRY)[0]
    restored = revisions.rollback(
        tmp_path, ENTRY, initial.rev, expected_rev=second.rev, owner="approval"
    )

    assert [
        (r.rev, r.supersedes_rev, r.data) for r in revisions.history(tmp_path, ENTRY)
    ] == [
        (initial.rev, None, payload("initial")),
        (first.rev, initial.rev, payload("first")),
        (second.rev, first.rev, payload("second")),
        (restored.rev, second.rev, payload("initial")),
    ]
    for entry in (initial, first, second, restored):
        assert revisions.read(tmp_path, ENTRY, rev=entry.rev) == entry
    assert revisions.read(tmp_path, ENTRY) == restored
    assert legacy.read_bytes() == original
    [record] = CanonicalAdapter().read(tmp_path, {}).records
    assert record.data["content"] == "# rule: policy\n\ninitial"
    assert record.data["revision"] == {
        "rev": restored.rev,
        "supersedes_rev": second.rev,
        "generation": None,
    }


def test_interrupted_object_write_is_invisible_and_can_be_retried(tmp_path):
    import subprocess
    import sys

    import pytest

    from semantica_dataagent import revisions

    first = revisions.append(
        tmp_path,
        ENTRY,
        payload("published source"),
        expected_rev=None,
        owner="approval",
    )
    old_sources = CanonicalAdapter().read(tmp_path, {})
    program = """
import os
import sys
from pathlib import Path
from semantica_dataagent import revisions

root, entry, expected = sys.argv[1:]
revisions._publish_head = lambda *_: os._exit(73)
revisions.append(
    Path(root), Path(entry),
    {"id": "orders", "rules": [{"id": "policy", "kind": "rule", "content": "interrupted"}]},
    expected_rev=expected, owner="approval",
)
"""
    crashed = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path), str(ENTRY), first.rev],
        check=False,
        timeout=30,
    )
    assert crashed.returncode == 73
    objects = tmp_path / revisions.OBJECTS / Path(*ENTRY.parts[1:])
    (orphan,) = {p.stem for p in objects.glob("*.yaml")} - {first.rev}
    assert revisions.history(tmp_path, ENTRY) == [first]
    assert CanonicalAdapter().read(tmp_path, {}) == old_sources
    with pytest.raises(KeyError, match="unknown committed revision"):
        revisions.read(tmp_path, ENTRY, rev=orphan)

    retry = revisions.append(
        tmp_path, ENTRY, payload("retried"), expected_rev=first.rev, owner="approval"
    )
    assert [
        (r.rev, r.supersedes_rev, r.data) for r in revisions.history(tmp_path, ENTRY)
    ] == [
        (first.rev, None, payload("published source")),
        (retry.rev, first.rev, payload("retried")),
    ]


def test_two_concurrent_writers_with_same_head_get_one_409(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from semantica_dataagent import revisions

    first = revisions.append(
        tmp_path, ENTRY, payload("initial"), expected_rev=None, owner="approval"
    )
    start = Barrier(2)

    def write(content):
        expected = revisions.read(tmp_path, ENTRY).rev
        start.wait(timeout=10)
        try:
            return revisions.append(
                tmp_path,
                ENTRY,
                payload(content),
                expected_rev=expected,
                owner="approval",
            )
        except revisions.RevisionConflict as exc:
            return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(write, ("first contender", "second contender")))
    assert results.count(409) == 1
    winner = next(result for result in results if result != 409)
    assert winner.data in (payload("first contender"), payload("second contender"))
    assert [
        (r.rev, r.supersedes_rev, r.data) for r in revisions.history(tmp_path, ENTRY)
    ] == [
        (first.rev, None, payload("initial")),
        (winner.rev, first.rev, winner.data),
    ]


def test_same_aggregate_identity_cannot_start_a_second_chain(tmp_path):
    import pytest

    from semantica_dataagent import revisions

    first = revisions.append(
        tmp_path, ENTRY, payload("first chain"), expected_rev=None, owner="approval"
    )
    other_path = ENTRY.with_name("renamed.yaml")
    with pytest.raises(revisions.RevisionConflict, match="aggregate identity") as error:
        revisions.append(
            tmp_path,
            other_path,
            payload("second chain"),
            expected_rev=None,
            owner="evolution",
        )
    assert error.value.status_code == 409
    assert revisions.read(tmp_path, other_path) is None
    assert revisions.history(tmp_path, ENTRY) == [first]


def test_revision_rejects_changes_to_inference_inputs(tmp_path):
    import pytest

    from semantica_dataagent import revisions

    path = Path("model/datasets/shop/orders.yaml")
    initial = {
        "table": {"database": "shop", "name": "orders", "comment": "订单"},
        "fields": [
            {
                "database": "shop",
                "table": "orders",
                "name": "id",
                "type": "string",
                "comment": "编号",
                "partition": False,
            }
        ],
    }
    first = revisions.append(
        tmp_path, path, initial, expected_rev=None, owner="approval"
    )
    physical_change = {
        **initial,
        "fields": [{**initial["fields"][0], "type": "bigint"}],
    }
    with pytest.raises(ValueError, match="L0a/L0b inference inputs"):
        revisions.append(
            tmp_path, path, physical_change, expected_rev=first.rev, owner="approval"
        )
    assert revisions.history(tmp_path, path) == [first]


def test_unreadable_committed_object_does_not_fall_back_to_legacy(
    tmp_path, monkeypatch
):
    import pytest

    from semantica_dataagent import revisions

    legacy = tmp_path / ENTRY
    legacy.parent.mkdir(parents=True)
    legacy.write_text(yaml.safe_dump(payload("legacy")))
    saved = revisions.append(
        tmp_path, ENTRY, payload("new"), expected_rev=None, owner="approval"
    )
    obj = tmp_path / revisions.OBJECTS / Path(*ENTRY.parts[1:]) / f"{saved.rev}.yaml"
    read_bytes = Path.read_bytes

    def fail_revision(path):
        if path == obj:
            raise PermissionError("injected unreadable revision")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", fail_revision)
    with pytest.raises(ValueError, match="unreadable revision"):
        CanonicalAdapter().read(tmp_path, {})
    with pytest.raises(ValueError, match="unreadable revision"):
        revisions.read(tmp_path, ENTRY)


def override_entry(section, key, comment):
    table = key.split(".")[-1]
    return {
        "id": "override-" + key.replace(".", "-"),
        "section": section,
        "key": key,
        "value": {"database": "shop", "name": table, "comment": comment},
    }


def test_append_many_rolls_back_every_head_when_one_publish_fails(
    tmp_path, monkeypatch
):
    import pytest

    from semantica_dataagent import revisions

    first_path = Path("model/overrides/first.yaml")
    second_path = Path("model/overrides/second.yaml")
    changes = [
        (first_path, override_entry("tables", "shop.orders", "first")),
        (second_path, override_entry("tables", "shop.users", "second")),
    ]
    original = revisions._publish_head
    calls = 0

    def fail_second(root, path, revision):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("injected publish failure")
        return original(root, path, revision)

    monkeypatch.setattr(revisions, "_publish_head", fail_second)
    with pytest.raises(OSError, match="injected publish failure"):
        revisions.append_many(
            tmp_path, changes, owner="overrides_adapter", commit_message=None
        )
    assert calls == 2
    assert revisions.read(tmp_path, first_path) is None
    assert revisions.read(tmp_path, second_path) is None
    assert list(revisions.active_entries(tmp_path, kind="overrides")) == []
    assert not (tmp_path / ".git" / "dataagent-revision-batch.json").exists()


def test_append_many_without_commit_is_rolled_back_by_repository_recovery(tmp_path):
    from semantica_dataagent import revisions, source_directory

    path = Path("model/overrides/orders.yaml")
    revisions.append_many(
        tmp_path,
        [(path, override_entry("tables", "shop.orders", "uncommitted"))],
        owner="overrides_adapter",
        commit_message="pending override batch",
    )
    assert revisions.read(tmp_path, path) is not None

    with source_directory.repository(tmp_path):
        pass
    assert revisions.read(tmp_path, path) is None
    assert not (tmp_path / ".git" / "dataagent-revision-batch.json").exists()


def test_build_read_recovers_uncommitted_revision_batch(tmp_path):
    from semantica_dataagent import revisions, source_directory
    from semantica_dataagent.knowledge import read_sources
    from semantica_dataagent.project_context import with_source_directory

    with source_directory.repository(tmp_path):
        pass
    path = Path("model/overrides/orders.yaml")
    revisions.append_many(
        tmp_path,
        [(path, override_entry("tables", "shop.orders", "uncommitted"))],
        owner="overrides_adapter",
        commit_message="pending override batch",
    )
    assert (tmp_path / ".git" / "dataagent-revision-batch.json").is_file()

    values = with_source_directory({"_project_type": "warehouse"}, tmp_path)
    read_sources(values, [("source", CanonicalAdapter(), True, {})])

    assert revisions.read(tmp_path, path) is None
    assert not (tmp_path / ".git" / "dataagent-revision-batch.json").exists()


def test_repository_recovery_rolls_back_interrupted_multi_entry_batch(tmp_path):
    import subprocess
    import sys

    from semantica_dataagent import revisions, source_directory

    first_path = Path("model/overrides/first.yaml")
    second_path = Path("model/overrides/second.yaml")
    program = """
import os
import sys
from pathlib import Path
from semantica_dataagent import revisions

root = Path(sys.argv[1])
first = Path("model/overrides/first.yaml")
second = Path("model/overrides/second.yaml")
original = revisions._publish_head
calls = 0

def interrupt(*args, **kwargs):
    global calls
    calls += 1
    if calls == 2:
        os._exit(73)
    return original(*args, **kwargs)

revisions._publish_head = interrupt
revisions.append_many(
    root,
    [
        (first, {
            "id": "override-first",
            "section": "tables",
            "key": "shop.orders",
            "value": {"database": "shop", "name": "orders", "comment": "first"},
        }),
        (second, {
            "id": "override-second",
            "section": "tables",
            "key": "shop.users",
            "value": {"database": "shop", "name": "users", "comment": "second"},
        }),
    ],
    owner="overrides_adapter",
    commit_message="interrupted override batch",
)
"""
    crashed = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path)],
        check=False,
        timeout=30,
    )
    assert crashed.returncode == 73
    assert revisions.read(tmp_path, first_path) is not None
    assert (tmp_path / ".git" / "dataagent-revision-batch.json").is_file()

    with source_directory.repository(tmp_path):
        pass

    assert revisions.read(tmp_path, first_path) is None
    assert revisions.read(tmp_path, second_path) is None
    assert list(revisions.active_entries(tmp_path, kind="overrides")) == []
    assert not (tmp_path / ".git" / "dataagent-revision-batch.json").exists()


def test_repository_recovery_keeps_heads_after_batch_commit(tmp_path):
    from semantica_dataagent import revisions, source_directory

    path = Path("model/overrides/orders.yaml")
    message = "commit override batch"
    with source_directory.repository(tmp_path):
        pass
    revisions.append_many(
        tmp_path,
        [(path, override_entry("tables", "shop.orders", "committed"))],
        owner="overrides_adapter",
        commit_message=message,
    )
    assert (
        tmp_path / ".git" / "dataagent-revision-batch.json"
    ).is_file()
    source_directory.git(tmp_path, "add", "-A")
    source_directory.git(tmp_path, "commit", "--quiet", "-m", message, author="Test")
    before = revisions.read(tmp_path, path)
    assert before is not None

    with source_directory.repository(tmp_path):
        pass
    assert revisions.read(tmp_path, path) == before
    assert not (tmp_path / ".git" / "dataagent-revision-batch.json").exists()
    revisions.complete_batch(tmp_path)


def test_append_many_finishes_uncommitted_batch_without_git(tmp_path):
    from semantica_dataagent import revisions

    first_path = Path("model/overrides/first.yaml")
    second_path = Path("model/overrides/second.yaml")
    written = revisions.append_many(
        tmp_path,
        [
            (first_path, override_entry("tables", "shop.orders", "first")),
            (second_path, override_entry("tables", "shop.users", "second")),
        ],
        owner="overrides_adapter",
        commit_message=None,
        finish=True,
    )
    assert len(written) == 2
    assert revisions.read(tmp_path, first_path).data["value"]["comment"] == "first"
    assert revisions.read(tmp_path, second_path).data["value"]["comment"] == "second"
    assert not (tmp_path / ".git" / "dataagent-revision-batch.json").exists()
