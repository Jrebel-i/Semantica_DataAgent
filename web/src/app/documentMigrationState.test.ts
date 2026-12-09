import { describe, expect, test } from "vitest";
import { documentMigrationState } from "./documentMigrationState";

describe("document migration state", () => {
  test.each([
    [
      "retired takes priority over a mapping",
      {
        state: { lifecycle: "retired" },
        coexistence: { entries: [], divergent: false },
      },
      "retired",
    ],
    ["mapped", { coexistence: { entries: [], divergent: false } }, "migrated"],
    [
      "unmapped",
      { state: { lifecycle: "active" }, coexistence: null },
      "pending",
    ],
    ["missing fields", {}, "pending"],
  ])("%s", (_name, document, expected) => {
    expect(documentMigrationState(document)).toBe(expected);
  });
});
