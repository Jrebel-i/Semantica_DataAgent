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
    path = adapter.write_model(tmp_path, "minimal", document)
    values = with_source_directory({"_project_type": "warehouse"}, tmp_path)
    records, hashes, _, _ = read_sources(
        values,
        [
            ("source", CanonicalAdapter(), True, {}),
            ("source", adapter, True, {"path": OSSIE_MODEL_ROOT.as_posix()}),
        ],
    )
    rel = path.relative_to(tmp_path).as_posix()
    assert rel in hashes
    assert any(
        record.kind == "table" and record.source_file == rel for record in records
    )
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
    with pytest.raises(ValueError, match="no model write ownership"):
        require_model_writer(path.relative_to(tmp_path), "approval")
    with pytest.raises(ValueError, match="owned by 'canonical'"):
        check_model_source_path(Path("model/knowledge/other/note.yaml"), "ossie")
