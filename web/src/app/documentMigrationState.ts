import type { components } from "../api";

type DocumentMigrationInput = {
  state?: components["schemas"]["DocumentView"]["state"];
  coexistence?: components["schemas"]["DocumentView"]["coexistence"];
};

export function documentMigrationState(document: DocumentMigrationInput) {
  if (document.state?.lifecycle === "retired") return "retired";
  if (document.coexistence) return "migrated";
  return "pending";
}
