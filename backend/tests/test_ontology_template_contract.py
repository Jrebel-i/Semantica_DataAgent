import copy
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from test_api import client  # noqa: F401 - reuse the authenticated app fixture

from semantica_dataagent import template_contract
from semantica_dataagent.db import ProjectAudit, sessions
from semantica_dataagent.template_contract import (
    ONTOLOGY_TEMPLATE_KEY,
    SEMANTIC_TEMPLATE_KEY,
    load_default_template,
    prepare_template_update,
    validate_entry,
    validate_template_document,
)

URL = "/api/v1/settings/ontology-schema"


@pytest.mark.parametrize("already_saved", [False, True])
def test_concurrent_template_writes_reject_stale_snapshot(
    client,  # noqa: F811
    monkeypatch,
    already_saved,
):
    http, token = client
    headers = {"Authorization": f"Bearer {token}"}
    current = http.get(URL, headers=headers).json()[ONTOLOGY_TEMPLATE_KEY]
    payload = {ONTOLOGY_TEMPLATE_KEY: {"fields": current["fields"]}}
    if already_saved:
        response = http.put(URL, headers=headers, json=payload)
        assert response.status_code == 200
        current = response.json()[ONTOLOGY_TEMPLATE_KEY]

    barrier = Barrier(2, timeout=10)
    original_prepare = template_contract.prepare_template_update

    def prepare_at_same_version(*args, **kwargs):
        prepared = original_prepare(*args, **kwargs)
        barrier.wait()
        return prepared

    monkeypatch.setattr(
        template_contract, "prepare_template_update", prepare_at_same_version
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        pending = [
            executor.submit(http.put, URL, headers=headers, json=payload)
            for _ in range(2)
        ]
        responses = sorted(
            (request.result() for request in pending),
            key=lambda response: response.status_code,
        )
    assert [response.status_code for response in responses] == [200, 409]
    saved = responses[0].json()[ONTOLOGY_TEMPLATE_KEY]
    assert saved["template_version"] == current["template_version"] + 1
    assert http.get(URL, headers=headers).json()[ONTOLOGY_TEMPLATE_KEY] == saved
    with sessions()() as db:
        audits = db.query(ProjectAudit).filter_by(action="ontology_template_update")
        assert audits.count() == (2 if already_saved else 1)


VALID_CONCEPT = {
    "template_version": 1,
    "ref": "concept:business_scenarios__adp_gmv",
    "name": "adp_gmv",
    "display_name": "ADP GMV",
    "description": "ADP 平台正向销售额，即已出票订单的渠道金额之和。",
    "origin": "migration",
    "generation": "proj1_build7",
    "generation_status": "generated",
}


def test_default_metric_template_reports_missing_fields():
    errors = validate_entry(
        {"template_version": 1},
        load_default_template(SEMANTIC_TEMPLATE_KEY),
        kind="metric",
    )
    assert ("metric.source_tables", "required") in {
        (error["path"], error["rule"]) for error in errors
    }


def test_metric_template_validates_nested_arrays_and_objects():
    entry = {
        "template_version": 1,
        "source_tables": [{}],
        "filter_conditions": [{"field": "item_status_name", "operator": "invalid"}],
        "time_semantics": {"bogus_nested": True},
    }
    errors = validate_entry(
        entry, load_default_template(SEMANTIC_TEMPLATE_KEY), kind="metric"
    )
    assert {
        ("metric.source_tables[0].table_ref", "required"),
        ("metric.filter_conditions[0].operator", "enum"),
        ("metric.time_semantics.default_time_column", "required"),
        ("metric.time_semantics.bogus_nested", "unknown_field"),
    } <= {(error["path"], error["rule"]) for error in errors}


def test_concept_template_rejects_unknown_nested_field():
    entry = dict(VALID_CONCEPT, ai_context={"bogus_nested": True})
    errors = validate_entry(
        entry, load_default_template(ONTOLOGY_TEMPLATE_KEY), kind="concept"
    )
    assert [(error["path"], error["rule"]) for error in errors] == [
        ("concept.ai_context.bogus_nested", "unknown_field")
    ]


def test_concept_template_requires_nested_provenance_fields():
    entry = dict(VALID_CONCEPT, provenance={"attributes": {"description": {}}})
    errors = validate_entry(
        entry, load_default_template(ONTOLOGY_TEMPLATE_KEY), kind="concept"
    )
    assert ("concept.provenance.attributes.description.layer", "required") in {
        (error["path"], error["rule"]) for error in errors
    }


def test_default_templates_are_valid_documents():
    for key in (ONTOLOGY_TEMPLATE_KEY, SEMANTIC_TEMPLATE_KEY):
        template = load_default_template(key)
        assert validate_template_document(key, template) == []


def test_default_field_sets_match_layer_specs():
    ontology = {
        field["path"]
        for field in load_default_template(ONTOLOGY_TEMPLATE_KEY)["fields"]
    }
    assert {
        "concept.display_name",
        "concept.platform_scope",
        "concept.boundary_notes",
        "concept.generation_status",
        "concept.certification",
        "concept.review_status",
    } <= ontology
    assert "concept.unsupported_dimensions" not in ontology

    semantic = {
        field["path"]
        for field in load_default_template(SEMANTIC_TEMPLATE_KEY)["fields"]
    }
    assert {
        "metric.display_name",
        "metric.canonical_sql",
        "metric.time_semantics",
        "metric.unsupported_dimensions",
        "metric.certification",
        "metric.review_status",
    } <= semantic
    assert any(path.startswith("mapping.") for path in semantic)


def test_valid_entry_passes_active_template():
    template = load_default_template(ONTOLOGY_TEMPLATE_KEY)
    assert validate_entry(VALID_CONCEPT, template, kind="concept") == []


def test_missing_required_field_is_reported():
    entry = copy.deepcopy(VALID_CONCEPT)
    entry.pop("description")
    errors = validate_entry(
        entry, load_default_template(ONTOLOGY_TEMPLATE_KEY), kind="concept"
    )
    assert {
        "path": "concept.description",
        "rule": "required",
        "expected": "string",
        "actual": None,
    } in errors


def test_unknown_field_is_reported():
    entry = copy.deepcopy(VALID_CONCEPT)
    entry["unsupported_dimensions"] = [
        {"dimension_field": "airline_account", "reason": "not supported"}
    ]
    errors = validate_entry(
        entry, load_default_template(ONTOLOGY_TEMPLATE_KEY), kind="concept"
    )
    assert any(
        error["path"] == "concept.unsupported_dimensions"
        and error["rule"] == "unknown_field"
        for error in errors
    )


def test_enum_violation_is_reported():
    entry = copy.deepcopy(VALID_CONCEPT)
    entry["origin"] = "inferred"
    errors = validate_entry(
        entry, load_default_template(ONTOLOGY_TEMPLATE_KEY), kind="concept"
    )
    assert any(
        error["path"] == "concept.origin" and error["rule"] == "enum"
        for error in errors
    )


def test_entry_from_another_version_is_rejected():
    entry = copy.deepcopy(VALID_CONCEPT)
    entry["template_version"] = 2
    errors = validate_entry(
        entry, load_default_template(ONTOLOGY_TEMPLATE_KEY), kind="concept"
    )
    assert errors == [
        {
            "path": "template_version",
            "rule": "version_mismatch",
            "expected": 1,
            "actual": 2,
        }
    ]


def test_new_field_gets_next_version_and_old_entry_stays_rejected():
    current = load_default_template(ONTOLOGY_TEMPLATE_KEY)
    fields = copy.deepcopy(current["fields"])
    fields.append(
        {
            "path": "concept.lifecycle_stage",
            "type": "string",
            "required_since": None,
            "status": "active",
            "description": "概念生命周期阶段",
        }
    )
    updated = prepare_template_update(
        ONTOLOGY_TEMPLATE_KEY, fields, current, actor_id="user_1"
    )
    assert updated["template_version"] == 2
    new_field = next(
        field
        for field in updated["fields"]
        if field["path"] == "concept.lifecycle_stage"
    )
    assert new_field["since_version"] == 2

    new_entry = dict(VALID_CONCEPT, template_version=2, lifecycle_stage="growth")
    assert validate_entry(new_entry, updated, kind="concept") == []
    assert validate_entry(VALID_CONCEPT, updated, kind="concept") == [
        {
            "path": "template_version",
            "rule": "version_mismatch",
            "expected": 2,
            "actual": 1,
        }
    ]


def test_put_template_increments_version_and_writes_audit(client):  # noqa: F811
    http, token = client
    headers = {"Authorization": f"Bearer {token}"}
    template = load_default_template(ONTOLOGY_TEMPLATE_KEY)

    first = http.put(
        URL,
        headers=headers,
        json={"ontology_template": {"fields": template["fields"]}},
    )
    assert first.status_code == 200
    assert first.json()[ONTOLOGY_TEMPLATE_KEY]["template_version"] == 2

    second = http.put(
        URL,
        headers=headers,
        json={"ontology_template": {"fields": template["fields"]}},
    )
    assert second.status_code == 200
    assert second.json()[ONTOLOGY_TEMPLATE_KEY]["template_version"] == 3

    with sessions()() as db:
        audits = (
            db.query(ProjectAudit)
            .filter(ProjectAudit.action == "ontology_template_update")
            .order_by(ProjectAudit.id)
            .all()
        )
    assert [audit.actor_name for audit in audits] == ["initial admin", "initial admin"]
    details = [json.loads(audit.detail) for audit in audits]
    assert [(item["before_version"], item["after_version"]) for item in details] == [
        (1, 2),
        (2, 3),
    ]
    assert details[0]["diff"] == {"added": [], "removed": [], "changed": []}
    assert details[0]["before"]["template_version"] == 1
    assert details[0]["after"]["template_version"] == 2


def test_put_rejects_invalid_template_without_writing(client):  # noqa: F811
    http, token = client
    headers = {"Authorization": f"Bearer {token}"}
    response = http.put(
        URL,
        headers=headers,
        json={"ontology_template": {"fields": [{"path": "concept.ref"}]}},
    )
    assert response.status_code == 422
    current = http.get(URL, headers=headers).json()[ONTOLOGY_TEMPLATE_KEY]
    assert current["template_version"] == 1
    with sessions()() as db:
        assert (
            db.query(ProjectAudit)
            .filter(ProjectAudit.action == "ontology_template_update")
            .count()
            == 0
        )


def test_semantic_write_references_ontology_version(client):  # noqa: F811
    http, token = client
    headers = {"Authorization": f"Bearer {token}"}
    ontology = load_default_template(ONTOLOGY_TEMPLATE_KEY)
    semantic = load_default_template(SEMANTIC_TEMPLATE_KEY)
    response = http.put(
        URL,
        headers=headers,
        json={
            "ontology_template": {"fields": ontology["fields"]},
            "semantic_template": {"fields": semantic["fields"]},
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body[ONTOLOGY_TEMPLATE_KEY]["template_version"] == 2
    assert body[SEMANTIC_TEMPLATE_KEY]["template_version"] == 2
    assert body[SEMANTIC_TEMPLATE_KEY]["references"]["shared_structures_version"] == 2
    with sessions()() as db:
        actions = {row.action for row in db.query(ProjectAudit).all()}
    assert actions == {"ontology_template_update", "semantic_template_update"}
