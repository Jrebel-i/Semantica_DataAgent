import { describe, expect, test } from "vitest";
import { documentMigrationState } from "./documentMigrationState";

describe("document migration state", () => {
  test.each([
    [
      "retired takes priority",
      { state: { lifecycle: "retired" }, migration_state: "settled" },
      "retired",
    ],
    ["pending", { migration_state: "pending" }, "pending"],
    ["scanned", { migration_state: "scanned" }, "scanned"],
    ["settled", { migration_state: "settled" }, "settled"],
    ["missing", {}, "pending"],
    [
      "coexistence does not imply migration",
      { coexistence: { entries: [] as string[], divergent: false } },
      "pending",
    ],
  ] as const)("%s", (_name, document, expected) => {
    expect(documentMigrationState(document)).toBe(expected);
  });
});
