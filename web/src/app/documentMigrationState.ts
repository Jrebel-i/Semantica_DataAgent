import type { components } from "../api";

type DocumentMigrationInput = {
  migration_status?: components["schemas"]["DocumentSummary"]["migration_status"];
};

export type DocumentMigrationStatus = NonNullable<
  components["schemas"]["DocumentSummary"]["migration_status"]
>;

export const DOCUMENT_MIGRATION_STATUSES: DocumentMigrationStatus[] = [
  "pending",
  "running",
  "scanned",
  "settled",
  "empty",
  "failed",
  "retired",
];

export function documentMigrationState(
  document: DocumentMigrationInput,
): DocumentMigrationStatus {
  return document.migration_status ?? "pending";
}

export function isDocumentMigratable(document: DocumentMigrationInput) {
  const state = documentMigrationState(document);
  return state === "pending" || state === "failed";
}
