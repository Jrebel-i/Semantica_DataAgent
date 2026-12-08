#!/usr/bin/env python3
"""Migrate a copied warehouse source and publish one full projection.

Run with the application venv and DATAAGENT_DB_PATH set to an isolated copy.
Stop its build worker and other writers first. Its configured source directory
must be a clean, disposable Git copy. Use --report to keep the audit summary.
"""

import argparse
import json
import os
from pathlib import Path

from semantica_dataagent import knowledge, project_context, revisions
from semantica_dataagent.build_queue import active_build, add_queued_build
from semantica_dataagent.canonical import CanonicalAdapter, load_model_yaml
from semantica_dataagent.db import Build, sessions
from semantica_dataagent.relationship_identity import relationship_ref
from semantica_dataagent.semantic_overrides import (
    _model_override_entries,
    dtb_metric_hash,
)
from semantica_dataagent.source_directory import (
    _atomic_write_bytes,
    git,
    repository,
    safe,
)
from sqlalchemy import text

_TRIGGER = "relationship-identity-rebuild"
_JOIN_QUERY = """
MATCH (a:SDATable {generation:$generation})-[r:RELATES_TO]->
      (b:SDATable {generation:$generation})
RETURN r.ref AS ref, [a.catalog, a.database, a.name] AS source,
       [b.catalog, b.database, b.name] AS target,
       r.from_columns AS from_columns, r.to_columns AS to_columns,
       r.cardinality AS cardinality, r.cardinality_source AS cardinality_source
"""
_METRIC_QUERY = """
MATCH (m:SDAMetricDefinition {generation:$generation})
RETURN m {.ref, .expression, .dialect, .filters, .grain_json, .concept_ref,
          .table_refs, .dependencies_json, .definition_version} AS metric
"""


def snapshot(project):
    params = {"generation": project.generation}
    graph = knowledge.read_graph(project.values)
    joins = knowledge.execute(graph, _JOIN_QUERY, params)
    metrics = {}
    for row in knowledge.execute(graph, _METRIC_QUERY, params):
        metric = row["metric"]
        ref = metric.pop("ref")
        if ref in metrics:
            raise ValueError(f"Duplicate published metric {ref}")
        metric["dependencies"] = json.loads(metric.pop("dependencies_json") or "{}")
        metric["grain"] = json.loads(metric.pop("grain_json") or "null")
        metrics[ref] = metric
    return joins, metrics


def join_identities(joins):
    identities = {}
    for row in joins:
        ref = row["ref"]
        if not ref or not row["from_columns"] or ref in identities:
            raise ValueError(f"Missing, incomplete or duplicate published JOIN {ref!r}")
        identities[ref] = relationship_ref(
            tuple(row["source"]),
            tuple(row["target"]),
            list(zip(row["from_columns"], row["to_columns"], strict=True)),
        )
    return identities


def rebind(metric, identities, label):
    dependencies = metric.get("dependencies") or {}
    if not (refs := dependencies.get("relationship_refs")):
        return False
    known = set(identities.values())
    rebound = []
    for ref in refs:
        if ref not in identities and ref not in known:
            raise ValueError(f"{label}: JOIN {ref!r} has no match in the baseline")
        rebound.append(identities.get(ref, ref))
    rebound = list(dict.fromkeys(rebound))
    if rebound == refs:
        return False
    dependencies["relationship_refs"] = rebound
    return True


def prepare_source(root, identities):
    """Commit all supported authority changes together on the disposable copy."""
    if not (root / ".git").is_dir():
        raise ValueError("The rehearsal source must be a Git copy")
    with repository(root):
        if git(root, "status", "--porcelain", "--untracked-files=all"):
            raise ValueError("The rehearsal source must be clean")
        records = CanonicalAdapter().read(root, {}).records
        revision_entries = dict(revisions.active_entries(root))
        aggregates = {}

        def plan(path, data, metrics):
            changed = [metric for metric in metrics if rebind(metric, identities, path)]
            if changed:
                aggregates[path] = data
            return len(changed)

        updated = 0
        for path, entry in revision_entries.items():
            data = entry.data
            if path.parts[1] == "metrics":
                updated += plan(path, data, [data["metric"], *data["variants"]])

        for path, data in _model_override_entries(root).items():
            if data["section"] == "metrics" and not data.get("deleted"):
                updated += plan(path, data, [data["value"]])

        plain_files = {}
        for record in records:
            if record.kind != "metric_definition" or not record.source_file:
                continue
            path = Path(record.source_file)
            if path.is_relative_to(revisions.HEADS):
                continue
            needs_rewrite = rebind(record.data, identities, path)
            plain_files[path] = plain_files.get(path, False) or needs_rewrite

        json_files = {}
        for path, needs_rewrite in plain_files.items():
            target = safe(root, path)
            if path.parts[:2] == ("model", "metrics"):
                data = load_model_yaml(target.read_bytes())
                updated += plan(path, data, [data["metric"], *data["variants"]])
            elif path.suffix.lower() == ".json":
                data = json.loads(target.read_bytes())
                if count := sum(rebind(metric, identities, path) for metric in data):
                    json_files[path] = data
                    updated += count
            elif needs_rewrite:
                raise ValueError(
                    f"{path}: convert tabular metric dependencies to JSON before rebuilding"
                )

        if not aggregates and not json_files:
            return updated
        message = "Rebind warehouse metric dependencies to paired JOIN identities"
        revisions.append_many_locked(
            root, list(aggregates.items()), owner="approval", commit_message=message
        )
        try:
            for path, data in json_files.items():
                _atomic_write_bytes(
                    safe(root, path),
                    (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode(),
                    temp_prefix=".relationship-rebuild-",
                )
            files = [*json_files]
            if aggregates:
                files.append(revisions.HEADS.parent)
            git(root, "add", "--", *files)
            git(root, "commit", "--quiet", "-m", message, author=_TRIGGER)
        except (OSError, ValueError):
            if json_files:
                git(
                    root,
                    "restore",
                    "--source=HEAD",
                    "--staged",
                    "--worktree",
                    "--",
                    *json_files,
                )
            if aggregates:
                revisions.recover_pending(root)
            raise
        if aggregates:
            revisions.complete_batch(root)
        return updated


def reconcile(before, after):
    before_joins, before_metrics = before
    after_joins, after_metrics = after
    old = join_identities(before_joins)
    new = join_identities(after_joins)
    changed = []
    rebound_metrics = []
    recalculated_versions = []
    dangling = []
    for ref, metric in sorted(after_metrics.items()):
        for join_ref in metric["dependencies"].get("relationship_refs", []):
            if join_ref not in new or new[join_ref] != join_ref:
                dangling.append({"metric": ref, "relationship": join_ref})
    for ref in sorted(before_metrics.keys() | after_metrics.keys()):
        if ref not in before_metrics or ref not in after_metrics:
            changed.append(
                {
                    "metric": ref,
                    "fields": ["added" if ref in after_metrics else "removed"],
                }
            )
            continue
        baseline = before_metrics[ref]
        expected = {**baseline, "dependencies": baseline["dependencies"].copy()}
        actual = after_metrics[ref]
        if rebind(expected, old, ref):
            rebound_metrics.append(ref)
            # Typed overrides derive mv2 from the dependency payload.
            old_version = f"mv2:{dtb_metric_hash(baseline)[:12]}"
            new_version = f"mv2:{dtb_metric_hash(expected)[:12]}"
            if (
                baseline["definition_version"] == old_version
                and actual["definition_version"] == new_version
            ):
                expected["definition_version"] = new_version
                recalculated_versions.append(
                    {"metric": ref, "before": old_version, "after": new_version}
                )
        fields = sorted(
            key
            for key in expected.keys() | actual.keys()
            if expected.get(key) != actual.get(key)
        )
        if fields:
            changed.append({"metric": ref, "fields": fields})

    # Cardinality affects planning, even when the calculation text is identical.
    def join_metadata(rows, ids):
        return {
            ids[row["ref"]]: {
                "cardinality": row["cardinality"],
                "cardinality_source": row["cardinality_source"],
            }
            for row in rows
        }

    old_metadata = join_metadata(before_joins, old)
    new_metadata = join_metadata(after_joins, new)
    metric_join_differences = []
    for ref, metric in sorted(after_metrics.items()):
        for join_ref in metric["dependencies"].get("relationship_refs", []):
            if (
                join_ref in old_metadata
                and join_ref in new_metadata
                and old_metadata[join_ref] != new_metadata[join_ref]
            ):
                metric_join_differences.append(
                    {
                        "metric": ref,
                        "relationship": join_ref,
                        "before": old_metadata[join_ref],
                        "after": new_metadata[join_ref],
                    }
                )
    return {
        "metrics_before": len(before_metrics),
        "metrics_after": len(after_metrics),
        "rebound_metrics": rebound_metrics,
        "recalculated_versions": recalculated_versions,
        "metric_differences": changed,
        "metric_join_differences": metric_join_differences,
        "noncanonical_relationships": sorted(
            ref for ref, expected in new.items() if ref != expected
        ),
        "dangling": dangling,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument(
        "--yes",
        action="store_true",
        help="confirm independent test storage and stopped workers",
    )
    args = parser.parse_args()
    db_path = os.environ.get("DATAAGENT_DB_PATH")
    if not args.yes or not db_path or not Path(db_path).is_file():
        parser.error("--yes and an existing isolated DATAAGENT_DB_PATH are required")
    project = project_context.current_project(args.project)
    if project.project_type != "warehouse" or not project.generation:
        parser.error("a warehouse project with a published baseline is required")
    with args.report.open("x", encoding="utf-8") as report_file:
        report = {"before_generation": project.generation}
        try:
            with sessions().begin() as db:
                db.execute(text("BEGIN IMMEDIATE"))
                if active_build(db, project.project_id):
                    raise ValueError("An active project build already exists")
                if (
                    db.query(Build)
                    .filter_by(
                        project_id=project.project_id,
                        triggered_by=_TRIGGER,
                        status="succeeded",
                    )
                    .first()
                ):
                    raise ValueError(
                        "This project already published a relationship rebuild"
                    )
            before = snapshot(project)
            identities = join_identities(before[0])
            for ref, metric in before[1].items():
                rebind(
                    {**metric, "dependencies": metric["dependencies"].copy()},
                    identities,
                    ref,
                )
            report["source_metrics_rebound"] = prepare_source(
                project.source_directory, identities
            )
            with sessions().begin() as db:
                db.execute(text("BEGIN IMMEDIATE"))
                if active_build(db, project.project_id):
                    raise ValueError("An active project build already exists")
                build_id = add_queued_build(
                    db, "full", _TRIGGER, project_id=project.project_id
                )
                db.get(Build, build_id).status = "running"
                report["build_id"] = build_id
            knowledge.run_build(build_id)
            with sessions()() as db:
                build = db.get(Build, build_id)
                report["build_status"] = build.status
                if build.status != "succeeded":
                    raise ValueError(
                        f"Full build {build_id} failed. Inspect its build log."
                    )
                report["after_generation"] = build.generation
            after_project = project_context.current_project(args.project)
            if after_project.generation != report["after_generation"]:
                raise ValueError("The full build is no longer the active generation")
            report.update(reconcile(before, snapshot(after_project)))
            if any(
                report[key]
                for key in (
                    "metric_differences",
                    "dangling",
                    "noncanonical_relationships",
                )
            ):
                raise ValueError("The before/after reconciliation found differences")
        finally:
            json.dump(report, report_file, ensure_ascii=False, indent=2, sort_keys=True)
            report_file.write("\n")
            knowledge.close_readers()


if __name__ == "__main__":
    main()
