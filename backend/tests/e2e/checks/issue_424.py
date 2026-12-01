"""Verify that YAML ontology overrides participate in REST build diffs."""

import json
import sqlite3
import time
from contextlib import closing

import yaml

CONCEPT_SLUG = "flights__booking"
CONCEPT_REF = f"concept:{CONCEPT_SLUG}"
METRIC_KEY = "booking-count"
METRIC_REF = f"metric:{METRIC_KEY}"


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
    return build_id


def _accounting(ctx, build_id):
    # REST exposes build status. The harness's SQLite DB holds raw refs and hashes.
    uri = ctx.runtime.db_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        hashes, affected = db.execute(
            "SELECT entity_hashes, affected_files FROM builds WHERE id = ?", (build_id,)
        ).fetchone()
    return json.loads(hashes), json.loads(affected or "{}")


def check_yaml_ontology_incremental_build(ctx):
    path = ctx.source_dir / "overrides" / "semantic_overrides.yaml"
    ctx.require(not path.exists(), "use a disposable demo source without overrides")
    initial_hashes, _ = _accounting(ctx, ctx.build_id)
    ctx.require(
        any(ref.startswith("table:") for ref in initial_hashes),
        "the demo baseline must contain a table",
    )
    doc = {
        "version": 1,
        "concepts": {CONCEPT_SLUG: {"name": "航班预订", "synonyms": ["订位"]}},
        "metrics": {
            METRIC_KEY: {
                "name": "预订数",
                "expression": "COUNT(*)",
                "dialect": "hive",
                "concept_ref": CONCEPT_SLUG,
            }
        },
    }

    def write_overrides():
        path.write_text(
            yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )

    created_directory = not path.parent.exists()
    path.parent.mkdir(exist_ok=True)
    try:
        write_overrides()
        full_id = _build(ctx, "full")
        added, _ = _accounting(ctx, full_id)
        ctx.require(
            {CONCEPT_REF, METRIC_REF} <= added.keys(),
            f"full build did not hash the YAML concept and metric: {sorted(added)}",
        )
        ctx.require(
            all(added.get(ref) == digest for ref, digest in initial_hashes.items()),
            "adding ontology overrides changed existing entity hashes",
        )

        doc["concepts"][CONCEPT_SLUG]["synonyms"] = ["机票订位"]
        write_overrides()
        edited_id = _build(ctx, "incremental")
        edited, affected = _accounting(ctx, edited_id)
        ctx.require(
            added.keys() == edited.keys(), "editing synonyms changed entity refs"
        )
        changed = {ref for ref, digest in added.items() if edited[ref] != digest}
        ctx.require(changed == {CONCEPT_REF}, f"wrong changed hash refs: {changed}")
        ctx.require(
            set(affected.get("entities", [])) == {CONCEPT_REF},
            f"incremental build did not isolate the edited concept: {affected}",
        )

        del doc["concepts"][CONCEPT_SLUG]
        write_overrides()
        deleted_id = _build(ctx, "incremental")
        deleted, affected = _accounting(ctx, deleted_id)
        expected_removed = {CONCEPT_REF, METRIC_REF}
        ctx.require(
            deleted
            == {
                ref: digest
                for ref, digest in edited.items()
                if ref not in expected_removed
            },
            "deleting the concept should also remove its metric definition and preserve Markdown",
        )
        ctx.require(
            set(affected.get("entities", [])) == expected_removed,
            f"incremental build did not detect the deleted ontology refs: {affected}",
        )
        return {
            "full_build": full_id,
            "edit_build": edited_id,
            "delete_build": deleted_id,
        }
    finally:
        path.unlink(missing_ok=True)
        if created_directory:
            path.parent.rmdir()
