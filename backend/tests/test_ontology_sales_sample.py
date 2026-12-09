"""samples/ontology-sales 是 docs/ontology-example.md 引用的本体语义示例，须始终能通过校验读取。"""

from pathlib import Path

from semantica_dataagent.canonical import CanonicalAdapter
from semantica_dataagent.knowledge import read_sources
from semantica_dataagent.markdown import MarkdownAdapter
from semantica_dataagent.project_context import with_source_directory

SAMPLE = Path(__file__).resolve().parents[2] / "samples" / "ontology-sales"


def test_ontology_sales_sample_reads_and_resolves_references():
    values = with_source_directory({"_project_type": "warehouse"}, SAMPLE)
    records, _, _, _ = read_sources(
        values,
        [
            ("source", CanonicalAdapter(), True, {}),
            ("source", MarkdownAdapter(), True, {}),
        ],
    )

    refs = {
        r.data["ref"] for r in records if r.kind in {"concept", "metric_definition"}
    }
    assert refs == {
        "concept:sales_amount",
        "metric:paid_sales",
        "metric:paid_sales_ex_coupon",
        "metric:order_sales",
    }
    assert sum(r.kind == "table" for r in records) == 2
    derived = sorted(
        r.data["path"]
        for r in records
        if r.kind == "document" and r.data.get("category") == "model"
    )
    assert derived == [
        "sales-refunds/full-refund.md",
        "sales-refunds/partial-refund-date.md",
        "sales-refunds/weekly-example.md",
    ]
