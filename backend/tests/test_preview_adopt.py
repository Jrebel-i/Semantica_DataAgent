"""Adoption preview through the migration REST route and production ranking."""

import json
import os
from hashlib import sha256
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet
from semantica_dataagent import knowledge, project_context
from semantica_dataagent import migration_category_state as lifecycle
from semantica_dataagent.db import KnowledgeGeneration, Setting, User, sessions
from sqlalchemy import select, text
from test_category_state_and_purpose import (
    CATEGORY,
    GEN,
    _adopt,
    _set_frozen,
    serving,  # noqa: F401
)
from test_go_live_and_actions import _generation
from test_migration_scan_pages import _freeze, scan_api  # noqa: F401

TARGET = "salesorder"
CONTROLS = ("inventory", "shipping", "returns")
SOURCE = "document:sales/orders.md#chunk-1"
GENERATED = "document:sales/projection.md#chunk-1"
FINANCE = "document:finance/ledger.md#chunk-1"


def _preview(case):
    client, headers, path = case
    return client.get(
        f"{path}/preview-adopt", headers=headers, params={"category": CATEGORY}
    )


def _refs(hits):
    return [hit["ref"] for hit in hits]


def _db_fingerprint():
    with sessions()() as db, db.begin():
        db.execute(text("BEGIN"))
        dump = "\n".join(db.connection().connection.driver_connection.iterdump())
        return sha256(dump.encode()).hexdigest()


def _questions(*, confirmed=True):
    path = project_context.eval_questions_path("default")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "questions": [
                    {
                        "id": "target",
                        "question": TARGET,
                        "category": CATEGORY,
                        "answer_confirmed": confirmed,
                    },
                    *[
                        {
                            "id": name,
                            "question": name,
                            "category": "operations",
                            "answer_confirmed": True,
                        }
                        for name in CONTROLS
                    ],
                ]
            }
        ),
        encoding="utf-8",
    )
    return path


def _candidate(case):
    client, headers, _ = case
    name = "preview_candidate"
    _generation(name, None)
    snapshot, run_id = _freeze(name)
    path = f"/api/v1/migrations/{snapshot}"
    scan = client.post(f"{path}/scan", headers=headers, json={"run_id": run_id})
    assert scan.status_code == 200, scan.text
    ruling = client.post(
        f"{path}/adjudications",
        headers=headers,
        json={"kind": "empty_category", "category": CATEGORY, "reason": "复核空分类"},
    )
    assert ruling.status_code == 201, ruling.text
    return client, headers, path


@pytest.fixture
def retrieval(monkeypatch):
    source = {
        "ref": SOURCE,
        "category": CATEGORY,
        "generated": False,
        "content": TARGET,
    }
    projection = {
        "ref": GENERATED,
        "category": CATEGORY,
        "generated": True,
        "content": TARGET,
    }
    finance = {"ref": FINANCE, "category": "finance", "generated": False}
    supporting = [{"ref": f"concept:sales{i}", "name": f"sales{i}"} for i in range(4)]

    class Graph:
        def execute_query(self, query, params):
            if "AS topic" in query:
                rows = (
                    [{"category": CATEGORY, "topic": TARGET}]
                    if params["target"]
                    else [
                        {"category": "operations", "topic": term} for term in CONTROLS
                    ]
                )
                rows = [
                    row for row in rows if row["topic"].lower() not in params["used"]
                ][: params["limit"]]
            elif "knowledge_v3" in params:
                term = params["query"]
                hits = (
                    [
                        ("fulltext", item)
                        for item in [source, projection, finance, *supporting]
                        if item.get("generated")
                        or item.get("category") not in params["hidden"]
                    ]
                    if term == TARGET
                    else [("exact", {"ref": f"table:db.{term}", "name": term})]
                )
                rows = [{"source": channel, "item": item} for channel, item in hits]
            elif "direct_refs" in params and "concept:sales0" in params["refs"]:
                rows = [
                    {
                        "owner_ref": "concept:sales0",
                        "doc_ref": "document:sales/projection.md",
                        "section_ref": "section:projection:1",
                        "direct_ref": None,
                    }
                ]
            else:
                rows = []
            return {"success": True, "records": rows}

    monkeypatch.setattr(knowledge, "_read_graph", lambda _: Graph())
    monkeypatch.setattr(knowledge, "embed", lambda *_: [[1.0]])
    monkeypatch.setattr(
        knowledge, "read_vectors", lambda _: Mock(search=Mock(return_value=[[]]))
    )


def test_preview_matches_real_adopt_and_keeps_candidate_eval_pending(
    serving,  # noqa: F811
    retrieval,
    monkeypatch,
):
    candidate = _candidate(serving)
    client, headers, _ = candidate
    _questions()
    password = "fixture-neo4j-value"
    encryptor = Fernet(os.environ["DATAAGENT_ENCRYPTION_KEY"].encode())
    with sessions().begin() as db:
        db.scalar(select(User)).last_used_at = None
        db.merge(
            Setting(
                key="neo4j_password",
                value=encryptor.encrypt(password.encode()).decode(),
            )
        )
    graph = knowledge._read_graph

    def authenticated_graph(values):
        assert values["neo4j_password"] == password
        return graph(values)

    monkeypatch.setattr(knowledge, "_read_graph", authenticated_graph)
    signer = Mock(wraps=project_context._sign_evidence)
    monkeypatch.setattr(project_context, "_sign_evidence", signer)

    def evaluate():
        with project_context.bind_evaluation_read("default", "preview_candidate"):
            return _refs(knowledge.search(TARGET, "all", 5))

    ordinary = evaluate()
    assert SOURCE in ordinary
    before = _db_fingerprint()
    response = _preview(candidate)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result == _preview(candidate).json()
    assert result["generation"] == "preview_candidate"
    assert _db_fingerprint() == before
    assert signer.call_count == 0
    assert evaluate() == ordinary

    (target,) = result["target_questions"]
    assert result["review_note"] is None
    assert target["source"] == "confirmed"
    assert _refs(target["current"]) == ordinary
    assert len(target["current"]) == len(target["proposed"]) == 5
    assert SOURCE not in _refs(target["proposed"])
    assert GENERATED in _refs(target["proposed"])
    controls = result["non_target_questions"]
    assert [item["question"] for item in controls] == list(CONTROLS)
    for item in controls:
        assert item["current"][0]["ref"] == f"table:db.{item['question']}"
        assert item["proposed"] == item["current"]

    _adopt(candidate)
    switched = client.post(
        "/api/v1/generations/preview_candidate/switch", headers=headers
    )
    assert switched.status_code == 200, switched.text
    for item in [target, *controls]:
        live = client.get(
            "/api/v1/search", headers=headers, params={"query": item["question"]}
        )
        assert live.status_code == 200, live.text
        assert _refs(live.json()) == _refs(item["proposed"])
    assert signer.call_count > 0
    rejected = _preview(candidate)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["detail"] == "Preview requires a pending category"


@pytest.mark.parametrize("configured", [False, True])
def test_document_samples_are_marked_unreviewed(serving, retrieval, configured):  # noqa: F811
    path = _questions(confirmed=False)
    if not configured:
        path.unlink()
    response = _preview(serving)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["review_note"] == "未经业务审定"
    assert result["sampling_note"] is None
    (target,) = result["target_questions"]
    assert (target["question"], target["source"]) == (TARGET, "document_sample")
    assert [item["question"] for item in result["non_target_questions"]] == list(
        CONTROLS
    )
    assert {item["source"] for item in result["non_target_questions"]} == {
        "confirmed" if configured else "document_sample"
    }


def test_document_samples_fill_missing_distinct_control_questions(serving, retrieval):  # noqa: F811
    path = _questions()
    questions = json.loads(path.read_text())["questions"][:2]
    questions[1]["question"] = CONTROLS[0].upper()
    path.write_text(json.dumps({"questions": questions}), encoding="utf-8")
    response = _preview(serving)
    assert response.status_code == 200, response.text
    controls = response.json()["non_target_questions"]
    assert [(row["question"], row["source"]) for row in controls] == [
        (CONTROLS[0].upper(), "confirmed"),
        *[(term, "document_sample") for term in CONTROLS[1:]],
    ]


def test_preview_preserves_previously_hidden_categories(
    serving,  # noqa: F811
    retrieval,
    monkeypatch,
):
    _questions()
    admitted_categories = lifecycle.admitted_categories
    monkeypatch.setattr(
        lifecycle,
        "admitted_categories",
        lambda *args, **kwargs: admitted_categories(*args, **kwargs) | {"finance"},
    )
    with sessions().begin() as db:
        lifecycle.update_category(
            db,
            "default",
            {},
            "finance",
            state="adopted",
            generation=GEN,
            reason="fixture",
            actor="test",
        )
    response = _preview(serving)
    assert response.status_code == 200, response.text
    (target,) = response.json()["target_questions"]
    assert SOURCE in _refs(target["current"])
    assert SOURCE not in _refs(target["proposed"])
    assert FINANCE not in _refs(target["current"])
    assert FINANCE not in _refs(target["proposed"])


def test_preview_requires_migration_management_permission(serving):  # noqa: F811
    client, admin_headers, path = serving
    issued = client.post(
        "/api/v1/tokens",
        headers=admin_headers,
        json={
            "name": "Reader",
            "role": "user",
            "projects": [{"project_id": "default", "role": "member"}],
        },
    )
    assert issued.status_code == 201, issued.text
    denied = _preview(
        (client, {"Authorization": f"Bearer {issued.json()['token']}"}, path)
    )
    assert denied.status_code == 403, denied.text


@pytest.mark.parametrize("failure", ["unmarked", "deleting", "not_admitted"])
def test_preview_rejects_ineligible_or_unadmitted_generation(serving, failure):  # noqa: F811
    if failure == "not_admitted":
        _set_frozen(False)
    else:
        with sessions().begin() as db:
            generation = db.get(KnowledgeGeneration, GEN)
            if failure == "unmarked":
                generation.d1_marked = False
            else:
                generation.deleting = True
    response = _preview(serving)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "Category is not admitted for this generation"
        if failure == "not_admitted"
        else "Preview requires an eligible D1-marked generation"
    )


def test_invalid_eval_config_is_unavailable(serving, retrieval):  # noqa: F811
    _questions().write_text("questions: [", encoding="utf-8")
    response = _preview(serving)
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == "Project evaluation questions are unavailable"
