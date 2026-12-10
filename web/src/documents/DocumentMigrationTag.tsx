import { Tag } from "antd";
import type { Messages } from "../i18n";
import { documentMigrationState } from "../app/documentMigrationState";

export function DocumentMigrationTag({
  document,
  messages,
}: {
  document: Parameters<typeof documentMigrationState>[0];
  messages: Messages;
}) {
  const state = documentMigrationState(document);
  const labels = {
    scanned: messages.documentMigrationScanned,
    settled: messages.documentMigrationSettled,
    pending: messages.documentMigrationPending,
    retired: messages.documentMigrationRetired,
  };
  return (
    <Tag
      color={
        state === "retired"
          ? "warning"
          : state === "settled"
            ? "success"
            : state === "scanned"
              ? "processing"
              : undefined
      }
    >
      {labels[state]}
    </Tag>
  );
}

