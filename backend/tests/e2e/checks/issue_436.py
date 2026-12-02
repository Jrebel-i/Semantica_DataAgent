"""Verify Concept document relationships across published knowledge generations."""

import yaml
from checks.issue_423 import _build_accounting
from checks.issue_426 import EVENTS, OPS, OVERRIDE, SALES, _current_generation, _edges
from checks.issue_429 import (
    FIXTURES,
    _assert_retired,
    _observe_publish,
    _set_retention,
)
from neo4j import GraphDatabase

SALES_DOC = "document:ossie/sales.md"
OPS_DOC = "document:ossie/ops.md"
MISSING = "document:ossie/missing.md"
DERIVED = {(OPS, OPS_DOC), (SALES, SALES_DOC), (EVENTS, SALES_DOC)}


def _assert_references(ctx, driver, generation, expected):
    rows = _edges(driver, generation, "REFERENCED_BY")
    actual = {(row["source"], row["target"]) for row in rows}
    ctx.require(
        len(rows) == len(expected)
        and actual == expected
        and all(
            row["target_generation"] == generation and "SDADocument" in row["labels"]
            for row in rows
        ),
        f"wrong REFERENCED_BY edges in {generation}: {rows}; expected {sorted(expected)}",
    )


def _publish_references(ctx, path, previous, refs):
    path.write_text(
        yaml.safe_dump({"concepts": {"sales__orders": {"references": refs}}}),
        encoding="utf-8",
    )
    build = _observe_publish(ctx, previous)
    return build, _current_generation(ctx)


def check_referenced_by_generation_lifecycle(ctx):
    path = ctx.source_dir / OVERRIDE
    ctx.require(
        ctx.source_dir.resolve() != (FIXTURES / "issue_425").resolve()
        and not path.parent.exists()
        and (ctx.source_dir / "ossie" / "sales.yaml").is_file(),
        "use a disposable copy of the issue_425 fixture without overrides",
    )
    initial = ctx.generation
    with GraphDatabase.driver(
        ctx.config.neo4j_uri,
        auth=(ctx.config.neo4j_user, ctx.runtime.password),
        connection_timeout=10,
    ) as driver:
        _assert_references(ctx, driver, initial, DERIVED)
        _set_retention(ctx, 2)
        path.parent.mkdir()
        try:
            build, overlaid = _publish_references(
                ctx, path, initial, [OPS_DOC, OPS_DOC, MISSING]
            )
            _assert_references(
                ctx,
                driver,
                overlaid,
                DERIVED - {(SALES, SALES_DOC)} | {(SALES, OPS_DOC)},
            )
            _assert_references(ctx, driver, initial, DERIVED)
            ctx.require(
                build["counts"].get("concept_dangling_references") == 1
                and build["counts"].get("concept_duplicate_references") == 1
                and any(
                    log["stage"] == "concept"
                    and log["message"]
                    == f"concept {SALES} references 指向不存在的文档 {MISSING}"
                    for log in build["logs"]
                ),
                f"expected dangling and duplicate reference diagnostics in {overlaid}: {build}",
            )
            _set_retention(ctx, 1)
            cleared_build, cleared = _publish_references(ctx, path, overlaid, [])
            _assert_references(ctx, driver, cleared, DERIVED - {(SALES, SALES_DOC)})
            before, _ = _build_accounting(ctx, build["id"])
            after, affected = _build_accounting(ctx, cleared_build["id"])
            changed = {
                ref
                for ref in before.keys() | after.keys()
                if before.get(ref) != after.get(ref)
            }
            ctx.require(
                changed == {SALES} and SALES in affected.get("entities", []),
                f"reference-only edit did not invalidate {SALES}: {changed}, {affected}",
            )
            for retired in (initial, overlaid):
                _assert_retired(ctx, driver, retired)
                rows, _, _ = driver.execute_query(
                    """MATCH (c)-[:REFERENCED_BY]->(d)
                    WHERE c.generation = $generation OR d.generation = $generation
                    RETURN c.ref AS concept, d.ref AS document LIMIT 1""",
                    generation=retired,
                )
                ctx.require(
                    not rows, f"retired generation {retired} still has edges: {rows}"
                )
        finally:
            path.unlink(missing_ok=True)
            path.parent.rmdir()
    return {"initial": initial, "overlaid": overlaid, "cleared": cleared}
