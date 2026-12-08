import { describe, expect, test } from "vitest";
import { getMessages } from "../i18n";
import {
  mergeMigrationRows,
  migrationError,
  migrationLabel,
  type CoverageReport,
  type FreezeMatrix,
  type MigrationStatus,
} from "./migrationStatus";

const t = getMessages("zh");
const builds = {
  auto_build: true,
  retry_allowed: false,
  state: "succeeded",
  effective_source_commit: "serving-commit",
};
const report: CoverageReport = {
  project_id: "default",
  generation: "g",
  complete_scan_rounds: 1,
  categories: {
    sales: { denominator: 30, narrative_limit_exceeded: false },
    policy: { denominator: 0, narrative_limit_exceeded: false },
  },
};
const matrix: FreezeMatrix = {
  project_id: "default",
  build: builds,
  source_head: "source-head",
  categories: [
    {
      category: "finance",
      state: "document_authority",
      write_locked: false,
      build: builds,
    },
    {
      category: "sales",
      state: "frozen",
      write_locked: true,
      source_commit: "locked-commit",
      build: builds,
    },
  ],
};
const status: MigrationStatus = {
  snapshot_id: "snapshot",
  generation: "g",
  snapshot_hash: "hash",
  parent_snapshot: null,
  run_id: "run",
  next_page: 0,
  snapshot_rescan_required: false,
  overall: "frozen",
  read_decision: {
    generation: "g",
    mode: "hybrid",
    source_doc_readable: true,
    reason: "non_exclusive",
    category_state: null,
  },
  categories: ["sales", "warehouse"].map((category) => ({
    category,
    scope: "snapshot",
    input: {
      total: 1,
      by_kind: { chunk: 1 },
      by_scan_state: { pending: 1 },
      missing_units: [],
      unscanned_reasons: [],
    },
    obligations: { total: 0, settled: 0, unsettled: 0 },
    effective: { total: 0, expressed: 0, unexpressed: 0 },
    adjudications: { terminal: 0, empty_category: 0, hash_semantic: 0 },
    status: {
      scan_complete: false,
      all_expressed: false,
      empty_category: false,
      all_settled: false,
      freeze_state: null,
      admitted: false,
    },
    blockers: ["completion_incomplete"],
  })),
};

describe("mergeMigrationRows", () => {
  test("joins each source once by category and keeps the category freeze commit", () => {
    expect(mergeMigrationRows(report, matrix, status)).toEqual([
      {
        category: "finance",
        coverage: undefined,
        freeze: matrix.categories?.[0],
        status: undefined,
        sourceCommit: "source-head",
      },
      {
        category: "policy",
        coverage: report.categories.policy,
        freeze: undefined,
        status: undefined,
        sourceCommit: "source-head",
      },
      {
        category: "sales",
        coverage: report.categories.sales,
        freeze: matrix.categories?.[1],
        status: status.categories[0],
        sourceCommit: "locked-commit",
      },
      {
        category: "warehouse",
        coverage: undefined,
        freeze: undefined,
        status: status.categories[1],
        sourceCommit: "source-head",
      },
    ]);
  });

  test("preserves missing state and never borrows a different category's freeze commit", () => {
    expect(mergeMigrationRows(null, null, null)).toEqual([]);
    expect(mergeMigrationRows(null, null, status)[1]).toEqual({
      category: "warehouse",
      coverage: undefined,
      freeze: undefined,
      status: status.categories[1],
      sourceCommit: null,
    });
    const rows = mergeMigrationRows(
      report,
      { ...matrix, source_head: null },
      null,
    );
    expect(rows.find((row) => row.category === "policy")?.sourceCommit).toBe(
      "serving-commit",
    );
    expect(
      rows.find((row) => row.category === "sales")?.status,
    ).toBeUndefined();
  });
});

describe("migration blocker labels", () => {
  test.each([
    ["snapshot_rescan_required", "需要从第 0 页重扫"],
    ["unscanned_or_incomplete", "存在未扫描或扫描不完整的文档"],
    ["unscanned", "unscanned"],
    ["toString", "toString"],
    ["SNAPSHOT_RESCAN_REQUIRED", "SNAPSHOT_RESCAN_REQUIRED"],
  ])("labels %s as %s", (code, expected) => {
    expect(migrationLabel(t.migrationBlockers, code)).toBe(expected);
  });
});

describe("migrationError", () => {
  test("identifies the backend's duplicate adjudication detail only for 409", () => {
    const payload = { detail: "Active adjudication already exists" };
    expect(migrationError(409, payload, t)).toBe(t.migrationDuplicate);
    expect(migrationError(503, payload, t)).toBe(t.operationFailed);
    expect(migrationError(409, { detail: "Migration is busy; retry" }, t)).toBe(
      "Migration is busy; retry",
    );
    expect(
      migrationError(409, { detail: "Adjudication already reopened" }, t),
    ).toBe("Adjudication already reopened");
  });

  test.each([
    null,
    {},
    { detail: [] },
    { detail: " " },
    "Active adjudication already exists",
  ])("uses a conflict fallback for malformed error payload %j", (payload) => {
    expect(migrationError(409, payload, t)).toBe(t.migrationConflict);
  });
});
