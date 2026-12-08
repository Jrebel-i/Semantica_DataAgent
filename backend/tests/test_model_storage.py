import hashlib
import json
from dataclasses import asdict
from pathlib import Path

import pytest
from semantica_dataagent.canonical import CanonicalAdapter, Record
from semantica_dataagent.knowledge import read_sources, validate_records
from semantica_dataagent.project_context import with_source_directory
from semantica_dataagent.relationship_identity import relationship_ref

TABLE = {"database": "shop", "name": "orders", "comment": "订单"}
FIELD = {
    "database": "shop",
    "table": "orders",
    "name": "id",
    "type": "string",
    "comment": "编号",
    "partition": False,
}
CONCEPT = {
    "ref": "concept:orders",
    "name": "订单",
    "maps_to": [{"ref": "field:shop.orders.id"}],
}


def write(root, path, data):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return hashlib.sha256(target.read_bytes()).hexdigest()


def read(root, *adapters):
    values = with_source_directory({"_project_type": "warehouse"}, root)
    plugins = [
        ("source", adapter, True, {}) for adapter in (CanonicalAdapter(), *adapters)
    ]
    return read_sources(values, plugins)


def test_merge_is_byte_identical_when_file_enumeration_is_reversed(
    tmp_path, monkeypatch
):
    dataset = "model/datasets/shop/renamed.yaml"
    domain = "model/concepts/commerce.yaml"
    hashes = {
        dataset: write(tmp_path, dataset, {"table": TABLE, "fields": [FIELD]}),
        domain: write(tmp_path, domain, {"id": "sales", "concepts": [CONCEPT]}),
    }
    expected = [
        ("concept", CONCEPT, domain),
        ("table", TABLE, dataset),
        ("field", FIELD, dataset),
    ]
    records, actual_hashes, commit, stats = read(tmp_path)
    assert [(r.kind, r.data, r.source_file) for r in records] == expected
    assert (actual_hashes, commit, stats) == (hashes, None, {})

    def encoded():
        records, hashes, _, _ = read(tmp_path)
        return json.dumps(
            [[asdict(r) for r in records], hashes], ensure_ascii=False
        ).encode()

    original = encoded()
    iterdir = Path.iterdir

    def reverse_iterdir(path):
        return iter(reversed(list(iterdir(path))))

    monkeypatch.setattr(Path, "iterdir", reverse_iterdir)
    assert encoded() == original


def test_duplicate_table_id_reports_both_files(tmp_path):
    first = "model/datasets/shop/one.yaml"
    second = "model/datasets/shop/two.yaml"
    write(tmp_path, first, {"table": TABLE, "fields": []})
    write(tmp_path, second, {"table": {**TABLE, "catalog": "warehouse"}, "fields": []})
    records, _, _, _ = read(tmp_path)
    assert [r.data for r in records] == [TABLE, {**TABLE, "catalog": "warehouse"}]
    write(tmp_path, second, {"table": TABLE, "fields": []})
    with pytest.raises(
        ValueError, match=f"Duplicate.*table:shop.orders.*{first}.*{second}"
    ):
        read(tmp_path)


def test_cross_source_reference_resolves_and_reports_its_source_when_missing(tmp_path):
    domain = "model/concepts/sales.yaml"
    write(tmp_path, "tables.json", [TABLE])
    write(tmp_path, "fields.json", [FIELD])
    write(tmp_path, domain, {"id": "sales", "concepts": [CONCEPT]})
    records, _, _, _ = read(tmp_path)
    assert [(r.kind, r.data, r.source_file) for r in records] == [
        ("concept", CONCEPT, domain),
        ("field", FIELD, "fields.json"),
        ("table", TABLE, "tables.json"),
    ]
    write(tmp_path, "fields.json", [])
    with pytest.raises(ValueError, match=f"{domain}.*Dangling.*field:shop.orders.id"):
        read(tmp_path)


def test_model_ownership_conflict_names_claimant_and_path(tmp_path):
    from semantica_dataagent.ossie_source import OssieAdapter

    path = "model/datasets/shop/orders.yaml"
    digest = write(tmp_path, path, {"table": TABLE, "fields": []})
    adapters = [("source", CanonicalAdapter(), True, {})]
    values = with_source_directory({"_project_type": "warehouse"}, tmp_path)
    ossie = ("source", OssieAdapter(), True, {"path": "model/datasets"})
    records, hashes, _, _ = read_sources(
        values, [*adapters, ("source", ossie[1], False, ossie[3])]
    )
    assert [(r.kind, r.data, r.source_file) for r in records] == [
        ("table", TABLE, path)
    ]
    assert hashes == {path: digest}
    with pytest.raises(ValueError, match="ossie.*model/datasets.*canonical"):
        read_sources(values, [*adapters, ossie])


def test_metric_variants_and_topic_rules_project_with_provenance(tmp_path):
    metric_path = "model/metrics/sales/revenue.yaml"
    topic_path = "model/knowledge/sales/refunds.yaml"
    primary = {"ref": "metric:revenue", "expression": "sum(price)", "dialect": "hive"}
    variant = {**primary, "ref": "metric:net_revenue", "expression": "sum(net_price)"}
    topic = {
        "id": "refunds",
        "rules": [
            {"id": "returns", "kind": "exception", "content": "扣除退款"},
            {"id": "sample", "kind": "example", "content": "实收减退款"},
        ],
    }
    write(tmp_path, metric_path, {"metric": primary, "variants": [variant]})
    write(tmp_path, topic_path, topic)
    records, hashes, _, _ = read(tmp_path)
    expected = [
        (
            "document",
            {
                "category": "model",
                "generated": True,
                "path": "refunds/returns.md",
                "content": "# exception: returns\n\n扣除退款",
                "knowledge": [
                    {
                        "id": "refunds/returns",
                        "rev": None,
                        "ref": "knowledge:refunds/returns",
                        "state": {
                            "lifecycle": "active",
                            "credibility": "verified",
                            "review": {"status": "none"},
                        },
                        "document_ref": "document:model/refunds/returns.md",
                    }
                ],
            },
            topic_path,
        ),
        (
            "document",
            {
                "category": "model",
                "generated": True,
                "path": "refunds/sample.md",
                "content": "# example: sample\n\n实收减退款",
                "knowledge": [
                    {
                        "id": "refunds/sample",
                        "rev": None,
                        "ref": "knowledge:refunds/sample",
                        "state": {
                            "lifecycle": "active",
                            "credibility": "verified",
                            "review": {"status": "none"},
                        },
                        "document_ref": "document:model/refunds/sample.md",
                    }
                ],
            },
            topic_path,
        ),
        ("metric_definition", primary, metric_path),
        ("metric_definition", variant, metric_path),
    ]
    assert [(r.kind, r.data, r.source_file) for r in records] == expected
    assert set(hashes) == {
        topic_path,
        metric_path,
        f"{topic_path}/__derived__/returns.md",
        f"{topic_path}/__derived__/sample.md",
    }
    write(tmp_path, metric_path, {"metric": primary, "variants": [primary]})
    with pytest.raises(ValueError, match=f"Duplicate.*metric:revenue.*{metric_path}"):
        read(tmp_path)


def test_model_mapping_rejects_target_of_wrong_kind(tmp_path):
    domain = "model/concepts/sales.yaml"
    write(
        tmp_path,
        domain,
        {
            "id": "sales",
            "concepts": [
                {
                    **CONCEPT,
                    "maps_to": [{"ref": "concept:orders"}],
                }
            ],
        },
    )
    with pytest.raises(ValueError, match=f"{domain}.*Dangling.*concept:orders"):
        read(tmp_path)


def test_duplicate_domain_id_with_distinct_concept_ids(tmp_path):
    first = "model/concepts/one.yaml"
    second = "model/concepts/two.yaml"
    write(
        tmp_path,
        first,
        {"id": "one", "concepts": [{"ref": "concept:one", "name": "one"}]},
    )
    two = {"ref": "concept:two", "name": "two"}
    write(tmp_path, second, {"id": "two", "concepts": [two]})
    records, _, _, _ = read(tmp_path)
    assert [r.data for r in records] == [{"ref": "concept:one", "name": "one"}, two]
    write(tmp_path, second, {"id": "one", "concepts": [two]})
    with pytest.raises(ValueError, match=f"{second}.*Duplicate.*one.*{first}"):
        read(tmp_path)


def test_duplicate_knowledge_topic_id_reports_both_files(tmp_path):
    first = "model/knowledge/sales/refunds.yaml"
    second = "model/knowledge/sales/returns.yaml"
    rule = {"id": "deduct", "kind": "rule", "content": "扣除退款"}
    other = {"id": "refund_fee", "kind": "rule", "content": "退款手续费"}
    write(tmp_path, first, {"id": "refunds", "rules": [rule]})
    write(tmp_path, second, {"id": "returns", "rules": [rule]})
    records, _, _, _ = read(tmp_path)
    assert [r.data["path"] for r in records] == [
        "refunds/deduct.md",
        "returns/deduct.md",
    ]
    write(tmp_path, second, {"id": "refunds", "rules": [other]})
    with pytest.raises(ValueError, match=f"{second}.*Duplicate.*refunds.*{first}"):
        read(tmp_path)


def test_duplicate_fields_and_field_outside_root(tmp_path):
    path = "model/datasets/shop/orders.yaml"
    write(tmp_path, path, {"table": TABLE, "fields": [FIELD, FIELD]})
    with pytest.raises(ValueError, match=f"Duplicate.*field:shop.orders.id.*{path}"):
        read(tmp_path)
    write(tmp_path, path, {"table": TABLE, "fields": [{**FIELD, "table": "customers"}]})
    with pytest.raises(ValueError, match=f"{path}.*does not belong"):
        read(tmp_path)


@pytest.mark.parametrize(
    ("name", "data", "message"),
    [
        ("model/datasets/orders.yaml", {}, "invalid model aggregate path"),
        ("model/overrides/sales.yaml", {}, "id.*required"),
        ("model/datasets/shop/orders.yaml", {"table": TABLE}, "fields.*required"),
    ],
)
def test_invalid_file_reports_actual_path(tmp_path, name, data, message):
    write(tmp_path, name, data)
    with pytest.raises(ValueError, match=f"{name}.*{message}"):
        read(tmp_path)


def test_yaml_parse_and_io_failures_keep_file_in_diagnostic(tmp_path, monkeypatch):
    source = "model/concepts/sales.yaml"
    path = tmp_path / source
    path.parent.mkdir(parents=True)
    path.write_text("id: sales\nid: finance\nconcepts: []\n", encoding="utf-8")
    with pytest.raises(ValueError, match=f"{source}.*duplicate YAML key"):
        read(tmp_path)

    read_bytes = Path.read_bytes

    def unreadable(candidate):
        if candidate == path:
            raise PermissionError("permission denied")
        return read_bytes(candidate)

    monkeypatch.setattr(Path, "read_bytes", unreadable)
    with pytest.raises(ValueError, match=f"{source}.*permission denied"):
        read(tmp_path)


def _assert_valid_dataset_reads(tmp_path):
    path = "model/datasets/shop/orders.yaml"
    write(tmp_path, path, {"table": TABLE, "fields": [FIELD]})
    records, _, _, _ = read(tmp_path)
    assert [(r.kind, r.data, r.source_file) for r in records] == [
        ("table", TABLE, path),
        ("field", FIELD, path),
    ]


def test_hidden_model_file_is_rejected_with_path(tmp_path):
    _assert_valid_dataset_reads(tmp_path)
    hidden = "model/datasets/shop/.orders.yaml"
    write(tmp_path, hidden, {"table": TABLE, "fields": []})
    with pytest.raises(ValueError) as excinfo:
        read(tmp_path)
    assert hidden in str(excinfo.value)
    assert "invalid model aggregate path" in str(excinfo.value)


def test_symlinked_model_file_is_rejected_with_path(tmp_path):
    _assert_valid_dataset_reads(tmp_path)
    target = tmp_path / "outside.yaml"
    target.write_text(json.dumps({"table": TABLE, "fields": []}), encoding="utf-8")
    link = tmp_path / "model/datasets/shop/link.yaml"
    link.symlink_to(target)
    with pytest.raises(ValueError) as excinfo:
        read(tmp_path)
    assert "model/datasets/shop/link.yaml" in str(excinfo.value)
    assert "symlinks are not supported" in str(excinfo.value)


def test_symlinked_model_directory_is_rejected_with_path(tmp_path):
    _assert_valid_dataset_reads(tmp_path)
    target = tmp_path / "outside"
    target.mkdir()
    (target / "orders.yaml").write_text(
        json.dumps({"table": TABLE, "fields": []}), encoding="utf-8"
    )
    link = tmp_path / "model/datasets/linked"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError) as excinfo:
        read(tmp_path)
    assert "model/datasets/linked" in str(excinfo.value)
    assert "symlinks are not supported" in str(excinfo.value)


def test_unknown_model_category_is_rejected_with_path(tmp_path):
    _assert_valid_dataset_reads(tmp_path)
    unknown = "model/unknown/orders.yaml"
    write(tmp_path, unknown, {"table": TABLE, "fields": []})
    with pytest.raises(ValueError) as excinfo:
        read(tmp_path)
    assert unknown in str(excinfo.value)
    assert "invalid model aggregate path" in str(excinfo.value)


@pytest.mark.parametrize(
    "kind, suffix",
    [
        ("datasets", "sales/orders.yaml"),
        ("metrics", "sales/orders.yaml"),
        ("concepts", "sales.yaml"),
        ("knowledge", "sales/orders.yaml"),
        ("overrides", "sales.yaml"),
    ],
)
def test_writer_ownership_registration(kind, suffix):
    from semantica_dataagent.plugins import require_model_writer

    path = Path("model", kind, suffix)
    assert require_model_writer(path, "approval") is None
    assert require_model_writer(path, "evolution") is None
    with pytest.raises(ValueError, match=f"{path}.*puller.*no model write ownership"):
        require_model_writer(path, "puller")


def test_override_writer_ownership_is_scoped_to_revisioned_overrides():
    from semantica_dataagent.plugins import require_model_writer

    override = Path("model/overrides/orders.yaml")
    assert require_model_writer(override, "overrides_adapter", revision=True) is None
    with pytest.raises(ValueError, match="overrides_adapter.*no model write ownership"):
        require_model_writer(override, "overrides_adapter")
    with pytest.raises(ValueError, match="overrides_adapter.*no model write ownership"):
        require_model_writer(
            Path("model/datasets/shop/orders.yaml"),
            "overrides_adapter",
            revision=True,
        )


def test_source_cannot_report_an_unregistered_model_file(tmp_path):
    from semantica_dataagent.canonical import ReadResult

    path = "model/datasets/shop/orders.yaml"
    digest = write(tmp_path, path, {"table": TABLE, "fields": []})

    class RivalSource:
        id = "rival"
        project_types = ("warehouse",)

        def read(self, directory, parameters):
            return ReadResult([], {path: digest})

    with pytest.raises(ValueError, match=f"rival.*{path}.*canonical"):
        read(tmp_path, RivalSource())


def test_model_id_collision_with_legacy_record_names_both_files(tmp_path):
    model = "model/datasets/shop/orders.yaml"
    write(tmp_path, model, {"table": TABLE, "fields": []})
    write(tmp_path, "tables.json", [TABLE])
    with pytest.raises(
        ValueError, match=f"Duplicate.*table:shop.orders.*{model}.*tables.json"
    ):
        read(tmp_path)


def test_metric_typed_dependencies_resolve_across_model_and_legacy(tmp_path):
    path = "model/metrics/sales/revenue.yaml"
    domain = "model/concepts/sales.yaml"
    write(tmp_path, domain, {"id": "sales", "concepts": [CONCEPT]})
    write(tmp_path, "tables.json", [TABLE])
    write(tmp_path, "fields.json", [FIELD])
    write(
        tmp_path,
        "relationships.json",
        [
            {
                "name": "self",
                "from_database": "shop",
                "from_table": "orders",
                "from_columns": ["id"],
                "to_database": "shop",
                "to_table": "orders",
                "to_columns": ["id"],
            }
        ],
    )
    ref = relationship_ref(
        (None, "shop", "orders"), (None, "shop", "orders"), [("id", "id")]
    )
    metric = {
        "ref": "metric:revenue",
        "expression": "count(id)",
        "dialect": "hive",
        "concept_ref": "concept:orders",
        "grain": {"entity_keys": ["field:shop.orders.id"], "time": None},
        "dependencies": {
            "table_refs": ["table:shop.orders"],
            "field_refs": {
                "expression": ["field:shop.orders.id"],
                "filter": [],
                "grain": [],
            },
            "relationship_refs": [ref],
        },
    }
    write(tmp_path, path, {"metric": metric, "variants": []})
    records, _, _, _ = read(tmp_path)
    assert [r.data for r in records if r.kind == "metric_definition"] == [metric]
    write(tmp_path, "relationships.json", [])
    with pytest.raises(ValueError, match=f"{path}.*Dangling.*{ref}"):
        read(tmp_path)
    metric["dependencies"]["relationship_refs"] = []
    metric["grain"]["entity_keys"] = ["field:shop.orders.absent"]
    write(tmp_path, path, {"metric": metric, "variants": []})
    with pytest.raises(ValueError, match=f"{path}.*Dangling.*field:shop.orders.absent"):
        read(tmp_path)


def test_model_evidence_section_is_resolved_in_its_document(tmp_path):
    from semantica_dataagent.markdown import MarkdownAdapter, section_instances

    doc_path = "knowledge/sales/operations.md"
    target = tmp_path / doc_path
    target.parent.mkdir(parents=True)
    content = "# 订单\n说明\n"
    target.write_text(content, encoding="utf-8")
    doc_id = "document:sales/operations.md"
    section = section_instances(doc_id, content)[0]
    concept = {
        "ref": "concept:orders",
        "name": "订单",
        "references": [doc_id],
        "evidence": [
            {
                "attribute": "name",
                "doc_ref": doc_id,
                "section_ref": section.ref,
                "section_path": list(section.section_path),
                "line_start": section.line_start,
                "line_end": section.line_end,
                "anchor_sha256": section.anchor_sha256,
            }
        ],
    }
    domain = "model/concepts/sales.yaml"
    write(tmp_path, domain, {"id": "sales", "concepts": [concept]})
    records, _, _, _ = read(tmp_path, MarkdownAdapter())
    assert records[0].data == concept
    target.write_text("# 退货\n说明\n", encoding="utf-8")
    with pytest.raises(
        ValueError, match=f"{domain}.*Dangling.*{section.ref}.*{doc_path}"
    ):
        read(tmp_path, MarkdownAdapter())


def test_build_validation_distinguishes_paired_columns_and_rejects_reverse_duplicate():
    join = {
        "name": "link",
        "from_database": "shop",
        "from_table": "orders",
        "from_columns": ["a", "b"],
        "to_database": "shop",
        "to_table": "items",
        "to_columns": ["x", "y"],
    }
    original = Record("relationship", join, "a/relationships.json")
    crossed = Record(
        "relationship", {**join, "to_columns": ["y", "x"]}, "b/relationships.json"
    )
    validate_records([original, crossed])
    reverse = Record(
        "relationship",
        {
            **join,
            "name": "renamed",
            "from_table": "items",
            "from_columns": ["y", "x"],
            "to_table": "orders",
            "to_columns": ["b", "a"],
        },
        "b/relationships.json",
    )
    with pytest.raises(ValueError, match="Duplicate relationship reference"):
        validate_records([original, reverse])
