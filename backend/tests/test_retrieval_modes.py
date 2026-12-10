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
        ("hybrid", "rag", "out", "hybrid"),
        ("rag", "structured", None, "rag"),
        ("structured", "rag", "in", "structured"),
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
            "knowledge_mode_policy": "manual",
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
            "knowledge_mode_policy": "manual",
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
    values["knowledge_retrieval_mode"] = "rag"
    assert [hit["ref"] for hit in knowledge.search("Paid orders", "tables", 5)] == [
        table["ref"]
    ]
    assert [hit["ref"] for hit in knowledge.search("Paid orders", "docs", 5)] == [
        doc["ref"]
    ]
    assert [hit["ref"] for hit in knowledge.search("Paid orders", "all", 5)] == [
        doc["ref"],
        table["ref"],
    ]
    for scope in ("concepts", "metrics"):
        with pytest.raises(
            project_context.RetrievalForbidden, match="retrieval_mode_forbidden"
        ):
            knowledge.search("Paid orders", scope, 5)


@pytest.mark.parametrize("project_type", ["warehouse", "document"])
def test_skill_discovery_outside_structured(project_type):
    from semantica_dataagent.skill import read_skill

    for mode in ("rag", "hybrid"):
        assert "list_categories" in read_skill(project_type, mode)
        assert "read_category_index" in read_skill(project_type, mode)
    structured = read_skill(project_type, "structured")
    assert "list_categories" not in structured
    assert "read_category_index" not in structured
    assert "evidence_token" in structured
    assert "section_ref" in structured


def _run_search(monkeypatch, mode, scope):
    """Drive the real search boundary with empty stores and capture its scopes."""
    from semantica_dataagent import migration_category_state as lifecycle

    captured = {}
    monkeypatch.setattr(
        lifecycle,
        "read_policy",
        lambda project, category, requested: lifecycle.ReadDecision(
            project.generation, mode, False, "admitted", "adopted"
        ),
    )
    monkeypatch.setattr(
        knowledge,
        "_project_settings",
        lambda _: {"knowledge_retrieval_mode": mode, "knowledge_generation": "test"},
    )
    monkeypatch.setattr(knowledge, "embed", lambda *_: [[1.0]])
    monkeypatch.setattr(knowledge, "collection_name", lambda _: "test")

    def execute(_store, _query, params):
        if "scopes" in params:
            captured.setdefault("scopes", list(params["scopes"]))
        return []

    class EmptyVectors:
        def search(self, **_kwargs):
            return [[]]

    monkeypatch.setattr(knowledge, "execute", execute)
    monkeypatch.setattr(knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: EmptyVectors())
    return captured, knowledge.search("orders", scope, 5)


def test_structured_mcp_docs_cursor_cannot_bypass_scope_gate(monkeypatch):
    import hashlib
    import json

    from semantica_dataagent import app, mcp_contract
    from test_mcp_contract import call_registered

    _run_search(monkeypatch, "structured", "all")
    args = {"query": "orders", "scope": "docs", "top_k": 5}
    fingerprint = hashlib.sha256(
        json.dumps(
            ["search_knowledge", args], sort_keys=True, ensure_ascii=False
        ).encode()
    ).hexdigest()
    cursor = mcp_contract._encode_warehouse_docs_cursor(
        project_id="default",
        fingerprint=fingerprint,
        offset=1,
        mode="items",
        generation="test",
        policy_fingerprint="policy",
        rerank_status="off",
        payload_sha256="0" * 64,
    )
    server = app.create_mcp()
    for request in (args, {**args, "cursor": cursor}):
        result = call_registered(server, "search_knowledge", request)
        assert result.isError
        assert result.structuredContent["code"] == "retrieval_mode_forbidden"


@pytest.mark.parametrize(
    ("mode", "allowed", "forbidden"),
    [
        ("rag", {"docs", "tables", "fields", "tasks"}, {"concepts", "metrics"}),
        (
            "hybrid",
            {"docs", "tables", "fields", "tasks", "concepts", "metrics"},
            set(),
        ),
        (
            "structured",
            {"tables", "fields", "tasks", "concepts", "metrics"},
            {"docs"},
        ),
    ],
)
def test_allowed_scopes_match_the_mode_whitelist(mode, allowed, forbidden):
    assert knowledge.allowed_scopes(mode) == frozenset(allowed)
    assert knowledge.allowed_scopes(mode).isdisjoint(forbidden)


@pytest.mark.parametrize(
    ("mode", "expanded"),
    [
        ("rag", {"tables", "fields", "docs", "tasks"}),
        ("hybrid", {"tables", "fields", "docs", "tasks", "concepts", "metrics"}),
        ("structured", {"tables", "fields", "tasks", "concepts", "metrics"}),
    ],
)
def test_all_expands_to_the_mode_whitelist(mode, expanded, monkeypatch):
    captured, _ = _run_search(monkeypatch, mode, "all")
    assert set(captured["scopes"]) == expanded


@pytest.mark.parametrize(
    ("mode", "scope"),
    [
        ("rag", "docs"),
        ("rag", "tables"),
        ("rag", "fields"),
        ("rag", "tasks"),
        ("hybrid", "docs"),
        ("hybrid", "concepts"),
        ("hybrid", "metrics"),
        ("structured", "tables"),
        ("structured", "concepts"),
        ("structured", "metrics"),
    ],
)
def test_explicit_scope_in_whitelist_is_accepted(mode, scope, monkeypatch):
    _run_search(monkeypatch, mode, scope)
    assert set(knowledge.allowed_scopes(mode)) >= {scope}


@pytest.mark.parametrize(
    ("mode", "scope"),
    [("rag", "concepts"), ("rag", "metrics"), ("structured", "docs")],
)
def test_scope_outside_whitelist_reports_mode_and_allowed_list(
    mode, scope, monkeypatch
):
    with pytest.raises(project_context.RetrievalForbidden) as excinfo:
        _run_search(monkeypatch, mode, scope)
    message = str(excinfo.value)
    assert f"'{mode}'" in message
    for allowed in knowledge.allowed_scopes(mode):
        assert allowed in message


def test_default_retrieval_mode_is_rag():
    project = project_context.from_values({})
    assert project.configured_retrieval_mode == "rag"
    assert project.retrieval_mode == "rag"
    assert project_context.RETRIEVAL_MODES == ("rag", "hybrid", "structured")


@pytest.mark.parametrize("raw", ["docs", "unknown"])
def test_removed_and_unknown_modes_are_rejected(raw):
    with pytest.raises(ValueError, match="Invalid knowledge_retrieval_mode"):
        project_context._parse_retrieval_mode(raw)
    with pytest.raises(ValueError, match="Invalid knowledge_retrieval_mode"):
        project_context.validate_retrieval_settings({"knowledge_retrieval_mode": raw})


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


@pytest.mark.parametrize(
    ("states", "admitted", "expected"),
    [
        ({}, [], "rag"),
        ({"a": {"state": "adopted"}, "b": {"state": "adopted"}}, ["a"], "hybrid"),
        ({"a": {"state": "adopted"}}, ["a"], "structured"),
        ({"a": {"state": "adopted"}, "b": {"state": "degraded"}}, ["a"], "hybrid"),
        ({"a": {"state": "adopted"}}, [], "hybrid"),
        ({"a": {"state": "degraded"}}, [], "hybrid"),
    ],
)
def test_follow_migration_progression_and_admission_loss(states, admitted, expected):
    project = project_context.from_values(
        {
            "_migration_states": states,
            "_migration_admitted": frozenset(admitted),
        }
    )
    assert project.retrieval_mode == expected


def test_manual_mode_ignores_migration_states(scanned_categories):
    scanned_categories("a")
    project = project_context.from_values(
        {
            "knowledge_mode_policy": "manual",
            "knowledge_retrieval_mode": "structured",
            "knowledge_generation": "test",
            "_migration_states": {"a": {"state": "degraded"}},
        }
    )
    assert project.retrieval_mode == "structured"


def test_policy_settings_api(settings_client):
    path = "/api/v1/projects/default/retrieval"
    initial = settings_client.get(path)
    assert initial.status_code == 200
    assert initial.json()["policy"] == "follow_migration"
    assert initial.json()["effective_mode"] == "rag"
    response = settings_client.put(path, json={"knowledge_mode_policy": "invalid"})
    assert response.status_code == 422
    response = settings_client.put(
        path,
        json={"knowledge_mode_policy": "manual", "knowledge_retrieval_mode": "hybrid"},
    )
    assert response.status_code == 200
    assert response.json()["policy"] == "manual"
    assert response.json()["effective_mode"] == "hybrid"


def test_mode_transition_log_only_on_change(caplog, monkeypatch):
    import logging

    monkeypatch.setattr(project_context, "_mode_observations", {})

    def context(state, admitted):
        return project_context.from_values(
            {
                "_migration_states": state,
                "_migration_admitted": frozenset(admitted),
            },
            "transition-test",
        )

    rag = context({}, [])
    structured = context({"a": {"state": "adopted"}}, ["a"])
    lost = context({"a": {"state": "adopted"}}, [])
    with caplog.at_level(logging.INFO, logger=project_context.__name__):
        for project in (rag, rag, structured, structured, lost, lost):
            project_context._observe_mode(project)
    events = [
        record.message
        for record in caplog.records
        if "retrieval_mode_changed" in record.message
    ]
    assert len(events) == 2
    assert (
        "project_id=transition-test from=rag to=structured reason=all_admitted"
        in events[0]
    )
    assert (
        "project_id=transition-test from=structured to=hybrid reason=admission_lost"
        in events[1]
    )


def test_follow_migration_only_adopted_categories_are_active():
    project = project_context.from_values(
        {
            "_migration_exclusive": True,
            "_migration_states": {
                "a": {"state": "adopted"},
                "b": {"state": "pending"},
            },
            "_migration_admitted": frozenset({"a", "b"}),
        }
    )
    assert project.retrieval_mode == "structured"
    assert project.active_structured_categories == frozenset({"a"})
    assert project.resolve_retrieval_mode(category="b") == "hybrid"
