"""Lightweight L1 static validation & anti-duplication gate for ADR-0013 evolution proposals.

Obsolete Phase-8 L2 candidate-generation A/B gating has been retired in Phase 11
(ADR-0013); standalone evaluation question sets remain managed independently in
``eval_questions.py``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from . import knowledge_synthesizer, proposal_suppression, semantic_overrides
from .agent_types import ProviderConfig

DEFAULT_JUDGE_TIMEOUT_SECONDS = 60.0


def correction_retry_blocker(
    db,
    project_id: str,
    structured_patch: dict[str, Any],
    evidence: Mapping[str, Any],
) -> str | None:
    """Check active and cooled-down structured proposals at the write boundary."""
    pool = proposal_suppression.duplicate_pool(
        db, project_id, ("pending", "applying", "reverting")
    )
    for proposal in pool.filter_by(target_kind="override"):
        if not proposal.structured_patch:
            continue
        try:
            previous = json.loads(proposal.structured_patch)
        except ValueError:
            continue
        if not isinstance(previous, dict):
            continue
        if proposal.status in {"rejected", "reverted"} and not structured_patch.get(
            "concepts"
        ):
            matches = knowledge_synthesizer._overrides_overlap(
                structured_patch, previous
            )
        else:
            matches = knowledge_synthesizer._override_matches_existing(
                previous, structured_patch
            )
        if matches and proposal_suppression.blocks_retry(
            proposal, evidence, structured_patch=structured_patch
        ):
            return proposal.id
    return None


def _judge_payload(provider: ProviderConfig, model: str, prompt: str) -> dict[str, Any]:
    """Build provider-specific non-streaming JSON chat payload for LLM helper calls."""
    if provider.type == "anthropic-messages":
        return {
            "model": model,
            "max_tokens": 512,
            "stream": False,
            "messages": [{"role": "user", "content": prompt}],
        }
    if provider.type == "openai-completions":
        return {
            "model": model,
            "max_completion_tokens": 512,
            "stream": False,
            "messages": [{"role": "user", "content": prompt}],
        }
    if provider.type == "openai-responses":
        return {
            "model": model,
            "max_output_tokens": 512,
            "store": False,
            "stream": False,
            "input": [{"role": "user", "content": prompt}],
        }
    return {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": 512},
    }


def validate_evolution_candidate(
    project_id: str,
    *,
    target: str,
    target_kind: knowledge_synthesizer.TargetKind,
    resolved_path: str,
    patch: str,
    structured_patch: dict[str, Any] | None,
    reason: str,
    original: str = "",
    is_new_file: bool = False,
    existing_overrides: Mapping[str, Any] | None = None,
    existing_docs: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Run the shared L1 override schema checks (including grain) and deduplication."""
    l1_report = semantic_overrides.run_l1_gate(
        target=target,
        patch=patch,
        reason=reason,
        structured_patch=structured_patch,
        target_kind=target_kind,
        project_id=project_id,
        resolved_path=resolved_path,
        is_new_file=is_new_file,
    )
    report = l1_report.to_dict()
    dup = knowledge_synthesizer.check_duplicate_candidate(
        project_id,
        target=target,
        target_kind=target_kind,
        resolved_path=resolved_path,
        patch=patch,
        structured_patch=structured_patch,
        reason=reason,
        original=original,
        is_new_file=is_new_file,
        existing_overrides=existing_overrides,
        existing_docs=existing_docs,
    )
    report.setdefault("checks", []).append(
        {
            "name": "anti_duplication",
            "passed": not dup.is_duplicate,
            "details": [dup.reason] if dup.is_duplicate and dup.reason else [],
        }
    )
    report["is_duplicate"] = dup.is_duplicate
    report["duplicate_of"] = dup.duplicate_of
    report["duplicate_reason"] = dup.reason
    return report
