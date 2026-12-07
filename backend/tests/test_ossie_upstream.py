import shutil
from pathlib import Path

import pytest

from semantica_dataagent.ossie_source import OssieAdapter

EXAMPLES = Path(__file__).parent / "fixtures" / "ossie" / "f215e77"
DOCUMENTS = sorted(EXAMPLES.glob("*.yaml")) + sorted(EXAMPLES.glob("*.json"))


def test_example_inventory():
    assert len(DOCUMENTS) == 15
    assert {path.name for path in EXAMPLES.iterdir()} - {p.name for p in DOCUMENTS} == {
        "README.md"
    }


@pytest.mark.parametrize("example", DOCUMENTS, ids=lambda path: path.name)
def test_locked_example_is_read_by_source_adapter(example, tmp_path):
    source_dir = tmp_path / "ossie"
    source_dir.mkdir()
    shutil.copyfile(example, source_dir / example.name)
    result = OssieAdapter().read(tmp_path, {})
    assert f"ossie/{example.name}" in result.hashes
    assert result.stats["files_hashed"] == len(result.hashes)
    if example.name == "renamed_fields.yaml":
        assert any(record.kind == "field" for record in result.records)


def test_metric_export_uses_new_dialect_key():
    from semantica_dataagent.ossie_export import _build_metrics, validate_ossie_document

    metrics = _build_metrics(
        [
            {
                "metric": {
                    "ref": "metric:count",
                    "dialect": "ANSI_SQL",
                    "expression": "COUNT(*)",
                }
            }
        ],
        None,
    )
    validate_ossie_document(
        {
            "version": "0.3.0.dev0",
            "name": "counts",
            "datasets": [{"name": "data", "source": "db.data"}],
            "metrics": metrics,
        }
    )
    assert metrics[0]["expression"] == {
        "nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": "COUNT(*)"}]
    }
