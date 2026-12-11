"""Attribute sources and versions for canonical facts."""

import json
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, Field, model_serializer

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
        "revision",
        "dtb_baseline_hash",
        "definition_version",
        "state",
        "knowledge",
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
    obligation_key: str | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_obligation(self, handler):
        data = handler(self)
        if data.get("obligation_key") is None:
            data.pop("obligation_key", None)
        return data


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
    if origin == "human" or (
        data.get("source") == "overrides" and data.get("verified_by_human")
    ):
        layer = "L1"
    elif (
        origin == "llm"
        or data.get("source") == "overrides"
        or (origin == "md" and kind in {"concept", "metric_definition"})
    ):
        layer = "L2"
    elif kind in _INFERRED_KINDS:
        layer = "L0b"
    else:
        layer = "L0a"

    sources = {}
    for key in fact_values(data):
        sources[key] = {
            "origin": origin,
            "layer": "L0a" if key in physical else layer,
            "verified": data.get("verified_by_human", False),
            "confidence": None,
            "derived_from": [],
            "evidence_refs": [],
            **declared.get(key, {}),
        }
    return sources


def validate_attribute_sources(kind: str, data: Mapping[str, Any]) -> None:
    for key, source in data.get("provenance", {}).get("attributes", {}).items():
        if key not in data or key in _METADATA:
            raise ValueError(
                f"provenance.attributes.{key} has no corresponding attribute"
            )
        if key in PHYSICAL_ATTRIBUTES.get(kind, ()) and source["layer"] != "L0a":
            raise ValueError(f"provenance.attributes.{key} must be L0a")


def inference_inputs(data: Mapping[str, Any], sources: Mapping[str, dict]) -> dict:
    return {
        key: value
        for key, value in fact_values(data).items()
        if sources[key]["layer"] in {"L0a", "L0b"} and key not in DESCRIPTIVE_ATTRIBUTES
    }


def finalize_fact(
    kind: str,
    data: dict,
    baseline: Mapping[str, Any],
    baseline_sources: dict | None = None,
) -> None:
    from .knowledge import _canonical_sha256

    if baseline_sources is None:
        baseline_sources = attribute_sources(kind, baseline)
    if data == baseline:
        after = baseline_sources
    else:
        after = attribute_sources(kind, data)
    data["provenance"] = {"attributes": after}
    if "state" in data:
        data["state"] = FactState.model_validate(data["state"]).model_dump(mode="json")
    data["fingerprints"] = {
        "l0b_inference_fingerprint": _canonical_sha256(
            inference_inputs(baseline, baseline_sources)
        ),
        "entry_effective_version": effective_version(data),
    }


def effective_version(data: Mapping[str, Any]) -> str:
    from .knowledge import _canonical_sha256

    effective = {
        "values": fact_values(data),
        "provenance": data["provenance"]["attributes"],
        "state": data.get("state"),
    }
    if "revision" in data:
        effective["rev"] = data["revision"]["rev"]
    return _canonical_sha256(effective)


def override_source(entry: Mapping[str, Any]) -> AttributeProvenance:
    origin = entry.get("origin", "human")
    verified = entry.get("verified_by_human", origin == "human")
    return AttributeProvenance(
        origin=origin,
        verified=verified,
        layer="L1" if verified or origin == "human" else "L2",
    )


def mark_override(data: dict, entry: Mapping[str, Any], *keys: str) -> None:
    declared = data.get("provenance", {}).get("attributes", {})
    source = override_source(entry).model_dump()
    data["provenance"] = {"attributes": {**declared, **{key: source for key in keys}}}


def graph_fact_metadata(data: Mapping[str, Any]) -> dict[str, str]:
    """Neo4j properties cannot contain nested maps."""
    return {
        key: json.dumps(data[key], ensure_ascii=False, sort_keys=True)
        for key in ("provenance", "fingerprints", "state", "revision", "knowledge")
        if key in data
    }


def graph_properties(data: dict) -> dict:
    result = {**data, **graph_fact_metadata(data)}
    from .knowledge_refs import entries_from_data

    refs = [item["ref"] for item in entries_from_data(data)]
    if refs:
        result["knowledge_refs"] = refs
        if len(refs) == 1:
            result["knowledge_ref"] = refs[0]
    return result


def read_graph_provenance(data: dict) -> dict:
    result = dict(data)
    for key in ("provenance", "fingerprints", "state", "revision", "knowledge"):
        if isinstance(result.get(key), str):
            result[key] = json.loads(result[key])
    return result
