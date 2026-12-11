import { describe, expect, test } from "vitest";
import {
  DOCUMENT_MIGRATION_STATUSES,
  documentMigrationState,
  isDocumentMigratable,
} from "./documentMigrationState";

describe("document migration state", () => {
  test.each(DOCUMENT_MIGRATION_STATUSES)("maps %s directly", (status) => {
    expect(documentMigrationState({ migration_status: status })).toBe(status);
  });

  test("missing backend status falls back to pending", () => {
    expect(documentMigrationState({})).toBe("pending");
  });

  test("legacy migration fields are not used to derive the state", () => {
    const legacy = {
      migration_state: "settled",
      state: { lifecycle: "retired" },
    } as unknown as Parameters<typeof documentMigrationState>[0];
    expect(documentMigrationState(legacy)).toBe("pending");
  });

  test.each([
    ["pending", true],
    ["failed", true],
    ["running", false],
    ["scanned", false],
    ["settled", false],
    ["empty", false],
    ["retired", false],
  ] as const)(
    "only pending and failed documents are migratable (%s)",
    (status, expected) => {
      expect(isDocumentMigratable({ migration_status: status })).toBe(expected);
    },
  );
});
