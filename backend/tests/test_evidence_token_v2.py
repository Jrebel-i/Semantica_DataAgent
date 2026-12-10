"""Evidence purpose and document visibility through REST and MCP."""

import hmac
import json
import os
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from semantica_dataagent import knowledge, mcp_context, project_context
from semantica_dataagent.db import (
    Build,
    KnowledgeGeneration,
    Setting,
    generation_pointer,
    sessions,
)
from semantica_dataagent.markdown import doc_ref, section_instances
from semantica_dataagent.skill import SKILL_NAME
from test_category_state_and_purpose import GEN, PROJECT, _adopt, serving  # noqa: F401
from test_eval_credentials import _mcp_call
from test_migration_scan_pages import scan_api  # noqa: F401
from test_visibility_predicate import _register_generation, _write_states

CANDIDATE = "evidence_candidate"
OWNER = "concept:orders"
HOST = {"Host": "127.0.0.1:8000"}


def _tool(client, bearer, name, arguments):
    response = _mcp_call(client, bearer, name, arguments, extra_headers=HOST)
    assert response.status_code == 200, response.text
    if "application/json" in response.headers["content-type"]:
        payload = response.json()
    else:
        payload = json.loads(
            next(
                line[6:]
                for line in response.text.splitlines()
                if line.startswith("data: ")
            )
        )
    result = payload["result"]
    assert not result.get("isError"), result
    return result["structuredContent"]


@pytest.fixture
def documents(serving, monkeypatch):  # noqa: F811
    client, headers, _ = serving
    _adopt(serving)
    _write_states(GEN, {"finance": "degraded", "support": "pending"})
    with sessions()() as db:
        root = Path(db.get(Setting, "source_directory").value)

    records = {}
    for category, path, generated in [
        ("sales", "source.md", False),
        ("sales", "index.md", False),
        ("sales", "projection.md", True),
        ("finance", "source.md", False),
        ("support", "source.md", False),
    ]:
        ref = doc_ref(category, path)
        content = f"# {category}\n\n{path} 的正文"
        (instance,) = section_instances(ref, content)
        records[ref] = (
            {
                "ref": ref,
                "category": category,
                "path": path,
                "content": content,
                "generated": generated,
            },
            {**asdict(instance), "ref": instance.ref},
        )
        if not generated:
            source = root / "knowledge" / category / path
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(content, encoding="utf-8")

    original_graph = knowledge._read_graph

    class Graph:
        def __init__(self, values):
            self.generation = values["knowledge_generation"]
            self.admission_graph = original_graph(values)

        def execute_query(self, query, parameters):
            if "RETURN properties(d) AS doc" in query:
                assert parameters["generation"] == self.generation
                match = records.get(parameters["ref"])
                if match is None:
                    return {"success": True, "records": []}
                doc, instance = match
                if self.generation == CANDIDATE:
                    doc = {**doc, "content": doc["content"].replace("正文", "候选正文")}
                sections = (
                    [instance]
                    if parameters["section_ref"] in (None, instance["ref"])
                    else []
                )
                return {
                    "success": True,
                    "records": [{"doc": doc, "sections": sections}],
                }
            if "CALL db.index.fulltext.queryNodes" in query:
                return {
                    "success": True,
                    "records": [
                        {"source": "fulltext", "item": {"ref": OWNER, "name": "订单"}}
                    ],
                }
            if "RETURN owner_ref, doc_ref, section_ref" in query:
                assert parameters["generation"] == self.generation
                doc, section = records[doc_ref("sales", "projection.md")]
                return {
                    "success": True,
                    "records": [
                        {
                            "owner_ref": OWNER,
                            "doc_ref": doc["ref"],
                            "section_ref": section["ref"],
                            "direct_ref": None,
                        }
                    ],
                }
            return self.admission_graph.execute_query(query, parameters)

    monkeypatch.setattr(knowledge, "_read_graph", Graph)
    monkeypatch.setattr(knowledge, "embed", lambda *_: [[1.0]])
    monkeypatch.setattr(
        knowledge, "read_vectors", lambda _: SimpleNamespace(search=lambda **_: [[]])
    )
    return client, headers, records


def _evidence(client, bearer):
    result = _tool(
        client, bearer, "search_knowledge", {"query": "订单", "scope": "concepts"}
    )
    [hit] = result["result"]
    [pointer] = hit["evidence"]
    assert pointer.get("evidence_token"), pointer
    return pointer


def _rest_read(client, headers, ref, section_ref=None, token=None):
    return client.get(
        "/api/v1/document",
        params={"doc_id": ref, **({"section_ref": section_ref} if section_ref else {})},
        headers={
            **headers,
            **({"X-Dataagent-Evidence": token} if token is not None else {}),
        },
    )


@pytest.mark.parametrize("category", ["sales", "finance"])
def test_structured_rest_read_without_evidence_returns_403(documents, monkeypatch, category):
    client, headers, _ = documents
    monkeypatch.setattr(
        project_context.ProjectContext, "retrieval_mode", property(lambda _: "structured")
    )
    monkeypatch.setattr(
        project_context.ProjectContext,
        "active_structured_categories",
        property(lambda _: frozenset({"sales"})),
    )
    response = _rest_read(client, headers, doc_ref(category, "source.md"))
    assert response.status_code == 403, response.text


def _v1_token(subject, generation, ref, section_ref):
    expires = int(time.time()) + 300
    key = hmac.digest(
        os.environ["DATAAGENT_ENCRYPTION_KEY"].encode(),
        b"dataagent/retrieval-evidence/signing-key/v1",
        "sha256",
    )
    payload = json.dumps(
        [
            "retrieval-evidence-v1",
            PROJECT,
            generation,
            subject,
            ref,
            section_ref,
            expires,
        ],
        separators=(",", ":"),
    ).encode()
    return f"{expires}.{hmac.digest(key, payload, 'sha256').hex()}"


def test_rest_rejects_v1_and_accepts_runtime_v2(documents):
    client, headers, _ = documents
    pointer = _evidence(client, headers["Authorization"].split()[1])
    ref, section = pointer["doc_ref"], pointer["section_ref"]
    user = client.get("/api/v1/me", headers=headers).json()["user_id"]
    old = _rest_read(
        client, headers, ref, section, _v1_token(f"user:{user}", GEN, ref, section)
    )
    assert old.status_code == 403, old.text
    response = _rest_read(client, headers, ref, section, pointer["evidence_token"])
    assert response.status_code == 200, response.text
    assert response.json()["content"] == "# sales\n\nprojection.md 的正文"


def test_evaluation_token_reads_candidate_in_mcp_and_stays_rejected_by_rest(documents):
    client, headers, _ = documents
    _register_generation(client, headers, CANDIDATE)
    with sessions().begin() as db:
        build_id = db.get(KnowledgeGeneration, CANDIDATE).build_id
        db.get(Build, build_id).go_live_settled = False
        assert generation_pointer(db).generation == GEN
    dedicated, _ = mcp_context.issue_eval_credential(PROJECT, generation=CANDIDATE)
    dedicated_pointer = _evidence(client, dedicated)
    dedicated_result = _tool(
        client,
        dedicated,
        "read_document",
        {
            "doc_id": dedicated_pointer["doc_ref"],
            "section_ref": dedicated_pointer["section_ref"],
            "evidence_token": dedicated_pointer["evidence_token"],
        },
    )
    assert dedicated_result["content"] == "# sales\n\nprojection.md 的候选正文"
    bearer = headers["Authorization"].split()[1]
    # A verified session marker keeps the same subject for both transports.
    mcp_context.register_eval_token(bearer, PROJECT, CANDIDATE)
    try:
        pointer = _evidence(client, bearer)
        ref, section, token = (
            pointer["doc_ref"],
            pointer["section_ref"],
            pointer["evidence_token"],
        )
        result = _tool(
            client,
            bearer,
            "read_document",
            {
                "doc_id": ref,
                "section_ref": section,
                "evidence_token": token,
            },
        )
        assert result["content"] == "# sales\n\nprojection.md 的候选正文"
        before = _rest_read(client, headers, ref, section, token)
        assert before.status_code == 403, before.text
    finally:
        mcp_context.unregister_eval_token(bearer)
    switched = client.post(f"/api/v1/generations/{CANDIDATE}/switch", headers=headers)
    assert switched.status_code == 200, switched.text
    with sessions()() as db:
        assert generation_pointer(db).generation == CANDIDATE
        assert db.get(Build, build_id).go_live_settled
    after = _rest_read(client, headers, ref, section, token)
    assert after.status_code == 403, after.text
    runtime = _evidence(client, bearer)
    ok = _rest_read(client, headers, ref, section, runtime["evidence_token"])
    assert ok.status_code == 200, ok.text
    assert ok.json()["content"] == "# sales\n\nprojection.md 的候选正文"


def test_document_visibility_uses_target_classification_and_manual_browse_uses_source_acl(
    documents,
):
    client, headers, records = documents
    for category, path, status in [
        ("sales", "source.md", 404),
        ("finance", "source.md", 200),
        ("support", "source.md", 200),
        ("sales", "projection.md", 200),
    ]:
        ref = doc_ref(category, path)
        response = _rest_read(client, headers, ref)
        assert response.status_code == status, response.text
        if status == 200:
            assert response.json()["content"] == records[ref][0]["content"]
    index = client.get(
        "/api/v1/category-index", headers=headers, params={"category": "sales"}
    )
    assert index.status_code == 404, index.text
    hidden = doc_ref("sales", "source.md")
    section = records[hidden][1]["ref"]
    user = client.get("/api/v1/me", headers=headers).json()["user_id"]
    signed = project_context.evidence_token(
        project_context.current_project(), f"user:{user}", hidden, section
    )
    denied = _rest_read(client, headers, hidden, section, signed)
    assert denied.status_code == 404, denied.text

    created = client.post(
        "/api/v1/tokens", headers=headers, json={"name": "reader", "role": "user"}
    )
    assert created.status_code == 201, created.text
    reader_headers = {"Authorization": f"Bearer {created.json()['token']}"}
    reader_doc = _rest_read(client, reader_headers, doc_ref("finance", "source.md"))
    assert reader_doc.status_code == 200, reader_doc.text
    for category in ("sales", "finance", "support"):
        params = {"path": f"knowledge/{category}/source.md"}
        source = client.get("/api/v1/source/file", headers=headers, params=params)
        assert source.status_code == 200, source.text
        assert (
            source.json()["content"]
            == records[doc_ref(category, "source.md")][0]["content"]
        )
        denied = client.get(
            "/api/v1/source/file", headers=reader_headers, params=params
        )
        assert denied.status_code == 403, denied.text


def test_exclusive_skill_skips_hidden_sources_even_with_signed_references(documents):
    client, headers, _ = documents
    response = client.get("/api/v1/skill", headers=headers)
    assert response.status_code == 200, response.text
    assert (
        "Skip source documents in hidden categories, including signed source references."
        in response.text
    )
    assert (
        "Use structured results and generated projections for those categories."
        in response.text
    )
    assert "read_category_index" not in response.text
    prompt = client.post(
        "/mcp/",
        headers={**headers, **HOST, "Accept": "application/json, text/event-stream"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "prompts/get",
            "params": {"name": SKILL_NAME},
        },
    )
    assert prompt.status_code == 200, prompt.text
    assert prompt.json()["result"]["messages"][0]["content"]["text"] == response.text
