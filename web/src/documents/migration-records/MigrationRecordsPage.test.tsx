// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import type { components } from "../../api";
import { getMessages } from "../../i18n";
import {
  MigrationRecordsPage,
  formatRecordsTime,
  migrationBatchId,
} from "./MigrationRecordsPage";

const zh = getMessages("zh");

type ListItem = components["schemas"]["DocumentMigrationListItem"];
type Task = components["schemas"]["DocumentMigrationTask"];

function item(overrides: Partial<ListItem> = {}): ListItem {
  return {
    task_id: "abcdef1234567890",
    snapshot_id: "snap-abcdef123",
    created_at: "2026-12-11T02:00:00Z",
    created_at_ns: 1797002400000000000,
    requester: "user-7",
    requester_name: "Alice",
    root_count: 3,
    closure_count: 2,
    succeeded_count: 4,
    failed_count: 1,
    skipped_count: 0,
    obligations_created: 9,
    status: "completed_with_errors",
    total: 5,
    processed: 5,
    ...overrides,
  };
}

function task(overrides: Partial<Task> = {}): Task {
  return {
    task_id: "abcdef1234567890",
    snapshot_id: "snap-abcdef123",
    created_at: "2026-12-11T02:00:00Z",
    requester: "user-7",
    requester_name: "Alice",
    root_count: 3,
    closure_count: 2,
    succeeded_count: 4,
    failed_count: 1,
    skipped_count: 0,
    obligations_created: 9,
    status: "completed_with_errors",
    counts: { roots: 3, closure: 2, limit: 50 },
    failed: [
      {
        doc_ref: "document:policy/big.md",
        code: "document_too_large",
        detail: "document exceeds limit",
      },
    ],
    progress: { processed: 5, total: 5 },
    truncated: false,
    error: null,
    started_at: "2026-12-11T02:00:01Z",
    finished_at: "2026-12-11T02:05:00Z",
    ...overrides,
  };
}

function stubBrowserApis() {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  vi.stubGlobal("matchMedia", () => ({
    matches: false,
    addListener() {},
    removeListener() {},
    addEventListener() {},
    removeEventListener() {},
  }));
}

function setup({
  items = [item()],
  nextCursor = null,
  detail = task(),
}: {
  items?: ListItem[];
  nextCursor?: string | null;
  detail?: Task;
} = {}) {
  stubBrowserApis();
  const navigate = vi.fn();
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/projects") {
        return Response.json([
          {
            id: "default",
            name: "Default",
            type: "warehouse",
            status: "active",
            permissions: [],
            my_role: "member",
          },
        ]);
      }
      if (
        url.pathname === "/api/v1/projects/default/migrate-documents" &&
        (!init?.method || init.method === "GET")
      ) {
        return Response.json({ items, next_cursor: nextCursor });
      }
      if (
        url.pathname ===
        `/api/v1/projects/default/migrate-documents/${detail.task_id}`
      ) {
        return Response.json(detail);
      }
      return new Response("not found", { status: 404 });
    },
  );
  vi.stubGlobal("fetch", fetcher);
  render(
    <MigrationRecordsPage
      token="token"
      messages={zh}
      project="default"
      onProjectChange={vi.fn()}
      navigate={navigate}
    />,
  );
  return { fetcher, navigate };
}

function listCalls(fetcher: ReturnType<typeof vi.fn>) {
  return fetcher.mock.calls
    .map(([input]) => new URL(String(input), "http://localhost"))
    .filter(
      (url) => url.pathname === "/api/v1/projects/default/migrate-documents",
    );
}

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.unstubAllGlobals();
});

describe("migration records list", () => {
  test("renders every batch column from the list contract", async () => {
    setup();
    await screen.findByText(migrationBatchId(item()));
    expect(
      screen.getByRole("columnheader", { name: zh.migrationRecordsBatch }),
    ).toBeTruthy();
    expect(
      screen.getByRole("columnheader", { name: zh.migrationRecordsCreatedAt }),
    ).toBeTruthy();
    expect(
      screen.getByRole("columnheader", { name: zh.migrationRecordsRequester }),
    ).toBeTruthy();
    expect(
      screen.getByRole("columnheader", { name: zh.migrationRecordsDocuments }),
    ).toBeTruthy();
    expect(
      screen.getByRole("columnheader", { name: zh.migrationRecordsResults }),
    ).toBeTruthy();
    expect(
      screen.getByRole("columnheader", {
        name: zh.migrationRecordsObligations,
      }),
    ).toBeTruthy();
    expect(
      screen.getByRole("columnheader", { name: zh.migrationRecordsStatus }),
    ).toBeTruthy();
    expect(
      screen.getByRole("columnheader", { name: zh.migrationRecordsSnapshot }),
    ).toBeTruthy();

    expect(screen.getByTitle("abcdef1234567890")).toBeTruthy();
    expect(
      screen.getByText(formatRecordsTime("2026-12-11T02:00:00Z")),
    ).toBeTruthy();
    expect(screen.getByText("Alice")).toBeTruthy();
    expect(screen.getByText("3 / 2")).toBeTruthy();
    expect(screen.getByText("4 / 1 / 0")).toBeTruthy();
    expect(screen.getByText("9")).toBeTruthy();
    expect(
      screen.getByText(zh.documentsMigrationStatusCompletedWithErrors, {
        selector: "span.ant-tag",
      }),
    ).toBeTruthy();
    expect(screen.getByText("snap-abc")).toBeTruthy();
  });

  test("applies status, requester and time filters", async () => {
    const { fetcher } = setup();
    await screen.findByText(migrationBatchId(item()));

    fireEvent.change(screen.getByLabelText(zh.migrationRecordsStatus), {
      target: { value: "failed" },
    });
    fireEvent.change(screen.getByLabelText(zh.migrationRecordsRequester), {
      target: { value: "user-7" },
    });
    fireEvent.change(screen.getByLabelText(zh.migrationRecordsSince), {
      target: { value: "2026-12-01" },
    });
    fireEvent.change(screen.getByLabelText(zh.migrationRecordsUntil), {
      target: { value: "2026-12-12" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: zh.migrationRecordsApply }),
    );

    await waitFor(() => {
      const last = listCalls(fetcher).at(-1);
      expect(last?.searchParams.get("status")).toBe("failed");
      expect(last?.searchParams.get("requester")).toBe("user-7");
      expect(last?.searchParams.get("since")).toBe(
        new Date("2026-12-01T00:00:00").toISOString(),
      );
      expect(last?.searchParams.get("until")).toBe(
        new Date("2026-12-12T23:59:59.999").toISOString(),
      );
    });
  });

  test("pages forward with the cursor and back to the first page", async () => {
    const { fetcher } = setup({ nextCursor: "1797002400000000000:abcdef" });
    await screen.findByText(migrationBatchId(item()));

    fireEvent.click(
      screen.getByRole("button", { name: zh.migrationRecordsNext }),
    );
    await waitFor(() => {
      const last = listCalls(fetcher).at(-1);
      expect(last?.searchParams.get("cursor")).toBe(
        "1797002400000000000:abcdef",
      );
    });
    expect(
      screen.getByText(zh.migrationRecordsPage.replace("{page}", "2")),
    ).toBeTruthy();

    fireEvent.click(
      screen.getByRole("button", { name: zh.migrationRecordsPrevious }),
    );
    await waitFor(() => {
      const last = listCalls(fetcher).at(-1);
      expect(last?.searchParams.has("cursor")).toBe(false);
    });
  });

  test("expands a batch into per-document failures, obligations and snapshot", async () => {
    setup();
    await screen.findByText(migrationBatchId(item()));
    fireEvent.click(
      screen.getByRole("button", { name: zh.migrationRecordsShowDetail }),
    );

    const detail = await screen.findByText(
      zh.documentsMigrationFailureDocumentTooLarge,
    );
    expect(detail).toBeTruthy();
    expect(screen.getByText("policy/big.md")).toBeTruthy();
    expect(
      screen.getByText(
        zh.documentsMigrationReceiptIncomplete
          .replace("{succeeded}", "4")
          .replace("{failed}", "1")
          .replace("{skipped}", "0"),
      ),
    ).toBeTruthy();
    expect(screen.getByText("9", { selector: "strong" })).toBeTruthy();
  });

  test("snapshot links jump to the governance migration page", async () => {
    const { navigate } = setup();
    await screen.findByText(migrationBatchId(item()));
    const link = screen.getByLabelText(
      zh.migrationRecordsOpenSnapshot.replace("{snapshot}", "snap-abcdef123"),
    );
    expect(link.getAttribute("href")).toBe("/migration");
    fireEvent.click(link);
    expect(navigate).toHaveBeenCalledWith("/migration");
  });

  test("empty state invites the user to start a migration", async () => {
    const { navigate } = setup({ items: [] });
    const empty = await screen.findByText(zh.migrationRecordsEmpty);
    expect(empty).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", { name: zh.migrationRecordsGoDocuments }),
    );
    expect(navigate).toHaveBeenCalledWith("/documents");
  });
});
