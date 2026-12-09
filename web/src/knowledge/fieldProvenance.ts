import type { components } from "../api";
import type { ProvenanceStatus, ProvenanceTuple } from "../theme";

export type AttributeProvenance = components["schemas"]["AttributeProvenance"];
export type FieldProvenanceAttributes =
  | Record<string, AttributeProvenance>
  | null
  | undefined;

const SOURCE_LAYERS = new Set<AttributeProvenance["layer"]>([
  "L0a",
  "L0b",
  "L1",
  "L2",
]);

function readSources(
  attributes: FieldProvenanceAttributes,
): AttributeProvenance[] | null {
  if (!attributes) return null;
  const sources = Object.values(attributes);
  if (!sources.length) return null;
  if (
    sources.some(
      (source) =>
        !source ||
        !SOURCE_LAYERS.has(source.layer as AttributeProvenance["layer"]),
    )
  ) {
    return null;
  }
  return sources;
}

export function fieldProvenanceTicks(
  attributes: FieldProvenanceAttributes,
): ProvenanceTuple | null {
  const sources = readSources(attributes);
  if (!sources) return null;
  const ticks: [boolean, boolean, boolean] = [false, false, false];
  for (const source of sources) {
    if (source.layer === "L0a" || source.layer === "L0b") ticks[0] = true;
    if (source.layer === "L1") ticks[1] = true;
    if (source.layer === "L2") ticks[2] = true;
  }
  return ticks;
}

export function fieldProvenanceEvidence(
  attributes: FieldProvenanceAttributes,
): string[] {
  const sources = readSources(attributes);
  if (!sources) return [];
  const evidence = new Set<string>();
  for (const source of sources) {
    for (const ref of source.evidence_refs ?? []) {
      if (typeof ref === "string" && ref) evidence.add(ref);
    }
  }
  return Array.from(evidence);
}

export function fieldProvenanceStatus(
  attributes: FieldProvenanceAttributes,
): ProvenanceStatus {
  const sources = readSources(attributes);
  return sources?.every((source) => source.verified) ? "verified" : "inferred";
}
