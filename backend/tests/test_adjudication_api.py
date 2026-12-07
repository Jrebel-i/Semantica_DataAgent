import json

from test_semantic_overrides import client as client

from semantica_dataagent.db import (
    Build,
    ChangeImpactRun,
    CorrectionProposal,
    GenerationPointer,
    KnowledgeGeneration,
    sessions,
)


def test_fact_ref_joins_published_build_conflict_and_repair(client):
    http, token = client
    fact_ref = "field:shop.orders.id"

    def decision(stage, ref=fact_ref):
        return {
            "fact_ref": ref,
            "attribute": "comment",
            "candidates": [{"id": "source", "value": "编号", "provenance": None}],
            "winners": ["source"],
            "rejected_reasons": {},
            "stage": stage,
            "build_id": 17,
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
                document_changes=json.dumps(
                    {
                        "added": [],
                        "adjudications": [
                            decision("build"),
                            decision("build", "field:other"),
                        ],
                    }
                ),
            )
        )
        db.add(KnowledgeGeneration(name="published", project_id="default", build_id=17))
        pointer = db.query(GenerationPointer).filter_by(project_id="default").first()
        if pointer is None:
            db.add(GenerationPointer(project_id="default", generation="published"))
        else:
            pointer.generation = "published"
        for project in ("default", "other"):
            db.add(
                CorrectionProposal(
                    project_id=project,
                    owner_id="owner",
                    target=fact_ref,
                    patch="注释",
                    original="",
                    diff="",
                    reason="冲突",
                    gate_report=json.dumps(
                        {
                            "adjudications": [decision("approval")],
                        }
                    ),
                )
            )
            db.add(
                ChangeImpactRun(
                    project_id=project,
                    instance_id="warehouse",
                    base_commit="a",
                    head_commit="b",
                    status="completed",
                    analysis_result={"adjudications": [decision("tier3")]},
                )
            )

    endpoint = "/api/v1/adjudications"
    headers = {"Authorization": f"Bearer {token}"}
    assert http.get(endpoint, params={"fact_ref": fact_ref}).status_code == 401
    response = http.get(endpoint, headers=headers, params={"fact_ref": fact_ref})
    assert response.status_code == 200
    assert response.json() == [
        decision(stage) for stage in ("build", "approval", "tier3")
    ]
    assert (
        http.get(endpoint, headers=headers, params={"fact_ref": "field:absent"}).json()
        == []
    )


def test_field_api_exposes_attribute_layer(client, monkeypatch):
    http, token = client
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
