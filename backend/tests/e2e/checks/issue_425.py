"""Verify REST build ontology hashes using a disposable copy of the Ossie fixture."""

import hashlib

import yaml
from checks.issue_423 import _build, _build_accounting

OVERRIDDEN_CONCEPT = "concept:sales__orders"


def _ontology_refs(hashes):
    return {ref for ref in hashes if ref.startswith(("concept:", "metric:"))}


def check_ossie_ontology_incremental_build(ctx):
    model_path = ctx.source_dir / "ossie" / "sales.yaml"
    override_path = ctx.source_dir / "overrides" / "semantic_overrides.yaml"
    ctx.require(
        model_path.is_file() and not override_path.exists(),
        "use a disposable copy of the issue_425 Ossie fixture without overrides",
    )
    original_model = model_path.read_bytes()
    model = yaml.safe_load(original_model)
    concept_suffix = hashlib.sha256("sales\0订单".encode()).hexdigest()[:8]
    metric_suffix = hashlib.sha256("sales\0订单\0total".encode()).hexdigest()[:8]
    removed_refs = {
        f"concept:sales_____{concept_suffix}",
        f"metric:sales______total_{metric_suffix}",
    }
    expected_refs = removed_refs | {
        OVERRIDDEN_CONCEPT,
        "concept:ops__orders",
        "metric:sales__orders__count",
        "metric:ops__orders__count",
    }
    initial, _ = _build_accounting(ctx, ctx.build_id)
    ctx.require(
        _ontology_refs(initial) == expected_refs,
        f"wrong ontology refs from fixture: {sorted(_ontology_refs(initial))}",
    )
    for kind in ("concept", "metric_definition"):
        ctx.require(
            ctx.build["counts"].get(kind) == 3,
            f"wrong {kind} count: {ctx.build['counts']}",
        )

    created_directory = not override_path.parent.exists()
    override_path.parent.mkdir(exist_ok=True)
    try:
        override_path.write_text(
            yaml.safe_dump(
                {"version": 1, "concepts": {"sales__orders": {"synonyms": ["交易"]}}},
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
        edited = _build(ctx, "incremental")
        edited_hashes, affected = _build_accounting(ctx, edited["id"])
        ctx.require(
            initial.keys() == edited_hashes.keys(), "a synonym edit changed refs"
        )
        changed = {
            ref for ref, digest in initial.items() if edited_hashes[ref] != digest
        }
        ctx.require(
            changed == {OVERRIDDEN_CONCEPT}
            and set(affected.get("entities", [])) == changed,
            f"wrong changes after editing synonyms: {changed}, {affected}",
        )

        model["datasets"] = [ds for ds in model["datasets"] if ds["name"] != "订单"]
        model_path.write_text(
            yaml.safe_dump(model, allow_unicode=True), encoding="utf-8"
        )
        deleted = _build(ctx, "incremental")
        deleted_hashes, affected = _build_accounting(ctx, deleted["id"])
        remaining = expected_refs - removed_refs
        ctx.require(
            _ontology_refs(deleted_hashes) == remaining
            and all(deleted_hashes[ref] == edited_hashes[ref] for ref in remaining),
            f"dataset deletion changed surviving ontology refs or hashes: {deleted_hashes}",
        )
        ctx.require(
            _ontology_refs(affected.get("entities", [])) == removed_refs,
            f"wrong affected ontology refs after dataset deletion: {affected}",
        )
        return {
            "initial_build": ctx.build_id,
            "edit_build": edited["id"],
            "delete_build": deleted["id"],
            "removed": sorted(removed_refs),
        }
    finally:
        model_path.write_bytes(original_model)
        override_path.unlink(missing_ok=True)
        if created_directory:
            override_path.parent.rmdir()
