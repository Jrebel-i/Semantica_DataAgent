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
