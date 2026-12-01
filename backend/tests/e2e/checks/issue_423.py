"""Verify ontology input and deletion through the build API using a disposable source copy."""

import json
import sqlite3
import time
from contextlib import closing


def _build(ctx, build_type):
    response = ctx.rest.post("/api/v1/builds", json={"build_type": build_type})
    response.raise_for_status()
    build_id = response.json()["id"]
    deadline = time.monotonic() + ctx.config.build_timeout
    while True:
        response = ctx.rest.get(f"/api/v1/builds/{build_id}")
        response.raise_for_status()
        build = response.json()
        if build["status"] not in {"queued", "running"}:
            break
        ctx.require(time.monotonic() < deadline, f"build {build_id} timed out")
        time.sleep(ctx.config.poll_interval)
    ctx.require(
        build["status"] == "succeeded" and build["build_type"] == build_type,
        f"build {build_id} failed or fell back: {build}",
    )
    return build


def _build_accounting(ctx, build_id):
    # BuildView exposes counts, while hash keys and affected refs are persisted internally.
    uri = ctx.runtime.db_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        hashes, affected = db.execute(
            "SELECT entity_hashes, affected_files FROM builds WHERE id = ?", (build_id,)
        ).fetchone()
    return json.loads(hashes), json.loads(affected or "{}")


def check_ontology_build_and_deletion(ctx):
    concepts = ctx.source_dir / "concepts.json"
    metrics = ctx.source_dir / "metric_definitions.json"
    ctx.require(
        not concepts.exists() and not metrics.exists(),
        "use a disposable copy of a legacy source, without ontology files",
    )
    ctx.require(ctx.build["status"] == "succeeded", f"legacy build: {ctx.build}")
    kinds = {"concept", "metric_definition"}
    ctx.require(
        kinds.isdisjoint(ctx.build["counts"]),
        f"legacy project published ontology counts: {ctx.build['counts']}",
    )
    legacy_hashes, _ = _build_accounting(ctx, ctx.build_id)
    ctx.require(
        any(ref.startswith("table:") for ref in legacy_hashes),
        "legacy fixture must contain a table",
    )
    concept_ref = "concept:booking"
    metric_ref = "metric:booking-count"
    try:
        concepts.write_text(json.dumps([{"ref": concept_ref, "name": "航班预订"}]))
        metrics.write_text(
            json.dumps(
                [{"ref": metric_ref, "expression": "COUNT(*)", "dialect": "hive"}]
            )
        )
        full = _build(ctx, "full")
        counts = full["counts"]
        for kind in sorted(kinds):
            ctx.require(counts.get(kind) == 1, f"missing {kind} in counts: {counts}")
        hashes, _ = _build_accounting(ctx, full["id"])
        ctx.require(
            {concept_ref, metric_ref} == hashes.keys() - legacy_hashes.keys(),
            "full build did not persist the expected ontology hash keys",
        )
        ctx.require(
            all(hashes.get(ref) == digest for ref, digest in legacy_hashes.items()),
            "legacy entity hashes changed when ontology files were added",
        )
        concepts.unlink()
        metrics.unlink()
        incremental = _build(ctx, "incremental")
        ctx.require(
            kinds.isdisjoint(incremental["counts"]),
            f"ontology counts remain after deletion: {incremental['counts']}",
        )
        hashes, affected = _build_accounting(ctx, incremental["id"])
        ctx.require(hashes == legacy_hashes, "deletion did not restore legacy hashes")
        for key in ("entities", "vector_ids"):
            ctx.require(
                set(affected.get(key, [])) == {concept_ref, metric_ref},
                f"wrong affected {key} after deletion: {affected}",
            )
        return {"full_build": full["id"], "incremental_build": incremental["id"]}
    finally:
        concepts.unlink(missing_ok=True)
        metrics.unlink(missing_ok=True)
