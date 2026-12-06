"""Online migration of the Neo4j fulltext index shared by all projects."""

from time import monotonic, sleep

from .project_context import index_name

INDEX_V1 = index_name("knowledge")
INDEX_V2 = index_name("knowledge_v2")
INDEX_V3 = index_name("knowledge_v3")
_ROUTE_LABEL = "SDAKnowledgeIndex"
_LABELS = "SDATable|SDAField|SDATask|SDAChunk|SDAConcept"
_TIMEOUT = 120
_READ_SIGNATURE = "AS knowledgeIndex"


def read_index_clause() -> str:
    """Resolve the durable route in the same statement as fulltext search."""
    return f"""WITH CASE
      WHEN EXISTS {{ MATCH (route:{_ROUTE_LABEL} {{name:$knowledge_v3}}) }}
      THEN $knowledge_v3
      WHEN EXISTS {{ MATCH (route:{_ROUTE_LABEL} {{name:$knowledge_v2}}) }}
      THEN $knowledge_v2 ELSE $knowledge_v1 END {_READ_SIGNATURE}"""


def _drain_readers(execute):
    # A statement already running at cutover may have selected an older index. Under
    # Neo4j's read-committed isolation, later statements see the new route.
    pending = execute(
        "SHOW TRANSACTIONS YIELD transactionId, currentQuery "
        "WHERE currentQuery CONTAINS $signature RETURN transactionId",
        {"signature": _READ_SIGNATURE},
    )
    deadline = monotonic() + _TIMEOUT
    while pending:
        if monotonic() >= deadline:
            raise TimeoutError("Timed out waiting for old knowledge index readers")
        sleep(0.1)
        pending = execute(
            "SHOW TRANSACTIONS YIELD transactionId "
            "WHERE transactionId IN $pending RETURN transactionId",
            {"pending": [row["transactionId"] for row in pending]},
        )


def upgrade(execute):
    # V2 remains available to applications deployed before the V3 cutover.
    execute(
        f"CREATE FULLTEXT INDEX {INDEX_V2} IF NOT EXISTS FOR (n:{_LABELS}) "
        "ON EACH [n.name, n.comment, n.description, n.content, n.synonyms, n.section] "
        "OPTIONS {indexConfig: {`fulltext.analyzer`: 'cjk'}}",
        {},
    )
    execute("CALL db.awaitIndex($index, 120)", {"index": INDEX_V2})
    execute(
        f"CREATE CONSTRAINT {INDEX_V2}_route IF NOT EXISTS "
        f"FOR (route:{_ROUTE_LABEL}) REQUIRE route.name IS UNIQUE",
        {},
    )
    execute(f"MERGE (route:{_ROUTE_LABEL} {{name:$index}})", {"index": INDEX_V2})
    execute(
        f"CREATE FULLTEXT INDEX {INDEX_V3} IF NOT EXISTS "
        f"FOR (n:{_LABELS}|SDAMetricDefinition) "
        "ON EACH [n.name, n.comment, n.description, n.content, n.synonyms, n.section, n.expression] "
        "OPTIONS {indexConfig: {`fulltext.analyzer`: 'cjk'}}",
        {},
    )
    execute("CALL db.awaitIndex($index, 120)", {"index": INDEX_V3})
    pending = execute(
        f"MERGE (route:{_ROUTE_LABEL} {{name:$index}}) "
        "ON CREATE SET route.drain_pending = true "
        "RETURN route.drain_pending AS drain_pending",
        {"index": INDEX_V3},
    )
    if pending and pending[0]["drain_pending"]:
        _drain_readers(execute)
        execute(
            f"MATCH (route:{_ROUTE_LABEL} {{name:$knowledge_v3}}) "
            "REMOVE route.drain_pending",
            {"knowledge_v3": INDEX_V3},
        )
