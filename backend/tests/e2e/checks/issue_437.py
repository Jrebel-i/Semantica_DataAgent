"""Run the shared e2e harness with isolated Neo4j index names for #437."""

import json
import os
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from neo4j import GraphDatabase

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "issue_437"
CATEGORY = "e2e437"
DOC = f"document:{CATEGORY}/definition.md"
METRIC = "支付成功率"
RULES = {f"{DOC}#chunk-3", f"{DOC}#chunk-5"}
REGRESSION_TERMS = {
    "tables": "e2e437tableword",
    "fields": "e2e437fieldword",
    "docs": "撤销",
}

if __name__.startswith("_e2e_checks_") and not os.environ.get("SDA_E2E437_FIXTURE"):
    raise RuntimeError("run tests/e2e/checks/issue_437.py as the fixture entry point")


def _names(generation):
    return tuple(f"{generation}_knowledge_v{version}" for version in (1, 2, 3))


def _install_fixture(generation, upgrade_enabled):
    from semantica_dataagent import document_stage, knowledge, knowledge_fulltext

    v1, v2, v3 = _names(generation)
    knowledge_fulltext.INDEX_V1 = v1
    knowledge_fulltext.INDEX_V2 = v2
    knowledge_fulltext.INDEX_V3 = v3
    knowledge_fulltext._ROUTE_LABEL = f"{generation}_Route"
    # Neo4j rejects duplicate schemas, even with distinct index names.
    knowledge_fulltext._LABELS += f"|{generation}_V2"
    execute = knowledge.execute
    upgrade = knowledge_fulltext.upgrade
    vector_text = document_stage._vector_text

    def prepare_index(execute):
        if upgrade_enabled.exists():
            upgrade(execute)
        else:
            execute(_v1_ddl(generation, v1), {})
            execute("CALL db.awaitIndex($index, 120)", {"index": v1})

    def document_vector_text(section, content):
        return vector_text(section, content) if upgrade_enabled.exists() else content

    def execute_owned_schema(store, query, parameters):
        if query.startswith(
            (
                "CREATE INDEX ",
                "CREATE FULLTEXT INDEX ",
                "CREATE CONSTRAINT ",
                "DROP INDEX ",
            )
        ):
            name = query.split()[3 if query.startswith("CREATE FULLTEXT") else 2]
            if name not in {v1, v2, v3, v2 + "_route"}:
                return []
        if query.startswith("CALL db.awaitIndex(") and parameters.get("index") not in {
            v1,
            v2,
            v3,
        }:
            return []
        return execute(store, query, parameters)

    knowledge.execute = execute_owned_schema
    knowledge_fulltext.upgrade = prepare_index
    document_stage._vector_text = document_vector_text


def _driver(runtime):
    config = runtime.config
    return GraphDatabase.driver(
        config.neo4j_uri, auth=(config.neo4j_user, runtime.password)
    )


def _run(driver, query, **params):
    return [
        dict(row) for row in driver.execute_query(query, parameters_=params).records
    ]


def _indexes(driver):
    return {
        row["name"]: row
        for row in _run(
            driver,
            "SHOW INDEXES YIELD name, id, type, state, labelsOrTypes, properties "
            "RETURN * ORDER BY name",
        )
    }


def _snapshot(runtime):
    with _driver(runtime) as driver:
        return _indexes(driver)


def _cleanup_indexes(runtime, before):
    generation = runtime.config.generation
    v1, v2, v3 = _names(generation)
    with _driver(runtime) as driver:
        for name in (v1, v2, v3):
            _run(driver, f"DROP INDEX {name} IF EXISTS")
        _run(driver, f"MATCH (n:{generation}_Route) DELETE n")
        _run(driver, f"DROP CONSTRAINT {v2}_route IF EXISTS")
        after = _indexes(driver)
        changed = {
            name: (entry, after.get(name))
            for name, entry in before.items()
            if after.get(name) != entry
        }
        leaked = {
            name for name in set(after) - set(before) if name.startswith(generation)
        }
        if changed or leaked:
            raise AssertionError(
                f"shared index snapshot changed: before={before}, after={after}, "
                f"changed={changed}, leaked={leaked}"
            )
        assert not _run(driver, f"MATCH (n:{generation}_Route) RETURN n.name"), (
            "migration route fixture leaked"
        )
    return sorted(before)


def _search(ctx, term, scope):
    response = ctx.rest.get(
        "/api/v1/search",
        params={
            "query": term,
            "scope": scope,
            "top_k": 5,
            **({"category": CATEGORY} if scope == "docs" else {}),
        },
    )
    ctx.require(response.is_success, f"{term!r}: HTTP {response.status_code}")
    return response.json()


def _regression_hits(ctx):
    hits = {
        scope: [
            hit["ref"]
            for hit in _search(ctx, term, scope)
            if "fulltext" in hit["sources"]
        ]
        for scope, term in REGRESSION_TERMS.items()
    }
    ctx.require(
        all(hits.values()), f"expected a known fulltext hit for each scope: {hits}"
    )
    return hits


def _section_hits(ctx):
    hits = _search(ctx, METRIC, "docs")
    refs = {hit["ref"] for hit in hits if "fulltext" in hit["sources"]}
    ctx.require(RULES <= refs, f"metric missed the rule or SQL body: {refs}")
    doc = ctx.mcp_call("read_document", {"doc_id": DOC})
    source = (FIXTURE / "definition.md").read_text().splitlines()
    ctx.require(doc["content"].splitlines() == source, f"document changed: {doc}")
    ctx.require(
        doc["ref"] == DOC and (doc["start_line"], doc["end_line"]) == (1, len(source)),
        f"incorrect document reference or lines: {doc}",
    )
    for hit in hits:
        if hit["ref"] in RULES:
            start, end = hit["start_line"], hit["end_line"]
            ctx.require(
                hit["doc_id"] == DOC
                and hit["content"] == "\n".join(source[start - 1 : end]),
                f"incorrect rule citation: {hit}",
            )
    return [
        {
            key: hit[key]
            for key in ("ref", "content", "start_line", "end_line", "sources")
        }
        for hit in hits
    ]


def _start_build(ctx):
    response = ctx.rest.post("/api/v1/builds")
    ctx.require(response.status_code == 202, f"start build: {response.text}")
    return response.json()["id"]


def _wait_build(ctx, build_id):
    deadline = time.monotonic() + ctx.config.build_timeout
    while True:
        response = ctx.rest.get(f"/api/v1/builds/{build_id}")
        response.raise_for_status()
        build = response.json()
        if build["status"] not in {"queued", "running"}:
            ctx.require(build["status"] == "succeeded", f"build failed: {build}")
            return build["counts"]
        ctx.require(time.monotonic() < deadline, f"build {build_id} timed out")
        time.sleep(ctx.config.poll_interval)


def _v1_ddl(generation, v1):
    return (
        f"CREATE FULLTEXT INDEX {v1} IF NOT EXISTS FOR (n:SDATable|SDAField|SDATask|SDAChunk|{generation}_V1) "
        "ON EACH [n.name, n.comment, n.description, n.content] "
        "OPTIONS {indexConfig: {`fulltext.analyzer`: 'cjk'}}"
    )


def _create_v1(driver, generation, v1):
    _run(driver, _v1_ddl(generation, v1))
    _run(driver, "CALL db.awaitIndex($index, 120)", index=v1)


def _top_five(driver, index, generation):
    return _run(
        driver,
        """CALL db.index.fulltext.queryNodes($index, $term) YIELD node, score
           WHERE node.generation = $generation AND node:SDAChunk AND node.category = $category
           RETURN node.ref AS ref, node.content AS content, node.start_line AS start_line,
                  node.end_line AS end_line
           ORDER BY score DESC, ref LIMIT 5""",
        index=index,
        term=METRIC,
        generation=generation,
        category=CATEGORY,
    )


def _upgrade_under_search(ctx, driver, v1, v2, v3):
    stop, ready = Event(), Event()

    def search_repeatedly():
        attempts = 0
        try:
            while not stop.is_set():
                hits = _search(ctx, REGRESSION_TERMS["tables"], "tables")
                ctx.require(
                    any(
                        hit["ref"] == "table:shop.orders"
                        and "fulltext" in hit["sources"]
                        for hit in hits
                    ),
                    f"concurrent search lost the known table: {hits}",
                )
                attempts += 1
                ready.set()
            return attempts
        finally:
            ready.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        reader = pool.submit(search_repeatedly)
        try:
            ctx.require(ready.wait(30), "concurrent search did not start")
            if reader.done():
                reader.result()
            counts = _wait_build(ctx, _start_build(ctx))
            indexes = _indexes(driver)
            ctx.require(
                all(indexes[name]["state"] == "ONLINE" for name in (v1, v2, v3)),
                "cutover did not preserve the compatible indexes",
            )
        finally:
            stop.set()
        attempts = reader.result(timeout=30)
    ctx.require(attempts > 1, f"expected searches during upgrade, got {attempts}")
    return counts, attempts


def check_online_fulltext_upgrade(ctx):
    generation = ctx.generation
    fixture = ctx.config.generation
    ctx.require(fixture.startswith("e2e437_"), "run via the #437 fixture entry point")
    ctx.require(
        os.environ.get("SDA_E2E437_FIXTURE") == fixture, "missing fixture isolation"
    )
    v1, v2, v3 = _names(fixture)
    upgrade_enabled = ctx.source_dir.parent / "upgrade-enabled"
    with _driver(ctx.runtime) as driver:
        initial = _indexes(driver)
        if upgrade_enabled.exists():
            ctx.require(
                v1 not in initial
                and all(initial[name]["state"] == "ONLINE" for name in (v2, v3)),
                "fresh build did not create V2 and V3",
            )
            return {"fresh_document_hits": _section_hits(ctx)}
        ctx.require(
            v2 not in initial
            and v3 not in initial
            and initial[v1]["state"] == "ONLINE",
            "legacy build did not create a V1-only fixture",
        )

        concept = f"concept:{generation}"
        terms = ("e2e437conceptname", "e2e437conceptdescription", "e2e437conceptalias")
        _run(
            driver,
            """CREATE (:SDAEntity:SDAConcept {generation:$generation, ref:$ref,
                       name:$name, description:$description, synonyms:['unusedalias', $alias]})""",
            generation=generation,
            ref=concept,
            name=terms[0],
            description=terms[1],
            alias=terms[2],
        )
        before = _regression_hits(ctx)
        body_only = _top_five(driver, v1, generation)
        ctx.require(
            body_only and not RULES & {hit["ref"] for hit in body_only},
            f"invalid body-only control: {body_only}",
        )

        upgrade_enabled.touch()
        rebuilt, attempts = _upgrade_under_search(ctx, driver, v1, v2, v3)
        ctx.require(
            _regression_hits(ctx) == before,
            "table, field or chunk fulltext hits changed",
        )
        section = _top_five(driver, v3, generation)
        ctx.require(
            RULES <= {hit["ref"] for hit in section},
            f"section index missed existing rule chunks: {section}",
        )
        for term in terms:
            hits = _run(
                driver,
                """CALL db.index.fulltext.queryNodes($index, $term) YIELD node
                   WHERE node:SDAConcept AND node.generation = $generation
                   RETURN node.ref AS ref""",
                index=v3,
                term=term,
                generation=generation,
            )
            ctx.require(
                hits == [{"ref": concept}], f"concept term {term!r} missed: {hits}"
            )
        rebuilt_docs = _section_hits(ctx)

        _create_v1(driver, fixture, v1)
        before_retry = _indexes(driver)
        recovered = _wait_build(ctx, _start_build(ctx))
        repeated = _wait_build(ctx, _start_build(ctx))
        final = _indexes(driver)
        ctx.require(
            all(final[name]["id"] == before_retry[name]["id"] for name in (v1, v2, v3)),
            "repeated upgrades did not retain the existing indexes",
        )
        ctx.require(
            rebuilt["embedding_cache_hits"] > 0
            and rebuilt["embedding_cache_misses"] > 0,
            f"legacy rebuild should mix reused and newly embedded texts: {rebuilt}",
        )
        for counts in (recovered, repeated):
            ctx.require(
                counts["embedding_cache_hits"] > 0
                and counts["embedding_cache_misses"] == 0,
                f"identical build did not reuse all embeddings: {counts}",
            )
    return {
        "concurrent_searches": attempts,
        "legacy_hits": before,
        "body_only_top_five": body_only,
        "section_top_five": section,
        "rebuilt_document_hits": rebuilt_docs,
        "concept_terms": terms,
        "rebuild_cache": [
            [c["embedding_cache_hits"], c["embedding_cache_misses"]]
            for c in (rebuilt, recovered, repeated)
        ],
    }


def _copy_sources(source, target):
    shutil.copytree(source, target)
    for file, term in (("tables.json", "tables"), ("fields.json", "fields")):
        path = target / file
        rows = json.loads(path.read_text())
        row = next(
            row
            for row in rows
            if row["name"] == ("orders" if term == "tables" else "id")
        )
        row["comment"] += " " + REGRESSION_TERMS[term]
        path.write_text(json.dumps(rows, ensure_ascii=False))
    shutil.copytree(FIXTURE, target / "knowledge" / CATEGORY)


def main(argv=None):
    # Keep all application lifecycle and final status reporting in the harness.
    sys.path.insert(0, str(FIXTURE.parents[1]))
    import harness

    args = list(argv or [])
    fresh = "--fresh" in args
    if fresh:
        args.remove("--fresh")
    generation = f"e2e437_{uuid4().hex[:16]}"
    config = harness.parse_args(
        ["--generation", generation, "--checks", __file__, *args]
    )
    if config.generation != generation:
        raise ValueError("the fixture entry point allocates its own generation")
    config.scratch.mkdir(parents=True, exist_ok=True)
    start_service = harness._start_service
    cleanup_neo4j = harness._cleanup_neo4j
    before = None

    with tempfile.TemporaryDirectory(
        prefix="e2e437-fixture-", dir=config.scratch
    ) as directory:
        root = Path(directory)
        source = root / "source"
        upgrade_enabled = root / "upgrade-enabled"
        if fresh:
            upgrade_enabled.touch()
        _copy_sources(config.source_dir, source)
        (root / "sitecustomize.py").write_text(
            "import os, runpy\n"
            "from pathlib import Path\n"
            "try:\n"
            f"    runpy.run_path({str(Path(__file__).resolve())!r})['_install_fixture']"
            f"(os.environ['SDA_E2E437_FIXTURE'], Path({str(upgrade_enabled)!r}))\n"
            "except Exception:\n"
            "    import traceback\n"
            "    traceback.print_exc()\n"
            "    os._exit(1)\n"
        )

        def start(runtime, key):
            nonlocal before
            snapshot = _snapshot(runtime)
            if any(name.startswith(config.generation) for name in snapshot):
                runtime.password = ""
                raise RuntimeError(
                    f"index fixture already present for {config.generation}"
                )
            before = snapshot
            runtime.logger.line(f"shared indexes before fixture: {sorted(before)}")
            pythonpath = os.pathsep.join(
                filter(None, (str(root), os.environ.get("PYTHONPATH")))
            )
            with patch.dict(os.environ, {"PYTHONPATH": pythonpath}):
                start_service(runtime, key)

        def cleanup(runtime):
            result = cleanup_neo4j(runtime)
            if before is not None:
                result["unchanged_indexes"] = _cleanup_indexes(runtime, before)
            return result

        with (
            patch.dict(os.environ, {"SDA_E2E437_FIXTURE": config.generation}),
            patch.object(harness, "_start_service", start),
            patch.object(harness, "_cleanup_neo4j", cleanup),
        ):
            return harness.run(replace(config, source_dir=source))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
