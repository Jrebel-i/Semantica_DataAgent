// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { DocumentMigrationTag } from "../documents/DocumentMigrationTag";
import { getMessages } from "../i18n";
import type { DocumentMigrationStatus } from "./documentMigrationState";

const messages = getMessages("zh");

const labels: Record<DocumentMigrationStatus, string> = {
  pending: messages.documentMigrationPending,
  running: messages.documentMigrationRunning,
  scanned: messages.documentMigrationScanned,
  settled: messages.documentMigrationSettled,
  empty: messages.documentMigrationEmpty,
  failed: messages.documentMigrationFailed,
  retired: messages.documentMigrationRetired,
};

afterEach(cleanup);

test.each(Object.entries(labels) as [DocumentMigrationStatus, string][])(
  "renders the %s migration tag",
  (status, label) => {
    render(
      <DocumentMigrationTag
        document={{ migration_status: status }}
        messages={messages}
      />,
    );
    expect(screen.getByText(label)).toBeTruthy();
  },
);

test("tag title shows the last migration time and task id", () => {
  const lastMigratedAt = "2026-12-11T08:30:00Z";
  render(
    <DocumentMigrationTag
      document={{
        migration_status: "settled",
        last_migrated_at: lastMigratedAt,
        migration_task_id: "task-968",
      }}
      messages={messages}
    />,
  );
  const title = screen
    .getByText(messages.documentMigrationSettled)
    .getAttribute("title");
  expect(title).toContain("task-968");
  expect(title).toContain(new Date(lastMigratedAt).toLocaleString());
});

test("tag title still shows the batch while a migration is running", () => {
  render(
    <DocumentMigrationTag
      document={{ migration_status: "running", migration_task_id: "task-968" }}
      messages={messages}
    />,
  );
  expect(
    screen.getByText(messages.documentMigrationRunning).getAttribute("title"),
  ).toContain("task-968");
});

test("a document view without a backend status renders no tag", () => {
  const { container } = render(
    <DocumentMigrationTag document={{}} messages={getMessages("en")} />,
  );
  expect(container.textContent).toBe("");
});

test("the tag has one label per state and distinct colors", () => {
  const classes = new Set<string>();
  for (const [status, label] of Object.entries(labels) as [
    DocumentMigrationStatus,
    string,
  ][]) {
    const { unmount } = render(
      <DocumentMigrationTag
        document={{ migration_status: status }}
        messages={messages}
      />,
    );
    const tag = screen.getByText(label);
    classes.add(tag.className);
    unmount();
  }
  expect(classes.size).toBe(Object.keys(labels).length);
});
