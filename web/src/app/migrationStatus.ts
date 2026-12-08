import type { components } from "../api";
import type { Messages } from "../i18n";

type Schema = components["schemas"];
export type MigrationStatus = Schema["MigrationStatus"];
export type Obligation = Schema["ObligationView"];
export type Adjudication = Schema["AdjudicationView"];
export type CoverageReport = Schema["CoverageReport"];
export type FreezeMatrix = Schema["CategoryFreezeMatrix"];

export function mergeMigrationRows(
  coverage: CoverageReport | null,
  matrix: FreezeMatrix | null,
  status: MigrationStatus | null,
) {
  const freezes = new Map(
    matrix?.categories?.map((row) => [row.category, row]),
  );
  const statuses = new Map(
    status?.categories.map((row) => [row.category, row]),
  );
  const categories = new Set([
    ...Object.keys(coverage?.categories ?? {}),
    ...freezes.keys(),
    ...statuses.keys(),
  ]);

  return Array.from(categories)
    .sort((left, right) => left.localeCompare(right))
    .map((category) => {
      const freeze = freezes.get(category);
      return {
        category,
        coverage: coverage?.categories[category],
        freeze,
        status: statuses.get(category),
        sourceCommit:
          freeze?.source_commit ??
          matrix?.source_head ??
          matrix?.build.effective_source_commit ??
          null,
      };
    });
}

export type MigrationRow = ReturnType<typeof mergeMigrationRows>[number];

export function migrationLabel(labels: Record<string, string>, value: string) {
  return Object.hasOwn(labels, value) ? labels[value] : value;
}

export function migrationError(status: number, payload: unknown, t: Messages) {
  if (status !== 409) return t.operationFailed;
  const detail =
    payload && typeof payload === "object" && "detail" in payload
      ? payload.detail
      : null;
  if (detail === "Active adjudication already exists") {
    return t.migrationDuplicate;
  }
  return typeof detail === "string" && detail.trim()
    ? detail
    : t.migrationConflict;
}
