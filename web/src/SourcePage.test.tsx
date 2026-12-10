// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { App } from "./App";
import { SourcePage } from "./SourcePage";
import { getMessages } from "./i18n";

const projects = [
  {
    id: "default",
    name: "业务数据",
    type: "warehouse",
    status: "active",
    created_at: "2026-01-01T00:00:00Z",
    my_role: "admin",
  },
  {
    id: "docs",
    name: "Platform Docs",
    type: "document",
    status: "active",
    created_at: "2026-01-01T00:00:00Z",
    my_role: "admin",
  },
];

const longName = `${"这是一个非常长的文件名".repeat(8)}.md`;
const manyFiles = Array.from(
  { length: 300 },
  (_, index) => `knowledge/架构文档/目录-${index}/document-${index}.md`,
);
manyFiles[299] = `knowledge/架构文档/${longName}`;

beforeEach(() => {
  localStorage.clear();
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    value: () => ({
      matches: false,
      addListener() {},
      removeListener() {},
      addEventListener() {},
      removeEventListener() {},
    }),
  });
  Object.defineProperty(window, "getComputedStyle", {
    configurable: true,
    value: () => ({ getPropertyValue: () => "" }),
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  history.replaceState(null, "", "/");
});

test("shows the Ossie instance scope from the query string", async () => {
  history.replaceState(null, "", "/source?project=default&instance=ossie_shop");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/projects") return Response.json(projects);
      return Response.json([]);
    }),
  );
  render(<SourcePage token="t" messages={getMessages("zh")} />);
  expect(await screen.findByText("实例 ossie_shop 的源文件")).toBeTruthy();
});

test("changing the project switches every source request", async () => {
  const calls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      calls.push(url);
      if (url === "/api/v1/projects") return Response.json(projects);
      return Response.json([]);
    }),
  );
  render(<SourcePage token="t" messages={getMessages("zh")} />);
  expect(await screen.findByText("业务数据")).toBeTruthy();
  fireEvent.mouseDown(screen.getAllByRole("combobox")[0]);
  fireEvent.click(await screen.findByTitle("Platform Docs"));
  await waitFor(() =>
    expect(calls).toContain(
      "/api/v1/source/files?prefix=ossie%2F&prefix=pulls%2F&project=docs",
    ),
  );
  expect(calls).toContain("/api/v1/categories?project=docs");
});

test("browses source history and compares versions", async () => {
  localStorage.setItem("token", "token");
  const fetcher = vi.fn(async (url: string) => {
    if (url === "/api/v1/me") return Response.json({ role: "admin" });
    if (url === "/healthz") return Response.json({});
    if (url === "/api/v1/projects") return Response.json(projects);
    if (url.startsWith("/api/v1/categories")) return Response.json([]);
    if (
      url ===
      "/api/v1/source/files?prefix=ossie%2F&prefix=pulls%2F&project=default"
    )
      return Response.json(["knowledge/sales/a.md"]);
    if (url.startsWith("/api/v1/source/file?"))
      return Response.json({
        path: "knowledge/sales/a.md",
        content: "current content",
      });
    if (url.startsWith("/api/v1/source/history?"))
      return Response.json([
        {
          commit: "a".repeat(40),
          author: "Alice",
          date: "2026-01-01T00:00:00Z",
          message: "first",
        },
        {
          commit: "b".repeat(40),
          author: "Bob",
          date: "2026-01-02T00:00:00Z",
          message: "second",
        },
      ]);
    if (url.startsWith("/api/v1/source/diff?"))
      return Response.json({ diff: "-old\n+new" });
    return new Response(null, { status: 404 });
  });
  vi.stubGlobal("fetch", fetcher);
  render(<App />);
  fireEvent.click(await screen.findByRole("link", { name: "DTB 数据" }));
  fireEvent.click(await screen.findByRole("link", { name: "源文件" }));
  fireEvent.click(await screen.findByRole("button", { name: "a.md" }));
  expect(await screen.findByText("current content")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "源码行号" }));
  expect(await screen.findByText("current content")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "版本历史与比较" }));
  expect((await screen.findAllByText(/Alice/)).length).toBeGreaterThan(0);
  fireEvent.change(screen.getByLabelText("旧版本"), {
    target: { value: "a".repeat(40) },
  });
  fireEvent.change(screen.getByLabelText("新版本"), {
    target: { value: "b".repeat(40) },
  });
  fireEvent.click(screen.getByRole("button", { name: "比较版本" }));
  expect(await screen.findByText("old")).toBeTruthy();
  expect(screen.getByText("new")).toBeTruthy();
  const splitBtn = screen.getByRole("button", { name: "左右对比" });
  const unifiedBtn = screen.getByRole("button", { name: "行内对比" });
  expect(splitBtn.getAttribute("aria-pressed")).toBe("true");
  fireEvent.click(unifiedBtn);
  expect(unifiedBtn.getAttribute("aria-pressed")).toBe("true");
  expect(screen.getByText("new")).toBeTruthy();
  const diffCall = fetcher.mock.calls.find(([url]) =>
    String(url).startsWith("/api/v1/source/diff?"),
  );
  const query = new URLSearchParams(String(diffCall![0]).split("?")[1]);
  expect(query.get("project")).toBe("default");
  expect(query.get("before")).toBe("a".repeat(40));
  expect(query.get("after")).toBe("b".repeat(40));
});

test("allows downloading binary source files", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/api/v1/projects") return Response.json(projects);
      if (
        url ===
        "/api/v1/source/files?prefix=ossie%2F&prefix=pulls%2F&project=default"
      )
        return Response.json(["warehouse/tables.xlsx"]);
      if (url.startsWith("/api/v1/source/file?"))
        return Response.json({
          path: "warehouse/tables.xlsx",
          content: "AP8=",
          encoding: "base64",
        });
      return Response.json([]);
    }),
  );
  render(<SourcePage token="t" messages={getMessages("zh")} />);
  fireEvent.click(await screen.findByRole("button", { name: "tables.xlsx" }));
  const link = await screen.findByRole("link", { name: "下载二进制文件" });
  expect(link.getAttribute("href")).toBe(
    "data:application/octet-stream;base64,AP8=",
  );
  expect(link.getAttribute("download")).toBe("tables.xlsx");
});

const pendingStatus = {
  state: "pending",
  due_in_seconds: 12,
  last_build_id: null,
  source_commit: null,
  serving_commit: null,
  candidate_commit: null,
  candidate_pending: false,
  auto_build: true,
  error: null,
};

test("shows pending source status and the auto build switch", async () => {
  const fetcher = vi.fn(async (url: string) => {
    if (url === "/api/v1/projects") return Response.json(projects);
    if (url.startsWith("/api/v1/categories")) return Response.json([]);
    if (
      url ===
      "/api/v1/source/files?prefix=ossie%2F&prefix=pulls%2F&project=default"
    )
      return Response.json([]);
    if (url.startsWith("/api/v1/projects/default/source-status"))
      return Response.json(pendingStatus);
    if (url.startsWith("/api/v1/projects/default/auto-build"))
      return Response.json({ enabled: true });
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetcher);
  render(<SourcePage token="t" messages={getMessages("zh")} />);

  expect(await screen.findByText("待构建（约 12 秒后开始）")).toBeTruthy();
  const autoBuild = await screen.findByRole("switch", { name: "自动构建" });
  expect((autoBuild as HTMLButtonElement).getAttribute("aria-checked")).toBe(
    "true",
  );
});

test("turning auto build off sends the new setting", async () => {
  const updates: { method?: string; body?: string }[] = [];
  const fetcher = vi.fn(async (url: string, options?: RequestInit) => {
    if (url === "/api/v1/projects") return Response.json(projects);
    if (url.startsWith("/api/v1/categories")) return Response.json([]);
    if (
      url ===
      "/api/v1/source/files?prefix=ossie%2F&prefix=pulls%2F&project=default"
    )
      return Response.json([]);
    if (url.startsWith("/api/v1/projects/default/source-status"))
      return Response.json({ ...pendingStatus, state: "effective" });
    if (url.startsWith("/api/v1/projects/default/auto-build")) {
      if (options?.method === "PUT") {
        updates.push({ method: options.method, body: String(options.body) });
        return Response.json({ enabled: false });
      }
      return Response.json({ enabled: true });
    }
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetcher);
  render(<SourcePage token="t" messages={getMessages("zh")} />);

  fireEvent.click(await screen.findByRole("switch", { name: "自动构建" }));
  await waitFor(() => expect(updates).toHaveLength(1));
  expect(updates[0]).toEqual({
    method: "PUT",
    body: JSON.stringify({ enabled: false }),
  });
});

test("shows the failure reason for a failed build", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/api/v1/projects") return Response.json(projects);
      if (url.startsWith("/api/v1/categories")) return Response.json([]);
      if (
        url ===
        "/api/v1/source/files?prefix=ossie%2F&prefix=pulls%2F&project=default"
      )
        return Response.json([]);
      if (url.startsWith("/api/v1/projects/default/source-status"))
        return Response.json({
          ...pendingStatus,
          state: "failed",
          last_build_id: 18,
          source_commit: "a1b2c3d4e5",
          serving_commit: "a1b2c3d4e5",
          due_in_seconds: null,
          error: "维度值读取失败",
        });
      if (url.startsWith("/api/v1/projects/default/auto-build"))
        return Response.json({ enabled: true });
      return Response.json([]);
    }),
  );
  render(<SourcePage token="t" messages={getMessages("zh")} />);
  expect(await screen.findByText("构建失败：维度值读取失败")).toBeTruthy();
  expect(screen.getByText(/在服版本 a1b2c3d/)).toBeTruthy();
  expect(screen.queryByText("源文件待构建")).toBeNull();
});

test.each(["candidate_ready", "effective"] as const)(
  "shows pending go-live and serving commit with source state %s",
  async (state) => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (url === "/api/v1/projects") return Response.json(projects);
        if (url.includes("/source-status"))
          return Response.json({
            ...pendingStatus,
            state,
            due_in_seconds: null,
            last_build_id: 18,
            source_commit: state === "effective" ? "a1b2c3d4" : "f1f2f3f4",
            serving_commit: "a1b2c3d4",
            candidate_commit: state === "effective" ? "a1b2c3d4" : "f1f2f3f4",
            candidate_pending: true,
          });
        return Response.json([]);
      }),
    );
    render(<SourcePage token="t" messages={getMessages("zh")} />);
    expect(await screen.findByText(/在服版本 a1b2c3d/)).toBeTruthy();
    expect(screen.getAllByText("已构建，待上线")).toHaveLength(
      state === "effective" ? 1 : 2,
    );
    expect(screen.queryByText(/f1f2f3f/)).toBeNull();
  },
);

test("switching to an empty project clears source state and ignores late responses", async () => {
  let complete!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => {
    complete = resolve;
  });
  const fetcher = vi.fn(async (url: string) => {
    if (url === "/api/v1/projects") return Response.json(projects);
    if (url.includes("/default/source-status")) return pending;
    if (url.includes("/docs/source-status"))
      return Response.json({
        ...pendingStatus,
        state: "unknown",
        due_in_seconds: null,
      });
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetcher);
  render(<SourcePage token="t" messages={getMessages("zh")} />);
  fireEvent.mouseDown((await screen.findAllByRole("combobox"))[0]);
  fireEvent.click(await screen.findByTitle("Platform Docs"));
  expect(await screen.findByText("尚未构建")).toBeTruthy();

  await act(async () => {
    complete(
      Response.json({
        ...pendingStatus,
        state: "failed",
        error: "之前项目的错误",
      }),
    );
  });
  expect(screen.getByText("尚未构建知识库")).toBeTruthy();
  expect(screen.queryByText(/之前项目的错误/)).toBeNull();
});

test("polls pending status every three seconds", async () => {
  vi.useFakeTimers();
  try {
    let statusCalls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (url === "/api/v1/projects") return Response.json(projects);
        if (url.startsWith("/api/v1/categories")) return Response.json([]);
        if (
          url ===
          "/api/v1/source/files?prefix=ossie%2F&prefix=pulls%2F&project=default"
        )
          return Response.json([]);
        if (url.startsWith("/api/v1/projects/default/source-status")) {
          statusCalls += 1;
          return Response.json(pendingStatus);
        }
        if (url.startsWith("/api/v1/projects/default/auto-build"))
          return Response.json({ enabled: true });
        return Response.json([]);
      }),
    );
    render(<SourcePage token="t" messages={getMessages("zh")} />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(statusCalls).toBe(1);
    await act(async () => {
      vi.advanceTimersByTime(3000);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(statusCalls).toBe(2);
  } finally {
    vi.useRealTimers();
  }
});

test("supports path filtering and quick incremental build", async () => {
  const builds: Record<string, unknown>[] = [];
  const onNavigateBuilds = vi.fn();

  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, options?: RequestInit) => {
      if (url === "/api/v1/projects") return Response.json(projects);
      if (url.startsWith("/api/v1/categories")) return Response.json([]);
      if (
        url ===
        "/api/v1/source/files?prefix=ossie%2F&prefix=pulls%2F&project=default"
      )
        return Response.json([
          "knowledge/metrics/sales.md",
          "ossie/city_domain.yaml",
          "dimension_values.json",
        ]);
      if (
        url === "/api/v1/builds?project=default" &&
        options?.method === "POST"
      ) {
        builds.push(
          JSON.parse(String(options?.body)) as Record<string, unknown>,
        );
        return Response.json({ id: 99 }, { status: 202 });
      }
      return Response.json([]);
    }),
  );

  render(
    <SourcePage
      token="t"
      messages={getMessages("zh")}
      onNavigateBuilds={onNavigateBuilds}
    />,
  );

  expect(await screen.findByText("city_domain.yaml")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "＋ 上传源文件" })).toBeNull();
  fireEvent.change(screen.getByLabelText("筛选源文件路径"), {
    target: { value: "city_domain" },
  });
  expect(screen.getByText("city_domain.yaml")).toBeTruthy();
  expect(screen.queryByText("sales.md")).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "立即增量构建" }));
  await waitFor(() => expect(builds).toEqual([{ build_type: "incremental" }]));

  fireEvent.click(screen.getByRole("button", { name: "查看构建记录" }));
  expect(onNavigateBuilds).toHaveBeenCalledTimes(1);
});
