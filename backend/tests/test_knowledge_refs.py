"""Structured knowledge references: parse, project, resolve and index."""

import json
from pathlib import Path

import pytest
from override_fixtures import seed_override_entries_locked

from semantica_dataagent import revisions
from semantica_dataagent.canonical import CanonicalAdapter, Record
from semantica_dataagent.knowledge_refs import (
    ParsedRef,
    entries_from_data,
    knowledge_ref,
    knowledge_reference_index,
    knowledge_refs_for_document,
    metrics_document_ref,
    parse_ref,
    resolve_knowledge_ref,
)
from semantica_dataagent.provenance import graph_properties, read_graph_provenance

KNOWLEDGE = Path("model/knowledge/business/orders.yaml")


def payload(*rules):
    return {"id": "orders", "rules": list(rules)}


def rule(rule_id, content, kind="rule"):
    return {"id": rule_id, "kind": kind, "content": content}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("document:model/orders.md", ParsedRef("document", "model/orders.md", None)),
        ("knowledge:orders", ParsedRef("knowledge", "orders", None)),
        (
            "knowledge:orders/policy@0123456789abcdef0123456789abcdef",
            ParsedRef("knowledge", "orders/policy", "0123456789abcdef0123456789abcdef"),
        ),
    ],
)
def test_parse_ref_splits_kind_identity_and_revision(value, expected):
    assert parse_ref(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "orders",
        "knowledge:",
        ":orders",
        "knowledge:@rev",
        "knowledge:orders/policy@",
    ],
)
def test_parse_ref_rejects_an_empty_kind_identity_or_revision(value):
    with pytest.raises(ValueError, match="Invalid reference"):
        parse_ref(value)


def test_parse_ref_does_not_treat_an_unterminated_suffix_as_a_revision():
    assert parse_ref("knowledge:orders/") == ParsedRef("knowledge", "orders/", None)


def test_knowledge_ref_and_generated_document_anchor_round_trip(tmp_path):
    first = revisions.append(
        tmp_path,
        KNOWLEDGE,
        payload(rule("policy", "policy text")),
        expected_rev=None,
        owner="approval",
    )
    records = CanonicalAdapter().read(tmp_path, {}).records
    [record] = records
    item = record.data["knowledge"][0]
    assert record.kind == "document"
    assert record.data["path"] == "orders/policy.md"
    assert record.data["revision"] == {
        "rev": first.rev,
        "supersedes_rev": None,
        "generation": None,
    }
    assert item == {
        "id": "orders/policy",
        "rev": first.rev,
        "ref": f"knowledge:orders/policy@{first.rev}",
        "state": {
            "lifecycle": "active",
            "credibility": "verified",
            "review": {"status": "none"},
        },
        "document_ref": "document:model/orders/policy.md",
    }
    properties = graph_properties(record.data)
    assert properties["knowledge_ref"] == f"knowledge:orders/policy@{first.rev}"
    assert properties["knowledge_refs"] == [f"knowledge:orders/policy@{first.rev}"]
    assert json.loads(properties["knowledge"]) == [item]
    assert read_graph_provenance(properties)["knowledge"] == [item]


def test_canonical_projection_keeps_one_reference_per_rule(tmp_path):
    first = revisions.append(
        tmp_path,
        KNOWLEDGE,
        payload(rule("policy", "policy"), rule("example", "example", "example")),
        expected_rev=None,
        owner="approval",
    )
    records = CanonicalAdapter().read(tmp_path, {}).records
    assert [(record.data["path"], record.data["knowledge"]) for record in records] == [
        (
            "orders/policy.md",
            [
                {
                    "id": "orders/policy",
                    "rev": first.rev,
                    "ref": f"knowledge:orders/policy@{first.rev}",
                    "state": {
                        "lifecycle": "active",
                        "credibility": "verified",
                        "review": {"status": "none"},
                    },
                    "document_ref": "document:model/orders/policy.md",
                }
            ],
        ),
        (
            "orders/example.md",
            [
                {
                    "id": "orders/example",
                    "rev": first.rev,
                    "ref": f"knowledge:orders/example@{first.rev}",
                    "state": {
                        "lifecycle": "active",
                        "credibility": "verified",
                        "review": {"status": "none"},
                    },
                    "document_ref": "document:model/orders/example.md",
                }
            ],
        ),
    ]
    properties = graph_properties(records[0].data)
    assert properties["knowledge_refs"] == [f"knowledge:orders/policy@{first.rev}"]
    assert properties["knowledge_ref"] == f"knowledge:orders/policy@{first.rev}"


def test_resolve_tracks_head_and_retires_superseded_revisions(tmp_path):
    first = revisions.append(
        tmp_path,
        KNOWLEDGE,
        payload(rule("policy", "first")),
        expected_rev=None,
        owner="approval",
    )
    second = revisions.append(
        tmp_path,
        KNOWLEDGE,
        payload(rule("policy", "second")),
        expected_rev=first.rev,
        owner="approval",
    )

    head = resolve_knowledge_ref(tmp_path, "knowledge:orders/policy")
    assert head.to_dict() == {
        "ref": f"knowledge:orders/policy@{second.rev}",
        "id": "orders/policy",
        "rev": second.rev,
        "content": "# rule: policy\n\nsecond",
        "document_ref": "document:model/orders/policy.md",
        "state": {
            "lifecycle": "active",
            "credibility": "verified",
            "review": {"status": "none"},
        },
        "retired": False,
        "source": KNOWLEDGE.as_posix(),
    }
    old = resolve_knowledge_ref(tmp_path, f"knowledge:orders/policy@{first.rev}")
    assert old.rev == first.rev
    assert old.content == "# rule: policy\n\nfirst"
    assert old.retired is True
    assert old.state["lifecycle"] == "retired"
    with pytest.raises(KeyError):
        resolve_knowledge_ref(tmp_path, "knowledge:orders/policy@" + "f" * 32)
    with pytest.raises(KeyError):
        resolve_knowledge_ref(tmp_path, "knowledge:orders/missing")
    with pytest.raises(ValueError, match="Invalid knowledge reference"):
        resolve_knowledge_ref(tmp_path, "document:model/orders/policy.md")
    with pytest.raises(ValueError, match="Invalid knowledge reference"):
        resolve_knowledge_ref(tmp_path, "knowledge:orders/policy@short")


def test_removed_rule_resolves_from_its_last_published_revision(tmp_path):
    first = revisions.append(
        tmp_path,
        KNOWLEDGE,
        payload(rule("policy", "policy"), rule("example", "example", "example")),
        expected_rev=None,
        owner="approval",
    )
    second = revisions.append(
        tmp_path,
        KNOWLEDGE,
        payload(rule("policy", "policy")),
        expected_rev=first.rev,
        owner="approval",
    )

    resolved = resolve_knowledge_ref(tmp_path, "knowledge:orders/example")
    assert resolved.rev == first.rev
    assert resolved.content == "# example: example\n\nexample"
    assert resolved.retired is True
    assert resolved.state["lifecycle"] == "retired"
    with pytest.raises(KeyError):
        resolve_knowledge_ref(tmp_path, f"knowledge:orders/example@{second.rev}")


def test_resolve_override_entries_by_stable_id_and_revision(tmp_path):
    seed_override_entries_locked(
        tmp_path,
        {
            "version": 1,
            "tables": {
                "shop.orders": {
                    "database": "shop",
                    "name": "orders",
                    "comment": "first",
                }
            },
        },
    )
    [(path, first)] = list(revisions.active_entries(tmp_path, kind="overrides"))
    identifier = path.stem
    assert first.data["id"] == identifier

    first_resolved = resolve_knowledge_ref(
        tmp_path, f"knowledge:{identifier}@{first.rev}"
    )
    assert first_resolved.to_dict() == {
        "ref": f"knowledge:{identifier}@{first.rev}",
        "id": identifier,
        "rev": first.rev,
        "content": json.dumps(
            {
                "section": "tables",
                "key": "shop.orders",
                "value": {"database": "shop", "name": "orders", "comment": "first"},
            },
            ensure_ascii=False,
            sort_keys=True,
        ),
        "document_ref": None,
        "state": {
            "lifecycle": "active",
            "credibility": "verified",
            "review": {"status": "none"},
        },
        "retired": False,
        "source": path.as_posix(),
    }

    second = revisions.append(
        tmp_path,
        path,
        {
            **first.data,
            "value": {**first.data["value"], "comment": "second"},
        },
        expected_rev=first.rev,
        owner="overrides_adapter",
    )
    assert resolve_knowledge_ref(tmp_path, f"knowledge:{identifier}").rev == second.rev
    retired = resolve_knowledge_ref(tmp_path, f"knowledge:{identifier}@{first.rev}")
    assert retired.retired is True
    assert retired.state["lifecycle"] == "retired"

    deleted = revisions.append(
        tmp_path,
        path,
        {**second.data, "deleted": True},
        expected_rev=second.rev,
        owner="overrides_adapter",
    )
    gone = resolve_knowledge_ref(tmp_path, f"knowledge:{identifier}")
    assert gone.rev == deleted.rev
    assert gone.retired is True
    assert gone.state["lifecycle"] == "retired"


def test_reference_index_is_keyed_by_id_revision_and_generated_document(tmp_path):
    first = revisions.append(
        tmp_path,
        KNOWLEDGE,
        payload(rule("policy", "first")),
        expected_rev=None,
        owner="approval",
    )
    second = revisions.append(
        tmp_path,
        KNOWLEDGE,
        payload(rule("policy", "second")),
        expected_rev=first.rev,
        owner="approval",
    )
    index = knowledge_reference_index(tmp_path)
    entries = index["by_id"]["orders/policy"]
    assert sorted((item["rev"], item["retired"]) for item in entries) == sorted(
        [(first.rev, True), (second.rev, False)]
    )
    by_revision = {item["rev"]: item for item in entries}
    assert by_revision[first.rev]["state"]["lifecycle"] == "retired"
    assert by_revision[second.rev]["state"]["lifecycle"] == "active"
    assert [item["ref"] for item in entries] == [
        f"knowledge:orders/policy@{item['rev']}" for item in entries
    ]
    assert {
        revision.rev: [item["ref"] for item in items]
        for revision, items in (
            (first, index["by_rev"][first.rev]),
            (second, index["by_rev"][second.rev]),
        )
    } == {
        first.rev: [f"knowledge:orders/policy@{first.rev}"],
        second.rev: [f"knowledge:orders/policy@{second.rev}"],
    }
    document = "document:model/orders/policy.md"
    assert {item["ref"] for item in index["by_document"][document]} == {
        f"knowledge:orders/policy@{first.rev}",
        f"knowledge:orders/policy@{second.rev}",
    }
    assert (
        knowledge_refs_for_document(tmp_path, document)
        == index["by_document"][document]
    )


def test_metrics_override_maps_to_generated_document_and_back(tmp_path):
    seed_override_entries_locked(
        tmp_path,
        {
            "version": 1,
            "metrics": {
                "gmv": {
                    "name": "gmv",
                    "description": "成交额",
                    "expression": "SUM(orders.amount)",
                    "dialect": "hive",
                    "tables": ["shop.orders"],
                }
            },
        },
    )
    [(path, revision)] = list(revisions.active_entries(tmp_path, kind="overrides"))
    metrics_ref = knowledge_ref(path.stem, revision.rev)
    index = knowledge_reference_index(tmp_path)
    assert index["by_document"][metrics_document_ref()] == [
        {
            "id": path.stem,
            "rev": revision.rev,
            "ref": metrics_ref,
            "state": {
                "lifecycle": "active",
                "credibility": "verified",
                "review": {"status": "none"},
            },
            "document_ref": metrics_document_ref(),
            "retired": False,
        }
    ]
    assert resolve_knowledge_ref(tmp_path, metrics_ref).document_ref == (
        metrics_document_ref()
    )


def test_apply_overrides_attaches_entry_identity_to_each_projected_record(
    tmp_path, monkeypatch
):
    from semantica_dataagent.semantic_overrides import apply_overrides_detailed

    monkeypatch.setattr(
        "semantica_dataagent.semantic_overrides._load_legacy_sqlite_comments",
        lambda _project_id: ({}, {}),
    )

    seed_override_entries_locked(
        tmp_path,
        {
            "version": 1,
            "tables": {
                "shop.orders": {
                    "database": "shop",
                    "name": "orders",
                    "comment": "已审订单",
                }
            },
            "metrics": {
                "gmv": {
                    "name": "gmv",
                    "description": "成交额",
                    "expression": "SUM(orders.amount)",
                    "dialect": "hive",
                    "tables": ["shop.orders"],
                }
            },
        },
    )
    versions = {
        revision.data["section"] + "." + revision.data["key"]: revision
        for _, revision in revisions.active_entries(tmp_path, kind="overrides")
    }
    records = [
        Record("table", {"database": "shop", "name": "orders"}, "tables.json"),
        Record(
            "field",
            {
                "database": "shop",
                "table": "orders",
                "name": "amount",
                "type": "double",
                "comment": "金额",
                "partition": False,
            },
            "fields.json",
        ),
    ]
    result = apply_overrides_detailed(records, source_dir=tmp_path)
    table = next(record for record in result.records if record.kind == "table")
    table_version = versions["tables.shop.orders"]
    document = next(
        record
        for record in result.records
        if record.data.get("path") == ("overrides/semantic_overrides/metrics.md")
    )
    metric_version = versions["metrics.gmv"]
    assert entries_from_data(table.data) == [
        {
            "id": table_version.data["id"],
            "rev": table_version.rev,
            "ref": knowledge_ref(table_version.data["id"], table_version.rev),
            "state": {
                "lifecycle": "active",
                "credibility": "verified",
                "review": {"status": "none"},
            },
        }
    ]
    table_item = entries_from_data(table.data)[0]
    table_properties = graph_properties(table.data)
    assert table_properties["knowledge_ref"] == table_item["ref"]
    assert table_properties["knowledge_refs"] == [table_item["ref"]]
    assert json.loads(table_properties["knowledge"]) == [table_item]
    assert entries_from_data(document.data) == [
        {
            "id": metric_version.data["id"],
            "rev": metric_version.rev,
            "ref": knowledge_ref(metric_version.data["id"], metric_version.rev),
            "state": {
                "lifecycle": "active",
                "credibility": "verified",
                "review": {"status": "none"},
            },
            "document_ref": metrics_document_ref(),
        }
    ]
    document_items = entries_from_data(document.data)
    document_properties = graph_properties(document.data)
    assert document_properties["knowledge_ref"] == document_items[0]["ref"]
    assert document_properties["knowledge_refs"] == [
        item["ref"] for item in document_items
    ]
    assert json.loads(document_properties["knowledge"]) == document_items
