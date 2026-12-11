"""Reusable bounded generation-repair loop (spec #958 D3).

The loop is deliberately tiny and dependency-free so both the document
extraction path and unit tests can drive it:

* ``generate`` receives the previous machine-readable error list (``None`` on the
  first attempt when there is nothing to repair) and returns the model output.
* ``validate`` returns a list of ``{path, rule, expected, actual}`` errors.  An
  empty list means the output is accepted.
* At most ``max_repairs`` re-prompts happen after the first attempt; a still
  non-conforming output is returned with its final error list so the caller can
  mark the offending entries invalid without writing proposals.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

MAX_REPAIR_ROUNDS = 2

_PROPOSAL_INDEX_RE = re.compile(r"^proposals\[(\d+)\]")


@dataclass
class RepairOutcome:
    """Result of :func:`run_repair_loop`.

    ``repairs`` counts the re-prompts that actually ran: ``0`` means the first
    attempt already conformed.  ``usage`` aggregates ``input_tokens`` and
    ``output_tokens`` across every attempt (keys omitted when the provider did
    not report them).
    """

    output: Any | None
    errors: list[dict[str, Any]]
    repairs: int
    converged: bool
    usage: dict[str, int]


def _accumulate_usage(usage: dict[str, int], meta: Any) -> None:
    if not isinstance(meta, Mapping):
        return
    for key in ("input_tokens", "output_tokens"):
        value = meta.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            usage[key] = usage.get(key, 0) + value


def run_repair_loop(
    generate: Callable[[list[dict[str, Any]] | None], Any],
    validate: Callable[[Any], list[dict[str, Any]]],
    *,
    max_repairs: int = MAX_REPAIR_ROUNDS,
) -> RepairOutcome:
    """Generate, validate, and re-prompt with the error list up to ``max_repairs`` times."""
    usage: dict[str, int] = {}
    errors: list[dict[str, Any]] = []
    output: Any | None = None
    tried = 0
    for attempt in range(max_repairs + 1):
        tried = attempt
        output = generate(errors if attempt else None)
        _accumulate_usage(usage, getattr(output, "meta", None))
        if output is None:
            fallback = errors or [
                {
                    "path": "$",
                    "rule": "generation_failed",
                    "expected": "JSON object",
                    "actual": None,
                }
            ]
            return RepairOutcome(None, list(fallback), attempt, False, usage)
        errors = list(validate(output) or [])
        if not errors:
            return RepairOutcome(output, [], attempt, True, usage)
    return RepairOutcome(output, errors, tried, False, usage)


def invalid_proposal_indices(errors: list[dict[str, Any]]) -> tuple[set[int], bool]:
    """Split errors into proposal indexes and a global (entry-agnostic) flag."""
    indices: set[int] = set()
    has_global = False
    for error in errors:
        match = _PROPOSAL_INDEX_RE.match(str(error.get("path") or ""))
        if match:
            indices.add(int(match.group(1)))
        else:
            has_global = True
    return indices, has_global


def group_proposal_errors(
    errors: list[dict[str, Any]],
) -> tuple[dict[int, list[dict[str, Any]]], bool]:
    """Group errors by their ``proposals[<i>]`` slot; also report global errors."""
    grouped: dict[int, list[dict[str, Any]]] = {}
    has_global = False
    for error in errors:
        match = _PROPOSAL_INDEX_RE.match(str(error.get("path") or ""))
        if match:
            grouped.setdefault(int(match.group(1)), []).append(error)
        else:
            has_global = True
    return grouped, has_global


def format_repair_errors(errors: list[dict[str, Any]]) -> str:
    """Render errors deterministically for the ``validation_errors`` prompt field."""
    import json

    return json.dumps(errors, ensure_ascii=False, sort_keys=True)
