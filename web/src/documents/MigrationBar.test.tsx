// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  within,
} from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import type { components } from "../api";
import { getMessages } from "../i18n";
import {
  MIGRATION_POLL_INTERVAL_MS,
  MIGRATION_POLL_RETRY_DELAYS_MS,
  MIGRATION_POLL_TOTAL_TIMEOUT_MS,
  MigrationBar,
  MigrationTaskResults,
  migrationFailureMessage,
  migrationPointerKey,
  migrationStatusLabel,
  useDocumentMigration,
} from "./MigrationBar";

const zh = getMessages("zh");
const en = getMessages("en");

type Task = components["schemas"]["DocumentMigrationTask"];

function task(overrides: Partial<Task> = {}): Task {
  return {
    task_id: "task-1",
    status: "completed",
    counts: {},
    created_at: "2026-12-12T00:00:00Z",
    error: null,
    failed: [],
    failed_count: 0,
    finished_at: "2026-12-12T00:01:00Z",
    obligations_created: 0,
    progress: { processed: 0, total: 0 },
    requester: null,
    snapshot_id: null,
    started_at: "2026-12-12T00:00:00Z",
    succeeded_count: 0,
    truncated: false,
    ...overrides,
  };
}

beforeEach(() => {
  sessionStorage.clear();
});

afterEach(() => {
  cleanup();
  sessionStorage.clear();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

test("migration status labels are localized for every documented status", () => {
  const cases: Array<[string, string, string]> = [
    [
      "queued",
      zh.documentsMigrationStatusQueued,
      en.documentsMigrationStatusQueued,
    ],
    [
      "running",
      zh.documentsMigrationStatusRunning,
      en.documentsMigrationStatusRunning,
    ],
    [
      "completed",
      zh.documentsMigrationStatusCompleted,
      en.documentsMigrationStatusCompleted,
    ],
    [
      "completed_with_errors",
      zh.documentsMigrationStatusCompletedWithErrors,
      en.documentsMigrationStatusCompletedWithErrors,
    ],
    [
      "failed",
      zh.documentsMigrationStatusFailed,
      en.documentsMigrationStatusFailed,
    ],
    [
      "incomplete",
      zh.documentsMigrationStatusIncomplete,
      en.documentsMigrationStatusIncomplete,
    ],
  ];
  for (const [status, chinese, english] of cases) {
    expect(migrationStatusLabel(status, zh)).toBe(chinese);
    expect(migrationStatusLabel(status, en)).toBe(english);
  }
});

test("migration failure codes explain the cause and next step in both languages", () => {
  expect(migrationFailureMessage("document_too_large", zh)).toBe(
    zh.documentsMigrationFailureDocumentTooLarge,
  );
  expect(migrationFailureMessage("document_too_large", zh)).toContain(
    "12 万字符",
  );
  expect(migrationFailureMessage("document_too_large", en)).toContain(
    "120,000",
  );
  const codes = [
    "selection_too_many",
    "closure_too_many",
    "document_too_large",
    "no_readable_generation",
    "storage_unavailable",
    "model_invalid",
    "permission_denied",
    "migration_failed",
  ];
  for (const code of codes) {
    expect(migrationFailureMessage(code, zh)).toBeTruthy();
    expect(migrationFailureMessage(code, en)).toBeTruthy();
  }
  expect(
    migrationFailureMessage("selection_too_many", zh, { roots: 3, limit: 2 }),
  ).toContain("3");
  expect(
    migrationFailureMessage("closure_too_many", en, {
      roots: 2,
      closure: 4,
      limit: 5,
    }),
  ).toContain("2");
  expect(migrationFailureMessage("some_new_code", zh)).toContain(
    "some_new_code",
  );
});

test("migration pointer key includes the user dimension", () => {
  const first = migrationPointerKey("project", "user-a");
  const second = migrationPointerKey("project", "user-b");
  expect(first).toContain("user-a");
  expect(first).not.toBe(second);
});

test("result receipt counts match the per-document detail and success rows link out", () => {
  const onOpenDocument = vi.fn();
  const completed = task({
    status: "completed",
    succeeded_count: 2,
    failed_count: 1,
    skipped_count: 1,
    obligations_created: 7,
    counts: { roots: 2, closure: 1, limit: 50 },
    failed: [
      {
        doc_ref: "document:cat/b.md",
        code: "document_too_large",
        detail: "document exceeds limit",
      },
    ],
  });
  render(
    <MigrationTaskResults
      task={completed}
      accepted={["document:cat/a.md", "document:cat/c.md"]}
      skipped={["document:cat/d.md"]}
      documents={[
        { ref: "document:cat/a.md", path: "a.md", migration_task_id: "task-1" },
        { ref: "document:cat/b.md", path: "b.md", migration_task_id: "task-1" },
        { ref: "document:cat/c.md", path: "c.md", migration_task_id: "task-1" },
        { ref: "document:cat/d.md", path: "d.md" },
      ]}
      messages={zh}
      project="project"
      onOpenDocument={onOpenDocument}
    />,
  );
  expect(
    screen.getByText(
      zh.documentsMigrationReceipt
        .replace("{succeeded}", "2")
        .replace("{failed}", "1")
        .replace("{skipped}", "1"),
    ),
  ).toBeTruthy();
  fireEvent.click(
    screen.getByRole("button", { name: zh.documentsMigrationViewDetails }),
  );
  const region = screen.getByRole("region", {
    name: zh.documentsMigrationDetails,
  });
  expect(
    within(region).getByText(
      zh.documentsMigrationDetailSummary
        .replace("{total}", "4")
        .replace("{obligations}", "7"),
    ),
  ).toBeTruthy();
  expect(
    within(region).getByText(zh.documentsMigrationFailureDocumentTooLarge),
  ).toBeTruthy();
  expect(
    within(region).getByText(
      zh.documentsSkippedReason.replace("{document}", "d.md"),
    ),
  ).toBeTruthy();
  expect(region.querySelectorAll('li[data-status="failed"]')).toHaveLength(1);
  expect(region.querySelectorAll('li[data-status="skipped"]')).toHaveLength(1);
  expect(region.querySelectorAll('li[data-status="succeeded"]')).toHaveLength(
    2,
  );
  fireEvent.click(
    within(region).getByRole("link", {
      name: zh.documentsMigrationOpenDocument.replace("{path}", "a.md"),
    }),
  );
  expect(onOpenDocument).toHaveBeenCalledWith("document:cat/a.md");
});

test("retry is offered for completed_with_errors, failed and incomplete", () => {
  for (const status of ["completed_with_errors", "failed", "incomplete"]) {
    const onRetry = vi.fn();
    const rendered = render(
      <MigrationTaskResults
        task={task({ status: status as Task["status"], failed_count: 1 })}
        accepted={[]}
        skipped={[]}
        documents={[]}
        messages={zh}
        project="project"
        onRetry={onRetry}
      />,
    );
    const button = screen.getByRole("button", {
      name: zh.documentsMigrationRetry,
    });
    fireEvent.click(button);
    expect(onRetry).toHaveBeenCalledTimes(1);
    rendered.unmount();
  }
  const completed = render(
    <MigrationTaskResults
      task={task({ status: "completed" })}
      accepted={[]}
      skipped={[]}
      documents={[]}
      messages={zh}
      project="project"
      onRetry={vi.fn()}
    />,
  );
  expect(
    screen.queryByRole("button", { name: zh.documentsMigrationRetry }),
  ).toBeNull();
  completed.unmount();
});

test("retry waits for an in-flight migration", () => {
  render(
    <MigrationTaskResults
      task={task({ status: "failed", failed_count: 1 })}
      accepted={[]}
      skipped={[]}
      documents={[]}
      messages={zh}
      project="project"
      onRetry={vi.fn()}
      retryDisabled
    />,
  );
  expect(
    screen.getByRole<HTMLButtonElement>("button", {
      name: zh.documentsMigrationRetry,
    }).disabled,
  ).toBe(true);
});

function runningTask() {
  return task({
    status: "running",
    failed_count: 0,
    progress: { processed: 1, total: 3 },
  });
}

test("polling backs off on network errors, pauses after five retries and resumes on demand", async () => {
  vi.useFakeTimers();
  const key = migrationPointerKey("project", "user-a");
  sessionStorage.setItem(key, JSON.stringify({ task_id: "task-1" }));
  const fetchMock = vi.fn();
  for (
    let index = 0;
    index < MIGRATION_POLL_RETRY_DELAYS_MS.length + 1;
    index++
  )
    fetchMock.mockRejectedValueOnce(new Error("network"));
  fetchMock
    .mockResolvedValueOnce(Response.json(runningTask()))
    .mockResolvedValueOnce(
      Response.json(task({ status: "completed", succeeded_count: 1 })),
    );
  vi.stubGlobal("fetch", fetchMock);
  const onCompleted = vi.fn();
  const { result, unmount } = renderHook(() =>
    useDocumentMigration({
      project: "project",
      token: "token",
      userId: "user-a",
      messages: zh,
      migrationRefs: [],
      setMigrationRefs: () => {},
      onCompleted,
    }),
  );
  await act(async () => {});
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(result.current.migrationPollAttempt).toBe(1);

  await act(async () => {
    await vi.advanceTimersByTimeAsync(MIGRATION_POLL_RETRY_DELAYS_MS[0] - 1);
  });
  expect(fetchMock).toHaveBeenCalledTimes(1);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1);
  });
  expect(fetchMock).toHaveBeenCalledTimes(2);

  for (const delay of MIGRATION_POLL_RETRY_DELAYS_MS.slice(1)) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(delay);
    });
  }
  expect(fetchMock).toHaveBeenCalledTimes(6);
  expect(result.current.migrationPollPaused).toBe("network");
  expect(result.current.migrationBusy).toBe(false);
  expect(sessionStorage.getItem(key)).not.toBeNull();

  await act(async () => {
    result.current.continuePolling();
  });
  await act(async () => {});
  expect(fetchMock).toHaveBeenCalledTimes(7);
  expect(result.current.migrationTask?.status).toBe("running");
  expect(result.current.migrationPollPaused).toBeNull();

  await act(async () => {
    await vi.advanceTimersByTimeAsync(MIGRATION_POLL_INTERVAL_MS);
  });
  expect(fetchMock).toHaveBeenCalledTimes(8);
  expect(result.current.migrationTask?.status).toBe("completed");
  expect(onCompleted).toHaveBeenCalled();
  expect(sessionStorage.getItem(key)).toBeNull();
  unmount();
});

test("polling stops at the overall timeout without discarding the task pointer", async () => {
  vi.useFakeTimers();
  const key = migrationPointerKey("project", "user-a");
  sessionStorage.setItem(key, JSON.stringify({ task_id: "task-1" }));
  const fetchMock = vi.fn(() => new Promise<Response>(() => {}));
  vi.stubGlobal("fetch", fetchMock);
  const onCompleted = vi.fn();
  const { result } = renderHook(() =>
    useDocumentMigration({
      project: "project",
      token: "token",
      userId: "user-a",
      messages: zh,
      migrationRefs: [],
      setMigrationRefs: () => {},
      onCompleted,
    }),
  );
  await act(async () => {});
  expect(fetchMock).toHaveBeenCalledTimes(1);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(MIGRATION_POLL_TOTAL_TIMEOUT_MS);
  });
  expect(result.current.migrationPollPaused).toBe("timeout");
  expect(result.current.migrationBusy).toBe(false);
  expect(sessionStorage.getItem(key)).not.toBeNull();
});

test("stored task pointers are scoped to the current user", async () => {
  vi.useFakeTimers();
  sessionStorage.setItem(
    migrationPointerKey("project", "user-a"),
    JSON.stringify({ task_id: "task-a" }),
  );
  const fetchMock = vi.fn(async () => Response.json(runningTask()));
  vi.stubGlobal("fetch", fetchMock);
  const onCompleted = vi.fn();
  const first = renderHook(() =>
    useDocumentMigration({
      project: "project",
      token: "token",
      userId: "user-a",
      messages: zh,
      migrationRefs: [],
      setMigrationRefs: () => {},
      onCompleted,
    }),
  );
  await act(async () => {});
  expect(fetchMock).toHaveBeenCalledWith(
    expect.stringContaining("/task-a"),
    expect.anything(),
  );
  first.unmount();
  fetchMock.mockClear();
  renderHook(() =>
    useDocumentMigration({
      project: "project",
      token: "token",
      userId: "user-b",
      messages: zh,
      migrationRefs: [],
      setMigrationRefs: () => {},
      onCompleted,
    }),
  );
  await act(async () => {});
  expect(fetchMock).not.toHaveBeenCalled();
});

function MigrationBarHarness({
  onOpenMigrationRecords,
}: {
  onOpenMigrationRecords: () => void;
}) {
  const [migrationRefs, setMigrationRefs] = useState<string[]>([]);
  const migration = useDocumentMigration({
    project: "project",
    token: "token",
    messages: zh,
    migrationRefs,
    setMigrationRefs,
    onCompleted: () => {},
  });
  return (
    <MigrationBar
      token="token"
      messages={zh}
      project="project"
      categories={[]}
      migration={migration}
      selectedDocuments={[]}
      canMigrate
      onOpenMigrationRecords={onOpenMigrationRecords}
    />
  );
}

test("the migration tasks button jumps to the records page instead of opening a modal", () => {
  const onOpenMigrationRecords = vi.fn();
  render(
    <MigrationBarHarness onOpenMigrationRecords={onOpenMigrationRecords} />,
  );
  expect(screen.queryByText(zh.documentsMigrationTasks)).toBeNull();
  fireEvent.click(
    screen.getByRole("button", { name: zh.documentsMigrationRecords }),
  );
  expect(onOpenMigrationRecords).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("dialog")).toBeNull();
});
