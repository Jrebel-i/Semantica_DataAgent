import json
import sys
from pathlib import Path

import pytest
from semantica_dataagent.canonical import CanonicalAdapter
from semantica_dataagent.revisions import history
from semantica_dataagent.source_directory import git

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from rebuild_relationship_projection import join_identities, prepare_source, reconcile

LEGACY = "relationship:shop.orders:shop.items:order_items"
JOIN = {
    "ref": LEGACY,
    "source": [None, "shop", "orders"],
    "target": [None, "shop", "items"],
    "from_columns": ["tenant_id", "id"],
    "to_columns": ["tenant_id", "order_id"],
    "cardinality": "many_to_one",
    "cardinality_source": "declared",
}
METRIC_REF = "metric:revenue"
PATH = Path("model/metrics/shop/revenue.yaml")


def metric(ref):
    return {
        "expression": "sum(total)",
        "dialect": "hive",
        "definition_version": "mv1:bbbbbbbbbbbb",
        "dependencies": {
            "table_refs": ["table:shop.orders"],
            "field_refs": {
                "expression": ["field:shop.orders.total"],
                "filter": [],
                "grain": [],
            },
            "relationship_refs": [ref],
        },
    }


def test_prepare_rebinds_source_as_a_revision_and_is_idempotent(tmp_path):
    target = tmp_path / PATH
    target.parent.mkdir(parents=True)
    before = {"metric": {"ref": METRIC_REF, **metric(LEGACY)}, "variants": []}
    target.write_text(json.dumps(before), encoding="utf-8")
    git(tmp_path, "init", "--quiet")
    git(tmp_path, "add", "--", PATH)
    git(tmp_path, "commit", "--quiet", "-m", "baseline", author="test")
    ids = join_identities([JOIN])
    assert prepare_source(tmp_path, ids) == 1
    assert prepare_source(tmp_path, ids) == 0
    assert git(tmp_path, "status", "--porcelain") == b""
    assert history(tmp_path, PATH)[0].data == before
    records = CanonicalAdapter().read(tmp_path, {}).records
    assert [record.data["dependencies"] for record in records] == [
        metric(ids[LEGACY])["dependencies"]
    ]


def test_unknown_join_leaves_source_copy_clean(tmp_path):
    target = tmp_path / PATH
    target.parent.mkdir(parents=True)
    target.write_text(
        json.dumps({"metric": {"ref": METRIC_REF, **metric(LEGACY)}, "variants": []}),
        encoding="utf-8",
    )
    git(tmp_path, "init", "--quiet")
    git(tmp_path, "add", "--", PATH)
    git(tmp_path, "commit", "--quiet", "-m", "baseline", author="test")
    with pytest.raises(ValueError, match="no match in the baseline"):
        prepare_source(tmp_path, {})
    assert git(tmp_path, "status", "--porcelain") == b""


def test_reconcile_identifies_rebinds_and_reportable_drift():
    identity = join_identities([JOIN])[LEGACY]
    before = [JOIN], {METRIC_REF: metric(LEGACY)}
    after = [{**JOIN, "ref": identity}], {METRIC_REF: metric(identity)}
    report = reconcile(before, after)
    assert report["rebound_metrics"] == [METRIC_REF]
    assert report["dangling"] == report["metric_differences"] == []
    after[1][METRIC_REF]["expression"] = "count(*)"
    report = reconcile(before, ([], after[1]))
    assert report["dangling"] == [{"metric": METRIC_REF, "relationship": identity}]
    assert report["metric_differences"] == [
        {"metric": METRIC_REF, "fields": ["expression"]}
    ]
