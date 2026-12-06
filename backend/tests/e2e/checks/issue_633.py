"""Exercise section publication and reading on disposable Markdown sources."""

from dataclasses import asdict

from checks.issue_423 import _build
from checks.issue_426 import _current_generation
from checks.issue_429 import _observe_publish, _set_retention
from neo4j import GraphDatabase

from semantica_dataagent.markdown import (
    doc_ref,
    section_body,
    section_instances,
    source_lines,
)

CATEGORY = "issue-633"
TABLE = "| 字段 | 描述 |\n| --- | --- |\n" + "\n".join(
    f"| 字段{i} | {'说明' * 40} |" for i in range(35)
)
SOURCE = f"序言\n# 指标 / A\n父\n## 明细\n{TABLE}\n# 指标 / A\n尾\n"


def _stored_sections(driver, generation, ref):
    rows, _, _ = driver.execute_query(
        """MATCH (d:SDADocument {generation:$generation, ref:$ref})
        -[:HAS_SECTION]->(s:SDASection)
        RETURN properties(s) AS section ORDER BY s.line_start""",
        generation=generation,
        ref=ref,
    )
    return [row["section"] for row in rows]


def _read(ctx, ref, **params):
    return ctx.rest.get("/api/v1/document", params={"doc_id": ref, **params})


def _assert_document(ctx, driver, generation, name, content):
    ref = doc_ref(CATEGORY, name)
    expected = [
        {
            **asdict(section),
            "ref": section.ref,
            "section_path": list(section.section_path),
        }
        for section in section_instances(ref, content)
    ]
    stored = _stored_sections(driver, generation, ref)
    ctx.require(
        all(row["generation"] == generation for row in stored),
        "cross-generation section edge",
    )
    payload = [{key: row[key] for key in expected[0]} for row in stored]
    response = _read(ctx, ref)
    response.raise_for_status()
    ctx.require(
        response.json()["sections"] == payload == expected,
        f"section listing mismatch for {name}",
    )
    for row in expected:
        response = _read(ctx, ref, section_ref=row["ref"])
        response.raise_for_status()
        result = response.json()
        first, last = row["line_start"], row["line_end"]
        ctx.require(
            (
                result["content"],
                result["start_line"],
                result["end_line"],
                result["sections"],
            )
            == (section_body(source_lines(content), first, last), first, last, [row]),
            f"section read mismatch for {name} lines {first}-{last}",
        )
    return stored


def check_section_snapshots(ctx):
    path = ctx.source_dir / "knowledge" / CATEGORY
    path.mkdir()
    docs = {"duplicate.md": SOURCE, "empty.md": "", "preamble.md": "无标题\n第二行\n"}
    for name, content in docs.items():
        (path / name).write_text(content, encoding="utf-8")
    ref = doc_ref(CATEGORY, "duplicate.md")
    try:
        _set_retention(ctx, 3)
        full = _build(ctx, "full")
        first = _current_generation(ctx)
        with GraphDatabase.driver(
            ctx.config.neo4j_uri, auth=(ctx.config.neo4j_user, ctx.runtime.password)
        ) as driver:
            before = {
                name: _assert_document(ctx, driver, first, name, content)
                for name, content in docs.items()
            }
            ctx.require(
                [row["section_ordinal"] for row in before["duplicate.md"]]
                == [1, 1, 1, 2],
                "duplicate heading ordinals are wrong",
            )
            chunks, _, _ = driver.execute_query(
                """MATCH (d:SDADocument {generation:$generation, ref:$ref})
                -[:HAS_CHUNK]->(chunk:SDAChunk {generation:$generation})
                RETURN chunk.section_ref AS section_ref, chunk.start_line AS first,
                    chunk.end_line AS last""",
                generation=first,
                ref=ref,
            )
            by_ref = {row["ref"]: row for row in before["duplicate.md"]}
            child_ref = before["duplicate.md"][2]["ref"]
            ctx.require(
                sum(row["section_ref"] == child_ref for row in chunks) > 1
                and all(
                    row["section_ref"] in by_ref
                    and by_ref[row["section_ref"]]["line_start"]
                    <= row["first"]
                    <= row["last"]
                    <= by_ref[row["section_ref"]]["line_end"]
                    for row in chunks
                ),
                "table chunks did not map to their owning source section",
            )
            changed = SOURCE.replace("字段10", "改名10")
            (path / "duplicate.md").write_text(changed, encoding="utf-8")
            incremental = _observe_publish(ctx, first)
            second = _current_generation(ctx)
            after = _assert_document(ctx, driver, second, "duplicate.md", changed)
            ctx.require(
                [row["build_id"] for row in after]
                == [full["id"], full["id"], incremental["id"], full["id"]],
                "only the changed child section should receive the incremental build ID",
            )
            ctx.require(
                [
                    old["anchor_sha256"] == new["anchor_sha256"]
                    for old, new in zip(before["duplicate.md"], after, strict=True)
                ]
                == [True, True, False, True],
                "the child-only edit changed another section anchor",
            )
            ctx.require(
                _stored_sections(driver, first, ref) == before["duplicate.md"],
                "incremental publication changed the previous generation",
            )
            for name in ("empty.md", "preamble.md"):
                rows = _assert_document(ctx, driver, second, name, docs[name])
                ctx.require(rows[0]["build_id"] == full["id"], f"{name} was rewritten")

            (path / "duplicate.md").unlink()
            _observe_publish(ctx, second)
            third = _current_generation(ctx)
            deleted, _, _ = driver.execute_query(
                """MATCH (s:SDASection {generation:$generation, doc_ref:$ref})
                RETURN s.ref AS ref""",
                generation=third,
                ref=ref,
            )
            ctx.require(not deleted, "deleted document kept section nodes")
            ctx.require(
                _read(ctx, ref).status_code == 404, "deleted document is still readable"
            )
            (path / "duplicate.md").write_text(SOURCE, encoding="utf-8")
            rebuilt = _observe_publish(ctx, third)
            fourth = _current_generation(ctx)
            rows = _assert_document(ctx, driver, fourth, "duplicate.md", SOURCE)
            ctx.require(
                [(row["ref"], row["build_id"]) for row in rows]
                == [(row["ref"], rebuilt["id"]) for row in before["duplicate.md"]],
                "recreated instances should keep their keys with new build provenance",
            )
            ctx.require(
                _read(
                    ctx, doc_ref(CATEGORY, "preamble.md"), section_ref=rows[0]["ref"]
                ).status_code
                == 404,
                "section selector matched an instance of a different document",
            )
        return {"full": first, "edited": second, "deleted": third, "recreated": fourth}
    finally:
        for name in docs:
            (path / name).unlink(missing_ok=True)
        path.rmdir()
