"""Exercise concept proposal validation and the real corrections queue."""

import os
from unittest.mock import patch

from semantica_dataagent.evolution_gate import validate_evolution_candidate
from semantica_dataagent.semantic_overrides import OVERRIDE_RELATIVE_PATH


def check_concept_proposal_duplication(ctx):
    slug = ctx.config.generation.lower()
    target = f"concept:{slug}"
    concept = {"name": "航班预订", "description": "已出票订单"}
    structured_patch = {"version": 1, "concepts": {slug: concept}}
    reason = "补充航班预订术语定义"

    def validate(candidate):
        # The concept-only L1 gate and duplicate check need only the SQLite
        # database and source directory configured by the harness.
        with patch.dict(os.environ, {"DATAAGENT_DB_PATH": str(ctx.runtime.db_path)}):
            return validate_evolution_candidate(
                "default",
                target=target,
                target_kind="override",
                resolved_path=OVERRIDE_RELATIVE_PATH,
                patch="",
                structured_patch=candidate,
                reason=reason,
            )

    novel = validate(structured_patch)
    ctx.require(
        novel["passed"] and not novel["is_duplicate"],
        f"new concept should pass L1 and deduplication: {novel}",
    )

    response = ctx.rest.post(
        "/api/v1/corrections",
        json={
            "target": target,
            "target_kind": "override",
            "structured_patch": structured_patch,
            "reason": reason,
        },
    )
    ctx.require(response.status_code == 201, response.text)
    proposal = response.json()
    ctx.require(proposal["status"] == "pending", f"concept was not queued: {proposal}")
    response = ctx.rest.get(f"/api/v1/corrections/{proposal['id']}")
    ctx.require(response.is_success, response.text)
    queued = response.json()
    ctx.require(
        queued["target"] == target
        and queued["target_kind"] == "override"
        and queued["structured_patch"]["concepts"] == {slug: concept},
        f"queued concept patch was altered: {queued}",
    )

    repeated = validate(structured_patch)
    expected_duplicate = f"pending_proposal:{proposal['id']}"
    ctx.require(
        repeated["is_duplicate"] and repeated["duplicate_of"] == expected_duplicate,
        f"expected {expected_duplicate} for the resubmission: {repeated}",
    )
    changed_patch = {
        "version": 1,
        "concepts": {slug: {**concept, "description": "包含未出票订单"}},
    }
    updated = validate(changed_patch)
    ctx.require(
        updated["passed"] and not updated["is_duplicate"],
        f"changed concept should remain eligible: {updated}",
    )

    response = ctx.rest.post(f"/api/v1/corrections/{proposal['id']}/reject")
    ctx.require(response.is_success, response.text)
    ctx.require(
        response.json()["status"] == "rejected",
        f"concept proposal was not rejected: {response.text}",
    )
    cooled_down = validate(structured_patch)
    expected_suppression = f"suppressed_proposal:{proposal['id']}"
    ctx.require(
        cooled_down["is_duplicate"]
        and cooled_down["duplicate_of"] == expected_suppression,
        f"expected {expected_suppression} after rejection: {cooled_down}",
    )
    updated = validate(changed_patch)
    ctx.require(
        updated["passed"] and not updated["is_duplicate"],
        f"changed concept should remain eligible during cooldown: {updated}",
    )
    return {
        "target": target,
        "duplicate_of": repeated["duplicate_of"],
        "cooldown_duplicate_of": cooled_down["duplicate_of"],
    }
