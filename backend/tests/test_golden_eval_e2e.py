"""Synthetic golden set end to end: real shape routing, scripted model boundary."""

import json
import os
from pathlib import Path

from semantica_dataagent import golden_eval
from test_auto_build import configure_upload_window, upload
from test_upload_extraction import _jobs, _publish, _start

FIXTURES = Path(__file__).parent / "fixtures" / "golden"
DOCUMENTS = FIXTURES / "documents"
SNAPSHOT = FIXTURES / "expected" / "synthetic_report_shape.json"


def _document_bodies():
    return {
        name: (DOCUMENTS / name).read_text(encoding="utf-8")
        for name in sorted(path.name for path in DOCUMENTS.glob("*.md"))
    }


def _mock_multi_doc_graph(monkeypatch, bodies_by_job_path):
    from semantica_dataagent import (
        corrections,
        discovery_doc_source,
        knowledge,
        knowledge_synthesizer,
    )
    from semantica_dataagent.semantic_overrides import GateReport

    monkeypatch.setattr(
        knowledge,
        "describe",
        lambda **kwargs: [
            {"ref": "table:shop.orders", "fields": [{"name": "order_id"}]}
        ],
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda *args: object())

    recovery_markers = (
        "MATCH (m:SDAReconciliationBackfill",
        "MATCH (n:SDAEntity",
        "MATCH (owner:SDAEntity",
        "MATCH (e:SDAEvidence",
        "MATCH (d:SDADocument {generation:$generation, ref:$doc_ref})",
    )

    def execute(graph, query, parameters):
        if "source_file:$doc_path" in query:
            body = bodies_by_job_path[parameters["doc_path"]]
            return [
                {
                    "document_ref": "document:auto/"
                    + parameters["doc_path"].rsplit("/", 1)[-1],
                    "chunk_ref": "chunk:000",
                    "section": "Section 1",
                    "content": body,
                    "document_safe": True,
                    "shape_text": body,
                    "category": "operations",
                    "section_ref": "section:" + "0" * 64,
                }
            ]
        if "MATCH (c:SDAConcept" in query:
            return [{"ref": "concept:orders", "name": "订单"}]
        if any(marker in query for marker in recovery_markers):
            return []
        raise AssertionError(f"unexpected knowledge query: {query!r}")

    monkeypatch.setattr(knowledge, "execute", execute)
    monkeypatch.setattr(
        knowledge_synthesizer, "resolve_llm_provider", lambda *args, **kwargs: {}
    )
    monkeypatch.setattr(
        discovery_doc_source, "run_l1_gate", lambda **kwargs: GateReport(passed=True)
    )
    monkeypatch.setattr(
        corrections, "run_l1_gate", lambda **kwargs: GateReport(passed=True)
    )
    monkeypatch.setattr(corrections, "_ontology_mapping_schema", lambda *args: {})

    def proposal(index, location, slug, name, statement, **entry):
        return {
            "chunk_index": index,
            "doc_ref": location["doc_ref"],
            "section_ref": location["section_ref"],
            "action": "create",
            "statement": statement,
            "reason": statement,
            "route": "override",
            "structured_patch": {
                "version": 1,
                "concepts": {slug: {"name": name, **entry}},
            },
        }

    def model(provider, prompt, payload, **kwargs):
        if "rows" in payload:
            return {"proposals": []}
        chunks = payload.get("chunks")
        if not isinstance(chunks, list) or not chunks:
            return {"proposals": []}
        proposals = []
        locations = payload.get("evidence_locations") or [{} for _ in chunks]
        for index, chunk in enumerate(chunks):
            body = str(chunk)
            location = locations[index]
            if "报销金额超过" in body:
                proposals.extend(
                    [
                        proposal(
                            index,
                            location,
                            "approval_threshold",
                            "审批金额阈值",
                            "如果报销金额超过 5000 元，则必须由部门负责人审批。",
                            description="报销金额超过 5000 元时触发的部门负责人审批阈值。",
                            synonyms=["报销限额"],
                        ),
                        proposal(
                            index,
                            location,
                            "approval_process",
                            "审批流程",
                            "审批通过后由财务复核入账。",
                            description="部门负责人审批通过后由财务复核并完成入账的流程。",
                        ),
                    ]
                )
            elif "季度分析报告" in body:
                proposals.extend(
                    [
                        proposal(
                            index,
                            location,
                            "demand_trend",
                            "需求趋势",
                            "本季度华东区需求下降 12%。",
                            description="本季度华东区需求相比上一季度下降 12%，主要受季节性因素影响。",
                        ),
                        proposal(
                            index,
                            location,
                            "supply_risk",
                            "供应风险",
                            "供应商交付周期延长，存在断供风险。",
                            description="供应商交付周期延长导致的可供量不足风险及其业务影响。",
                        ),
                    ]
                )
        return {"proposals": proposals}

    monkeypatch.setattr(knowledge_synthesizer, "invoke_llm_json", model)


def _release_every_proposal():
    from semantica_dataagent.db import CorrectionProposal, sessions

    with sessions().begin() as db:
        rows = db.query(CorrectionProposal).all()
        for row in rows:
            row.status = "auto_applied"
            row.auto_applied = True
        db.flush()
        return [
            {
                "target": row.target,
                "status": row.status,
                "auto_applied": row.auto_applied,
                "doc_ref": row.doc_ref,
                "structured_patch": json.loads(row.structured_patch or "{}"),
                "gate_report": json.loads(row.gate_report or "{}"),
            }
            for row in rows
        ]


def _snapshot(report):
    return {
        "version": report["version"],
        "document_keys": sorted(report["documents"][0]),
        "count_keys": sorted(report["totals"]),
        "difference_keys": sorted(report["documents"][0]["differences"]),
        "shapes": sorted(report["by_shape"]),
        "doc_refs": [item["doc_ref"] for item in report["documents"]],
        "totals": {
            key: report["totals"][key]
            for key in (
                "expected",
                "produced",
                "matched",
                "missing",
                "extra",
                "suspected",
            )
        },
        "rates": {
            "false_negative_rate": report["totals"]["false_negative_rate"],
            "false_positive_rate": report["totals"]["false_positive_rate"],
        },
    }


def test_synthetic_golden_set_runs_shape_routing_to_report(tmp_path, monkeypatch):
    from semantica_dataagent import project_context, upload_extraction
    from semantica_dataagent.db import ProjectSetting, sessions

    client, auth = _start(tmp_path, monkeypatch)
    bodies = _document_bodies()
    with client:
        configure_upload_window(client, tmp_path)
        for name, body in bodies.items():
            response = upload(client, auth, "default", name, body)
            assert response.status_code == 200, response.text
        with sessions().begin() as db:
            db.merge(
                ProjectSetting(
                    project_id="default",
                    key=project_context.DISCOVERY_DOC_SOURCE_MAX_CHUNKS_KEY,
                    value="1",
                )
            )
        _publish(tmp_path / "sources", 1, build_type="full")
        assert upload_extraction.post_build_hook() == len(bodies)
        jobs = _jobs(client)
        by_path = {path: bodies[path.rsplit("/", 1)[-1]] for path in jobs}
        _mock_multi_doc_graph(monkeypatch, by_path)
        for _ in range(len(bodies)):
            assert upload_extraction.work_once()
        statuses = _jobs(client)
        summary = {
            path: (job["status"], job["message"]) for path, job in statuses.items()
        }
        assert all(job["status"] == "succeeded" for job in statuses.values()), summary

        records = _release_every_proposal()

    targets = {record["target"] for record in records}
    assert {
        "field:shop.orders.order_id",
        "field:shop.orders.created_at",
        "metric:order_count",
        "concept:approval_threshold",
        "concept:approval_process",
        "concept:demand_trend",
        "concept:supply_risk",
    } == targets

    annotations = golden_eval.load_golden_annotations(FIXTURES)
    batch = golden_eval.observations_from_proposal_records(records)
    report = golden_eval.score(
        annotations,
        batch,
        generated_at="2026-12-12T00:00:00+00:00",
    )

    assert report["totals"]["expected"] == 7
    assert report["totals"]["produced"] == 7
    assert report["totals"]["matched"] == 7
    assert report["totals"]["missing"] == 0
    assert report["totals"]["extra"] == 0
    assert report["totals"]["false_negative_rate"] == 0.0
    assert report["totals"]["false_positive_rate"] == 0.0
    assert set(report["by_shape"]) == set(golden_eval.SUPPORTED_SHAPES)
    assert all(
        not any(
            document["differences"][key] for key in ("missing", "extra", "suspected")
        )
        for document in report["documents"]
    )
    assert _snapshot(report) == json.loads(SNAPSHOT.read_text(encoding="utf-8"))

    artifacts = os.environ.get("GOLDEN_EVAL_ARTIFACTS")
    if artifacts:
        out = Path(artifacts)
        out.mkdir(parents=True, exist_ok=True)
        (out / "proposals.json").write_text(
            json.dumps({"proposals": records}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (out / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (out / "report.md").write_text(
            golden_eval.render_markdown(report), encoding="utf-8"
        )
