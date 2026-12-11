// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { getMessages } from "../i18n";
import { ZonePage } from "./ZonePage";

afterEach(() => {
  cleanup();
  sessionStorage.clear();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});
const rows = [
  { ref: "document:policy/a.md", path: "a.md" },
  { ref: "document:policy/b.md", path: "b.md" },
  {
    ref: "document:policy/c.md",
    migration_status: "scanned",
    path: "c.md",
    coexistence: { entries: [], divergent: false },
  },
];
function setup(
  handler: (url: string, init?: RequestInit) => Promise<Response>,
  project = "default",
) {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  Object.defineProperty(window, "matchMedia", {
    writable: true,
    value: () => ({
      matches: false,
      addListener() {},
      removeListener() {},
      addEventListener() {},
      removeEventListener() {},
    }),
  });
  const fetchMock = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path.includes("migrate-documents")) return handler(path, init);
      if (path === "/api/v1/projects")
        return Response.json([
          {
            id: "default",
            name: "default",
            type: "warehouse",
            status: "active",
          },
          { id: "other", name: "other", type: "warehouse", status: "active" },
        ]);
      if (path === "/api/v1/categories")
        return Response.json([
          {
            ref: "category:policy",
            name: "Policy",
            description: "",
            documents: rows,
          },
        ]);
      if (path.endsWith("/category-freezes"))
        return Response.json({ categories: [] });
      return Response.json([]);
    },
  );
  vi.stubGlobal("fetch", fetchMock);
  const props = {
    zone: "documents" as const,
    token: "token",
    messages: getMessages("zh"),
    project,
    onProjectChange: () => {},
    navigate: () => {},
  };
  return { ...render(<ZonePage {...props} />), props, fetchMock };
}
async function selectAll() {
  fireEvent.click(await screen.findByRole("option", { name: /Policy/ }));
  fireEvent.click(screen.getByRole("checkbox", { name: "全选 Policy" }));
}
async function confirm() {
  fireEvent.click(screen.getByRole("button", { name: "迁移到本体语义" }));
  fireEvent.click(await screen.findByRole("button", { name: "确认迁移" }));
}
const task = (status: string) => ({
  task_id: "task",
  status,
  progress: { processed: 1, total: 2 },
  error: status === "failed" ? "处理失败" : null,
  truncated: false,
  snapshot_id: null,
});

test("selects only pending documents and clears the action bar", async () => {
  setup(async () => Response.json({}));
  await selectAll();
  expect(screen.getByRole("checkbox", { name: "选择 a.md" })).toHaveProperty(
    "checked",
    true,
  );
  expect(screen.getByRole("checkbox", { name: "选择 c.md" })).toHaveProperty(
    "disabled",
    true,
  );
  expect(screen.getByText(/已选 2 篇/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "取消选择" }));
  expect(screen.queryByText(/已选 2 篇/)).toBeNull();
});

test("posts selected refs, shows skipped and refreshes after completion", async () => {
  let polls = 0;
  const { fetchMock } = setup(async (_path, init) =>
    init?.method === "POST"
      ? Response.json({
          task_id: "task",
          accepted: [rows[0].ref],
          skipped: [rows[1].ref],
        })
      : Response.json(task(++polls === 1 ? "running" : "completed")),
  );
  await selectAll();
  fireEvent.click(screen.getByRole("button", { name: "迁移到本体语义" }));
  const button = await screen.findByRole("button", { name: "确认迁移" });
  vi.useFakeTimers();
  await act(async () => {
    fireEvent.click(button);
  });
  expect(screen.getByText(/跳过的文档/)).toBeTruthy();
  expect(screen.getByText(/document:policy\/b.md：/)).toBeTruthy();
  const post = fetchMock.mock.calls.find(
    ([, init]) => init?.method === "POST",
  )!;
  expect(JSON.parse(String(post[1]?.body))).toEqual({
    document_refs: [rows[0].ref, rows[1].ref],
  });
  expect(screen.getByRole("status").textContent).toContain("running");
  await act(async () => {
    await vi.advanceTimersByTimeAsync(3000);
  });
  vi.useRealTimers();
  expect(screen.getByRole("status").textContent).toContain("completed");
  expect(polls).toBe(2);
  await waitFor(() =>
    expect(
      fetchMock.mock.calls.filter(([url]) =>
        String(url).startsWith("/api/v1/categories?"),
      ).length,
    ).toBeGreaterThan(1),
  );
});

test("shows 422 and task errors", async () => {
  let failure = false;
  setup(async (_path, init) =>
    init?.method === "POST"
      ? failure
        ? Response.json({ task_id: "task", accepted: [], skipped: [] })
        : new Response("", { status: 422 })
      : Response.json(task("failed")),
  );
  await selectAll();
  await confirm();
  expect(await screen.findByText("迁移提交失败 (422)")).toBeTruthy();
  failure = true;
  await confirm();
  expect(await screen.findByText("处理失败")).toBeTruthy();
});

test("ignores old project responses and stops after unmount", async () => {
  let resolve!: (response: Response) => void;
  const { rerender, props, unmount, fetchMock } = setup(async (_path, init) =>
    init?.method === "POST"
      ? Response.json({ task_id: "task", accepted: [], skipped: [] })
      : new Promise<Response>((r) => {
          resolve = r;
        }),
  );
  await selectAll();
  await confirm();
  await waitFor(() => expect(resolve).toBeDefined());
  vi.useFakeTimers();
  rerender(<ZonePage {...props} project="other" />);
  await act(async () => resolve(Response.json(task("failed"))));
  expect(screen.queryByText("处理失败")).toBeNull();
  unmount();
  await vi.advanceTimersByTimeAsync(3100);
  expect(
    fetchMock.mock.calls.filter(([url]) =>
      String(url).endsWith("/migrate-documents/task"),
    ),
  ).toHaveLength(1);
});

test("clears the scheduled poll on unmount", async () => {
  const { unmount, fetchMock } = setup(async (_path, init) =>
    init?.method === "POST"
      ? Response.json({ task_id: "task", accepted: [], skipped: [] })
      : Response.json(task("running")),
  );
  await selectAll();
  fireEvent.click(screen.getByRole("button", { name: "迁移到本体语义" }));
  const button = await screen.findByRole("button", { name: "确认迁移" });
  vi.useFakeTimers();
  await act(async () => {
    fireEvent.click(button);
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
  });
  expect(screen.getByRole("status").textContent).toContain("running");
  unmount();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(6000);
  });
  expect(
    fetchMock.mock.calls.filter(([url]) =>
      String(url).endsWith("/migrate-documents/task"),
    ),
  ).toHaveLength(1);
});

test("文档区英文文案覆盖搜索和迁移确认", async () => {
  const { rerender, props } = setup(async () => Response.json({}));
  rerender(<ZonePage {...props} messages={getMessages("en")} />);
  expect(
    await screen.findByRole("textbox", { name: "Search documents" }),
  ).toBeTruthy();
  fireEvent.click(
    await screen.findByRole("checkbox", { name: "Select all Policy" }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Migrate to ontology" }));
  expect(await screen.findByText("Migrate to semantic layer")).toBeTruthy();
  expect(
    screen.getByRole("button", { name: "Confirm migration" }),
  ).toBeTruthy();
});
test.each([
  [
    "selection_too_many",
    422,
    { roots: 3, limit: 2 },
    "已选 3 篇，超过上限 2 篇",
  ],
  [
    "closure_too_many",
    422,
    { roots: 2, closure: 2, limit: 3 },
    "选择 2 篇，引用闭包带入 2 篇，合计超过上限 3",
  ],
  [
    "document_too_large",
    422,
    {},
    "文档 document:policy/a.md 超过单篇上限，请拆分后再迁移",
  ],
  ["no_readable_generation", 422, {}, "当前没有可读的知识代，请先完成构建"],
  ["storage_unavailable", 503, {}, "存储不可用，请稍后重试"],
  ["permission_denied", 403, {}, "无迁移权限"],
  ["unknown", 409, {}, "迁移提交失败：document:policy/a.md"],
  ["constructor", 409, {}, "迁移提交失败：document:policy/a.md"],
])(
  "shows migration submission error %s",
  async (code, status, counts, message) => {
    setup(async () =>
      Response.json(
        { code, counts, detail: "document:policy/a.md" },
        { status },
      ),
    );
    await selectAll();
    await confirm();
    expect(await screen.findByText(message)).toBeTruthy();
  },
);

test("刷新后恢复项目任务轮询并在完成时清除记录", async () => {
  sessionStorage.setItem("document-migration:default", "task");
  const { fetchMock } = setup(async () => Response.json(task("completed")));
  expect(await screen.findByText(/迁移状态：completed/)).toBeTruthy();
  expect(sessionStorage.getItem("document-migration:default")).toBeNull();
  expect(
    fetchMock.mock.calls.some(([url]) =>
      String(url).endsWith("/migrate-documents/task"),
    ),
  ).toBe(true);
});

test("任务列表展示空态", async () => {
  setup(async () => Response.json({ items: [] }));
  fireEvent.click(await screen.findByRole("button", { name: "迁移任务" }));
  expect(await screen.findByText("暂无迁移任务")).toBeTruthy();
});

test("失败篇目可见并重试后轮询新任务", async () => {
  sessionStorage.setItem("document-migration:default", "task");
  const { fetchMock } = setup(async (path, init) => {
    if (path.endsWith("/retry") && init?.method === "POST")
      return Response.json({ task_id: "retry-task" });
    if (path.endsWith("/retry-task"))
      return Response.json({ ...task("completed"), task_id: "retry-task", failed: [] });
    return Response.json({ ...task("completed_with_errors"), failed: [
      { doc_ref: rows[0].ref, code: "model_invalid", detail: "bad output" },
    ] });
  });
  expect(await screen.findByText(/model_invalid · bad output/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "重试失败篇目" }));
  await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/retry-task"))).toBe(true));
  expect(await screen.findByText(/迁移状态：completed/)).toBeTruthy();
});
