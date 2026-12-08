"""D12 visibility through the pointer, graph, vector and evidence read paths."""

import json
import os
from uuid import uuid4

import pytest
from semantica_dataagent import knowledge, knowledge_fulltext, project_context
from semantica_dataagent import migration_category_state as lifecycle
from semantica_dataagent.db import Build, KnowledgeGeneration, Setting, sessions
from semantica_dataagent.semantic_overrides import OVERRIDE_METRICS_SOURCE_KEY
from test_category_state_and_purpose import _adopt, _set_frozen, serving  # noqa: F401
from test_eval_credentials import _mcp_call
from test_migration_scan_pages import _freeze, scan_api  # noqa: F401

READ_GRAPH = knowledge._read_graph
TERM = "visibilityprobe"
CATEGORIES = {"sales": "adopted", "finance": "degraded", "support": "pending"}


def _write_states(generation, states):
    with sessions().begin() as db:
        current = lifecycle.category_states(db, "default")
        for category, state in states.items():
            lifecycle.update_category(
                db,
                "default",
                current,
                category,
                state=state,
                generation=generation,
                reason="fixture",
                actor="test",
            )


def test_read_policy_hides_only_admitted_adopted_categories(serving):  # noqa: F811
    _adopt(serving)
    _write_states(
        "scan_generation",
        {"finance": "degraded", "support": "pending", "other": "adopted"},
    )
    project = project_context.current_project()
    for category in (None, "sales", "finance", "support"):
        decision = lifecycle.read_policy(project, category, persist=False)
        assert decision.hidden_categories == {"sales"}


def test_unreadable_pointer_is_unavailable_in_rest_and_mcp(scan_api):  # noqa: F811
    client, headers, *_ = scan_api
    switch = client.post("/api/v1/generations/scan_generation/switch", headers=headers)
    assert switch.status_code == 200, switch.text
    with sessions().begin() as db:
        db.get(KnowledgeGeneration, "scan_generation").deleting = True
    for path in ("/api/v1/tables", "/api/v1/tables/db/missing"):
        response = client.get(path, headers=headers)
        assert response.status_code == 503, response.text
        assert response.json()["code"] == "no_readable_generation"
    tool = _mcp_call(
        client,
        headers["Authorization"].split()[1],
        "describe_tables",
        {"names": ["db.missing"]},
        extra_headers={"Host": "127.0.0.1:8000"},
    )
    assert tool.status_code == 200, tool.text
    payload = (
        tool.json()
        if "application/json" in tool.headers["content-type"]
        else json.loads(
            next(
                line[6:] for line in tool.text.splitlines() if line.startswith("data: ")
            )
        )
    )
    assert payload["result"]["isError"], payload
    assert payload["result"]["structuredContent"]["code"] == "no_readable_generation"


def _register_generation(client, headers, generation):
    with sessions().begin() as db:
        build = Build(
            project_id="default",
            status="succeeded",
            counts="{}",
            started_at="2026-01-01T00:00:00Z",
            generation=generation,
        )
        db.add(build)
        db.flush()
        db.add(KnowledgeGeneration(name=generation, build_id=build.id, d1_marked=True))
    snapshot, run_id = _freeze(generation)
    path = f"/api/v1/migrations/{snapshot}"
    scan = client.post(f"{path}/scan", headers=headers, json={"run_id": run_id})
    assert scan.status_code == 200, scan.text
    ruling = client.post(
        f"{path}/adjudications",
        headers=headers,
        json={"kind": "empty_category", "category": "sales", "reason": "复核空分类"},
    )
    assert ruling.status_code == 201, ruling.text


def _document(name, category=None, generated=None, **extra):
    return {
        "ref": f"document:{name}.md",
        "path": f"{name}.md",
        **({"category": category} if category is not None else {}),
        **({"generated": generated} if generated is not None else {}),
        **extra,
    }


def _graph_records(graph, generation, table, docs):
    graph.execute_query(
        """CREATE (t:SDAEntity:SDATable {generation:$generation, ref:$ref,
                                        name:$table, database:'db', comment:''})
        CREATE (c:SDAEntity:SDAConcept {generation:$generation, ref:'concept:visible',
                                        name:$table})
        WITH t, c
        UNWIND $docs AS row
        CREATE (d:SDAEntity:SDADocument) SET d = row.doc, d.generation = $generation
        CREATE (p:SDAEntity:SDAChunk) SET p = row.chunk, p.generation = $generation
        CREATE (s:SDAEntity:SDASection {generation:$generation, ref:row.chunk.section_ref})
        CREATE (t)-[:HAS_DOCUMENT]->(d)-[:HAS_CHUNK]->(p)
        CREATE (d)-[:HAS_SECTION]->(s)
        CREATE (c)-[:HAS_EVIDENCE]->(:SDAEntity:SDAEvidence {generation:$generation,
            project_id:'default', category:d.category, status:'fresh', doc_ref:d.ref,
            section_ref:s.ref})""",
        generation=generation,
        ref=f"table:db.{table}",
        table=table,
        docs=docs,
    )


def _chunk(doc, content, *, knowledge_refs=()):
    section_ref = f"section:{doc['ref']}"
    return {
        **doc,
        "doc_id": doc["ref"],
        "ref": f"{doc['ref']}#chunk-1",
        "section_ref": section_ref,
        "content": content,
        "knowledge": [{"ref": ref} for ref in knowledge_refs],
    }


def _search(query, top_k=20, **kwargs):
    before = knowledge.round_trip_counts()
    result = knowledge._search_with_meta(query, "all", top_k, **kwargs)
    after = knowledge.round_trip_counts()
    trips = {kind: after[kind] - before[kind] for kind in before}
    assert trips["neo4j"] + trips["milvus"] <= 5, trips
    print(f"{query} / {top_k}: {trips}", flush=True)
    return result


@pytest.mark.extended_timeout(180)
def test_real_storage_visibility_and_switch(scan_api, monkeypatch):  # noqa: F811
    password = os.environ.get("I763_NEO4J_PASSWORD")
    if not password:
        pytest.skip("I763_NEO4J_PASSWORD is required for test Neo4j and Milvus")
    from neo4j import GraphDatabase
    from pymilvus import MilvusClient

    client, headers, *_ = scan_api
    prefix = f"i763_{uuid4().hex[:12]}"
    generations = (prefix + "_a", prefix + "_b")
    values = {
        "neo4j_uri": "bolt://172.16.242.124:31611",
        "neo4j_user": "neo4j",
        "neo4j_password": password,
        "milvus_uri": "http://172.16.242.124:31612",
        "embedding_url": "http://172.16.242.124:31613",
        "embedding_model": "model/bge-small-zh-v1.5",
    }
    monkeypatch.setenv("DATAAGENT_NEO4J_AUTH", f"neo4j/{password}")
    with sessions().begin() as db:
        for key, value in values.items():
            if key != "neo4j_password":
                db.merge(Setting(key=key, value=value))
    monkeypatch.setattr(knowledge, "_read_graph", READ_GRAPH)
    for index in ("INDEX_V1", "INDEX_V2", "INDEX_V3"):
        monkeypatch.setattr(knowledge_fulltext, index, prefix)

    _set_frozen(True)
    for generation in generations:
        _register_generation(client, headers, generation)
    _write_states(generations[0], CATEGORIES)
    keys = [
        "knowledge:sales/source@" + "a" * 32,
        "knowledge:sales/projection@" + "b" * 32,
    ]
    visible = [
        _document("z_sales_projection", "sales", True, knowledge_refs=[keys[1]]),
        _document("z_finance_source", "finance", False),
        _document("z_finance_projection", "finance", True),
        _document("z_support_source", "support"),  # legacy missing generated
        _document("z_uncategorized"),  # legacy missing generated and category
    ]
    hidden_docs = [
        _document(
            f"a_hidden_{i}", "sales", False, knowledge_refs=[keys[0]] if i == 0 else []
        )
        for i in range(55)
    ]
    excluded = _document(
        "a_excluded", "sales", True, source_key=OVERRIDE_METRICS_SOURCE_KEY
    )
    docs = hidden_docs + [excluded] + visible
    chunks = [
        _chunk(
            doc,
            TERM if doc in hidden_docs else f"{TERM} " + "details " * 30,
            knowledge_refs=keys if doc is visible[0] else (),
        )
        for doc in docs
    ]
    # Neo4j properties cannot hold nested maps. Its chunk metadata uses JSON.
    graph_rows = [
        {
            "doc": {"category": "", **doc},
            "chunk": {**chunk, "knowledge": json.dumps(chunk["knowledge"])},
        }
        for doc, chunk in zip(docs, chunks, strict=True)
    ]
    names = [
        knowledge.collection_name(
            project_context.with_generation(
                {**values, "_project_id": "default"}, generation
            )
        )
        for generation in generations
    ]
    graph = GraphDatabase.driver(values["neo4j_uri"], auth=("neo4j", password))
    vectors = MilvusClient(uri=values["milvus_uri"])
    try:
        graph.execute_query(
            f"CREATE FULLTEXT INDEX {prefix} FOR (n:SDATable|SDAChunk|SDAConcept) "
            "ON EACH [n.name, n.content] OPTIONS {indexConfig: {`fulltext.analyzer`: 'cjk'}}"
        )
        graph.execute_query("CALL db.awaitIndex($name, 60)", name=prefix)
        for generation, table in zip(generations, (TERM, "revisiontwo"), strict=True):
            _graph_records(graph, generation, table, graph_rows)
        close_vector, other_vector = knowledge.embed(
            values, [TERM, "a different topic"]
        )
        for collection, generation in zip(names, generations, strict=True):
            writer = knowledge.milvus(values)
            try:
                writer.create_collection(
                    collection, len(close_vector), metric_type="COSINE"
                )
            finally:
                knowledge.release_milvus(writer)
            vectors.insert(
                collection,
                [
                    {
                        "id": chunk["ref"],
                        "vector": close_vector if doc in hidden_docs else other_vector,
                        "metadata": {
                            **chunk,
                            "scope": "docs",
                            "generation": generation,
                        },
                    }
                    for doc, chunk in zip(docs, chunks, strict=True)
                ],
            )
            vectors.flush(collection)

        expected_docs = {doc["ref"] for doc in visible}
        expected_chunks = {f"{ref}#chunk-1" for ref in expected_docs}
        for generation, table in (
            (generations[0], TERM),
            (generations[1], "revisiontwo"),
            (generations[0], TERM),
        ):
            switch = client.post(
                f"/api/v1/generations/{generation}/switch", headers=headers
            )
            assert switch.status_code == 200, switch.text
            summary = client.get("/api/v1/tables?view=summary", headers=headers)
            assert summary.status_code == 200, summary.text
            assert [(row["name"], row["document_count"]) for row in summary.json()] == [
                (table, len(expected_docs) + 1)
            ]
            detail = client.get(f"/api/v1/tables/db/{table}", headers=headers)
            assert detail.status_code == 200, detail.text
            assert {
                row["ref"] for row in detail.json()["documents"]
            } == expected_docs | {excluded["ref"]}
            missing = client.get("/api/v1/tables/db/missing", headers=headers)
            assert missing.status_code == 404, missing.text
            result = _search(table, subject="user:test")
            assert result.generation == generation
            assert f"table:db.{table}" in {hit["ref"] for hit in result.hits}

        hits = result.hits
        for channel in ("fulltext", "vector", "graph"):
            assert {
                hit["ref"]
                for hit in hits
                if hit["type"] == "document" and channel in hit["sources"]
            } == expected_chunks
        projection = next(
            hit for hit in hits if hit["ref"] == visible[0]["ref"] + "#chunk-1"
        )
        assert [p["doc_ref"] for p in projection["evidence"]] == [keys[1]]
        signed = projection["evidence"][0]
        assert project_context.valid_evidence_token(
            project_context.current_project(),
            "user:test",
            keys[1],
            signed["section_ref"],
            signed["evidence_token"],
        )
        concept = next(hit for hit in hits if hit["ref"] == "concept:visible")
        assert {p["doc_ref"] for p in concept["evidence"]} == expected_docs
        assert all(p["evidence_token"] for p in concept["evidence"])
        limited = _search(TERM, top_k=2, capture_pre_rerank_limit=20)
        assert (
            sum("fulltext" in hit["sources"] for hit in limited.pre_rerank_candidates)
            == 6
        )
        for channel in ("vector", "graph"):
            assert {
                hit["ref"]
                for hit in limited.pre_rerank_candidates
                if hit["type"] == "document" and channel in hit["sources"]
            } == expected_chunks, channel
        # The first runtime request after losing an admission still fits the
        # budget and keeps the other adopted category hidden.
        _write_states(generations[0], {"finance": "adopted"})
        degraded = _search(TERM, subject="user:test")
        assert {
            hit["ref"] for hit in degraded.hits if hit["type"] == "document"
        } == expected_chunks
        with sessions()() as db:
            assert (
                lifecycle.category_states(db, "default")["finance"]["state"]
                == "degraded"
            )
    finally:
        knowledge.close_readers()
        try:
            for generation in generations:
                graph.execute_query(
                    "MATCH (n:SDAEntity {generation:$g}) DETACH DELETE n", g=generation
                )
            graph.execute_query(f"DROP INDEX {prefix} IF EXISTS")
            for collection in names:
                if vectors.has_collection(collection):
                    vectors.drop_collection(collection)
            remaining, _, _ = graph.execute_query(
                "MATCH (n:SDAEntity) WHERE n.generation IN $g RETURN count(n) AS remaining",
                g=list(generations),
            )
            assert remaining[0]["remaining"] == 0
            left = [name for name in names if vectors.has_collection(name)]
            assert left == []
            print(f"{prefix}: neo4j=0, milvus={left}", flush=True)
        finally:
            graph.close()
            vectors.close()
