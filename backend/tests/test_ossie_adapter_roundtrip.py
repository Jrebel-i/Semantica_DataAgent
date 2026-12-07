import json
import shutil
from pathlib import Path

import pytest
import yaml
from test_ossie_upstream import DOCUMENTS

from semantica_dataagent.canonical import CanonicalAdapter
from semantica_dataagent.ossie_export import serialize_ossie
from semantica_dataagent.ossie_source import OssieAdapter
from semantica_dataagent.plugins import OSSIE_MODEL_ROOT, check_model_source_path


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


@pytest.mark.parametrize("example", DOCUMENTS, ids=lambda path: path.name)
def test_locked_example_roundtrips_through_model_storage(example, tmp_path):
    adapter = OssieAdapter()
    raw_dir = tmp_path / "input"
    raw_dir.mkdir()
    source = raw_dir / example.name
    shutil.copyfile(example, source)
    original = adapter.read_document(source)
    expected = yaml.safe_load(example.read_text(encoding="utf-8"))
    assert canonical(original) == canonical(expected)
    initial = adapter.read(tmp_path, {"path": "input"})
    storage_dir = tmp_path / "stored"
    storage_dir.mkdir()
    stored = adapter.write_model(storage_dir, "example", original)
    stored_rel = stored.relative_to(storage_dir).as_posix()
    check_model_source_path(Path(stored_rel), adapter.id)
    assert stored_rel in CanonicalAdapter().read(storage_dir, {}).hashes
    restored = adapter.read_document(stored)
    assert canonical(restored) == canonical(original)
    for fmt in ("yaml", "json"):
        exported = tmp_path / f"exported.{fmt}"
        exported.write_text(serialize_ossie(restored, fmt), encoding="utf-8")
        assert canonical(adapter.read_document(exported)) == canonical(expected)
    restored_result = adapter.read(storage_dir, {"path": OSSIE_MODEL_ROOT.as_posix()})
    assert stored_rel in restored_result.hashes
    assert [
        (r.kind, r.data) for r in restored_result.records if r.kind != "document"
    ] == [(r.kind, r.data) for r in initial.records if r.kind != "document"]


def test_legacy_dialects_and_unknown_payload_roundtrip(tmp_path):
    adapter = OssieAdapter()
    source = tmp_path / "source.yaml"
    source.write_text(
        """version: '0.3.0.dev0'
name: compat
nonportable_extensions:
  - vendor_name: FUTURE
    data:
      dialects: [null, {bool: false, int: 1, float: 1.0, code: '001', date: '2026-12-07'}]
datasets:
  - name: sale
    source: shop.sale
    primary_key: [id]
    unique_keys: [[id, audit]]
    nonportable_extensions: [{vendor_name: CUSTOM, data: {future: {nested: null}}}]
    metrics:
      - name: record_count
        extended_metadata: {desired_direction: neutral}
        expression:
          sql: COUNT(*)
          dialects:
            - {dialect: ossie_sql_2026, expression: COUNT(shadow_id)}
            - {dialect: ANSI_SQL, expression: COUNT(id)}
    fields:
      - name: id
        expression:
          sql: sale.id
          dialects: [{dialect: OSSIE_SQL_2026, expression: wrong_column}]
        extended_metadata: {hidden: false, group_labels: [Business]}
      - name: audit
        dimension: {is_time: false}
        datatype: DateTime
        expression:
          dialects: [{dialect: ANSI_SQL, expression: audit}]
""",
        encoding="utf-8",
    )
    document = adapter.read_document(source)
    dataset = document["datasets"][0]
    assert dataset["fields"][0]["expression"] == {
        "sql": "sale.id",
        "nonportable_dialects": [
            {"dialect": "OSSIE_SQL_2026", "expression": "wrong_column"}
        ],
    }
    assert dataset["fields"][1]["expression"] == {
        "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "audit"}],
    }
    assert canonical(document["nonportable_extensions"]) == canonical(
        [
            {
                "vendor_name": "FUTURE",
                "data": {
                    "dialects": [
                        None,
                        {
                            "bool": False,
                            "int": 1,
                            "float": 1.0,
                            "code": "001",
                            "date": "2026-12-07",
                        },
                    ]
                },
            }
        ]
    )
    path = adapter.write_model(tmp_path, "compat", document)
    restored = adapter.read_document(path)
    assert canonical(restored) == canonical(document)
    result = adapter.read(tmp_path, {"path": OSSIE_MODEL_ROOT.as_posix()})
    assert {r.data["name"] for r in result.records if r.kind == "field"} == {
        "id",
        "audit",
    }
    assert canonical(json.loads(serialize_ossie(restored, "json"))) == canonical(
        document
    )


def test_model_carrier_is_read_by_normal_source_pipeline(tmp_path):
    from semantica_dataagent.knowledge import read_sources
    from semantica_dataagent.project_context import with_source_directory

    adapter = OssieAdapter()
    document = adapter.read_document(
        next(path for path in DOCUMENTS if path.name == "minimal.yaml")
    )
    path = adapter.write_model(
        tmp_path, "minimal", {**document, "description": "persisted"}
    )
    raw_dir = tmp_path / "ossie"
    raw_dir.mkdir()
    shutil.copyfile(
        next(path for path in DOCUMENTS if path.name == "minimal.json"),
        raw_dir / "minimal.json",
    )
    rule_path = path.with_name("legacy.yaml")
    rule_path.write_text(
        "id: legacy\nrules: [{id: previous, kind: rule, content: existing}]\n",
        encoding="utf-8",
    )
    values = with_source_directory({"_project_type": "warehouse"}, tmp_path)
    records, hashes, _, _ = read_sources(
        values,
        [
            ("source", CanonicalAdapter(), True, {}),
            ("source", adapter, True, {}),
        ],
    )
    rel = path.relative_to(tmp_path).as_posix()
    assert {
        rel,
        "ossie/minimal.json",
        rule_path.relative_to(tmp_path).as_posix(),
    } <= hashes.keys()
    assert {record.source_file for record in records if record.kind == "table"} == {rel}
    assert any(r.data.get("path") == "legacy/previous.md" for r in records)
    assert any(
        record.kind == "document" and record.source_file == rel for record in records
    )


def test_model_carrier_enforces_writer_scope_and_rolls_back_failed_validation(tmp_path):
    from semantica_dataagent.plugins import require_model_writer

    adapter = OssieAdapter()
    document = adapter.read_document(
        next(path for path in DOCUMENTS if path.name == "minimal.yaml")
    )
    path = adapter.write_model(tmp_path, "minimal", document)
    before = path.read_bytes()
    invalid = {
        **document,
        "datasets": [{**document["datasets"][0], "primary_key": ["x", "x"]}],
    }
    with pytest.raises(ValueError, match="non-unique"):
        adapter.write_model(tmp_path, "minimal", invalid)
    assert path.read_bytes() == before
    assert list(path.parent.iterdir()) == [path]

    with pytest.raises(ValueError, match="no model write ownership"):
        require_model_writer(Path("model/datasets/demo/sale.yaml"), "ossie_adapter")
    assert require_model_writer(path.relative_to(tmp_path), "approval") is None
    with pytest.raises(ValueError, match="owned by 'canonical'"):
        check_model_source_path(Path("model/knowledge/other/note.yaml"), "ossie")


@pytest.mark.parametrize(
    "existing",
    [
        "id: legacy\nrules: [{id: rule, kind: rule, content: existing}]\n",
        "ossie_document: [broken",
    ],
    ids=["old-rules", "damaged-yaml"],
)
def test_writer_preserves_existing_noncarrier_or_damaged_file(tmp_path, existing):
    adapter = OssieAdapter()
    document = adapter.read_document(
        next(path for path in DOCUMENTS if path.name == "minimal.yaml")
    )
    path = tmp_path / OSSIE_MODEL_ROOT / "minimal.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(existing, encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="Missing ossie_document|Invalid YAML"):
        adapter.write_model(tmp_path, "minimal", document)
    assert path.read_bytes() == before


def test_invalid_json_values_fail_before_export_or_legacy_normalization(tmp_path):
    from semantica_dataagent.ossie_export import OssieExportError

    adapter = OssieAdapter()
    document = adapter.read_document(
        next(path for path in DOCUMENTS if path.name == "minimal.yaml")
    )
    document["nonportable_extensions"] = [
        {"vendor_name": "UNKNOWN", "data": {"nested": [float("nan")]}}
    ]
    for fmt in ("yaml", "json"):
        with pytest.raises(OssieExportError, match="JSON values"):
            serialize_ossie(document, fmt)
    document["version"] = "0.2"
    del document["nonportable_extensions"]
    document["custom_extensions"] = [
        {"vendor_name": "UNKNOWN", "data": '{"nested": [NaN]}'}
    ]
    source = tmp_path / "legacy.json"
    source.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="JSON values"):
        adapter.read_document(source)


@pytest.mark.parametrize("slot", ["fields", "metrics"])
@pytest.mark.parametrize(
    "expression",
    [
        {},
        {"sql": ""},
        {"sql": "value", "unexpected": True},
        {"dialects": [{"dialect": "ANSI_SQL", "expression": "value"}]},
        {"nonportable_dialects": []},
        {"nonportable_dialects": [{"dialect": "ANSI_SQL"}]},
        {"nonportable_dialects": [{"dialect": "", "expression": "value"}]},
        {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": ""}]},
    ],
)
def test_canonical_rejects_invalid_ossie_carrier_expressions(
    tmp_path, slot, expression
):
    adapter = OssieAdapter()
    document = adapter.read_document(
        next(path for path in DOCUMENTS if path.name == "minimal.yaml")
    )
    document["datasets"][0][slot] = [
        {"name": "example", "expression": {"sql": "value"}}
    ]
    carrier = adapter.write_model(tmp_path, "example", document)
    aggregate = yaml.safe_load(carrier.read_text(encoding="utf-8"))
    aggregate["ossie_document"]["datasets"][0][slot][0]["expression"] = expression
    carrier.write_text(yaml.safe_dump(aggregate), encoding="utf-8")

    with pytest.raises(ValueError, match="ossie_document"):
        CanonicalAdapter().read(tmp_path, {})
