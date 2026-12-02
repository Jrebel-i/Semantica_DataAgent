"""Check concept and existing correction paths through approval and writeback."""

from time import monotonic, sleep

from semantica_dataagent.semantic_overrides import (
    load_overrides_file,
    override_file_path,
)


def _latest_build(ctx):
    response = ctx.rest.get("/api/v1/builds", params={"limit": 1})
    ctx.require(response.status_code == 200, response.text)
    builds = response.json()
    ctx.require(bool(builds), "No build found for the test project")
    return builds[0]


def _wait_for_correction_build(ctx, previous_id):
    deadline = monotonic() + ctx.config.build_timeout
    while monotonic() < deadline:
        build = _latest_build(ctx)
        if build["id"] > previous_id:
            ctx.require(build["status"] not in {"failed", "cancelled"}, str(build))
            if build["status"] == "succeeded":
                ctx.require(build["build_type"] == "incremental", str(build))
                return build["id"]
        sleep(ctx.config.poll_interval)
    raise AssertionError(f"Timed out waiting for correction build after {previous_id}")


def _create_override(ctx, payload):
    ctx.require(
        ctx.source_dir.is_relative_to(ctx.config.scratch),
        "Pass a disposable --source-dir under --scratch for correction writeback",
    )
    ref = payload["target"]
    created = ctx.rest.post("/api/v1/corrections", json=payload)
    ctx.require(created.status_code == 201, f"Create {ref}: {created.text}")
    proposal = created.json()
    ctx.require(proposal["target_kind"] == "override", str(proposal))
    ctx.require(proposal["status"] == "pending", str(proposal))
    return proposal["id"]


def _approve_override(ctx, payload):
    proposal_id = _create_override(ctx, payload)
    approved = ctx.rest.post(f"/api/v1/corrections/{proposal_id}/approve")
    ctx.require(
        approved.status_code == 200, f"Approve {payload['target']}: {approved.text}"
    )
    result = approved.json()
    ctx.require(result["status"] == "approved" and result["commit_sha"], str(result))


def _check_formatting_only_patch(ctx, payload, proposal_id):
    path = override_file_path(ctx.source_dir)
    original = path.read_bytes()
    formatted = b"# Keep this comment on the existing override.\n" + original
    path.write_bytes(formatted)
    try:
        rejected = ctx.rest.post("/api/v1/corrections", json=payload)
        ctx.require(rejected.status_code == 422, rejected.text)
        ctx.require(
            "does not change semantic_overrides.yaml" in rejected.json()["detail"],
            rejected.text,
        )
        rejected = ctx.rest.post(f"/api/v1/corrections/{proposal_id}/approve")
        ctx.require(rejected.status_code == 409, rejected.text)
        ctx.require(
            "does not change semantic_overrides.yaml" in rejected.json()["detail"],
            rejected.text,
        )
        ctx.require(path.read_bytes() == formatted, "No-op proposal rewrote the YAML")
    finally:
        path.write_bytes(original)


def check_concept_correction_round_trip(ctx):
    build_id = ctx.build_id
    refs = []
    for mode, kind in (("inferred", {}), ("explicit", {"target_kind": "override"})):
        slug = f"{ctx.config.generation.lower()}_{mode}"
        ref = f"concept:{slug}"
        entry = {"name": f"已完成退款 {mode}", "synonyms": ["退款完成"]}
        base = {"target": ref, "reason": "补充退款口径术语", **kind}
        payload = {
            **base,
            "structured_patch": {"version": 1, "concepts": {slug: entry}},
        }

        stale_id = _create_override(ctx, payload) if mode == "inferred" else None
        _approve_override(ctx, payload)

        doc, _ = load_overrides_file(ctx.source_dir)
        ctx.require(doc["concepts"].get(slug) == entry, f"Missing YAML entry for {ref}")
        build_id = _wait_for_correction_build(ctx, build_id)
        readback = ctx.rest.get(f"/api/v1/concepts/{ref}")
        ctx.require(readback.status_code == 200, f"Read {ref}: {readback.text}")
        concept = readback.json()
        ctx.require(
            concept["ref"] == ref and concept["name"] == entry["name"], str(concept)
        )

        for patch, detail in (
            ({"patch": ""}, "patch must not be blank"),
            ({"patch": entry["name"]}, "Concept corrections require structured_patch"),
            (payload, "does not change semantic_overrides.yaml"),
        ):
            rejected = ctx.rest.post("/api/v1/corrections", json={**base, **patch})
            ctx.require(rejected.status_code == 422, f"Reject {ref}: {rejected.text}")
            ctx.require(detail in rejected.json()["detail"], rejected.text)
        if stale_id is not None:
            _check_formatting_only_patch(ctx, payload, stale_id)
        refs.append(ref)

    return {"concept_refs": refs, "last_build_id": build_id}


def check_table_and_field_corrections_round_trip(ctx):
    build_id = _latest_build(ctx)["id"]
    for ref, section, key, comment in (
        ("table:shop.orders", "tables", "shop.orders", "交易订单主表"),
        ("field:shop.orders.id", "fields", "shop.orders.id", "交易订单编号"),
    ):
        _approve_override(
            ctx, {"target": ref, "patch": comment, "reason": "补充订单说明"}
        )
        doc, _ = load_overrides_file(ctx.source_dir)
        ctx.require(
            doc[section].get(key, {}).get("comment") == comment,
            f"Missing written comment for {ref}",
        )
        build_id = _wait_for_correction_build(ctx, build_id)

    return {"last_build_id": build_id}


def check_metric_and_relationship_corrections_round_trip(ctx):
    build_id = _latest_build(ctx)["id"]
    for kind, section, key, entry in (
        (
            "metric",
            "metrics",
            "order-count",
            {
                "name": "订单数",
                "expression": "COUNT(*)",
                "dialect": "doris",
                "tables": ["shop.orders"],
            },
        ),
        (
            "relationship",
            "relationships",
            "order_items_to_orders",
            {
                "name": "order_items_to_orders",
                "from_database": "shop",
                "from_table": "order_items",
                "from_columns": ["id"],
                "to_database": "shop",
                "to_table": "orders",
                "to_columns": ["id"],
            },
        ),
    ):
        ref = f"{kind}:{key}"
        _approve_override(
            ctx,
            {
                "target": ref,
                "target_kind": "override",
                "reason": "补充订单语义定义",
                "structured_patch": {"version": 1, section: {key: entry}},
            },
        )
        doc, _ = load_overrides_file(ctx.source_dir)
        ctx.require(doc[section].get(key) == entry, f"Missing YAML entry for {ref}")
        build_id = _wait_for_correction_build(ctx, build_id)

    return {"last_build_id": build_id}
