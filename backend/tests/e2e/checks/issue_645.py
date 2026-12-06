"""Exercise production admission and version restoration against real stores."""

import json
import time
from unittest.mock import patch

from checks.issue_423 import _build
from neo4j import GraphDatabase

from semantica_dataagent.coverage import DOCUMENT_UNITS, record_batch
from semantica_dataagent.markdown import section_instances

GOOD = "issue-645-verified"
BAD = "issue-645-missing"
TERM = "蓝鲸结算口径"
RETRIEVAL = "/api/v1/projects/default/retrieval"


def _seed_coverage(ctx):
    with GraphDatabase.driver(
        ctx.config.neo4j_uri, auth=(ctx.config.neo4j_user, ctx.runtime.password)
    ) as driver:
        rows, _, _ = driver.execute_query(
            DOCUMENT_UNITS
            + "RETURN d.ref AS document_ref, d.category AS category, unit AS chunk_ref",
            parameters_={
                "generation": ctx.generation,
                "category": None,
                "categories": [GOOD, BAD],
                "doc_path": None,
            },
        )
    units = [row.data() for row in rows]
    assert {unit["category"] for unit in units} == {GOOD, BAD}, units
    assert all(unit["chunk_ref"] for unit in units), units
    with patch.dict("os.environ", {"DATAAGENT_DB_PATH": str(ctx.runtime.db_path)}):
        record_batch(
            "default",
            ctx.generation,
            time.time_ns(),
            [
                (
                    unit,
                    [
                        {
                            "statement_key": unit["chunk_ref"],
                            "disposition": "kept_in_doc",
                            "evidence": {"statement": TERM},
                        }
                    ],
                )
                for unit in units
            ],
        )
    return units


def _search_args(category, *, mode="structured"):
    arguments = {"query": TERM, "scope": "docs", "category": category}
    if mode is not None:
        arguments["mode"] = mode
    return arguments


def _put(ctx, values):
    response = ctx.rest.put(RETRIEVAL, json=values)
    response.raise_for_status()
    return response.json()


def check_retrieval_gate_and_restore(ctx):
    assert ctx.source_dir.is_relative_to(ctx.config.scratch)
    source = f"# 对账规则\n{TERM}按自然日计算。\n"
    for category in (GOOD, BAD):
        folder = ctx.source_dir / "knowledge" / category
        folder.mkdir()
        (folder / "payment.md").write_text(source)
    bad_ref = f"document:{BAD}/payment.md"
    (section,) = section_instances(bad_ref, source)
    (ctx.source_dir / "concepts.json").write_text(
        json.dumps(
            [
                {
                    "ref": "concept:issue-645-payment",
                    "name": "支付口径",
                    "description": TERM,
                    "evidence": [
                        {
                            "attribute": "description",
                            "doc_ref": bad_ref,
                            "section_ref": "section:" + "0" * 64,
                            "section_path": list(section.section_path),
                            "line_start": section.line_start,
                            "line_end": section.line_end,
                            "anchor_sha256": section.anchor_sha256,
                        }
                    ],
                }
            ],
            ensure_ascii=False,
        )
    )
    _build(ctx, "full")
    generations = ctx.rest.get("/api/v1/generations")
    generations.raise_for_status()
    ctx.generation = next(
        row["name"] for row in generations.json()["generations"] if row["current"]
    )
    units = _seed_coverage(ctx)

    first = _put(
        ctx,
        {
            "knowledge_retrieval_mode": "structured",
            "structured_categories": json.dumps([GOOD]),
        },
    )
    assert first["verified"] and first["effective_mode"] == "structured", first
    mixed = _put(ctx, {"structured_categories": json.dumps([GOOD, BAD])})
    decisions = mixed["assessment"]["categories"]
    assert decisions[GOOD]["admitted"] and decisions[GOOD]["coverage_ratio"] == 1, mixed
    assert decisions[BAD]["reasons"] == ["missing_evidence"], mixed
    assert not mixed["verified"]

    plain = ctx.mcp_call("search_knowledge", _search_args(BAD, mode=None))
    assert any(hit.get("doc_id") == bad_ref for hit in plain), plain
    # Production ignores the experimental mode parameter. A structured request
    # for the unadmitted category therefore still follows the hybrid fallback.
    explicit = ctx.mcp_call("search_knowledge", _search_args(BAD))
    assert any(hit.get("doc_id") == bad_ref for hit in explicit), explicit

    # Admission is per category: the admitted category stays structured (its
    # documents require evidence), while the blocked category falls back to
    # hybrid and remains searchable as documents.
    mixed_hits = ctx.mcp_call(
        "search_knowledge", {"query": TERM, "scope": "all", "top_k": 50}
    )
    assert any(hit.get("doc_id") == bad_ref for hit in mixed_hits), mixed_hits
    assert all(
        hit.get("doc_id") != f"document:{GOOD}/payment.md" for hit in mixed_hits
    ), mixed_hits

    issued = ctx.rest.post(
        "/api/v1/eval-tokens",
        json={"project_id": "default", "generation": ctx.generation},
    )
    issued.raise_for_status()
    token = issued.json()["token"]
    try:
        evaluation = ctx.open_mcp(token)
        sampled = evaluation.call_tool("search_knowledge", _search_args(BAD))
        assert (
            sampled.isError
            and sampled.structuredContent["code"] == "retrieval_mode_forbidden"
        ), sampled
        # The same arguments on the production identity fall back to hybrid.
        production = ctx.mcp_call("search_knowledge", _search_args(BAD))
        assert any(hit.get("doc_id") == bad_ref for hit in production), production
    finally:
        ctx.rest.post(
            "/api/v1/eval-tokens/revoke", json={"token": token}
        ).raise_for_status()

    history = ctx.rest.get(f"{RETRIEVAL}/history")
    history.raise_for_status()
    current, previous = history.json()
    assert not current["verified"] and previous["verified"]
    assert previous["assessment"] == first["assessment"]
    restored = _put(ctx, previous["settings"])
    assert restored["verified"] and restored["settings"] == previous["settings"]
    history = ctx.rest.get(f"{RETRIEVAL}/history")
    history.raise_for_status()
    assert history.json()[0]["fingerprint"] != previous["fingerprint"]

    with patch.dict("os.environ", {"DATAAGENT_DB_PATH": str(ctx.runtime.db_path)}):
        record_batch(
            "default",
            ctx.generation,
            time.time_ns(),
            [(unit, None) for unit in units if unit["category"] == GOOD],
        )
    degraded = ctx.rest.get(RETRIEVAL)
    degraded.raise_for_status()
    assert degraded.json()["effective_mode"] == "hybrid"
    assert (
        "unscanned_or_incomplete"
        in degraded.json()["assessment"]["categories"][GOOD]["reasons"]
    )
    return {"admitted": GOOD, "blocked": BAD, "eval_isolated": True, "versions": 3}
