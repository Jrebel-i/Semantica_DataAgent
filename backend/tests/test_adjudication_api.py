import json

import pytest
from override_fixtures import seed_override_entries
from test_model_storage import FIELD, TABLE, write
from test_semantic_overrides import client as semantic_override_client

from semantica_dataagent import change_impact_service
from semantica_dataagent.canonical import CanonicalAdapter
from semantica_dataagent.db import (
    Build,
    ChangeImpactRun,
    CorrectionProposal,
    GenerationPointer,
    KnowledgeGeneration,
    sessions,
)
from semantica_dataagent.knowledge import compute_entity_hashes
from semantica_dataagent.semantic_overrides import apply_overrides_detailed

api_client = semantic_override_client


@pytest.mark.parametrize("can_repair", [False, True])
def test_fact_ref_joins_published_build_conflict_and_repair(
    api_client, tmp_path, monkeypatch, can_repair
):
    http, token = api_client
    fact_ref = "field:warehouse.shop.orders.id"
    field_selector = {"database": "shop", "table": "orders", "name": "id"}
    write(
        tmp_path,
        "model/datasets/shop/orders.yaml",
        {
            "table": {**TABLE, "catalog": "warehouse"},
            "fields": [{**FIELD, "catalog": "warehouse"}],
        },
    )
    seed_override_entries(
        tmp_path,
        {
            "version": 1,
            "fields": {"shop.orders.id": {**field_selector, "comment": "当前注释"}},
        },
    )
    records = CanonicalAdapter().read(tmp_path, {}).records
    snapshot = apply_overrides_detailed(records, source_dir=tmp_path, build_id=17)
    build_decisions = [item.model_dump(mode="json") for item in snapshot.adjudications]
    assert len(build_decisions) == 1
    assert build_decisions[0]["fact_ref"] == fact_ref
    edited = {
        "version": 1,
        "fields": {
            "shop.orders.id": {
                **field_selector,
                "comment": "新提案",
                "synonyms": ["订单号"],
            },
        },
    }
    with sessions().begin() as db:
        db.add(
            Build(
                id=17,
                generation="published",
                project_id="default",
                status="succeeded",
                started_at="2026-12-07T00:00:00Z",
                counts="{}",
                entity_hashes=json.dumps(compute_entity_hashes(snapshot.records)),
                document_changes=json.dumps(
                    {"added": [], "adjudications": build_decisions}
                ),
            )
        )
        db.add(KnowledgeGeneration(name="published", project_id="default", build_id=17))
        pointer = db.query(GenerationPointer).filter_by(project_id="default").first()
        if pointer is None:
            db.add(GenerationPointer(project_id="default", generation="published"))
        else:
            pointer.generation = "published"
        db.add(
            CorrectionProposal(
                id="stale-proposal",
                project_id="default",
                owner_id="owner",
                target="field:shop.orders.id",
                target_kind="override",
                patch=json.dumps(edited),
                structured_patch=json.dumps(edited),
                original="",
                diff="",
                reason="冲突",
                expected_digest={"generation": "old"},
            )
        )
        for project in ("default", "other"):
            db.add(
                ChangeImpactRun(
                    project_id=project,
                    instance_id="warehouse",
                    base_commit="a",
                    head_commit="b",
                    status="completed",
                    analysis_result={
                        "tier3": {"status": "pending"},
                        "tier3_candidates": [
                            {
                                "entity_ref": fact_ref,
                                "broken_ref": "field:old",
                                "candidates": ["field:new"]
                                if project == "default"
                                else ["field:other"],
                            },
                            {
                                "entity_ref": "metric:gross_sales",
                                "broken_ref": "metric:gross_sales",
                                "reason_type": "dtb_baseline_changed",
                            },
                        ],
                        **(
                            {"adjudications": build_decisions}
                            if project == "other"
                            else {}
                        ),
                    },
                )
            )

    headers = {"Authorization": f"Bearer {token}"}
    approval = http.post("/api/v1/corrections/stale-proposal/approve", headers=headers)
    assert approval.status_code == 200, approval.text
    assert approval.json()["status"] == "needs_review"

    if can_repair:
        monkeypatch.setattr(
            "semantica_dataagent.knowledge_synthesizer.synthesize_proposals",
            lambda **_: [],
        )
        monkeypatch.setattr(
            change_impact_service,
            "_dtb_reproposal",
            lambda *_: {"id": "repair-proposal"},
        )
    else:
        monkeypatch.setattr(change_impact_service, "_repair_actor", lambda *_: None)
    assert change_impact_service.process_tier3_proposals() == 1

    endpoint = "/api/v1/adjudications"
    assert http.get(endpoint, params={"fact_ref": fact_ref}).status_code == 401
    response = http.get(endpoint, headers=headers, params={"fact_ref": fact_ref})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result[0] == build_decisions[0]
    origin = {
        "origin": "human",
        "layer": "L1",
        "verified": False,
        "confidence": None,
        "derived_from": [],
        "evidence_refs": [],
    }
    reason = approval.json()["gate_report"]["approval_conflict"]
    assert result[1:] == [
        *[
            {
                "fact_ref": fact_ref,
                "attribute": attribute,
                "build_id": 17,
                "stage": "approval",
                "candidates": [
                    {
                        "id": "proposal:stale-proposal",
                        "value": value,
                        "provenance": origin,
                    }
                ],
                "winners": [],
                "rejected_reasons": {"proposal:stale-proposal": reason},
            }
            for attribute, value in (("comment", "新提案"), ("synonyms", ["订单号"]))
        ],
        {
            "fact_ref": fact_ref,
            "attribute": "dependencies",
            "build_id": 17,
            "stage": "tier3",
            "candidates": [
                {"id": "field:new", "value": "field:new", "provenance": None}
            ],
            "winners": [],
            "rejected_reasons": {
                "field:new": "No repair was published"
                if can_repair
                else "No active user can propose a repair"
            },
        },
    ]
    repair = http.get(
        endpoint, headers=headers, params={"fact_ref": "metric:gross_sales"}
    )
    expected_candidates = [
        {"id": "metric:gross_sales", "value": "metric:gross_sales", "provenance": None},
    ]
    expected_reasons = {"metric:gross_sales": "No active user can propose a repair"}
    if can_repair:
        expected_candidates.append(
            {
                "id": "proposal:repair-proposal",
                "value": "proposal:repair-proposal",
                "provenance": None,
            }
        )
        expected_reasons = {
            "metric:gross_sales": "No repair was published",
            "proposal:repair-proposal": "Repair proposed; awaiting publication",
        }
    assert repair.json() == [
        {
            "fact_ref": "metric:gross_sales",
            "attribute": "expression",
            "build_id": 17,
            "stage": "tier3",
            "candidates": expected_candidates,
            "winners": [],
            "rejected_reasons": expected_reasons,
        }
    ]
    assert (
        http.get(endpoint, headers=headers, params={"fact_ref": "field:absent"}).json()
        == []
    )


def test_field_api_exposes_attribute_layer(api_client, monkeypatch):
    http, token = api_client
    sources = {
        "type": {"origin": "dtb", "layer": "L0a"},
        "comment": {"origin": "human", "layer": "L1", "verified": True},
        "description": {"origin": "dtb", "layer": "L0b"},
        "synonyms": {"origin": "llm", "layer": "L2"},
    }
    monkeypatch.setattr(
        "semantica_dataagent.knowledge.describe",
        lambda **_: [
            {
                "name": "orders",
                "database": "shop",
                "comment": "",
                "ref": "table:shop.orders",
                "documents": [],
                "fields": [
                    {
                        "name": "id",
                        "type": "string",
                        "comment": "编号",
                        "partition": False,
                        "ref": "field:shop.orders.id",
                        "provenance": json.dumps({"attributes": sources}),
                    }
                ],
            }
        ],
    )
    response = http.get(
        "/api/v1/tables/shop/orders", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 200
    (field,) = response.json()["fields"]
    assert field.get("ref") == "field:shop.orders.id"
    defaults = {
        "verified": False,
        "confidence": None,
        "derived_from": [],
        "evidence_refs": [],
    }
    assert field.get("provenance") == {
        "attributes": {
            attr: {**defaults, **source} for attr, source in sources.items()
        },
    }
