import type { Messages } from "../i18n";
import type { DocumentMigrationStatus } from "../app/documentMigrationState";

export function documentMigrationLabel(
  status: DocumentMigrationStatus,
  messages: Messages,
) {
  switch (status) {
    case "pending":
      return messages.documentMigrationPending;
    case "running":
      return messages.documentMigrationRunning;
    case "scanned":
      return messages.documentMigrationScanned;
    case "settled":
      return messages.documentMigrationSettled;
    case "empty":
      return messages.documentMigrationEmpty;
    case "failed":
      return messages.documentMigrationFailed;
    case "retired":
      return messages.documentMigrationRetired;
  }
}
