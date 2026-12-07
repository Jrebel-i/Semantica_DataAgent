"""Attribute sources and versions for canonical facts."""

import json
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, Field

from .api_time import UtcDatetime

Layer = Literal["L0a", "L0b", "L1", "L2"]
Origin = Literal["dtb", "md", "human", "llm"]

PHYSICAL_ATTRIBUTES = {
    "table": frozenset({"catalog", "database", "name"}),
    "field": frozenset({"catalog", "database", "table", "name", "type", "partition"}),
    "task": frozenset({"name", "sql"}),
    "dimension_value": frozenset({"catalog", "database", "table", "field", "value"}),
}
FACT_KINDS = frozenset(
    {
        "table",
        "field",
        "relationship",
        "concept",
        "metric_definition",
        "task",
        "dimension_value",
        "lineage",
        "column_lineage",
    }
)
DESCRIPTIVE_ATTRIBUTES = frozenset(
    {
        "comment",
        "description",
        "display_name",
        "synonyms",
        "instructions",
    }
)
_METADATA = frozenset(
    {
        "class",
        "source",
        "origin",
        "verified_by_human",
        "provenance",
        "fingerprints",
        "dtb_baseline_hash",
        "definition_version",
    }
)
_INFERRED_KINDS = frozenset(
    {"relationship", "metric_definition", "lineage", "column_lineage"}
)
_SOURCE_ORIGINS = {"ossie": "dtb", "overrides": "human", "discovery": "llm"}


class AttributeProvenance(BaseModel):
    origin: Origin
    layer: Layer
    verified: bool = False
    confidence: float | None = Field(default=None, ge=0, le=1)
    derived_from: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)


class Provenance(BaseModel):
    attributes: dict[str, AttributeProvenance]


class EntryFingerprints(BaseModel):
    l0b_inference_fingerprint: str
    entry_effective_version: str


class ReviewState(BaseModel):
    status: Literal["none", "pending_review"] = "none"
    review_started_at: UtcDatetime | None = None
    review_deadline: UtcDatetime | None = None
    write_locked: bool = False


class FactState(BaseModel):
    lifecycle: Literal["active", "suppressed", "retired"]
    credibility: Literal["verified", "inferred", "stale", "conflicted"]
    review: ReviewState = Field(default_factory=ReviewState)


def fact_values(data: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in data.items() if key not in _METADATA}


def attribute_sources(kind: str, data: Mapping[str, Any]) -> dict[str, dict]:
    declared = data.get("provenance", {}).get("attributes", {})
    physical = PHYSICAL_ATTRIBUTES.get(kind, ())
    origin = data.get("origin") or _SOURCE_ORIGINS.get(data.get("source"), "md")
    if origin == "human":
        layer = "L1"
    elif origin == "llm" or (
        origin == "md" and kind in {"concept", "metric_definition"}
    ):
        layer = "L2"
    elif kind in _INFERRED_KINDS:
        layer = "L0b"
    else:
        layer = "L0a"

    sources = {}
    for key in fact_values(data):
        source = AttributeProvenance(
            origin=origin,
            layer="L0a" if key in physical else layer,
            verified=data.get("verified_by_human", False),
        ).model_dump()
        source.update(declared.get(key, {}))
        sources[key] = source
    return sources


def validate_attribute_sources(kind: str, data: Mapping[str, Any]) -> None:
    for key, source in data.get("provenance", {}).get("attributes", {}).items():
        if key not in data or key in _METADATA:
            raise ValueError(
                f"provenance.attributes.{key} has no corresponding attribute"
            )
        if key in PHYSICAL_ATTRIBUTES.get(kind, ()) and source["layer"] != "L0a":
            raise ValueError(f"provenance.attributes.{key} must be L0a")


def finalize_fact(kind: str, data: dict, baseline: Mapping[str, Any]) -> None:
    from .knowledge import _canonical_sha256

    before = attribute_sources(kind, baseline)
    after = attribute_sources(kind, data)
    values = fact_values(data)
    if data.get("source") == "overrides":
        prior_values = fact_values(baseline)
        for key, value in values.items():
            if key not in prior_values or prior_values[key] != value:
                after[key] = approved_source()
            else:
                after[key] = before[key]
    data["provenance"] = {"attributes": after}
    data["fingerprints"] = {
        "l0b_inference_fingerprint": _canonical_sha256(
            {
                key: value
                for key, value in fact_values(baseline).items()
                if before[key]["layer"] in {"L0a", "L0b"}
                and key not in DESCRIPTIVE_ATTRIBUTES
            }
        ),
        "entry_effective_version": _canonical_sha256(
            {"values": values, "provenance": after}
        ),
    }


def approved_source() -> dict:
    return AttributeProvenance(origin="human", layer="L1", verified=True).model_dump()


def mark_approved(data: dict, *keys: str) -> None:
    declared = data.get("provenance", {}).get("attributes", {})
    data["provenance"] = {
        "attributes": {**declared, **{key: approved_source() for key in keys}}
    }


def graph_properties(data: dict) -> dict:
    """Neo4j properties cannot contain nested maps."""
    return {
        key: json.dumps(value, ensure_ascii=False, sort_keys=True)
        if key in {"provenance", "fingerprints"}
        else value
        for key, value in data.items()
    }


def read_graph_provenance(data: dict) -> dict:
    result = dict(data)
    for key in ("provenance", "fingerprints"):
        if isinstance(result.get(key), str):
            result[key] = json.loads(result[key])
    return result
