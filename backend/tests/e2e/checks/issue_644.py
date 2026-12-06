"""Verify statement coverage and periodic reconciliation against real stores."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import yaml
from checks.issue_423 import _build
from checks.issue_429 import _set_retention
from semantica_dataagent import discovery_doc_source, discovery_runner
from semantica_dataagent.auth import Requester
from semantica_dataagent.db import (
    CorrectionProposal,
    ProjectDiscoveryConfig,
    ProjectSetting,
    sessions,
)
from semantica_dataagent.discovery_scheduler import DiscoveryScheduler
from semantica_dataagent.markdown import section_instances

CATEGORY = "issue-644"
DOC = f"document:{CATEGORY}/orders.md"
RELATIVE_DOC = f"knowledge/{CATEGORY}/orders.md"
SOURCE = "# 订单\n按订单编号去重。\n节假日统计存在争议。\n跨境订单口径延期。\n"
INDEX_BODY = "订单数据仅按自然日结算。"
QUIET_BODY = "历史报表说明永久保留在文档。"


def check_statement_coverage(ctx):
    assert ctx.source_dir.is_relative_to(ctx.config.scratch)
    category = ctx.source_dir / "knowledge" / CATEGORY
    category.mkdir()
    order_doc = category / "orders.md"
    order_doc.write_text(SOURCE)
    (category / "index.md").write_text(
        "# 导航\n" + "导航说明。\n" * 100 + INDEX_BODY + "\n"
    )
    quiet_body = f"# 历史报表\n{QUIET_BODY}\n"
    (category / "quiet.md").write_text(quiet_body)
    quiet_ref = f"document:{CATEGORY}/quiet.md"
    (quiet_section,) = section_instances(quiet_ref, quiet_body)
    (section,) = section_instances(DOC, SOURCE)
    concept = "concept:issue-644-orders"
    target = "metric:issue-644-count"
    evidence = {
        "attribute": "description",
        "doc_ref": DOC,
        "section_ref": section.ref,
        "section_path": list(section.section_path),
        "line_start": section.line_start,
        "line_end": section.line_end,
        "anchor_sha256": section.anchor_sha256,
    }
    (ctx.source_dir / "concepts.json").write_text(
        json.dumps(
            [
                {
                    "ref": concept,
                    "name": "订单",
                    "description": "按订单编号去重。",
                    "evidence": [
                        evidence,
                        {**evidence, "section_ref": "section:" + "0" * 64},
                    ],
                }
            ],
            ensure_ascii=False,
        )
    )
    (ctx.source_dir / "metric_definitions.json").write_text(
        json.dumps(
            [
                {
                    "ref": target,
                    "name": "订单",
                    "description": "按订单编号去重。",
                    "concept_ref": concept,
                    "expression": "COUNT(DISTINCT id)",
                    "dialect": "doris",
                    "evidence": [evidence],
                }
            ],
            ensure_ascii=False,
        )
    )
    overrides = ctx.source_dir / "overrides" / "semantic_overrides.yaml"
    overrides.parent.mkdir(exist_ok=True)
    overrides.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "metrics": {
                    "stale-coverage": {
                        "name": "Coverage stale fixture",
                        "expression": "COUNT(id)",
                        "dialect": "doris",
                        "table": "shop.absent_coverage_table",
                        "concept_ref": "absent-coverage-concept",
                    }
                },
            }
        )
    )
    _set_retention(ctx, 3)
    _build(ctx, "full")
    user = ctx.rest.get("/api/v1/me")
    user.raise_for_status()
    owner_id = user.json()["user_id"]
    server = ctx.runtime.server
    assert server is not None
    environment = dict(
        item.split(b"=", 1)
        for item in Path(f"/proc/{server.pid}/environ").read_bytes().split(b"\0")
        if b"=" in item
    )

    def report(category=CATEGORY, **params):
        response = ctx.rest.get(
            "/api/v1/coverage", params={"category": category, **params}
        )
        response.raise_for_status()
        return response.json()

    def summary(**params):
        return report(**params)["categories"][CATEGORY]

    def llm(payload):
        proposals = []
        cases = (
            (
                "按订单编号去重。",
                "noop",
                {
                    "target": target,
                    "definition_attribute": "description",
                    "definition_quote": "按订单编号去重。",
                },
            ),
            ("节假日统计存在争议。", "conflict", {}),
            ("跨境订单口径延期。", "defer", {}),
            (INDEX_BODY, "retain", {}),
            (QUIET_BODY, "retain", {}),
        )
        for index, content in enumerate(payload["chunks"]):
            for statement, action, extra in cases:
                if statement in content:
                    if action == "noop":
                        assert (
                            payload["effective_definitions"][target]["description"]
                            == statement
                        )
                    proposals.append(
                        {
                            **payload["evidence_locations"][index],
                            "chunk_index": index,
                            "statement": statement,
                            "action": action,
                            **extra,
                        }
                    )
        return {"coverage_complete": True, "proposals": proposals}

    with patch.dict(
        os.environ,
        {
            "DATAAGENT_DB_PATH": str(ctx.runtime.db_path),
            "DATAAGENT_ENCRYPTION_KEY": os.fsdecode(
                environment[b"DATAAGENT_ENCRYPTION_KEY"]
            ),
            "DATAAGENT_COVERAGE_SWEEP_SECONDS": "86400",
        },
    ):
        with sessions().begin() as db:
            db.add(
                ProjectSetting(
                    project_id="default",
                    key="discovery_doc_source_enabled",
                    value="true",
                )
            )
            db.add(
                ProjectSetting(
                    project_id="default",
                    key="discovery_doc_source_max_chunks",
                    value="2",
                )
            )
            db.add(
                ProjectSetting(
                    project_id="default",
                    key="discovery_doc_source_max_chars",
                    value="500",
                )
            )
            db.add(
                ProjectSetting(
                    project_id="default",
                    key="discovery_doc_source_categories",
                    value=json.dumps([CATEGORY]),
                )
            )
            db.add(
                CorrectionProposal(
                    id="i644-approved-retention",
                    project_id="default",
                    owner_id=owner_id,
                    target_kind="document",
                    target=quiet_ref,
                    patch=QUIET_BODY,
                    gate_report=json.dumps(
                        {
                            "evidence": {
                                "trigger_evidence": {
                                    "coverage_retention": {
                                        "disposition": "retain_in_document",
                                        "section_ref": quiet_section.ref,
                                        "statement": QUIET_BODY,
                                    }
                                }
                            },
                        }
                    ),
                    original="",
                    diff=QUIET_BODY,
                    reason="保留历史规则",
                    status="approved",
                    reviewer_id=owner_id,
                )
            )

            db.add(
                CorrectionProposal(
                    id="i644-unrelated-approval",
                    project_id="default",
                    owner_id=owner_id,
                    target_kind="document",
                    target=f"document:{CATEGORY}/index.md",
                    patch=INDEX_BODY,
                    original="",
                    diff=INDEX_BODY,
                    reason="调整导航",
                    status="approved",
                    reviewer_id=owner_id,
                )
            )

        original = report()
        generation = original["generation"]
        assert summary()["health"]["unscanned_documents"] == 3
        assert summary()["health"]["needs_reconciliation"] is None
        config = {"doc_source_max_chunks": 2}
        draft_result = discovery_doc_source.run_document_source(
            "default",
            "i644-doc-event",
            Requester(id=owner_id, role="admin", token="", project_id="default"),
            config,
            [],
            doc_path=RELATIVE_DOC,
            llm_fn=llm,
        )
        assert not draft_result.errors, draft_result.errors
        after = summary()
        assert (
            after["denominator"] == 3 and after["reconciled_statement_ratio"] == 1 / 3
        ), after
        assert after["health"]["unscanned_documents"] == 2, after
        assert after["health"]["missing_evidence"] == 1, after
        with sessions()() as db:
            from semantica_dataagent.db import CoverageStatement

            noop = (
                db.query(CoverageStatement)
                .filter_by(
                    project_id="default", generation=generation, disposition="expressed"
                )
                .one()
            )
            assert noop.evidence["definition_quote"] == "按订单编号去重。"
            assert (
                noop.evidence["definition_version"]
                and noop.evidence["section_ref"] == section.ref
            )

        response = ctx.rest.post("/api/v1/discovery/context/backfill")
        response.raise_for_status()
        assert summary()["health"]["needs_reconciliation"] == 0

        order_doc.write_text(SOURCE + "文档修订。\n")
        _build(ctx, "incremental")
        current = summary()
        assert current["health"]["drifted_sections"] == 1, current
        assert current["health"]["unscanned_documents"] == 3, current
        assert current["health"]["sections"] == 3, current
        assert summary(generation=generation)["denominator"] == 3
        assert (
            report("_unattributed")["categories"]["_unattributed"]["health"][
                "stale_overrides"
            ]
            == 1
        )

        with sessions().begin() as db:
            db.add(ProjectDiscoveryConfig(project_id="default", enabled=True))
        scheduler = DiscoveryScheduler()
        now = datetime.now(UTC)
        runs = scheduler.tick_once(now=now, dispatch=False)
        assert len(runs) == 1, runs
        discovery_runner.execute_discovery_run(runs[0], owner_id=None, llm_fn=llm)
        response = ctx.rest.get(f"/api/v1/discovery/runs/{runs[0]}")
        response.raise_for_status()
        assert response.json()["status"] == "completed", response.json()
        assert scheduler.tick_once(now=now, dispatch=False) == []
        final = summary()
        assert final["counts"] == dict.fromkeys(
            ("expressed", "no_slot", "kept_in_doc", "conflict", "deferred"), 1
        ), final
        assert (
            final["denominator"] == 5 and final["reconciled_statement_ratio"] == 1 / 5
        ), final
        assert final["health"]["unscanned_documents"] == 0, final

        def ungrounded_noop(payload):
            output = llm(payload)
            for proposal in output["proposals"]:
                if proposal["action"] == "noop":
                    proposal["definition_quote"] = "定义中没有这句话"
            return output

        discovery_doc_source.run_document_source(
            "default",
            "i644-invalid-rescan",
            Requester(id=owner_id, role="admin", token="", project_id="default"),
            config,
            [],
            doc_path=RELATIVE_DOC,
            sweep=True,
            llm_fn=ungrounded_noop,
        )
        invalidated = summary()
        assert invalidated["counts"]["expressed"] == 0, invalidated
        assert invalidated["health"]["unscanned_documents"] == 1, invalidated
