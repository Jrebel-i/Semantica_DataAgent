import { expect, test } from "vitest";
import {
  fieldProvenanceEvidence,
  fieldProvenanceStatus,
  fieldProvenanceTicks,
  type AttributeProvenance,
  type FieldProvenanceAttributes,
} from "./fieldProvenance";

function source(
  layer: AttributeProvenance["layer"],
  overrides: Partial<AttributeProvenance> = {},
): AttributeProvenance {
  return {
    origin: "dtb",
    layer,
    verified: false,
    evidence_refs: [],
    derived_from: [],
    ...overrides,
  };
}

const tickCases: Array<{
  name: string;
  attributes: FieldProvenanceAttributes;
  expected: readonly [boolean, boolean, boolean] | null;
}> = [
  { name: "missing provenance", attributes: undefined, expected: null },
  { name: "empty attributes", attributes: {}, expected: null },
  {
    name: "L0a fills the first tick",
    attributes: { name: source("L0a") },
    expected: [true, false, false],
  },
  {
    name: "L0b shares the first tick",
    attributes: { name: source("L0a"), comment: source("L0b") },
    expected: [true, false, false],
  },
  {
    name: "L1 fills the middle tick",
    attributes: { comment: source("L1") },
    expected: [false, true, false],
  },
  {
    name: "L2 fills the last tick",
    attributes: { comment: source("L2") },
    expected: [false, false, true],
  },
  {
    name: "mixed layers fill their combined ticks",
    attributes: {
      name: source("L0a"),
      comment: source("L1"),
      description: source("L2"),
    },
    expected: [true, true, true],
  },
  {
    name: "unknown layer is not rendered as an empty scale",
    attributes: { name: source("L3" as AttributeProvenance["layer"]) },
    expected: null,
  },
];

test.each(tickCases)("$name", ({ attributes, expected }) => {
  expect(fieldProvenanceTicks(attributes)).toEqual(expected);
});

test("evidence refs are collected once in attribute order", () => {
  const attributes = {
    name: source("L0a", { evidence_refs: ["doc:orders@1#L1-L2"] }),
    comment: source("L1", {
      evidence_refs: ["review:42", "doc:orders@1#L1-L2"],
    }),
    description: source("L2", { evidence_refs: ["doc:metrics@3#L8"] }),
  };

  expect(fieldProvenanceEvidence(attributes)).toEqual([
    "doc:orders@1#L1-L2",
    "review:42",
    "doc:metrics@3#L8",
  ]);
  expect(fieldProvenanceEvidence(undefined)).toEqual([]);
});

test.each([
  {
    name: "all sources verified",
    attributes: {
      name: source("L0a", { verified: true }),
      comment: source("L1", { verified: true }),
    },
    expected: "verified",
  },
  {
    name: "an unverified source stays inferred",
    attributes: {
      name: source("L0a", { verified: true }),
      comment: source("L2"),
    },
    expected: "inferred",
  },
] as const)("$name", ({ attributes, expected }) => {
  expect(fieldProvenanceStatus(attributes)).toBe(expected);
});
