"""Project retrieval mode behavior at the shared search boundary."""

import pytest
from semantica_dataagent import coverage, knowledge, project_context


@pytest.fixture
def scanned_categories(monkeypatch, register_readable_generation):
    register_readable_generation("test")

    def seed(*categories):
        monkeypatch.setattr(project_context, "generation_is_readable", lambda *_: True)
        monkeypatch.setattr(
            coverage,
            "read_report",
            lambda project, _: coverage.CoverageReport(
                project_id=project.project_id,
                generation=project.generation,
                categories={
                    category: coverage.CategoryCoverage(
                        denominator=1, counts=coverage.Counts(expressed=1)
                    )
                    for category in categories
                },
            ),
        )

    return seed


def test_structured_rejects_docs_before_loading_storage(
    monkeypatch, scanned_categories
):
    from semantica_dataagent import migration_category_state as lifecycle

    scanned_categories("in")
    monkeypatch.setattr(
        lifecycle,
        "read_policy",
        lambda project, category, mode: lifecycle.ReadDecision(
            project.generation, "structured", False, "admitted", "adopted"
        ),
    )
    monkeypatch.setattr(
        knowledge,
        "_project_settings",
        lambda _: {
            "knowledge_retrieval_mode": "structured",
            "knowledge_generation": "test",
        },
    )
    with pytest.raises(ValueError, match="retrieval_mode_forbidden"):
        knowledge._search_with_meta("orders", "docs", 5)


@pytest.mark.parametrize("enabled", [False, True])
def test_structured_docs_rejection_never_calls_rerank(
    monkeypatch, enabled, scanned_categories
):
    from semantica_dataagent import migration_category_state as lifecycle

    scanned_categories("in")
    monkeypatch.setattr(
        lifecycle,
        "read_policy",
        lambda project, category, mode: lifecycle.ReadDecision(
            project.generation, "structured", False, "admitted", "adopted"
        ),
    )

    def unexpected(*_args, **_kwargs):
        pytest.fail("Structured document search forwarded candidates to reranking")

    monkeypatch.setattr(
        knowledge,
        "_project_settings",
        lambda _: {
            "_project_type": "warehouse",
            "knowledge_retrieval_mode": "structured",
            "knowledge_generation": "test",
            "rerank_enabled": str(enabled).lower(),
        },
    )
    monkeypatch.setattr(knowledge, "_maybe_rerank_docs", unexpected)
    monkeypatch.setattr(knowledge, "embed", unexpected)
    with pytest.raises(project_context.RetrievalForbidden):
        knowledge._search_with_meta("orders", "docs", 5, mode="hybrid")


@pytest.mark.parametrize(
    ("configured", "requested", "category", "effective"),
    [
        ("hybrid", None, None, "hybrid"),
        ("hybrid", "structured", "in", "hybrid"),
        ("hybrid", "docs", "out", "hybrid"),
        ("docs", "structured", None, "docs"),
        ("structured", "docs", "in", "structured"),
        ("structured", "hybrid", "out", "hybrid"),
        ("structured", None, None, "structured"),
    ],
)
def test_project_mode_and_category_resolution(
    configured, requested, category, effective, scanned_categories
):
    scanned_categories("in", "out")
    project = project_context.from_values(
        {
            "knowledge_generation": "test",
            "knowledge_retrieval_mode": configured,
            "structured_categories": '["in"]',
        }
    )
    assert project.resolve_retrieval_mode(requested, category) == effective


def test_cross_category_evidence_rolls_back_as_a_unit(scanned_categories):
    scanned_categories("in", "out")
    project = project_context.from_values(
        {
            "knowledge_generation": "test",
            "knowledge_retrieval_mode": "structured",
            "structured_categories": '["in"]',
        }
    )
    assert project.uses_structured_evidence([])
    assert project.uses_structured_evidence(["in"])
    assert not project.uses_structured_evidence(["in", "out"])


def test_evidence_token_binds_project_generation_subject_document_and_section(
    monkeypatch,
):
    monkeypatch.setattr(project_context.time, "time", lambda: 1000)
    project = project_context.from_values({"knowledge_generation": "current"})
    token = project_context.evidence_token(
        project, "user:alice", "document:a", "section:a"
    )
    assert project_context.valid_evidence_token(
        project,
        "user:alice",
        "document:a",
        "section:a",
        token,
    )
    for scope, subject, doc, section in [
        (
            project_context.from_values({"knowledge_generation": "next"}),
            "user:alice",
            "document:a",
            "section:a",
        ),
        (
            project_context.from_values(
                {"knowledge_generation": "current", "_project_id": "other"}
            ),
            "user:alice",
            "document:a",
            "section:a",
        ),
        (project, "user:bob", "document:a", "section:a"),
        (project, "user:alice", "document:b", "section:a"),
        (project, "user:alice", "document:a", "section:b"),
        (project, "user:alice", "document:a", None),
    ]:
        assert not project_context.valid_evidence_token(
            scope, subject, doc, section, token
        )
    monkeypatch.setattr(project_context.time, "time", lambda: 1300)
    assert not project_context.valid_evidence_token(
        project, "user:alice", "document:a", "section:a", token
    )


def test_evidence_token_binds_knowledge_revision(monkeypatch):
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", "fixed-key")
    monkeypatch.setattr(project_context.time, "time", lambda: 1000)
    project = project_context.from_values({"knowledge_generation": "current"})
    token = project_context.evidence_token(
        project, "user:alice", "knowledge:orders@rev1", "section:a", expires=1300
    )
    assert project_context.valid_evidence_token(
        project, "user:alice", "knowledge:orders@rev1", "section:a", token
    )
    assert not project_context.valid_evidence_token(
        project, "user:alice", "knowledge:orders@rev2", "section:a", token
    )
    assert not project_context.valid_evidence_token(
        project, "user:alice", "document:model/orders.md", "section:a", token
    )


def test_chunk_seed_cannot_introduce_table_in_structured(
    monkeypatch, scanned_categories
):
    from semantica_dataagent import migration_category_state as lifecycle

    scanned_categories("operations")
    values = {
        "knowledge_generation": "test",
        "knowledge_retrieval_mode": "hybrid",
    }
    doc = {
        "ref": "document:operations/dictionaries/shop.orders.md#chunk-2",
        "doc_id": "document:operations/dictionaries/shop.orders.md",
        "type": "document",
        "category": "operations",
        "content": "Paid orders",
    }
    table = {"ref": "table:shop.orders", "type": "table"}

    def graph(_store, query, params):
        if "queryNodes" in query:
            return (
                [{"source": "fulltext", "item": doc}]
                if "docs" in params["scopes"]
                and doc["category"] not in params["hidden"]
                else []
            )
        assert params["seeds"] == [doc["ref"]]
        return [{"seed_ref": doc["ref"], "item": table}]

    class EmptyVectors:
        def search(self, **_kwargs):
            return [[]]

    monkeypatch.setattr(knowledge, "_project_settings", lambda _: values)

    def read_policy(project, category, mode):
        configured = project.values.get("knowledge_retrieval_mode", "hybrid")
        hidden = (
            frozenset({"operations"}) if configured == "structured" else frozenset()
        )
        effective_mode = "structured" if configured == "structured" else configured
        return lifecycle.ReadDecision(
            project.generation,
            effective_mode,
            not hidden,
            "admitted" if hidden else "non_exclusive",
            "adopted" if hidden else None,
            hidden,
        )

    monkeypatch.setattr(lifecycle, "read_policy", read_policy)
    monkeypatch.setattr(knowledge, "embed", lambda *_: [[1.0]])
    monkeypatch.setattr(knowledge, "collection_name", lambda _: "test")
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: EmptyVectors())
    monkeypatch.setattr(knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(knowledge, "execute", graph)
    assert [hit["ref"] for hit in knowledge.search("Paid orders", "tables", 5)] == [
        table["ref"]
    ]
    assert [hit["ref"] for hit in knowledge.search("Paid orders", "all", 5)] == [
        doc["ref"],
        table["ref"],
    ]
    values["knowledge_retrieval_mode"] = "structured"
    assert knowledge.search("Paid orders", "tables", 5) == []
    assert knowledge.search("Paid orders", "all", 5) == []
    values["knowledge_retrieval_mode"] = "docs"
    for scope in ("tables", "fields", "tasks", "concepts", "metrics", "all"):
        hits = knowledge.search("Paid orders", scope, 5)
        assert [hit["ref"] for hit in hits] == [doc["ref"]]


@pytest.mark.parametrize("project_type", ["warehouse", "document"])
def test_skill_discovery_only_in_docs_and_hybrid(project_type):
    from semantica_dataagent.skill import read_skill

    for mode in ("docs", "hybrid"):
        assert "list_categories" in read_skill(project_type, mode)
        assert "read_category_index" in read_skill(project_type, mode)
    structured = read_skill(project_type, "structured")
    assert "list_categories" not in structured
    assert "read_category_index" not in structured
    assert "evidence_token" in structured
    assert "section_ref" in structured


@pytest.mark.parametrize(
    "raw",
    [
        "orders",
        '["orders"',
        '"orders"',
        '{"orders": true}',
        "[1]",
        "[null]",
        '[""]',
        '["  "]',
    ],
)
def test_parse_structured_categories_rejects_non_category_arrays(raw):
    with pytest.raises(
        ValueError,
        match="^structured_categories must be a JSON array of category names$",
    ):
        project_context.parse_structured_categories(raw)


def test_parse_structured_categories_accepts_a_json_array_string():
    assert project_context.parse_structured_categories('["orders", "in"]') == frozenset(
        {"orders", "in"}
    )


def test_parse_coverage_threshold_rejects_non_number_with_friendly_error():
    with pytest.raises(
        ValueError,
        match="^structured_coverage_threshold must be a number from 0 to 1$",
    ):
        project_context.parse_coverage_threshold("not-a-number")


@pytest.fixture
def settings_client(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "retrieval-modes.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    token = initialize()
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        yield client


@pytest.mark.parametrize(
    ("key", "value", "detail"),
    [
        (
            "structured_categories",
            "orders",
            "structured_categories must be a JSON array of category names",
        ),
        (
            "structured_coverage_threshold",
            "not-a-number",
            "structured_coverage_threshold must be a number from 0 to 1",
        ),
    ],
)
def test_retrieval_settings_reject_bare_values_with_friendly_422(
    settings_client, key, value, detail
):
    response = settings_client.put(
        "/api/v1/projects/default/retrieval", json={key: value}
    )
    assert response.status_code == 422
    assert response.json() == {"detail": detail}


def test_retrieval_settings_accept_structured_categories_array(settings_client):
    response = settings_client.put(
        "/api/v1/projects/default/retrieval",
        json={"structured_categories": '["orders"]'},
    )
    assert response.status_code == 200, response.text
    assert response.json()["settings"]["structured_categories"] == '["orders"]'


def test_structured_document_hits_expose_revision_bound_knowledge_evidence(monkeypatch):
    import json

    monkeypatch.setattr(project_context.time, "time", lambda: 1000)
    project = project_context.from_values({"knowledge_generation": "current"})
    first = {
        "id": "orders/policy",
        "rev": "a" * 32,
        "ref": "knowledge:orders/policy@" + "a" * 32,
        "state": {
            "lifecycle": "active",
            "credibility": "verified",
            "review": {"status": "none"},
        },
        "document_ref": "document:model/orders/policy.md",
    }
    second = {
        "id": "orders/example",
        "rev": "b" * 32,
        "ref": "knowledge:orders/example@" + "b" * 32,
        "state": {
            "lifecycle": "active",
            "credibility": "verified",
            "review": {"status": "none"},
        },
        "document_ref": "document:model/orders/example.md",
    }
    hit = {
        "ref": "document:model/orders.md#chunk-1",
        "type": "document",
        "section_ref": "section:" + "c" * 64,
        "knowledge": json.dumps([first, second], ensure_ascii=False),
    }
    [exposed] = knowledge._expose_knowledge_refs([hit])
    assert exposed["knowledge"] == [first, second]
    assert exposed["knowledge_refs"] == [first["ref"], second["ref"]]
    assert "knowledge_ref" not in exposed
    [evidenced] = knowledge._attach_evidence_pointers([exposed], project, "user:alice")
    assert [
        (item["doc_ref"], item["section_ref"]) for item in evidenced["evidence"]
    ] == [
        (first["ref"], hit["section_ref"]),
        (second["ref"], hit["section_ref"]),
    ]
    for evidence, item in zip(evidenced["evidence"], (first, second), strict=True):
        assert project_context.valid_evidence_token(
            project,
            "user:alice",
            item["ref"],
            hit["section_ref"],
            evidence["evidence_token"],
        )
        assert not project_context.valid_evidence_token(
            project,
            "user:alice",
            item["document_ref"],
            hit["section_ref"],
            evidence["evidence_token"],
        )


def test_single_knowledge_hit_exposes_status_for_the_cited_entry(monkeypatch):
    import json

    monkeypatch.setattr(project_context.time, "time", lambda: 1000)
    project = project_context.from_values({"knowledge_generation": "current"})
    item = {
        "id": "orders/policy",
        "rev": "a" * 32,
        "ref": "knowledge:orders/policy@" + "a" * 32,
        "state": {
            "lifecycle": "retired",
            "credibility": "verified",
            "review": {"status": "none"},
        },
        "document_ref": "document:model/orders/policy.md",
    }
    hit = {
        "ref": "document:model/orders/policy.md#chunk-1",
        "type": "document",
        "section_ref": "section:" + "c" * 64,
        "knowledge": json.dumps([item], ensure_ascii=False),
    }
    [exposed] = knowledge._expose_knowledge_refs([hit])
    assert exposed["knowledge_ref"] == item["ref"]
    assert exposed["knowledge_refs"] == [item["ref"]]
    assert exposed["state"] == item["state"]
    [evidenced] = knowledge._attach_evidence_pointers([exposed], project, "user:alice")
    assert evidenced["evidence"] == [
        {
            "doc_ref": item["ref"],
            "section_ref": hit["section_ref"],
            "evidence_token": project_context.evidence_token(
                project, "user:alice", item["ref"], hit["section_ref"]
            ),
        }
    ]


@pytest.mark.parametrize("lifecycle", ["active", "suppressed"])
@pytest.mark.parametrize(
    "table_name", ["orders", "shipments", "customers", "products", "returns"]
)
@pytest.mark.parametrize("unrelated_chunk", [False, True])
def test_structured_table_search_follows_effective_relationship_without_chunks(
    monkeypatch, scanned_categories, lifecycle, table_name, unrelated_chunk
):
    import json

    scanned_categories("operations")
    direct = {
        "ref": f"table:operations.{table_name}",
        "type": "table",
        "name": table_name,
    }
    alternatives = [
        {"ref": f"table:history.{table_name}_{year}", "type": "table"}
        for year in (2025, 2024, 2023)
    ]
    related = {"ref": "table:finance.payments", "type": "table", "name": "payments"}

    def graph(_store, query, params):
        if "queryNodes" in query:
            rows = [{"source": "exact", "item": direct}] + [
                {"source": "fulltext", "item": item} for item in alternatives
            ]
            if unrelated_chunk:
                rows.append(
                    {
                        "source": "fulltext",
                        "item": {
                            "ref": "document:unrelated.md#chunk-1",
                            "type": "document",
                        },
                    }
                )
            return rows
        if "RELATES_TO" in query:
            assert params["generation"] == "test"
            assert params["refs"] == [
                direct["ref"],
                *(item["ref"] for item in alternatives),
            ]
            return [
                {
                    "item": related,
                    "relationship": {"state": json.dumps({"lifecycle": lifecycle})},
                }
            ]
        return []

    class EmptyVectors:
        def search(self, **_kwargs):
            return [[]]

    monkeypatch.setattr(
        knowledge,
        "_project_settings",
        lambda _: {
            "knowledge_generation": "test",
            "knowledge_retrieval_mode": "hybrid" if unrelated_chunk else "structured",
        },
    )
    monkeypatch.setattr(knowledge, "embed", lambda *_: [[1.0]])
    monkeypatch.setattr(knowledge, "collection_name", lambda _: "test")
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: EmptyVectors())
    monkeypatch.setattr(knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(knowledge, "execute", graph)

    hits = knowledge.search(table_name, "tables", 5)
    expected = [direct["ref"], *(item["ref"] for item in alternatives)]
    if lifecycle == "active":
        expected.append(related["ref"])
    assert [hit["ref"] for hit in hits] == expected
    assert hits[0]["sources"] == ["exact"]
    if lifecycle == "active":
        assert hits[4]["sources"] == ["graph"]
