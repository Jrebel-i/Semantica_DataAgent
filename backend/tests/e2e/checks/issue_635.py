"""Exercise document reconciliation against the harness's real stores."""

import json
import sqlite3
from contextlib import closing
from hashlib import sha256

from checks.issue_423 import _build
from checks.issue_426 import _current_generation
from neo4j import GraphDatabase

from semantica_dataagent.semantic_overrides import scrub_document_model_text

CATEGORY = "issue-635"
DOC = f"document:{CATEGORY}/orders.md"
FREE = f"document:{CATEGORY}/free.md"
ENDPOINT = "/api/v1/discovery/context"


def check_reconciliation_context(ctx):
    directory = ctx.source_dir / "knowledge" / CATEGORY
    source = ctx.source_dir / "concepts.json"
    ctx.require(
        not source.exists() and not directory.exists(), "use a disposable source"
    )
    directory.mkdir()
    orders = directory / "orders.md"
    orders.write_text("# 对账\n凤凰订单独立短语\n", encoding="utf-8")
    (directory / "free.md").write_text("# 对账\n星云退款独立短语\n", encoding="utf-8")
    bound = {f"concept:order-{i}" for i in range(3)}
    source.write_text(
        json.dumps(
            [
                *[
                    {"ref": ref, "name": ref, "references": [DOC]}
                    for ref in sorted(bound)
                ],
                {"ref": "concept:phoenix", "name": "凤凰订单独立短语"},
                {"ref": "concept:nebula", "name": "星云退款独立短语"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    def preview(ref=DOC):
        response = ctx.rest.get(ENDPOINT, params={"doc_ref": ref})
        response.raise_for_status()
        return response.json()

    def backfill():
        response = ctx.rest.post(ENDPOINT + "/backfill")
        response.raise_for_status()
        return response.json()

    def candidates(context):
        return [
            row["ref"]
            for part in context["semantic_candidates"]
            for row in part["candidates"]
        ]

    _build(ctx, "full")
    generation = _current_generation(ctx)
    with GraphDatabase.driver(
        ctx.config.neo4j_uri, auth=(ctx.config.neo4j_user, ctx.runtime.password)
    ) as driver:
        # Reproduce a generation whose old resolved edge predates evidence declarations.
        driver.execute_query(
            """MATCH (e:SDAEvidence {generation:$generation, owner_ref:'concept:order-0', doc_ref:$doc})
            DETACH DELETE e
            CREATE (:SDAEntity:SDAEvidence {generation:$generation, project_id:'default',
                    ref:'evidence:issue-635-orphan', doc_ref:$doc, owner_ref:'concept:missing'})""",
            generation=generation,
            doc=DOC,
        )
        records, _, _ = driver.execute_query(
            """MATCH (d:SDADocument {generation:$generation, ref:$doc})
                  -[:HAS_CHUNK]->(c:SDAChunk {generation:$generation})
            WHERE c.content CONTAINS '凤凰订单独立短语'
            RETURN c.content AS content, c.section AS section, c.section_ref AS section_ref""",
            generation=generation,
            doc=DOC,
        )
    (chunk,) = records
    trigger = {
        "document_ref": DOC,
        "section": scrub_document_model_text(chunk["section"]),
        "chunk_sha256": sha256(
            scrub_document_model_text(chunk["content"]).encode()
        ).hexdigest(),
    }
    before = preview()
    assert not before["backfill"]["complete"]
    assert before["legacy_concepts"]
    assert before["legacy_bindings_match"] is False
    assert before["orphan_declarations"] == 1

    with closing(sqlite3.connect(ctx.runtime.db_path)) as db, db:
        db.executemany(
            """INSERT INTO correction_proposals
               (id, project_id, owner_id, source, target_kind, target,
                patch, original, diff, reason, status, approval_tier,
                auto_applied, gate_report, created_at)
               VALUES (?, 'default', 'test', 'discovery',
                       'override', ?, '', '', '', '', ?,
                       'manual', 0, ?, CURRENT_TIMESTAMP)""",
            [
                (
                    proposal_id,
                    target,
                    state,
                    json.dumps({"evidence": {"trigger_evidence": hint}}),
                )
                for proposal_id, target, state, hint in [
                    ("issue-635-pending", "concept:queued", "pending", trigger),
                    ("issue-635-approved", "concept:order-1", "approved", trigger),
                    (
                        "issue-635-stale",
                        "concept:order-2",
                        "approved",
                        {**trigger, "chunk_sha256": "0" * 64},
                    ),
                ]
            ],
        )

    assert backfill() == {"complete": True, "needs_reconciliation": 1}
    first = preview()
    assert first["legacy_bindings_match"] is True
    assert first["orphan_declarations"] == 1
    detail = ctx.rest.get("/api/v1/concepts/concept:order-1")
    detail.raise_for_status()
    assert [
        (row["section_ref"], row["status"])
        for row in detail.json()["evidence"]
        if row["section_ref"]
    ] == [(chunk["section_ref"], "fresh")]
    assert {row["ref"] for row in first["strong_bindings"]} == bound
    assert candidates(first)[0] == "concept:phoenix"
    assert "concept:nebula" in candidates(first)
    assert first["pending_proposals"] == [
        {"id": "issue-635-pending", "target_slug": "queued", "action": "create"}
    ]
    assert all(
        set(item) == {"ref", "name", "summary"}
        for item in first["strong_bindings"]
        + [item for part in first["semantic_candidates"] for item in part["candidates"]]
    )
    free = preview(FREE)
    assert free["strong_bindings"] == free["pending_proposals"] == []
    assert candidates(free)[0] == "concept:nebula"
    assert backfill() == first["backfill"]
    assert preview() == first

    orders.write_text("# 对账\n星云退款独立短语\n", encoding="utf-8")
    _build(ctx, "incremental")
    assert _current_generation(ctx) != generation
    assert not preview()["backfill"]["complete"]
    assert backfill() == {"complete": True, "needs_reconciliation": 2}
    edited = preview()
    assert candidates(edited)[0] == "concept:nebula"
    assert {row["ref"] for row in edited["strong_bindings"]} == bound
    assert edited["pending_proposals"] == first["pending_proposals"]
    ctx.logger.line(
        "verified full/incremental publication, legacy parity, three bindings, content-sensitive recall and pending isolation"
    )
