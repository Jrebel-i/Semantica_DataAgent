// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { ZonePage } from "../app/ZonePage";
import { getMessages } from "../i18n";
import { hrefFor } from "../refs";

const messages = getMessages("zh");
const categories = [
  {
    ref: "category:policy",
    name: "Policy",
    description: "Policy overview",
    documents: [
      {
        ref: "document:policy/guides/first.md",
        path: "guides/first.md",
        migration_status: "pending",
        updated_at: "2026-01-01T00:00:00Z",
        size_bytes: 2048,
        section_count: 3,
      },
      {
        ref: "document:policy/second.md",
        path: "second.md",
        migration_status: "settled",
        last_migrated_at: "2026-06-02T00:00:00Z",
        migration_task_id: "task-policy-second",
        updated_at: "2026-06-01T00:00:00Z",
      },
    ],
  },
  {
    ref: "category:finance",
    name: "Finance",
    description: "Finance overview",
    documents: [
      {
        ref: "document:finance/budget.md",
        path: "budget.md",
        migration_status: "pending",
      },
    ],
  },
  {
    ref: "category:archive",
    name: "Archive",
    description: "Archive overview",
    documents: [
      {
        ref: "document:archive/alpha.md",
        path: "alpha.md",
        updated_at: "2026-01-01T00:00:00Z",
        migration_status: "settled",
      },
      {
        ref: "document:archive/zulu.md",
        path: "zulu.md",
        updated_at: "2026-06-01T00:00:00Z",
        migration_status: "settled",
      },
    ],
  },
  {
    ref: "category:batch",
    name: "Batch",
    description: "Batch overview",
    documents: [
      { ref: "document:batch/a.md", path: "a.md", migration_status: "pending" },
      { ref: "document:batch/b.md", path: "b.md", migration_status: "pending" },
      {
        ref: "document:batch/c.md",
        path: "c.md",
        migration_status: "settled",
      },
      { ref: "document:batch/d.md", path: "d.md", migration_status: "pending" },
    ],
  },
  {
    ref: "category:legacy",
    name: "Legacy",
    description: "Legacy overview",
    documents: [
      {
        ref: "document:legacy/old.md",
        path: "old.md",
        migration_status: "retired",
      },
      {
        ref: "document:legacy/new.md",
        path: "new.md",
        migration_status: "pending",
      },
    ],
  },
];

afterEach(() => {
  cleanup();
  sessionStorage.clear();
  window.history.replaceState(null, "", "/");
  vi.unstubAllGlobals();
});

function setup(
  initialRef?: string,
  readDocument?: (ref: string) => Promise<Response>,
  options: {
    permissions?: string[];
    projectType?: string;
    freezes?: unknown[];
    preview?: (refs: string[]) => Response | Promise<Response>;
    migrationResult?: (ref: string) => Response | Promise<Response>;
    obligations?: unknown[];
  } = {},
) {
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
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/projects") {
        return Response.json([
          {
            id: "default",
            name: "Default",
            type: options.projectType ?? "warehouse",
            status: "active",
            permissions: options.permissions ?? [
              "discovery.manage",
              "knowledge.edit",
            ],
            my_role: "member",
          },
        ]);
      }
      if (url.pathname === "/api/v1/categories")
        return Response.json(categories);
      if (url.pathname.endsWith("/category-freezes"))
        return Response.json({ categories: options.freezes ?? [] });
      if (url.pathname.endsWith("/migrate-documents/preview")) {
        const body = JSON.parse(String(init?.body ?? "{}")) as {
          document_refs?: string[];
        };
        if (options.preview) return options.preview(body.document_refs ?? []);
        return Response.json({
          selected: body.document_refs ?? [],
          closure: [],
          excluded_frozen: [],
          skipped: [],
          estimated_obligations: null,
          truncated: false,
        });
      }
      if (
        url.pathname.endsWith("/migrate-documents") &&
        init?.method === "POST"
      ) {
        const body = JSON.parse(String(init.body ?? "{}")) as {
          document_refs?: string[];
        };
        return Response.json({
          accepted: body.document_refs ?? [],
          skipped: [],
          task_id: "task-new",
        });
      }
      if (/\/migrate-documents\/task-new$/.test(url.pathname)) {
        return Response.json({
          task_id: "task-new",
          status: "completed",
          progress: { processed: 1, total: 1 },
          failed: [],
          truncated: false,
          snapshot_id: null,
          error: null,
        });
      }
      if (url.pathname === "/api/v1/document") {
        const ref = url.searchParams.get("doc_id")!;
        if (readDocument) return readDocument(ref);
        return documentResponse(ref);
      }
      if (
        url.pathname === "/api/v1/projects/default/documents/migration-result"
      ) {
        if (options.migrationResult)
          return options.migrationResult(url.searchParams.get("doc_ref") ?? "");
        return new Response(null, { status: 404 });
      }
      if (/^\/api\/v1\/migrations\/[^/]+\/obligations$/.test(url.pathname))
        return Response.json(options.obligations ?? []);
      return Response.json([]);
    }),
  );
  return render(
    <ZonePage
      zone="documents"
      token="token"
      project="default"
      messages={messages}
      initialRef={initialRef}
      onProjectChange={() => {}}
      navigate={() => {}}
    />,
  );
}

function documentResponse(ref: string) {
  return Response.json({
    ref,
    path: ref.slice("document:".length),
    category: ref.split(":")[1].split("/")[0],
    content: "**Document body**",
    generated: false,
  });
}

test("DocumentBrowser switches the list and category overview together", async () => {
  setup();
  const tree = await screen.findByRole("listbox", {
    name: messages.navigationDocuments,
  });
  const finance = await within(tree).findByRole("option", { name: /Finance/ });
  expect(screen.getByRole("button", { name: "first.md" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "budget.md" })).toBeNull();

  fireEvent.click(finance);
  expect(finance.getAttribute("aria-selected")).toBe("true");
  expect(screen.getByText("Finance overview")).toBeTruthy();
  expect(screen.getByRole("button", { name: "budget.md" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "first.md" })).toBeNull();
});

test("CategoryTree displays counts and selects pending documents from another category", async () => {
  setup();
  const tree = await screen.findByRole("listbox", {
    name: messages.navigationDocuments,
  });
  expect(
    await within(tree).findByRole("option", { name: /Policy.*2 篇/ }),
  ).toBeTruthy();
  fireEvent.click(within(tree).getByRole("checkbox", { name: "全选 Finance" }));
  expect(screen.getByText("已选 1 篇")).toBeTruthy();
  fireEvent.click(within(tree).getByRole("option", { name: /Finance/ }));
  expect(
    screen.getByRole<HTMLInputElement>("checkbox", { name: "选择 budget.md" })
      .checked,
  ).toBe(true);
});

test("category select-all only selects pending documents visible after search", async () => {
  setup();
  await screen.findByRole("button", { name: "first.md" });
  const tree = screen.getByRole("listbox", {
    name: messages.navigationDocuments,
  });
  fireEvent.click(within(tree).getByRole("option", { name: /Batch/ }));

  vi.useFakeTimers();
  fireEvent.change(
    screen.getByRole("textbox", { name: messages.searchDocuments }),
    { target: { value: "a.md" } },
  );
  await act(async () => {
    vi.advanceTimersByTime(200);
  });
  expect(screen.queryByRole("button", { name: "b.md" })).toBeNull();

  fireEvent.click(within(tree).getByRole("checkbox", { name: "全选 Batch" }));
  expect(screen.getByText("已选 1 篇")).toBeTruthy();

  fireEvent.change(
    screen.getByRole("textbox", { name: messages.searchDocuments }),
    { target: { value: "" } },
  );
  await act(async () => {
    vi.advanceTimersByTime(200);
  });
  expect(
    screen.getByRole<HTMLInputElement>("checkbox", { name: "选择 a.md" })
      .checked,
  ).toBe(true);
  expect(
    screen.getByRole<HTMLInputElement>("checkbox", { name: "选择 b.md" })
      .checked,
  ).toBe(false);
  expect(
    screen.getByRole<HTMLInputElement>("checkbox", { name: "选择 d.md" })
      .checked,
  ).toBe(false);
  vi.useRealTimers();
});

test("document search echoes input immediately and filters after the debounce", async () => {
  setup();
  const search = await screen.findByRole("textbox", {
    name: messages.searchDocuments,
  });
  await screen.findByRole("button", { name: "first.md" });

  vi.useFakeTimers();
  fireEvent.change(search, { target: { value: "budget" } });
  expect((search as HTMLInputElement).value).toBe("budget");
  expect(screen.getByRole("button", { name: "first.md" })).toBeTruthy();

  await act(async () => {
    vi.advanceTimersByTime(199);
  });
  expect(screen.getByRole("button", { name: "first.md" })).toBeTruthy();

  await act(async () => {
    vi.advanceTimersByTime(1);
  });
  expect(screen.queryByRole("button", { name: "first.md" })).toBeNull();
  expect(screen.getByRole("button", { name: "budget.md" })).toBeTruthy();
  vi.useRealTimers();
});

test("DocumentList filters documents by the seven migration statuses", async () => {
  setup();
  await screen.findByRole("button", { name: "first.md" });

  fireEvent.click(
    screen.getByRole("checkbox", { name: messages.documentMigrationSettled }),
  );
  expect(screen.queryByRole("button", { name: "second.md" })).toBeNull();
  expect(screen.getByRole("button", { name: "first.md" })).toBeTruthy();

  fireEvent.click(
    screen.getByRole("checkbox", { name: messages.documentMigrationPending }),
  );
  expect(screen.queryByRole("button", { name: "first.md" })).toBeNull();
  expect(screen.getByText(messages.listEmpty)).toBeTruthy();

  fireEvent.click(
    screen.getByRole("checkbox", { name: messages.documentMigrationPending }),
  );
  expect(screen.getByRole("button", { name: "first.md" })).toBeTruthy();
});

test("retired documents are visible in the list and cannot be selected", async () => {
  setup();
  await screen.findByRole("button", { name: "first.md" });
  fireEvent.click(screen.getByRole("option", { name: /Legacy/ }));

  fireEvent.click(
    screen.getByRole("checkbox", { name: messages.documentMigrationPending }),
  );
  expect(screen.queryByRole("button", { name: "new.md" })).toBeNull();

  const row = screen.getByRole<HTMLInputElement>("checkbox", {
    name: "选择 old.md",
  });
  expect(row.disabled).toBe(true);
  expect(
    within(row.closest(".documents-row")!).getByText(
      messages.documentMigrationRetired,
    ),
  ).toBeTruthy();
});

test("DocumentList sorts by path or updated time", async () => {
  setup();
  await screen.findByRole("button", { name: "first.md" });
  fireEvent.click(screen.getByRole("option", { name: /Archive/ }));
  const branch = screen.getByLabelText("Archive 目录");
  const names = () =>
    within(branch)
      .getAllByRole("button")
      .map((button) => button.getAttribute("aria-label"));

  expect(names()).toEqual(["alpha.md", "zulu.md"]);
  fireEvent.click(screen.getByRole("button", { name: "按更新时间" }));
  expect(names()).toEqual(["zulu.md", "alpha.md"]);
});

test("DocumentRow shows updated time, size, section count and last migrated time", async () => {
  setup();
  await screen.findByRole("button", { name: "first.md" });
  const row = screen
    .getByTitle("guides/first.md")
    .closest(".documents-row") as HTMLElement;
  expect(row.querySelector("time")?.getAttribute("datetime")).toBe(
    "2026-01-01T00:00:00Z",
  );
  expect(within(row).getByText("2.0 KB")).toBeTruthy();
  expect(within(row).getByText("3 节")).toBeTruthy();

  const settled = screen
    .getByTitle("second.md")
    .closest(".documents-row") as HTMLElement;
  expect(
    settled.querySelector('time[datetime="2026-06-02T00:00:00Z"]'),
  ).toBeTruthy();
  const migratedAt = messages.documentMigrationLastAt.replace(
    "{time}",
    new Date("2026-06-02T00:00:00Z").toLocaleString(),
  );
  expect(within(settled).getByText(migratedAt)).toBeTruthy();
  const tag = within(settled).getByText(messages.documentMigrationSettled);
  expect(tag.getAttribute("title")).toContain("task-policy-second");
});

test("empty search results offer a clear action", async () => {
  setup();
  await screen.findByRole("button", { name: "first.md" });
  vi.useFakeTimers();
  fireEvent.change(
    screen.getByRole("textbox", { name: messages.searchDocuments }),
    { target: { value: "nothing-matches" } },
  );
  await act(async () => {
    vi.advanceTimersByTime(200);
  });
  expect(screen.getByText(messages.listEmpty)).toBeTruthy();
  expect(document.querySelector(".empty-state")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: messages.clearSearch }));
  expect(screen.getByRole("button", { name: "first.md" })).toBeTruthy();
  vi.useRealTimers();
});

test("shift-click selects the pending range from the last clicked row", async () => {
  setup();
  await screen.findByRole("button", { name: "first.md" });
  fireEvent.click(screen.getByRole("option", { name: /Batch/ }));
  const a = screen.getByRole<HTMLInputElement>("checkbox", {
    name: "选择 a.md",
  });
  const b = screen.getByRole<HTMLInputElement>("checkbox", {
    name: "选择 b.md",
  });
  const c = screen.getByRole<HTMLInputElement>("checkbox", {
    name: "选择 c.md",
  });
  const d = screen.getByRole<HTMLInputElement>("checkbox", {
    name: "选择 d.md",
  });

  fireEvent.click(a);
  fireEvent.click(d, { shiftKey: true });
  expect(a.checked).toBe(true);
  expect(b.checked).toBe(true);
  expect(c.checked).toBe(false);
  expect(c.disabled).toBe(true);
  expect(d.checked).toBe(true);
  expect(screen.getByText("已选 3 篇")).toBeTruthy();

  fireEvent.click(a, { shiftKey: true });
  expect(a.checked).toBe(false);
  expect(b.checked).toBe(false);
  expect(d.checked).toBe(false);
  expect(screen.getByText("已选 0 篇")).toBeTruthy();
});

test("DocumentList shows directory rows and lets users select only pending documents", async () => {
  setup();
  const row = await screen.findByRole<HTMLInputElement>("checkbox", {
    name: "选择 guides/first.md",
  });
  expect(screen.getByText("guides")).toBeTruthy();
  expect(
    screen.getByRole<HTMLInputElement>("checkbox", { name: "选择 second.md" })
      .disabled,
  ).toBe(true);
  fireEvent.click(row);
  expect(row.checked).toBe(true);
  expect(screen.getByText("已选 1 篇")).toBeTruthy();
});

test("DocumentReader and its header show the newest document and its Markdown", async () => {
  let finishFirst: (response: Response) => void = () => {};
  const first = new Promise<Response>((resolve) => {
    finishFirst = resolve;
  });
  setup(undefined, async (ref) =>
    ref.endsWith("first.md") ? first : documentResponse(ref),
  );
  fireEvent.click(await screen.findByRole("button", { name: "first.md" }));
  fireEvent.click(screen.getByRole("button", { name: "second.md" }));
  const article = await screen.findByRole("article");
  expect(
    within(article).getByRole("heading", { name: "policy/second.md" }),
  ).toBeTruthy();
  expect(
    within(article).getByText("Document body", { selector: "strong" }),
  ).toBeTruthy();
  await act(async () => {
    finishFirst(documentResponse("document:policy/guides/first.md"));
  });
  expect(
    within(article).getByRole("heading", { name: "policy/second.md" }),
  ).toBeTruthy();
});

test("DocumentReader builds a TOC from headings and scrolls to its anchors", async () => {
  const scrollIntoView = vi.fn();
  Element.prototype.scrollIntoView = scrollIntoView;
  setup(undefined, async (ref) =>
    Response.json({
      ref,
      path: ref.slice("document:".length),
      category: "policy",
      content: "# Overview\n\n## Details\n\n## Overview\n",
      generated: false,
    }),
  );
  fireEvent.click(await screen.findByRole("button", { name: "first.md" }));
  const toc = await screen.findByRole("navigation", {
    name: messages.documentToc,
  });
  const links = within(toc).getAllByRole("link");
  expect(links.map((link) => link.textContent)).toEqual([
    "Overview",
    "Details",
    "Overview",
  ]);
  const duplicateId = links[2].getAttribute("href")!.slice(1);
  expect(duplicateId).toBe("overview-2");
  expect(document.getElementById(duplicateId)).toBeTruthy();

  fireEvent.click(links[2]);
  expect(scrollIntoView).toHaveBeenCalledTimes(1);
});

test("MigrationBar opens confirmation and can clear the shared selection", async () => {
  setup();
  const row = await screen.findByRole<HTMLInputElement>("checkbox", {
    name: "选择 guides/first.md",
  });
  fireEvent.click(row);
  fireEvent.click(
    screen.getByRole("button", { name: messages.documentsMigrate }),
  );
  const dialog = await screen.findByRole("dialog");
  expect(
    within(dialog).getByText(messages.documentsMigrateDescription),
  ).toBeTruthy();
  fireEvent.click(within(dialog).getByRole("button", { name: /取\s*消/ }));
  fireEvent.click(
    screen.getByRole("button", { name: messages.documentsClearSelection }),
  );
  expect(row.checked).toBe(false);
  expect(screen.getByText("已选 0 篇")).toBeTruthy();
});

test("collapsing the category tree leaves the current list and selection available", async () => {
  setup();
  const row = await screen.findByRole<HTMLInputElement>("checkbox", {
    name: "选择 guides/first.md",
  });
  fireEvent.click(row);
  const toggle = screen.getByRole("button", { name: "收起分类树" });
  expect(toggle.getAttribute("aria-expanded")).toBe("true");

  fireEvent.click(toggle);
  expect(
    screen.queryByRole("listbox", { name: messages.navigationDocuments }),
  ).toBeNull();
  expect(row.checked).toBe(true);
  expect(screen.getByText("已选 1 篇")).toBeTruthy();

  const expand = screen.getByRole("button", { name: "展开分类树" });
  expect(expand.getAttribute("aria-expanded")).toBe("false");
  fireEvent.click(expand);
  expect(
    screen
      .getByRole("option", { name: /Policy/ })
      .getAttribute("aria-selected"),
  ).toBe("true");
});

test("returning to the document list clears the reader and preserves migration selection", async () => {
  setup("document:finance/budget.md");
  expect(
    await screen.findByRole("heading", { name: "finance/budget.md" }),
  ).toBeTruthy();
  const back = screen.getByRole("button", { name: "返回文档列表" });
  fireEvent.click(back);

  expect(screen.queryByRole("article")).toBeNull();
  const row = screen.getByRole<HTMLInputElement>("checkbox", {
    name: "选择 budget.md",
  });
  fireEvent.click(row);
  fireEvent.click(screen.getByRole("button", { name: "budget.md" }));
  expect(
    await screen.findByRole("heading", { name: "finance/budget.md" }),
  ).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "返回文档列表" }));
  expect(row.checked).toBe(true);
});

test("selected documents expand into a grouped panel with remove and clear", async () => {
  setup();
  const tree = await screen.findByRole("listbox", {
    name: messages.navigationDocuments,
  });
  fireEvent.click(
    await within(tree).findByRole("checkbox", { name: "全选 Finance" }),
  );
  fireEvent.click(within(tree).getByRole("checkbox", { name: "全选 Policy" }));
  expect(screen.getByText("已选 2 篇")).toBeTruthy();
  fireEvent.click(within(tree).getByRole("option", { name: /Finance/ }));

  fireEvent.click(screen.getByRole("button", { name: "已选 2 篇" }));
  const panel = await screen.findByRole("region", {
    name: messages.documentsSelectionPanel,
  });
  expect(within(panel).getByText("Policy")).toBeTruthy();
  expect(within(panel).getByText("Finance")).toBeTruthy();
  expect(within(panel).getByText("first.md")).toBeTruthy();
  expect(within(panel).getByText("budget.md")).toBeTruthy();

  fireEvent.click(
    within(panel).getByRole("button", {
      name: messages.documentsRemoveSelected.replace("{name}", "first.md"),
    }),
  );
  expect(within(panel).queryByText("first.md")).toBeNull();
  expect(screen.getByText("已选 1 篇")).toBeTruthy();

  fireEvent.click(
    screen.getByRole("button", {
      name: messages.documentsClearSelection,
    }),
  );
  expect(screen.getByText("已选 0 篇")).toBeTruthy();
  expect(
    screen.queryByRole("region", {
      name: messages.documentsSelectionPanel,
    }),
  ).toBeNull();
});

test("without discovery.manage selection and migration are disabled with a reason", async () => {
  setup(undefined, undefined, { permissions: [] });
  const row = await screen.findByRole<HTMLInputElement>("checkbox", {
    name: "选择 guides/first.md",
  });
  expect(row.disabled).toBe(true);
  expect(
    screen.getByRole<HTMLInputElement>("checkbox", { name: "全选 Policy" })
      .disabled,
  ).toBe(true);
  expect(
    screen.getByRole<HTMLButtonElement>("button", {
      name: messages.documentsMigrate,
    }).disabled,
  ).toBe(true);
  expect(screen.getByText(messages.documentsMigrateNoPermission)).toBeTruthy();
});

test("frozen categories cannot be selected and explain why", async () => {
  setup(undefined, undefined, {
    freezes: [
      {
        category: "policy",
        state: "frozen",
        write_locked: true,
        build: { state: "frozen" },
      },
    ],
  });
  const row = await screen.findByRole<HTMLInputElement>("checkbox", {
    name: "选择 guides/first.md",
  });
  expect(row.disabled).toBe(true);
  expect(
    screen.getByRole<HTMLInputElement>("checkbox", { name: "全选 Policy" })
      .disabled,
  ).toBe(true);
  expect(
    within(row.closest(".documents-row")!).getByText(
      messages.documentsMigrateCategoryFrozen,
    ),
  ).toBeTruthy();
});

test("document projects disable migration and explain why", async () => {
  setup(undefined, undefined, { projectType: "document" });
  const row = await screen.findByRole<HTMLInputElement>("checkbox", {
    name: "选择 guides/first.md",
  });
  expect(row.disabled).toBe(true);
  expect(
    screen.getByRole<HTMLButtonElement>("button", {
      name: messages.documentsMigrate,
    }).disabled,
  ).toBe(true);
  expect(
    screen.getByText(messages.documentsMigrateProjectDisabled),
  ).toBeTruthy();
});

test("migration confirmation shows preview groups, closure details and exclusions", async () => {
  const preview = vi.fn((refs: string[]) =>
    Response.json({
      selected: refs,
      closure: ["document:policy/closure.md"],
      excluded_frozen: ["document:batch/a.md"],
      skipped: [],
      estimated_obligations: 42,
      truncated: false,
    }),
  );
  setup(undefined, undefined, { preview });
  const row = await screen.findByRole<HTMLInputElement>("checkbox", {
    name: "选择 guides/first.md",
  });
  fireEvent.click(row);
  fireEvent.click(
    screen.getByRole("button", { name: messages.documentsMigrate }),
  );
  const dialog = await screen.findByRole("dialog");
  expect(
    await within(dialog).findByText(
      messages.documentsMigratePreviewSelected.replace("{count}", "1"),
    ),
  ).toBeTruthy();
  expect(
    within(dialog).getByText(
      messages.documentsMigratePreviewTitle.replace("{count}", "2"),
    ),
  ).toBeTruthy();
  expect(
    within(dialog).getByText(
      messages.documentsMigratePreviewClosure.replace("{count}", "1"),
    ),
  ).toBeTruthy();
  expect(within(dialog).getByText("document:policy/closure.md")).toBeTruthy();
  expect(
    within(dialog).getByText(
      messages.documentsMigratePreviewEstimate.replace("{count}", "42"),
    ),
  ).toBeTruthy();
  expect(
    within(dialog).getByText(
      messages.documentsMigratePreviewExcluded.replace("{count}", "1"),
    ),
  ).toBeTruthy();
  expect(within(dialog).getByText("document:batch/a.md")).toBeTruthy();
  expect(
    within(dialog).getByText(messages.documentsMigrateDescription),
  ).toBeTruthy();
  expect(preview).toHaveBeenCalledWith(["document:policy/guides/first.md"]);

  fireEvent.click(
    within(dialog).getByRole("button", {
      name: messages.documentsMigrateConfirm,
    }),
  );
  const fetchMock = vi.mocked(fetch);
  await waitFor(() => {
    expect(
      fetchMock.mock.calls.some(
        ([input, init]) =>
          String(input).endsWith("/migrate-documents") &&
          init?.method === "POST",
      ),
    ).toBe(true);
  });
});

test("preview failure falls back to the confirmation dialog with a warning", async () => {
  setup(undefined, undefined, {
    preview: () => Response.json({ detail: "preview failed" }, { status: 500 }),
  });
  const row = await screen.findByRole<HTMLInputElement>("checkbox", {
    name: "选择 guides/first.md",
  });
  fireEvent.click(row);
  fireEvent.click(
    screen.getByRole("button", { name: messages.documentsMigrate }),
  );
  const dialog = await screen.findByRole("dialog");
  expect(
    await within(dialog).findByText(
      messages.documentsMigratePreviewUnavailable,
    ),
  ).toBeTruthy();
  expect(
    within(dialog).getByText(messages.documentsMigrateDescription),
  ).toBeTruthy();
  expect(
    within(dialog).getByRole<HTMLButtonElement>("button", {
      name: messages.documentsMigrateConfirm,
    }).disabled,
  ).toBe(false);
});

test("reader header offers single-document migration with the same confirmation copy", async () => {
  setup();
  fireEvent.click(await screen.findByRole("button", { name: "first.md" }));
  const article = await screen.findByRole("article");
  const migrate = within(article).getByRole<HTMLButtonElement>("button", {
    name: messages.documentsMigrate,
  });
  expect(migrate.disabled).toBe(false);
  fireEvent.click(migrate);
  const dialog = await screen.findByRole("dialog");
  expect(
    within(dialog).getByText(messages.documentsMigrateDescription),
  ).toBeTruthy();
  expect(
    within(dialog).queryByText(
      messages.documentsMigratePreviewSelected.replace("{count}", "1"),
    ),
  ).toBeNull();
});

test("reader single migration is disabled for non-migratable documents", async () => {
  setup();
  fireEvent.click(await screen.findByRole("button", { name: "second.md" }));
  const article = await screen.findByRole("article");
  const migrate = within(article).getByRole<HTMLButtonElement>("button", {
    name: messages.documentsMigrate,
  });
  expect(migrate.disabled).toBe(true);
  expect(migrate.title).toBe(messages.documentMigrationSettled);
});

test("reader single migration is disabled without permission", async () => {
  setup("document:policy/guides/first.md", undefined, { permissions: [] });
  const article = await screen.findByRole("article");
  const migrate = within(article).getByRole<HTMLButtonElement>("button", {
    name: messages.documentsMigrate,
  });
  expect(migrate.disabled).toBe(true);
  expect(migrate.title).toBe(messages.documentsMigrateNoPermission);
});

test("reader single migration is disabled in a frozen category", async () => {
  setup("document:policy/guides/first.md", undefined, {
    freezes: [
      {
        category: "policy",
        state: "frozen",
        write_locked: true,
        build: { state: "frozen" },
      },
    ],
  });
  const article = await screen.findByRole("article");
  const migrate = within(article).getByRole<HTMLButtonElement>("button", {
    name: messages.documentsMigrate,
  });
  expect(migrate.disabled).toBe(true);
  expect(migrate.title).toBe(messages.documentsMigrateCategoryFrozen);
});

const structuredContent = `# 财务
## 经营指标

毛利率应保持在 30% 以上。

净利润率低于 5% 需说明原因。
`;

function structuredDocument(ref: string) {
  return Response.json({
    ref,
    path: ref.slice("document:".length),
    category: "policy",
    content: structuredContent,
    generated: false,
  });
}

test("DocumentReader lists structured results from the latest batch", async () => {
  setup(undefined, async (ref) => structuredDocument(ref), {
    migrationResult: () =>
      Response.json({
        doc_ref: "document:policy/guides/first.md",
        task_id: "task-1",
        snapshot_id: "snapshot-1",
        status: "succeeded",
        finished_at: null,
        obligations: [
          { key: "key-1", category: "finance", status: "unsettled" },
          { key: "key-2", category: "finance", status: "expressed" },
        ],
        concept_refs: ["concept:gross-margin"],
        failure_code: null,
        failure_reason: null,
      }),
    obligations: [
      {
        obligation_key: "key-1",
        doc_ref: "document:policy/guides/first.md",
        statement: "毛利率应保持在 30% 以上。",
        category: "finance",
        status: "unsettled",
      },
      {
        obligation_key: "key-2",
        doc_ref: "document:policy/guides/first.md",
        statement: "净利润率低于 5% 需说明原因。",
        category: "finance",
        status: "expressed",
      },
    ],
  });
  fireEvent.click(await screen.findByRole("button", { name: "first.md" }));
  const article = await screen.findByRole("article");
  expect(
    await within(article).findByText(messages.structuredResultTitle),
  ).toBeTruthy();
  expect(within(article).getByText("concept:gross-margin")).toBeTruthy();
  expect(
    within(article).getByText(
      messages.structuredResultCounts
        .replace("{concepts}", "1")
        .replace("{obligations}", "2"),
    ),
  ).toBeTruthy();
  expect(
    within(article).getByText(messages.structuredResultStatusUnsettled),
  ).toBeTruthy();
  expect(
    within(article).getByRole("button", {
      name: "毛利率应保持在 30% 以上。",
    }),
  ).toBeTruthy();
  expect(
    within(article).getByText(
      `${messages.structuredResultUnsettledSection} (1)`,
    ),
  ).toBeTruthy();
  expect(
    within(article).getByText(messages.structuredResultNoReason),
  ).toBeTruthy();
});

test("DocumentReader focuses the first derived concept from the ontology link", async () => {
  setup(
    undefined,
    async (ref) =>
      Response.json({
        ...(await structuredDocument(ref).json()),
        coexistence: { entries: [], divergent: false },
      }),
    {
      migrationResult: () =>
        Response.json({
          doc_ref: "document:policy/guides/first.md",
          task_id: "task-1",
          snapshot_id: null,
          status: "succeeded",
          finished_at: null,
          obligations: [],
          concept_refs: ["concept:gross-margin", "concept:net-margin"],
          failure_code: null,
          failure_reason: null,
        }),
    },
  );
  fireEvent.click(await screen.findByRole("button", { name: "first.md" }));
  const article = await screen.findByRole("article");
  const link = within(article).getByRole("link", {
    name: messages.documentViewOntology,
  });
  await waitFor(() =>
    expect(link.getAttribute("href")).toBe(
      "/model?project=default&focus=concept%3Agross-margin",
    ),
  );
});

test("clicking an obligation scrolls to and highlights the matching passage", async () => {
  const scrollIntoView = vi.fn();
  Element.prototype.scrollIntoView = scrollIntoView;
  setup(undefined, async (ref) => structuredDocument(ref), {
    migrationResult: () =>
      Response.json({
        doc_ref: "document:policy/guides/first.md",
        task_id: "task-1",
        snapshot_id: "snapshot-1",
        status: "succeeded",
        finished_at: null,
        obligations: [
          { key: "key-1", category: "finance", status: "unsettled" },
        ],
        concept_refs: [],
        failure_code: null,
        failure_reason: null,
      }),
    obligations: [
      {
        obligation_key: "key-1",
        doc_ref: "document:policy/guides/first.md",
        statement: "毛利率应保持在 30% 以上。",
        category: "finance",
        status: "unsettled",
      },
    ],
  });
  fireEvent.click(await screen.findByRole("button", { name: "first.md" }));
  const article = await screen.findByRole("article");
  const button = await within(article).findByRole<HTMLButtonElement>("button", {
    name: "毛利率应保持在 30% 以上。",
  });
  await waitFor(() => expect(button.disabled).toBe(false));
  fireEvent.click(button);
  const paragraph = screen
    .getAllByText("毛利率应保持在 30% 以上。")
    .find((element) => element.tagName === "P");
  expect(scrollIntoView).toHaveBeenCalled();
  expect(paragraph?.style.backgroundColor).not.toBe("");
});

test("obligations without a matching passage stay disabled", async () => {
  setup(undefined, async (ref) => structuredDocument(ref), {
    migrationResult: () =>
      Response.json({
        doc_ref: "document:policy/guides/first.md",
        task_id: "task-1",
        snapshot_id: "snapshot-1",
        status: "succeeded",
        finished_at: null,
        obligations: [
          { key: "key-1", category: "finance", status: "unsettled" },
        ],
        concept_refs: [],
        failure_code: null,
        failure_reason: null,
      }),
    obligations: [
      {
        obligation_key: "key-1",
        doc_ref: "document:policy/guides/first.md",
        statement: "正文里不存在的陈述。",
        category: "finance",
        status: "unsettled",
      },
    ],
  });
  fireEvent.click(await screen.findByRole("button", { name: "first.md" }));
  const article = await screen.findByRole("article");
  const button = await within(article).findByRole<HTMLButtonElement>("button", {
    name: "正文里不存在的陈述。",
  });
  expect(button.disabled).toBe(true);
  expect(button.title).toBe(messages.structuredResultLocateUnavailable);
});

test("DocumentReader guides users to migrate when the document has no batch", async () => {
  setup();
  fireEvent.click(await screen.findByRole("button", { name: "first.md" }));
  const article = await screen.findByRole("article");
  expect(
    await within(article).findByText(messages.structuredResultNone),
  ).toBeTruthy();
  expect(
    within(article).getByText(messages.structuredResultNoneHint),
  ).toBeTruthy();
  expect(
    within(article).getByRole<HTMLButtonElement>("button", {
      name: messages.structuredResultMigrate,
    }).disabled,
  ).toBe(false);
});

test("DocumentReader shows the recorded failure and a retry entry", async () => {
  setup(undefined, async (ref) => structuredDocument(ref), {
    migrationResult: () =>
      Response.json({
        doc_ref: "document:policy/guides/first.md",
        task_id: "task-1",
        snapshot_id: null,
        status: "failed",
        finished_at: null,
        obligations: [],
        concept_refs: [],
        failure_code: "migration_failed",
        failure_reason: "解析失败",
      }),
  });
  fireEvent.click(await screen.findByRole("button", { name: "first.md" }));
  const article = await screen.findByRole("article");
  expect(await within(article).findByText("解析失败")).toBeTruthy();
  expect(
    within(article).getByText(
      messages.structuredResultFailureCode.replace(
        "{code}",
        "migration_failed",
      ),
    ),
  ).toBeTruthy();
  expect(
    within(article).getByRole<HTMLButtonElement>("button", {
      name: messages.structuredResultMigrate,
    }).disabled,
  ).toBe(false);
});

test("DocumentReader consumes the anchor parameter and highlights its heading", async () => {
  const scrollIntoView = vi.fn();
  Element.prototype.scrollIntoView = scrollIntoView;
  window.history.replaceState(
    null,
    "",
    "/documents/policy/guides/first.md?project=default&anchor=details",
  );
  setup("document:policy/guides/first.md", async (ref) =>
    Response.json({
      ref,
      path: ref.slice("document:".length),
      category: "policy",
      content: "# Overview\n\n## Details\n\nBody text\n",
      generated: false,
    }),
  );
  await screen.findByRole("heading", { name: "Details" });
  await waitFor(() => expect(scrollIntoView).toHaveBeenCalled());
  expect(
    screen.getByRole("heading", { name: "Details" }).style.backgroundColor,
  ).not.toBe("");
});

test("document deep links carry the anchor query", () => {
  expect(
    hrefFor("document:policy/fin.md", {
      project: "default",
      anchor: "经营指标",
    }),
  ).toBe(
    "/documents/policy/fin.md?project=default&anchor=%E7%BB%8F%E8%90%A5%E6%8C%87%E6%A0%87",
  );
});
