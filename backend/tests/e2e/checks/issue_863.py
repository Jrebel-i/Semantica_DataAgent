"""Build the issue_442 declarations through concept_stage and read provenance."""

from neo4j import GraphDatabase

SOURCE = "concept:carrier"
TARGETS = {"document:e2e442/dispatch.md", "document:e2e442/operations.md"}
UNLINKED = "concept:shared_a"


def check_concept_source_documents(ctx):
    with GraphDatabase.driver(
        ctx.config.neo4j_uri,
        auth=(ctx.config.neo4j_user, ctx.runtime.password),
    ) as driver:
        rows, _, _ = driver.execute_query(
            "MATCH (c:SDAConcept {generation:$generation}) "
            "-[:HAS_EVIDENCE]->(e:SDAEvidence {generation:$generation}) "
            "WHERE c.ref IN $concepts "
            "RETURN c.ref AS concept, e.doc_ref AS document",
            generation=ctx.generation,
            concepts=[SOURCE, UNLINKED],
        )
    evidence = {(row["concept"], row["document"]) for row in rows}
    assert evidence == {(SOURCE, target) for target in TARGETS}, evidence

    response = ctx.rest.get(
        "/api/v1/ontology-graph", params={"include_documents": True}
    )
    assert response.is_success, response.text
    graph = response.json()
    assert graph["generation"] == ctx.generation
    assert UNLINKED in {node["ref"] for node in graph["nodes"]}
    documents = {node["ref"] for node in graph["nodes"] if node["kind"] == "document"}
    assert documents == TARGETS
    edges = {
        (edge["source"], edge["target"])
        for edge in graph["edges"]
        if edge["kind"] == "derived_from"
    }
    assert edges == {(SOURCE, document) for document in TARGETS}, edges
    return {
        "generation": ctx.generation,
        "documents": sorted(documents),
        "edges": sorted(edges),
    }
