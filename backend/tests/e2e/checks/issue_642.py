"""Verify published manifest changes, rename pointers, and soft deletion."""

import json
import shutil
import sqlite3
import time
from contextlib import closing
from hashlib import sha256

from checks.issue_426 import _current_generation
from checks.issue_429 import _observe_publish, _set_retention
from neo4j import GraphDatabase

from semantica_dataagent.markdown import section_body, section_instances, source_lines

CATEGORY = "issue-642"
OLD_NAME = "orders.md"
NEW_NAME = "orders-renamed.md"
OLD_REF = f"document:{CATEGORY}/{OLD_NAME}"
NEW_REF = f"document:{CATEGORY}/{NEW_NAME}"
CONCEPT = "concept:manifest-orders"


def _build_changes(ctx, build_id):
    uri = ctx.runtime.db_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        changes, manifest = db.execute(
            "SELECT document_changes, source_manifest FROM builds WHERE id = ?",
            (build_id,),
        ).fetchone()
    return json.loads(changes or "{}"), json.loads(manifest or "{}")


def _jobs(ctx, build_id):
    uri = ctx.runtime.db_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        rows = db.execute(
            """SELECT change_type, old_doc_path, status, event_key
               FROM document_extraction_jobs WHERE build_id = ?""",
            (build_id,),
        ).fetchall()
    return [
        {
            "change_type": row[0],
            "old_doc_path": row[1],
            "status": row[2],
            "event_key": row[3],
        }
        for row in rows
    ]


def _build_logs(ctx, build_id):
    uri = ctx.runtime.db_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        row = db.execute("SELECT logs FROM builds WHERE id = ?", (build_id,)).fetchone()
    return json.loads(row[0] or "[]") if row else []


def _wait_for(ctx, probe, label):
    deadline = time.monotonic() + min(ctx.config.build_timeout, 60)
    while True:
        result = probe()
        if result is not None:
            return result
        ctx.require(time.monotonic() < deadline, f"timed out waiting for {label}")
        time.sleep(0.2)


def _assert_change(ctx, build_id, kind, *, source_file, old_source_file=None):
    changes, _ = _build_changes(ctx, build_id)
    events = changes.get(kind, [])
    match = [event for event in events if event.get("source_file") == source_file]
    ctx.require(
        match, f"build {build_id} has no {kind} event for {source_file}: {changes}"
    )
    if old_source_file is not None:
        ctx.require(
            match[0].get("old_source_file") == old_source_file,
            f"rename source mismatch: {match[0]}",
        )
    return changes


def _concept_evidence(ctx, generation, ref, doc_ref):
    with GraphDatabase.driver(
        ctx.config.neo4j_uri, auth=(ctx.config.neo4j_user, ctx.runtime.password)
    ) as driver:
        rows, _, _ = driver.execute_query(
            """MATCH (e:SDAEvidence {generation:$generation, owner_ref:$owner_ref, doc_ref:$doc_ref})
               RETURN e.attribute AS attribute ORDER BY e.attribute""",
            generation=generation,
            owner_ref=ref,
            doc_ref=doc_ref,
        )
        edge_rows, _, _ = driver.execute_query(
            """MATCH (c:SDAConcept {generation:$generation, ref:$owner_ref})
                     -[:REFERENCED_BY]->(d:SDADocument {generation:$generation})
               RETURN d.ref AS doc_ref""",
            generation=generation,
            owner_ref=ref,
        )
    return [row["attribute"] for row in rows], {row["doc_ref"] for row in edge_rows}


def _write_concept(path, doc_ref, content):
    (first,) = section_instances(doc_ref, content)
    declaration = {
        "attribute": "description",
        "doc_ref": doc_ref,
        "section_ref": first.ref,
        "section_path": list(first.section_path),
        "line_start": first.line_start,
        "line_end": first.line_end,
        "anchor_sha256": sha256(
            section_body(
                source_lines(content), first.line_start, first.line_end
            ).encode()
        ).hexdigest(),
    }
    path.write_text(
        json.dumps(
            [
                {
                    "ref": CONCEPT,
                    "name": "清单订单",
                    "references": [doc_ref],
                    "evidence": [declaration],
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def check_manifest_changes_and_document_lifecycle(ctx):
    directory = ctx.source_dir / "knowledge" / CATEGORY
    concepts = ctx.source_dir / "concepts.json"
    ctx.require(
        not directory.exists() and not concepts.exists(), "use a disposable source"
    )
    _set_retention(ctx, 10)

    baseline, _ = _build_changes(ctx, ctx.build_id)
    ctx.require(
        baseline.get("baseline") is True, f"initial build is not a baseline: {baseline}"
    )
    ctx.require(baseline.get("deleted") == [], "baseline produced deletions")
    ctx.require(
        baseline.get("deletion_skip_reason") == "baseline",
        f"baseline reason mismatch: {baseline}",
    )

    directory.mkdir()
    content = "# 订单\n以付款为准\n"
    old_path = directory / OLD_NAME
    old_path.write_text(content, encoding="utf-8")
    _write_concept(concepts, OLD_REF, content)
    try:
        added = _observe_publish(ctx, ctx.generation)
        _assert_change(
            ctx,
            added["id"],
            "added",
            source_file=f"knowledge/{CATEGORY}/{OLD_NAME}",
        )
        jobs = {row["change_type"]: row for row in _jobs(ctx, added["id"])}
        ctx.require(
            jobs.get("A", {}).get("status") == "pending", f"A job mismatch: {jobs}"
        )

        edited = "# 订单\n以发货为准\n"
        old_path.write_text(edited, encoding="utf-8")
        _write_concept(concepts, OLD_REF, edited)
        modified = _observe_publish(ctx, _current_generation(ctx))
        _assert_change(
            ctx,
            modified["id"],
            "modified",
            source_file=f"knowledge/{CATEGORY}/{OLD_NAME}",
        )
        jobs = {row["change_type"]: row for row in _jobs(ctx, modified["id"])}
        ctx.require(
            jobs.get("M", {}).get("status") == "pending", f"M job mismatch: {jobs}"
        )

        new_path = directory / NEW_NAME
        old_path.rename(new_path)
        renamed = _observe_publish(ctx, _current_generation(ctx))
        rename_changes = _assert_change(
            ctx,
            renamed["id"],
            "renamed",
            source_file=f"knowledge/{CATEGORY}/{NEW_NAME}",
            old_source_file=f"knowledge/{CATEGORY}/{OLD_NAME}",
        )
        ctx.require(
            rename_changes["renamed"][0]["doc_ref"] == NEW_REF
            and rename_changes["renamed"][0]["old_doc_ref"] == OLD_REF,
            f"rename refs mismatch: {rename_changes['renamed']}",
        )
        jobs = {row["change_type"]: row for row in _jobs(ctx, renamed["id"])}
        ctx.require(
            jobs.get("R", {}).get("status") == "skipped", f"R job mismatch: {jobs}"
        )
        generation = _current_generation(ctx)
        attributes, edges = _concept_evidence(ctx, generation, CONCEPT, NEW_REF)
        ctx.require(
            "description" in attributes, f"evidence did not follow rename: {attributes}"
        )
        ctx.require(edges == {NEW_REF}, f"references did not follow rename: {edges}")
        old_attributes, old_edges = _concept_evidence(ctx, generation, CONCEPT, OLD_REF)
        ctx.require(
            old_attributes == [] and old_edges == {NEW_REF}, "old ref survived rename"
        )

        with closing(sqlite3.connect(ctx.runtime.db_path)) as db, db:
            db.execute(
                """INSERT INTO correction_proposals
                   (id, project_id, owner_id, source, target_kind, target,
                    patch, original, diff, reason, status, approval_tier,
                    auto_applied, gate_report, created_at)
                   VALUES ('issue-642-inflight', 'default', 'owner', 'discovery',
                           'override', ?, '', '', '', '', 'pending', 'manual', 0, ?,
                           CURRENT_TIMESTAMP)""",
                (
                    CONCEPT,
                    json.dumps(
                        {"evidence": {"trigger_evidence": {"document_ref": NEW_REF}}}
                    ),
                ),
            )
        new_path.unlink()
        deleted = _observe_publish(ctx, _current_generation(ctx))
        delete_changes = _assert_change(
            ctx,
            deleted["id"],
            "deleted",
            source_file=f"knowledge/{CATEGORY}/{NEW_NAME}",
        )
        ctx.require(
            delete_changes["deleted"][0]["doc_ref"] == NEW_REF,
            f"deleted ref mismatch: {delete_changes['deleted']}",
        )
        jobs = {row["change_type"]: row for row in _jobs(ctx, deleted["id"])}
        ctx.require(
            jobs.get("D", {}).get("status") == "skipped", f"D job mismatch: {jobs}"
        )

        def deletion_effects():
            with closing(sqlite3.connect(ctx.runtime.db_path)) as db:
                inflight = db.execute(
                    "SELECT status FROM correction_proposals WHERE id='issue-642-inflight'"
                ).fetchone()
                deprecations = db.execute(
                    """SELECT target, approval_tier, structured_patch
                       FROM correction_proposals
                       WHERE id != 'issue-642-inflight' AND status='pending'"""
                ).fetchall()
                health = db.execute(
                    "SELECT status, stale_reason FROM entity_health_status WHERE entity_ref=?",
                    (CONCEPT,),
                ).fetchone()
            if inflight == ("cancelled",) and deprecations and health:
                return inflight, deprecations, health
            return None

        inflight, deprecations, health = _wait_for(
            ctx, deletion_effects, "deletion effects"
        )
        ctx.require(
            inflight == ("cancelled",),
            f"in-flight proposal not cancelled: {inflight}; "
            f"changes: {delete_changes}; build logs: {_build_logs(ctx, deleted['id'])}",
        )
        ctx.require(len(deprecations) == 1, f"deprecation proposals: {deprecations}")
        target, tier, patch = deprecations[0]
        ctx.require(
            target == CONCEPT and tier == "manual", f"deprecation shape: {deprecations}"
        )
        ctx.require(
            json.loads(patch)["concepts"]["manifest-orders"]["deprecated"] is True,
            f"deprecation patch: {patch}",
        )
        ctx.require(
            health == ("stale", "source_doc_deleted"),
            f"entity health after deletion: {health}",
        )

        response = ctx.rest.get(f"/api/v1/concepts/{CONCEPT}")
        response.raise_for_status()
        detail = response.json()
        matching = [
            entry for entry in detail["evidence"] if entry["doc_ref"] == NEW_REF
        ]
        ctx.require(matching, f"deleted evidence declaration vanished: {detail}")
        ctx.require(
            all(entry["status"] == "missing" for entry in matching),
            f"deleted evidence is not missing: {matching}",
        )
        return {
            "baseline_build": ctx.build_id,
            "added": added["id"],
            "modified": modified["id"],
            "renamed": renamed["id"],
            "deleted": deleted["id"],
        }
    finally:
        concepts.unlink(missing_ok=True)
        if directory.exists():
            shutil.rmtree(directory)
