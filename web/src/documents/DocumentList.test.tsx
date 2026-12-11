// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { useState } from "react";
import { getMessages } from "../i18n";
import type { Category } from "../knowledge/types";
import {
  DOCUMENT_STATUS_FILTERS,
  DocumentList,
  type DocumentStatusFilter,
} from "./DocumentList";

const messages = getMessages("zh");
const lastMigratedAt = "2026-12-11T08:30:00Z";

const documents = [
  {
    ref: "document:policy/pending.md",
    path: "pending.md",
    migration_status: "pending",
  },
  {
    ref: "document:policy/running.md",
    path: "running.md",
    migration_status: "running",
    migration_task_id: "task-running",
  },
  {
    ref: "document:policy/scanned.md",
    path: "scanned.md",
    migration_status: "scanned",
    last_migrated_at: lastMigratedAt,
    migration_task_id: "task-scanned",
  },
  {
    ref: "document:policy/settled.md",
    path: "settled.md",
    migration_status: "settled",
    last_migrated_at: lastMigratedAt,
    migration_task_id: "task-settled",
  },
  {
    ref: "document:policy/empty.md",
    path: "empty.md",
    migration_status: "empty",
    last_migrated_at: lastMigratedAt,
    migration_task_id: "task-empty",
  },
  {
    ref: "document:policy/failed.md",
    path: "failed.md",
    migration_status: "failed",
    migration_task_id: "task-failed",
  },
  {
    ref: "document:policy/retired.md",
    path: "retired.md",
    migration_status: "retired",
  },
];

const category = {
  ref: "category:policy",
  name: "Policy",
  description: "",
  documents,
} as Category;

const statusLabels = [
  ["pending", messages.documentMigrationPending],
  ["running", messages.documentMigrationRunning],
  ["scanned", messages.documentMigrationScanned],
  ["settled", messages.documentMigrationSettled],
  ["empty", messages.documentMigrationEmpty],
  ["failed", messages.documentMigrationFailed],
  ["retired", messages.documentMigrationRetired],
] as const;

function Harness({
  initialStatuses = DOCUMENT_STATUS_FILTERS,
}: {
  initialStatuses?: DocumentStatusFilter[];
}) {
  const [statuses, setStatuses] =
    useState<DocumentStatusFilter[]>(initialStatuses);
  const [migrationRefs, setMigrationRefs] = useState<string[]>([]);
  return (
    <DocumentList
      category={category}
      search=""
      messages={messages}
      onClearSearch={() => {}}
      statuses={statuses}
      setStatuses={setStatuses}
      migrationDisabled={false}
      migrationRefs={migrationRefs}
      setMigrationRefs={setMigrationRefs}
      onOpenDocument={() => {}}
    />
  );
}

afterEach(cleanup);

test("filter chips and tags use the same seven migration words", () => {
  render(<Harness />);
  for (const [status, label] of statusLabels) {
    expect(screen.getByRole("checkbox", { name: label })).toBeTruthy();
    const row = screen
      .getByTitle(`${status}.md`)
      .closest(".documents-row") as HTMLElement;
    expect(within(row).getByText(label)).toBeTruthy();
  }
});

test("unchecking a status hides only documents in that group", () => {
  render(<Harness />);
  expect(screen.getByRole("button", { name: "settled.md" })).toBeTruthy();

  fireEvent.click(
    screen.getByRole("checkbox", { name: messages.documentMigrationSettled }),
  );

  expect(screen.queryByRole("button", { name: "settled.md" })).toBeNull();
  expect(screen.getByRole("button", { name: "pending.md" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "scanned.md" })).toBeTruthy();
});

test("only pending and failed documents can be selected for migration", () => {
  render(<Harness />);
  for (const [status] of statusLabels) {
    const checkbox = screen.getByRole<HTMLInputElement>("checkbox", {
      name: `选择 ${status}.md`,
    });
    expect(checkbox.disabled).toBe(status !== "pending" && status !== "failed");
  }
});

test("rows show the last migrated time and tags expose the batch id", () => {
  render(<Harness />);
  const row = screen
    .getByTitle("scanned.md")
    .closest(".documents-row") as HTMLElement;
  expect(row.querySelector(`time[datetime="${lastMigratedAt}"]`)).toBeTruthy();
  expect(
    within(row).getByText(
      messages.documentMigrationLastAt.replace(
        "{time}",
        new Date(lastMigratedAt).toLocaleString(),
      ),
    ),
  ).toBeTruthy();
  expect(
    within(row)
      .getByText(messages.documentMigrationScanned)
      .getAttribute("title"),
  ).toContain("task-scanned");
});
