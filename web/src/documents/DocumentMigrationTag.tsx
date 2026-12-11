import { Tag } from "antd";
import type { components } from "../api";
import type { Messages } from "../i18n";
import {
  documentMigrationState,
  type DocumentMigrationStatus,
} from "../app/documentMigrationState";
import { documentMigrationLabel } from "./migrationLabels";

type MigrationDocument = Pick<
  components["schemas"]["DocumentSummary"],
  "migration_status" | "last_migrated_at" | "migration_task_id"
> & {
  ref?: components["schemas"]["DocumentSummary"]["ref"];
};

const statusColors: Record<DocumentMigrationStatus, string | undefined> = {
  pending: undefined,
  running: "processing",
  scanned: "gold",
  settled: "success",
  empty: "cyan",
  failed: "error",
  retired: "warning",
};

function formatMigratedAt(value: string | null | undefined) {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString();
}

export function DocumentMigrationTag({
  document,
  messages,
}: {
  document: MigrationDocument;
  messages: Messages;
}) {
  if (
    document.migration_status === null ||
    document.migration_status === undefined
  )
    return null;
  const state: DocumentMigrationStatus = documentMigrationState(document);
  const migratedAt = formatMigratedAt(document.last_migrated_at);
  const details = [
    migratedAt &&
      messages.documentMigrationLastAt.replace("{time}", migratedAt),
    document.migration_task_id &&
      messages.documentMigrationTask.replace(
        "{task}",
        document.migration_task_id,
      ),
  ].filter(Boolean);
  return (
    <Tag color={statusColors[state]} title={details.join(" · ") || undefined}>
      {documentMigrationLabel(state, messages)}
    </Tag>
  );
}
