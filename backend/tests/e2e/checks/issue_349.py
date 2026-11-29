"""Verify incremental publication through the build, generation and read APIs."""

import time


def check_incremental_publication(ctx):
    before = ctx.rest.get("/api/v1/tables/shop/orders")
    before.raise_for_status()
    response = ctx.rest.post("/api/v1/builds", json={"build_type": "incremental"})
    response.raise_for_status()
    build_id = response.json()["id"]
    deadline = time.monotonic() + ctx.config.build_timeout
    while True:
        response = ctx.rest.get(f"/api/v1/builds/{build_id}")
        response.raise_for_status()
        build = response.json()
        if build["status"] not in {"queued", "running"}:
            break
        ctx.require(time.monotonic() < deadline, "incremental build timed out")
        time.sleep(ctx.config.poll_interval)
    ctx.require(build["status"] == "succeeded", str(build))
    ctx.require(build["build_type"] == "incremental", str(build))
    response = ctx.rest.get("/api/v1/generations")
    response.raise_for_status()
    current = next(row for row in response.json()["generations"] if row["current"])
    ctx.require(current["name"] != ctx.generation, "incremental reused old generation")
    after = ctx.rest.get("/api/v1/tables/shop/orders")
    after.raise_for_status()

    def content(response):
        data = response.json()
        for key, identity in (
            ("fields", "name"),
            ("documents", "ref"),
            ("relationships", "ref"),
        ):
            if key in data:
                data[key] = sorted(data[key], key=lambda row: row[identity])
        return data

    previous, published = content(before), content(after)
    ctx.require(
        published == previous,
        f"table fields changed after publication: {[key for key in previous if previous[key] != published.get(key)]}",
    )
    capabilities = ctx.mcp_call("get_capabilities", {})
    ctx.require(
        capabilities["current_generation"] == current["name"],
        "MCP sees a different generation",
    )
    return {"generation": current["name"], "build_id": build_id}
