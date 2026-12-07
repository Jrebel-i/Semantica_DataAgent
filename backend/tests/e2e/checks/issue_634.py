"""Verify evidence resolution and retention with real generation publication."""

import json
from hashlib import sha256

from checks.issue_423 import _build
from checks.issue_426 import _current_generation
from checks.issue_429 import _observe_publish, _set_retention
from checks.override_store import has_overrides, replace_overrides

from semantica_dataagent.markdown import section_instances

CATEGORY = "issue-634"
DOC = f"document:{CATEGORY}/orders.md"
ABSENT = f"document:{CATEGORY}/absent.md"
CONCEPT = "concept:evidence-orders"
METRIC = "metric:evidence-count"
OSSIE_SLUG = "tpcds_retail_model__store_sales"
OSSIE_DOC = "document:ossie/tpcds_retail_model.md"
SOURCE = "# 订单\n以付款为准\n# 退款\n剔除退款\n"


def _write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def check_evidence_snapshots(ctx):
    directory = ctx.source_dir / "knowledge" / CATEGORY
    path = directory / "orders.md"
    concepts = ctx.source_dir / "concepts.json"
    metrics = ctx.source_dir / "metric_definitions.json"
    ctx.require(
        not any(
            fixture.exists() or fixture.is_symlink()
            for fixture in (directory, concepts, metrics)
        ),
        "use a disposable source without an issue-634 category, canonical ontology files, or semantic overrides",
    )
    ctx.require(not has_overrides(ctx.source_dir))
    first, second = section_instances(DOC, SOURCE)

    def declaration(attribute, section, start, end, body):
        return {
            "attribute": attribute,
            "doc_ref": DOC,
            "section_ref": section.ref,
            "section_path": list(section.section_path),
            "line_start": start,
            "line_end": end,
            "anchor_sha256": sha256(body.encode()).hexdigest(),
        }

    baseline = declaration("description", first, 1, 2, "# 订单\n以付款为准\n")
    sibling = declaration("description", second, 3, 4, "# 退款\n剔除退款\n")
    broken = {**baseline, "section_ref": "section:" + "0" * 64}
    concept_declarations = [
        baseline,
        sibling,
        broken,
        {**baseline, "attribute": "synonyms"},
        {**sibling, "attribute": "synonyms"},
    ]
    metric_declarations = [
        {**baseline, "attribute": "expression"},
        {"attribute": "expression", "doc_ref": ABSENT},
    ]

    def expected(entries, owner_kind, owner_ref, generation, statuses):
        rows = [
            {
                "owner_kind": owner_kind,
                "owner_ref": owner_ref,
                "category": entry["doc_ref"].removeprefix("document:").split("/", 1)[0],
                "project_id": "default",
                "generation": generation,
                "status": status,
                "section_ref": None,
                "section_path": None,
                "line_start": None,
                "line_end": None,
                "anchor_sha256": None,
                **entry,
            }
            for entry, status in zip(entries, statuses, strict=True)
        ]
        return sorted(
            rows,
            key=lambda row: (
                row["attribute"],
                row["doc_ref"],
                row["section_ref"] or "",
            ),
        )

    def assert_detail(
        generation,
        first_status,
        second_status,
        doc_status,
        *,
        overlay=None,
        metric_overlay=None,
    ):
        response = ctx.rest.get(f"/api/v1/concepts/{CONCEPT}")
        response.raise_for_status()
        detail = response.json()
        entries = concept_declarations if overlay is None else overlay
        status = [first_status, second_status, "missing", first_status, second_status]
        if overlay is not None:
            status = ["missing"] * len(overlay)
        ctx.require(
            detail["evidence"]
            == expected(
                [*entries, {"attribute": "references", "doc_ref": DOC}],
                "concept",
                CONCEPT,
                generation,
                [*status, doc_status],
            ),
            f"{generation}: concept evidence mismatch: {detail}",
        )
        ctx.require(
            len(detail["metrics"]) == 1 and detail["metrics"][0]["ref"] == METRIC,
            f"{generation}: missing metric: {detail}",
        )
        metric_entries = (
            metric_declarations if metric_overlay is None else metric_overlay
        )
        metric_status = (
            [first_status, "missing"]
            if metric_overlay is None
            else ["missing"] * len(metric_entries)
        )
        ctx.require(
            detail["metrics"][0].get("evidence", [])
            == expected(
                metric_entries,
                "metric_definition",
                METRIC,
                generation,
                metric_status,
            ),
            f"{generation}: metric evidence mismatch: {detail}",
        )

    def assert_ossie_overlay(generation):
        owner = f"concept:{OSSIE_SLUG}"
        response = ctx.rest.get(f"/api/v1/concepts/{owner}")
        response.raise_for_status()
        detail = response.json()
        ctx.require(
            detail["source"] == "overrides", f"Ossie overlay not applied: {detail}"
        )
        ctx.require(
            detail["evidence"]
            == expected(
                [
                    {"attribute": attribute, "doc_ref": OSSIE_DOC}
                    for attribute in ("description", "references")
                ],
                "concept",
                owner,
                generation,
                ["fresh", "fresh"],
            ),
            f"Ossie model evidence not inherited: {detail}",
        )

    directory.mkdir()
    try:
        _write_json(
            concepts,
            [
                {
                    "ref": CONCEPT,
                    "name": "订单",
                    "synonyms": ["购买"],
                    "references": [DOC],
                    "evidence": [
                        baseline,
                        {**baseline, "anchor_sha256": "f" * 64},
                        *concept_declarations[1:],
                    ],
                }
            ],
        )
        _write_json(
            metrics,
            [
                {
                    "ref": METRIC,
                    "name": "订单数",
                    "concept_ref": CONCEPT,
                    "expression": "COUNT(*)",
                    "dialect": "hive",
                    "evidence": metric_declarations,
                }
            ],
        )
        path.write_text(SOURCE, encoding="utf-8")
        _set_retention(ctx, 5)
        _build(ctx, "full")
        full = _current_generation(ctx)
        assert_detail(full, "fresh", "fresh", "fresh")

        path.write_text(SOURCE.replace("以付款为准", "以发货为准"), encoding="utf-8")
        _observe_publish(ctx, full)
        edited = _current_generation(ctx)
        assert_detail(edited, "drifted", "fresh", "fresh")

        path.unlink()
        _observe_publish(ctx, edited)
        deleted = _current_generation(ctx)
        assert_detail(deleted, "missing", "missing", "missing")
        try:
            ctx.rest.post(f"/api/v1/generations/{edited}/switch").raise_for_status()
            assert_detail(edited, "drifted", "fresh", "fresh")
        finally:
            ctx.rest.post(f"/api/v1/generations/{deleted}/switch").raise_for_status()
        assert_detail(deleted, "missing", "missing", "missing")

        path.write_text(SOURCE, encoding="utf-8")
        _observe_publish(ctx, deleted)
        recreated = _current_generation(ctx)
        assert_detail(recreated, "fresh", "fresh", "fresh")

        replacement = [{"attribute": "name", "doc_ref": ABSENT}]
        metric_replacement = [{"attribute": "expression", "doc_ref": ABSENT}]
        for build_type, entry, metric_patch in [
            ("full", {}, {}),
            ("incremental", {"evidence": []}, {"evidence": []}),
            ("full", {"evidence": replacement}, {"evidence": metric_replacement}),
        ]:
            replace_overrides(
                ctx.source_dir,
                {
                    "concepts": {
                        "evidence-orders": {"name": "覆盖订单", **entry},
                        OSSIE_SLUG: {"name": "覆盖销量"},
                    },
                    "metrics": {
                        "evidence-count": {
                            "name": "订单数",
                            "expression": "COUNT(*)",
                            "dialect": "hive",
                            "concept_ref": "evidence-orders",
                            **metric_patch,
                        },
                    },
                },
            )
            _build(ctx, build_type)
            generation = _current_generation(ctx)
            assert_detail(
                generation,
                "fresh",
                "fresh",
                "fresh",
                overlay=entry.get("evidence"),
                metric_overlay=metric_patch.get("evidence"),
            )
            assert_ossie_overlay(generation)
        return {
            "full": full,
            "edited": edited,
            "deleted": deleted,
            "recreated": recreated,
        }
    finally:
        for fixture in (path, concepts, metrics):
            fixture.unlink(missing_ok=True)
        replace_overrides(ctx.source_dir, {})
        directory.rmdir()
