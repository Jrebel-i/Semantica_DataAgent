import type { components } from "../api";

type DocumentMigrationInput = {
  coexistence?: components["schemas"]["DocumentView"]["coexistence"];
  state?: components["schemas"]["DocumentView"]["state"];
  migration_state?: components["schemas"]["DocumentView"]["migration_state"];
};

export function documentMigrationState(document: DocumentMigrationInput) {
  if (document.state?.lifecycle === "retired") return "retired";
  return document.migration_state ?? "pending";
}
