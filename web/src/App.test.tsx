// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { App } from "./App";
import { getMessages } from "./i18n";
import { clearTableDetailCache } from "./tableDetail";

function conversationFixture(id: string, title: string, question: string) {
  const row = {
    id,
    project_id: "default",
    project_name: "业务数据",
    title,
    agent: "pi",
    provider_id: "provider-1",
    model: "model-1",
    created_at: "2026-11-05T00:00:00Z",
    updated_at: "2026-11-05T00:00:00Z",
    turn_count: 1,
    resumable: true,
    pinned: false,
    archived: false,
  };
  return {
    row,
    detail: {
      ...row,
      turns: [
        {
          id: 1,
          sequence: 1,
          question,
          status: "completed",
          answer: `${title}回答`,
          sql: [],
          citations: [],
          error: null,
          started_at: row.created_at,
          finished_at: row.updated_at,
          events: [],
        },
      ],
    },
  };
}

function conversationAppFetcher(
  rows: { id: string; title: string }[],
  detail: (id: string) => Response | Promise<Response>,
) {
  return vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/api/v1/me") return Response.json({ role: "user" });
    if (url === "/api/v1/agents") return Response.json([]);
    if (url === "/api/v1/providers") return Response.json([]);
    if (url === "/api/v1/assistant-defaults") return Response.json({});
    if (url === "/api/v1/projects")
      return Response.json([
        {
          id: "default",
          name: "业务数据",
          status: "active",
          my_role: "member",
        },
      ]);
    if (url === "/api/v1/conversations") return Response.json(rows);
    if (url === "/api/v1/conversations?archived=true") return Response.json([]);
    const match = url.match(/^\/api\/v1\/conversations\/([^/?]+)$/);
    if (match) return detail(decodeURIComponent(match[1]));
    if (url === "/healthz") return Response.json({});
    return Response.json({});
  });
}

beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  history.replaceState(null, "", "/chat");
  localStorage.clear();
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
  Object.defineProperty(window, "getComputedStyle", {
    value: () => ({ getPropertyValue: () => "" }),
    writable: true,
  });
});
afterEach(() => {
  cleanup();
  clearTableDetailCache();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("sign in and render dependency states", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      url === "/api/v1/auth/admin/login"
        ? Response.json({ token: "token", role: "admin" })
        : url === "/api/v1/me"
          ? Response.json({ role: "admin" })
          : new Response(
              JSON.stringify({
                neo4j: { status: "up", elapsed_ms: 1 },
                milvus: { status: "down", elapsed_ms: 2 },
              }),
              { status: 200 },
            ),
    ),
  );
  render(<App />);
  fireEvent.change(screen.getByLabelText("管理员密码"), {
    target: { value: "AdminPass123" },
  });
  fireEvent.click(screen.getByRole("button", { name: /管理员进入/ }));
  expect(
    await screen.findByText(/neo4j: 正常.*1 ms/, {}, { timeout: 5_000 }),
  ).toBeTruthy();
  expect(screen.getByText(/milvus: 不可用.*2 ms/)).toBeTruthy();
  expect(localStorage.getItem("token")).toBe("token");
});

test("401 returns to login", async () => {
  localStorage.setItem("token", "bad");
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("", { status: 401 })),
  );
  render(<App />);
  expect(await screen.findByText("令牌无效")).toBeTruthy();
  await waitFor(() => expect(localStorage.getItem("token")).toBeNull());
  const zh = getMessages("zh");
  expect(screen.getByLabelText(zh.adminPasswordLabel)).toBeTruthy();
  expect(
    screen.getByRole("button", { name: zh.adminLoginSubmit }),
  ).toBeTruthy();
});

test("language selection persists", () => {
  render(<App />);
  fireEvent.click(screen.getByText("English"));
  expect(screen.getByText("System status")).toBeTruthy();
  expect(localStorage.getItem("language")).toBe("en");
});

test("admin navigation offers user management instead of a separate token page", async () => {
  localStorage.setItem("token", "admin");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      url === "/api/v1/me"
        ? Response.json({ role: "admin" })
        : Response.json({}),
    ),
  );
  render(<App />);
  fireEvent.click(await screen.findByRole("link", { name: "设置" }));
  expect(await screen.findByRole("link", { name: "用户管理" })).toBeTruthy();
  expect(screen.queryByRole("link", { name: "令牌管理" })).toBeNull();
});

test("search debug is accessible from navigation", async () => {
  history.replaceState(null, "", "/chat");
  localStorage.setItem("token", "user");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/api/v1/me") return Response.json({ role: "user" });
      if (
        url.startsWith("/api/v1/categories") ||
        url.startsWith("/api/v1/tables")
      )
        return Response.json([]);
      return Response.json({});
    }),
  );
  const { container } = render(<App />);
  fireEvent.click(await screen.findByRole("link", { name: "治理队列" }));
  expect(container.querySelector(".sub-nav")).toBeNull();
  expect(screen.getByRole("link", { name: "迁移与冻结" })).toBeTruthy();
  expect(screen.getByRole("link", { name: "检索调试" })).toBeTruthy();

  fireEvent.click(screen.getByRole("link", { name: "检索调试" }));
  expect(container.querySelector(".sub-nav")).toBeNull();
  expect(screen.getByRole("heading", { name: "检索调试" })).toBeTruthy();
  expect(screen.getByLabelText("查询内容")).toBeTruthy();
});

test("conversation deep links open the addressed conversation with the current token", async () => {
  const conversation = {
    id: "conv-deep",
    project_id: "default",
    project_name: "业务数据",
    title: "深链接会话",
    agent: "pi",
    provider_id: "provider-1",
    model: "model-1",
    created_at: "2026-11-05T00:00:00Z",
    updated_at: "2026-11-05T00:00:00Z",
    turn_count: 1,
    resumable: true,
    pinned: false,
    archived: false,
  };
  const detail = {
    ...conversation,
    turns: [
      {
        id: 1,
        sequence: 1,
        question: "深链接问题",
        status: "completed",
        answer: "深链接回答",
        sql: [],
        citations: [],
        error: null,
        started_at: conversation.created_at,
        finished_at: conversation.updated_at,
        events: [],
      },
    ],
  };
  history.replaceState(null, "", "/chat/conv-deep");
  localStorage.setItem("token", "deep-token");
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/api/v1/me") return Response.json({ role: "user" });
    if (url === "/api/v1/agents") return Response.json([]);
    if (url === "/api/v1/providers") return Response.json([]);
    if (url === "/api/v1/assistant-defaults") return Response.json({});
    if (url === "/api/v1/projects")
      return Response.json([
        {
          id: "default",
          name: "业务数据",
          status: "active",
          my_role: "member",
        },
      ]);
    if (url === "/api/v1/conversations") return Response.json([conversation]);
    if (url === "/api/v1/conversations?archived=true") return Response.json([]);
    if (url === "/api/v1/conversations/conv-deep") return Response.json(detail);
    if (url === "/healthz") return Response.json({});
    return Response.json({});
  });
  vi.stubGlobal("fetch", fetcher);
  render(<App />);

  expect(
    await screen.findByText("深链接会话", {
      selector: ".chat-header-title strong",
    }),
  ).toBeTruthy();
  expect(await screen.findByText("深链接问题")).toBeTruthy();
  expect(fetcher).toHaveBeenCalledWith(
    "/api/v1/conversations/conv-deep",
    expect.objectContaining({
      headers: { Authorization: "Bearer deep-token" },
      signal: expect.any(AbortSignal),
    }),
  );
  expect(window.location.pathname).toBe("/chat/conv-deep");
  history.replaceState(null, "", "/chat");
});

test("a path-prefixed chat URL is not treated as a supported deep link", async () => {
  const conversation = conversationFixture(
    "conv-prefix",
    "前缀会话",
    "前缀问题",
  );
  history.replaceState(null, "", "/workbench/chat/conv-prefix");
  localStorage.setItem("token", "deep-token");
  const fetcher = conversationAppFetcher([conversation.row], () =>
    Response.json(conversation.detail),
  );
  vi.stubGlobal("fetch", fetcher);

  render(<App />);
  await waitFor(() =>
    expect(fetcher).toHaveBeenCalledWith("/api/v1/me", expect.anything()),
  );

  expect(
    fetcher.mock.calls.some(([input]) =>
      String(input).startsWith("/api/v1/conversations/conv-prefix"),
    ),
  ).toBe(false);
  expect(
    document.querySelector(".chat-page-host")?.hasAttribute("hidden"),
  ).toBe(true);
  expect(screen.queryByText("前缀问题")).toBeNull();
  history.replaceState(null, "", "/chat");
});

test("browser back reopens a deep link after the user selected another conversation", async () => {
  const first = conversationFixture("conv-a", "会话 A", "问题 A");
  const second = conversationFixture("conv-b", "会话 B", "问题 B");
  history.replaceState(null, "", "/chat/conv-a");
  localStorage.setItem("token", "deep-token");
  vi.stubGlobal(
    "fetch",
    conversationAppFetcher([first.row, second.row], (id) =>
      Response.json(id === first.row.id ? first.detail : second.detail),
    ),
  );

  render(<App />);
  expect(
    await screen.findByText("会话 A", {
      selector: ".chat-header-title strong",
    }),
  ).toBeTruthy();

  fireEvent.click(await screen.findByRole("button", { name: "会话 B" }));
  expect(
    await screen.findByText("会话 B", {
      selector: ".chat-header-title strong",
    }),
  ).toBeTruthy();
  expect(window.location.pathname).toBe("/chat/conv-b");

  act(() => window.history.back());

  await waitFor(() => expect(window.location.pathname).toBe("/chat/conv-a"));
  expect(
    await screen.findByText("会话 A", {
      selector: ".chat-header-title strong",
    }),
  ).toBeTruthy();
  expect(await screen.findByText("问题 A")).toBeTruthy();
  expect(screen.queryByText("问题 B")).toBeNull();
  history.replaceState(null, "", "/chat");
});

test("a late conversation response cannot replace the conversation restored by browser back", async () => {
  const first = conversationFixture("conv-a", "会话 A", "问题 A");
  const second = conversationFixture("conv-b", "会话 B", "问题 B");
  let resolveSecond!: (response: Response) => void;
  const secondResponse = new Promise<Response>((resolve) => {
    resolveSecond = resolve;
  });
  history.replaceState(null, "", "/chat/conv-a");
  localStorage.setItem("token", "deep-token");
  vi.stubGlobal(
    "fetch",
    conversationAppFetcher([first.row, second.row], (id) =>
      id === first.row.id ? Response.json(first.detail) : secondResponse,
    ),
  );

  render(<App />);
  expect(
    await screen.findByText("会话 A", {
      selector: ".chat-header-title strong",
    }),
  ).toBeTruthy();

  fireEvent.click(await screen.findByRole("button", { name: "会话 B" }));
  await waitFor(() => expect(window.location.pathname).toBe("/chat/conv-b"));
  act(() => window.history.back());
  await waitFor(() => expect(window.location.pathname).toBe("/chat/conv-a"));

  await act(async () => {
    resolveSecond(Response.json(second.detail));
    await new Promise((resolve) => window.setTimeout(resolve, 0));
  });

  expect(
    screen.getByText("会话 A", { selector: ".chat-header-title strong" }),
  ).toBeTruthy();
  expect(screen.queryByText("问题 B")).toBeNull();
  history.replaceState(null, "", "/chat");
});

test("a rejected stored token does not load a deep link before the login retry", async () => {
  const conversation = conversationFixture(
    "conv-retry",
    "登录重试会话",
    "登录重试问题",
  );
  const detailTokens: string[] = [];
  history.replaceState(null, "", "/chat/conv-retry");
  localStorage.setItem("token", "expired-token");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const authorization =
        (init?.headers as Record<string, string> | undefined)?.Authorization ??
        "";
      if (url === "/api/v1/me") {
        return authorization === "Bearer fresh-token"
          ? Response.json({ role: "user" })
          : new Response("", { status: 401 });
      }
      const match = url.match(/^\/api\/v1\/conversations\/([^/?]+)$/);
      if (match) {
        detailTokens.push(authorization);
        return authorization === "Bearer fresh-token"
          ? Response.json(conversation.detail)
          : new Response("", { status: 401 });
      }
      if (url === "/api/v1/agents") return Response.json([]);
      if (url === "/api/v1/providers") return Response.json([]);
      if (url === "/api/v1/assistant-defaults") return Response.json({});
      if (url === "/api/v1/projects")
        return Response.json([
          {
            id: "default",
            name: "业务数据",
            status: "active",
            my_role: "member",
          },
        ]);
      if (url === "/api/v1/conversations")
        return Response.json([conversation.row]);
      if (url === "/api/v1/conversations?archived=true")
        return Response.json([]);
      if (url === "/healthz") return Response.json({});
      if (url === "/api/v1/auth/admin/login") {
        return Response.json({ token: "fresh-token", role: "admin" });
      }
      return Response.json({});
    }),
  );

  render(<App />);
  expect(
    await screen.findByRole("button", { name: /管理员进入/ }),
  ).toBeTruthy();
  expect(detailTokens).toEqual([]);

  fireEvent.change(screen.getByLabelText("管理员密码"), {
    target: { value: "AdminPass123" },
  });
  fireEvent.click(screen.getByRole("button", { name: /管理员进入/ }));

  expect(
    await screen.findByText("登录重试会话", {
      selector: ".chat-header-title strong",
    }),
  ).toBeTruthy();
  expect(await screen.findByText("登录重试问题")).toBeTruthy();
  expect(detailTokens).toEqual(["Bearer fresh-token"]);
  history.replaceState(null, "", "/chat");
});

test("MCP access page is reachable from navigation", async () => {
  history.replaceState(null, "", "/chat");
  localStorage.setItem("token", "user");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      url === "/api/v1/me"
        ? Response.json({ role: "user" })
        : Response.json({}),
    ),
  );
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "用户菜单" }));
  fireEvent.click(await screen.findByRole("link", { name: "个人设置" }));
  fireEvent.click(await screen.findByRole("link", { name: "MCP 接入" }));
  expect(screen.getByRole("heading", { name: "MCP 接入" })).toBeTruthy();
  expect(screen.getByLabelText("MCP 连接地址")).toBeTruthy();
  history.replaceState(null, "", "/chat");
});

test("user cannot access correction review", async () => {
  localStorage.setItem("token", "reader");
  history.replaceState(null, "", "/corrections");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      url === "/api/v1/me"
        ? Response.json({ role: "user" })
        : Response.json({}),
    ),
  );
  render(<App />);
  expect(await screen.findByText("无权限访问")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "批准" })).toBeNull();
  expect(screen.queryByText("纠错审批")).toBeNull();
});

test("status bar distinguishes knowledge generations by suffix and tooltip", async () => {
  history.replaceState(null, "", "/chat");
  const name = "default_4177a9e7c8a844aa9a889b5166999f";
  localStorage.setItem("token", "admin");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/api/v1/me") return Response.json({ role: "admin" });
      if (url === "/api/v1/generations")
        return Response.json({
          generations: [
            {
              name,
              current: true,
              created_at: "2026-11-07T03:51:00Z",
              source_commit: null,
              counts: {},
            },
            {
              name: "default_4177a9e7c8a844aa9a889b5166999e",
              current: false,
              created_at: null,
              source_commit: null,
              counts: {},
            },
          ],
          source_head: null,
          behind: false,
        });
      return Response.json({});
    }),
  );
  render(<App />);

  const suffix = await screen.findByText(/5166999f/);
  expect(suffix.textContent).toContain("5166999f");
  expect(suffix.textContent).toMatch(/· \d{2}-\d{2} \d{2}:\d{2}/);
  const item = suffix.closest(".status-item");
  expect(item?.getAttribute("title")).toBe(name);
  expect(screen.queryByText(/default_4177a9e7c8a844aa9a…/)).toBeNull();
});

test("status bar is rendered for admins", async () => {
  history.replaceState(null, "", "/chat");
  localStorage.setItem("token", "admin");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/api/v1/me") return Response.json({ role: "admin" });
      return Response.json({});
    }),
  );
  const { container } = render(<App />);
  await screen.findByRole("button", { name: "用户菜单" });
  expect(container.querySelector(".status-bar")).not.toBeNull();
  expect(screen.getByText(/当前代/)).toBeTruthy();
  expect(screen.getByText(/AI Gov Dev Key/)).toBeTruthy();
});

test("status bar is hidden for regular users", async () => {
  history.replaceState(null, "", "/chat");
  localStorage.setItem("token", "user");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/api/v1/me") return Response.json({ role: "user" });
      return Response.json({});
    }),
  );
  const { container } = render(<App />);
  await screen.findByRole("button", { name: "用户菜单" });
  expect(container.querySelector(".status-bar")).toBeNull();
  expect(screen.queryByText(/当前代/)).toBeNull();
  expect(screen.queryByText(/AI Gov Dev Key/)).toBeNull();
});

test("admin opens the projects page from the management menu", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/api/v1/me") return Response.json({ role: "admin" });
      if (url === "/api/v1/projects")
        return Response.json([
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
            created_at: "2026-01-02T00:00:00Z",
            my_role: "admin",
          },
        ]);
      if (url === "/healthz") return Response.json({});
      return Response.json({});
    }),
  );
  localStorage.setItem("token", "admin");
  render(<App />);
  fireEvent.click(await screen.findByRole("link", { name: "项目" }));
  const page = within(document.querySelector(".admin-page") as HTMLElement);
  expect(await page.findByText("Platform Docs")).toBeTruthy();
  expect(page.getByText("数仓型")).toBeTruthy();
  expect(page.getByText("文档型")).toBeTruthy();
  history.replaceState(null, "", "/chat");
});

test("regular users cannot see or open the projects page", async () => {
  history.replaceState(null, "", "/projects");
  localStorage.setItem("token", "user");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      url === "/api/v1/me"
        ? Response.json({ role: "user" })
        : Response.json({}),
    ),
  );
  render(<App />);
  expect(await screen.findByText("无权限访问")).toBeTruthy();
  expect(screen.queryByRole("link", { name: "项目" })).toBeNull();
  history.replaceState(null, "", "/chat");
});

test("ordinary project admins get the project management menu entry", async () => {
  history.replaceState(null, "", "/chat");
  localStorage.setItem("token", "user");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/api/v1/me") return Response.json({ role: "user" });
      if (url === "/api/v1/projects")
        return Response.json([
          {
            id: "alpha",
            name: "Alpha",
            type: "document",
            status: "active",
            created_at: "2026-01-01T00:00:00Z",
            my_role: "admin",
          },
        ]);
      return Response.json({});
    }),
  );
  render(<App />);
  fireEvent.click(await screen.findByRole("link", { name: "项目" }));
  const page = within(document.querySelector(".admin-page") as HTMLElement);
  expect(await page.findByText("Alpha")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "创建项目" })).toBeNull();
  history.replaceState(null, "", "/chat");
});

test("ordinary members see authorized projects and knowledge gaps, not builds or system settings", async () => {
  history.replaceState(null, "", "/chat");
  localStorage.setItem("token", "user");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/api/v1/me") return Response.json({ role: "user" });
      if (url === "/api/v1/projects")
        return Response.json([
          {
            id: "alpha",
            name: "Alpha",
            type: "document",
            status: "active",
            created_at: "2026-01-01T00:00:00Z",
            my_role: "member",
          },
        ]);
      if (
        url.startsWith("/api/v1/categories") ||
        url.startsWith("/api/v1/tables")
      )
        return Response.json([]);
      return Response.json({});
    }),
  );
  render(<App />);
  expect(await screen.findByRole("link", { name: "项目" })).toBeTruthy();
  expect(screen.queryByRole("link", { name: "构建与数据" })).toBeNull();
  fireEvent.click(screen.getByRole("link", { name: "治理队列" }));
  expect(await screen.findByRole("link", { name: "检索调试" })).toBeTruthy();
  fireEvent.click(screen.getByRole("link", { name: "设置" }));
  expect(screen.queryByRole("link", { name: "Agent 配置" })).toBeNull();
  expect(screen.getByRole("link", { name: "个人设置" })).toBeTruthy();
  history.replaceState(null, "", "/chat");
});

test("settings sub-routes (/config, /agents, /agent-settings, /providers, /agent-runners, /platform) are directly reachable for admin", async () => {
  localStorage.setItem("token", "admin");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/me") return Response.json({ role: "admin" });
      if (url === "/api/v1/agent-runners")
        return Response.json([
          {
            id: "pi",
            display_name: "pi",
            npm_package: "@earendil-works/pi-coding-agent",
            package_version: "1.2.0",
            executable: "pi",
            adapter_id: "pi",
            status_override: null,
            builtin: true,
            cli_deployed: true,
            adapter_registered: true,
            available: true,
            status: "available",
            created_at: "2026-11-25T00:00:00Z",
            updated_at: "2026-11-25T00:00:00Z",
          },
          {
            id: "claude",
            display_name: "Claude",
            npm_package: "@anthropic-ai/claude-code",
            package_version: "2.1.318",
            executable: "claude",
            adapter_id: "claude",
            status_override: null,
            builtin: true,
            cli_deployed: true,
            adapter_registered: true,
            available: true,
            status: "available",
            created_at: "2026-11-25T00:00:00Z",
            updated_at: "2026-11-25T00:00:00Z",
          },
        ]);
      if (url === "/api/v1/agent-profiles")
        return Response.json([
          {
            id: "claude-daily",
            name: "日常助手",
            runner_id: "claude",
            enabled: true,
            is_system_default: true,
            default_provider_id: null,
            default_model: null,
            provider_models: {},
            missing_models: {},
            pending_verification: {},
            runner_available: true,
            version: 1,
            created_at: "2026-11-25T00:00:00Z",
            updated_at: "2026-11-25T00:00:00Z",
          },
        ]);
      if (url === "/api/v1/providers") return Response.json([]);
      if (url === "/api/v1/settings") return Response.json({});
      if (url === "/healthz") return Response.json({});
      return Response.json([]);
    }),
  );

  history.replaceState(null, "", "/agent-runners");
  render(<App />);
  expect(
    await screen.findByRole("heading", { level: 1, name: "Agent 运行器" }),
  ).toBeTruthy();
  const runnersPage = within(
    document.querySelector(".admin-page") as HTMLElement,
  );
  expect(await runnersPage.findByText("Claude")).toBeTruthy();
  expect(
    runnersPage.getByText("@anthropic-ai/claude-code@2.1.318"),
  ).toBeTruthy();

  fireEvent.click(screen.getByRole("link", { name: "Agent 配置" }));
  expect(window.location.pathname).toBe("/agents");
  expect(
    await screen.findByRole("heading", { level: 1, name: "Agent 配置" }),
  ).toBeTruthy();
  expect(await screen.findByText("日常助手")).toBeTruthy();

  fireEvent.click(screen.getByRole("link", { name: "供应商与模型" }));
  expect(window.location.pathname).toBe("/providers");
  expect(
    await screen.findByRole("heading", { level: 1, name: "模型服务配置" }),
  ).toBeTruthy();

  fireEvent.click(screen.getByRole("link", { name: "平台设置" }));
  expect(window.location.pathname).toBe("/platform");
  expect(
    await screen.findByRole("heading", { level: 1, name: "平台设置" }),
  ).toBeTruthy();

  history.replaceState(null, "", "/chat");
});

test("config alias renders AgentProfilesPage and blocks non-admin on /agents, /providers, /agent-runners, /platform", async () => {
  localStorage.setItem("token", "admin");
  history.replaceState(null, "", "/config");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/me") return Response.json({ role: "admin" });
      if (url === "/api/v1/agent-profiles") return Response.json([]);
      if (url === "/api/v1/agent-runners") return Response.json([]);
      if (url === "/api/v1/providers") return Response.json([]);
      return Response.json({});
    }),
  );
  render(<App />);
  expect(
    await screen.findByRole("heading", { level: 1, name: "Agent 配置" }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("heading", { level: 1, name: "平台设置" }),
  ).toBeNull();
  cleanup();

  for (const route of [
    "/agents",
    "/providers",
    "/agent-runners",
    "/platform",
  ]) {
    localStorage.setItem("token", "user");
    history.replaceState(null, "", route);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        if (String(input) === "/api/v1/me")
          return Response.json({ role: "user" });
        return Response.json({});
      }),
    );
    render(<App />);
    expect(await screen.findByText("无权限访问")).toBeTruthy();
    cleanup();
  }
  history.replaceState(null, "", "/chat");
});

test("user cannot access evolution dashboard", async () => {
  localStorage.setItem("token", "reader");
  history.replaceState(null, "", "/evolution");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      url === "/api/v1/me"
        ? Response.json({ role: "user" })
        : Response.json([]),
    ),
  );
  render(<App />);
  expect(await screen.findByText("无权限访问")).toBeTruthy();
  expect(screen.queryByRole("button", { name: /立即演化/ })).toBeNull();
  history.replaceState(null, "", "/chat");
});

test("projectAdmin can open evolution dashboard and navigate to generated proposal", async () => {
  localStorage.setItem("token", "padmin");
  history.replaceState(null, "", "/evolution");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/api/v1/me") return Response.json({ role: "user" });
      if (url === "/api/v1/projects") {
        return Response.json([
          {
            id: "default",
            name: "业务数据",
            type: "warehouse",
            status: "active",
            created_at: "2026-01-01T00:00:00Z",
            my_role: "admin",
          },
        ]);
      }
      if (url === "/api/v1/trace-source-plugins") return Response.json([]);
      if (url === "/api/v1/projects/default/evolution/config") {
        return Response.json({
          project_id: "default",
          enabled: false,
          trace_source_plugin: "langfuse",
          trace_source_parameters: {},
          trace_source_secrets: {},
          configured_secrets: [],
          secret_configured: false,
          schedule_cron: null,
          timezone: "Asia/Shanghai",
          evolution_provider_id: null,
          evolution_model: null,
          max_traces_per_run: 200,
          last_trace_timestamp: null,
          last_triggered_at: null,
          next_run_at: null,
          global_langfuse_configured: false,
        });
      }
      if (url === "/api/v1/projects/default/evolution/runs") {
        return Response.json([
          {
            id: "run-route-1",
            project_id: "default",
            trigger_type: "manual",
            status: "succeeded",
            trace_source_plugin: "langfuse",
            traces_fetched: 3,
            proposals_created: 1,
            duplicates_skipped: 0,
            l1_rejected: 0,
            proposal_ids: ["prop-88"],
            proposal_id: "prop-88",
            window_since: "2026-01-01T00:00:00Z",
            window_until: "2026-01-01T00:01:00Z",
            summary: "生成 1 条待审批纠错提案。",
            error: null,
            created_by: "padmin",
            started_at: "2026-01-01T00:00:00Z",
            finished_at: "2026-01-01T00:01:00Z",
            created_at: "2026-01-01T00:00:00Z",
          },
        ]);
      }
      if (url === "/api/v1/corrections?project=default") {
        return Response.json([
          {
            id: "prop-88",
            target: "semantic_overrides:gmv",
            reason: "跨页跳转验证",
            diff: "-a\n+b",
            patch: "b",
            status: "pending",
            source: "evolution",
            gate_report: {
              passed: true,
              checks: [],
              errors: [],
              provenance: {
                evolution_run_id: "run-route-1",
                round_number: 1,
                signal_kind: "search_detour",
                hypothesis: "路由跳转验证假设",
              },
            },
          },
        ]);
      }
      return Response.json([]);
    }),
  );

  render(<App />);
  fireEvent.click(
    await screen.findByRole("button", { name: "查看产出纠错提案" }),
  );
  expect(await screen.findByText("路由跳转验证假设")).toBeTruthy();
  history.replaceState(null, "", "/chat");
});

test("skills management route is admin-only", async () => {
  localStorage.setItem("token", "valid-token");
  history.replaceState(null, "", "/skills");

  // Non-admin sees forbidden alert
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/me") return Response.json({ role: "user" });
      if (url === "/api/v1/projects") return Response.json([]);
      return Response.json([]);
    }),
  );
  render(<App />);
  expect(await screen.findByText("无权限访问")).toBeTruthy();

  cleanup();
  // Admin loads SkillsPage
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/me") return Response.json({ role: "admin" });
      if (url === "/api/v1/skills") return Response.json([]);
      if (url.startsWith("/api/v1/skills/audit")) return Response.json([]);
      if (url === "/api/v1/projects") return Response.json([]);
      if (url === "/healthz") return Response.json({});
      if (url === "/api/v1/generations")
        return Response.json({ generations: [] });
      if (url === "/api/v1/me/dtb-token")
        return Response.json({ configured: false });
      return Response.json([]);
    }),
  );
  render(<App />);
  expect(
    await screen.findByRole("heading", { level: 1, name: "Skill 管理" }),
  ).toBeTruthy();
  history.replaceState(null, "", "/chat");
});

test("知识治理拆分为独立子导航入口并校验权限", async () => {
  localStorage.setItem("token", "valid-token");
  history.replaceState(null, "", "/evaluations");

  // Non-admin user gets forbidden on /evaluations and /discovery
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/me") return Response.json({ role: "user" });
      if (url === "/api/v1/projects") return Response.json([]);
      return Response.json([]);
    }),
  );
  render(<App />);
  expect(await screen.findByText("无权限访问")).toBeTruthy();
  cleanup();

  // Project admin sees 构建与数据 + 知识治理 two sub-groups and can open /evaluations and /discovery
  history.replaceState(null, "", "/builds");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/me") return Response.json({ role: "admin" });
      if (url === "/api/v1/projects")
        return Response.json([
          {
            id: "default",
            name: "业务数据",
            type: "warehouse",
            status: "active",
            created_at: "2026-01-01T00:00:00Z",
            my_role: "admin",
          },
        ]);
      if (url === "/healthz") return Response.json({});
      if (url === "/api/v1/generations")
        return Response.json({ generations: [] });
      if (url === "/api/v1/me/dtb-token")
        return Response.json({ configured: true });
      if (url.startsWith("/api/v1/projects/default/discovery-config")) {
        return Response.json({
          preset: "doris_audit_log",
          source_table: "__internal_schema.audit_log",
          sql_column: "stmt",
          status_column: "state",
          time_column: "time",
          database_column: "db",
          caller_column: "user",
          dialect_column: null,
          success_statuses: ["OK"],
          lookback_days: 7,
          max_queries: 5000,
          min_frequency: 3,
          max_fk_candidates: 20,
          sample_limit: 1000,
          min_inclusion_ratio: 0.8,
          fetch_timeout_seconds: 125,
          probe_timeout_seconds: 30,
          probe_concurrency: 2,
          provider_id: null,
          model: null,
          presets: {},
        });
      }
      return Response.json([]);
    }),
  );
  const { container } = render(<App />);

  expect(
    (await screen.findAllByRole("link", { name: "治理队列" })).length,
  ).toBeGreaterThan(0);
  expect(screen.getByRole("link", { name: "迁移与冻结" })).toBeTruthy();
  expect(screen.getByRole("link", { name: "评测题集" })).toBeTruthy();
  expect(screen.getByRole("link", { name: "自主演化" })).toBeTruthy();
  expect(screen.getByRole("link", { name: "冷启动发现" })).toBeTruthy();

  fireEvent.click(screen.getByRole("link", { name: "评测题集" }));
  expect(
    await screen.findByRole("heading", { level: 1, name: "评测题集" }),
  ).toBeTruthy();
  expect(container.querySelector(".workbench-crumb")?.textContent).toContain(
    "治理队列 / 评测题集",
  );

  fireEvent.click(screen.getByRole("link", { name: "冷启动发现" }));
  expect(
    await screen.findByRole("heading", { level: 1, name: "冷启动发现" }),
  ).toBeTruthy();
  expect(container.querySelector(".workbench-crumb")?.textContent).toContain(
    "治理队列 / 冷启动发现",
  );
  await waitFor(() =>
    expect(
      (screen.getByLabelText("取数超时（秒）") as HTMLInputElement).value,
    ).toBe("125"),
  );
  history.replaceState(null, "", "/chat");
});

test("新对话提问生成会话后 replaceState 同步为 /chat/<id>，点击新对话回到 /chat", async () => {
  history.replaceState(null, "", "/chat");
  localStorage.setItem("token", "user-token");
  let created = false;
  const createdRow = {
    ...conversationFixture("conv-created-1", "新建问题", "新建回答").row,
    turn_count: 1,
  };
  const createdDetail = conversationFixture(
    "conv-created-1",
    "新建问题",
    "新建回答",
  ).detail;
  const providerFixture = {
    id: "provider-1",
    name: "Local gateway",
    type: "anthropic-messages",
    base_url: "http://127.0.0.1:3425",
    models: ["model-1"],
    has_api_key: false,
    created_at: "2026-11-05T00:00:00Z",
    updated_at: "2026-11-05T00:00:00Z",
  };
  const sseStream = [
    'event: conversation\ndata: {"conversation_id":"conv-created-1","turn_id":1}',
    'event: done\ndata: {"text":"新建回答","sql":[],"citations":[]}',
  ].join("\n\n");

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/me") return Response.json({ role: "user" });
      if (url === "/api/v1/projects")
        return Response.json([
          {
            id: "default",
            name: "业务数据",
            status: "active",
            my_role: "member",
          },
        ]);
      if (url === "/api/v1/agents")
        return Response.json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return Response.json([providerFixture]);
      if (url === "/api/v1/conversations")
        return Response.json(created ? [createdRow] : []);
      if (url === "/api/v1/conversations?archived=true")
        return Response.json([]);
      if (url === "/api/v1/conversations/ask" && init?.method === "POST") {
        created = true;
        return new Response(sseStream, {
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      if (url === "/api/v1/conversations/conv-created-1")
        return Response.json(createdDetail);
      return Response.json({});
    }),
  );

  const replaceSpy = vi.spyOn(history, "replaceState");
  const pushSpy = vi.spyOn(history, "pushState");

  render(<App />);
  const questionInput = (await screen.findByLabelText(
    "问题",
  )) as HTMLTextAreaElement;
  await waitFor(() => {
    fireEvent.change(questionInput, { target: { value: "新建问题" } });
    expect(
      (screen.getByRole("button", { name: /提\s*问/ }) as HTMLButtonElement)
        .disabled,
    ).toBe(false);
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));

  await waitFor(() =>
    expect(window.location.pathname).toBe("/chat/conv-created-1"),
  );
  expect(
    replaceSpy.mock.calls.some(([, , url]) => url === "/chat/conv-created-1"),
  ).toBe(true);
  expect(
    pushSpy.mock.calls.some(([, , url]) => url === "/chat/conv-created-1"),
  ).toBe(false);

  fireEvent.click(screen.getByRole("button", { name: "新对话" }));
  expect(window.location.pathname).toBe("/chat");
  history.replaceState(null, "", "/chat");
});

test("未登录访问 /share/<token> 直接渲染只读分享页，不展示登录框且不请求认证接口", async () => {
  localStorage.clear();
  history.replaceState(null, "", "/share/share-token-123456");
  const requests: { url: string; auth: string | null }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const headers = new Headers(init?.headers);
      requests.push({ url, auth: headers.get("Authorization") });
      if (url === "/api/v1/shared/share-token-123456") {
        return Response.json({
          share_id: "share-token-123456",
          conversation_id: "conv-shared-99",
          title: "订单分享分析",
          project_name: "业务数据",
          model: "model-1",
          created_at: "2026-11-30T00:00:00Z",
          updated_at: "2026-11-30T00:05:00Z",
          shared_at: "2026-11-30T01:00:00Z",
          turns: [
            {
              id: 1,
              sequence: 1,
              question: "请汇总订单数",
              skill_name: null,
              attachments: [
                {
                  name: "report.csv",
                  size: 2048,
                  mime_type: "text/csv",
                  is_image: false,
                },
              ],
              status: "completed",
              answer: "共 42 单。",
              sql: [
                {
                  sql: "SELECT COUNT(*) FROM shop.orders",
                  dialect: "hive",
                },
              ],
              citations: [],
              error: null,
              started_at: "2026-11-30T00:00:00Z",
              finished_at: "2026-11-30T00:01:00Z",
              events: [],
            },
          ],
        });
      }
      return new Response("", { status: 404 });
    }),
  );

  render(<App />);

  expect(await screen.findByText("共 42 单。")).toBeTruthy();
  expect(screen.getByText("订单分享分析")).toBeTruthy();
  expect(screen.getByText("report.csv")).toBeTruthy();
  expect(screen.getByText("SELECT COUNT(*) FROM shop.orders")).toBeTruthy();
  expect(screen.getByText("只读分享")).toBeTruthy();
  expect(screen.queryByLabelText("管理员密码")).toBeNull();
  expect(screen.queryByRole("button", { name: /管理员进入/ })).toBeNull();
  expect(screen.queryByRole("button", { name: "返回工作台" })).toBeNull();

  expect(requests).toEqual([
    { url: "/api/v1/shared/share-token-123456", auth: null },
  ]);
  history.replaceState(null, "", "/chat");
});

test("带前缀的 /workbench/share/<token> 或多段 /share/a/b 不识别为分享页", async () => {
  localStorage.clear();
  for (const invalidPath of [
    "/workbench/share/share-token-123456",
    "/share/a/b",
  ]) {
    history.replaceState(null, "", invalidPath);
    const fetcher = vi.fn(
      async (_input: RequestInfo | URL) => new Response("", { status: 404 }),
    );
    vi.stubGlobal("fetch", fetcher);

    render(<App />);
    expect(screen.getByLabelText("管理员密码")).toBeTruthy();
    expect(
      fetcher.mock.calls.some(([input]) =>
        String(input).startsWith("/api/v1/shared/"),
      ),
    ).toBe(false);
    cleanup();
  }
  history.replaceState(null, "", "/chat");
});

test("未登录访问已撤销或不存在的 /share/<bad> 展示失效提示而非登录框", async () => {
  localStorage.clear();
  history.replaceState(null, "", "/share/revoked-token-1234");
  const requests: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      requests.push(url);
      if (url === "/api/v1/shared/revoked-token-1234") {
        return new Response(JSON.stringify({ detail: "Not found" }), {
          status: 404,
        });
      }
      return Response.json({});
    }),
  );

  render(<App />);

  expect(await screen.findByText("分享链接不存在或已失效")).toBeTruthy();
  expect(screen.queryByLabelText("管理员密码")).toBeNull();
  expect(requests).toEqual(["/api/v1/shared/revoked-token-1234"]);
  history.replaceState(null, "", "/chat");
});

test("已登录访问 /share/<token> 显示返回工作台按钮，点击后回到 /chat", async () => {
  localStorage.setItem("token", "user-token");
  history.replaceState(null, "", "/share/share-token-123456");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/me") return Response.json({ role: "user" });
      if (url === "/api/v1/shared/share-token-123456") {
        return Response.json({
          share_id: "share-token-123456",
          conversation_id: "conv-shared-99",
          title: "订单分享分析",
          project_name: "业务数据",
          model: "model-1",
          created_at: "2026-11-30T00:00:00Z",
          updated_at: "2026-11-30T00:05:00Z",
          shared_at: "2026-11-30T01:00:00Z",
          turns: [],
        });
      }
      if (url === "/api/v1/projects") return Response.json([]);
      if (url === "/api/v1/agents") return Response.json([]);
      if (url === "/api/v1/providers") return Response.json([]);
      if (url === "/api/v1/conversations") return Response.json([]);
      if (url === "/api/v1/conversations?archived=true")
        return Response.json([]);
      return Response.json({});
    }),
  );

  render(<App />);

  const backButton = await screen.findByRole("button", { name: "返回工作台" });
  expect(await screen.findByText("订单分享分析")).toBeTruthy();
  fireEvent.click(backButton);
  expect(window.location.pathname).toBe("/chat");
  expect(await screen.findByRole("button", { name: "新对话" })).toBeTruthy();
  history.replaceState(null, "", "/chat");
});

async function openSelectedCarrierMapping(completeConversation = false) {
  history.replaceState(null, "", "/chat/conv-old");
  localStorage.setItem("token", "user-token");
  const oldConversation = conversationFixture(
    "conv-old",
    "旧会话",
    "旧项目问题",
  );
  const completed = conversationFixture(
    "conv-carrier",
    "承运人会话",
    "各承运人发运量是多少？",
  );
  completed.row.project_id = "retail";
  completed.row.project_name = "零售数据";
  completed.detail.project_id = "retail";
  completed.detail.project_name = "零售数据";
  let created = false;
  const refs = [
    "field:retail.dw.orders.carrier_id",
    "field:retail.dw.shipments.carrier_id",
  ];
  const conceptRefs = ["concept:sales-carrier", "concept:ops-carrier"];
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/me") return Response.json({ role: "user" });
      if (url === "/api/v1/projects")
        return Response.json([
          {
            id: "default",
            name: "业务数据",
            type: "warehouse",
            status: "active",
            my_role: "member",
          },
          {
            id: "retail",
            name: "零售数据",
            type: "warehouse",
            status: "active",
            my_role: "member",
          },
        ]);
      if (url === "/api/v1/conversations")
        return Response.json(
          created
            ? [completed.row, oldConversation.row]
            : [oldConversation.row],
        );
      if (url === "/api/v1/conversations/conv-old")
        return Response.json(oldConversation.detail);
      if (url === "/api/v1/conversations/conv-carrier")
        return Response.json(completed.detail);
      if (url === "/api/v1/agents")
        return Response.json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers")
        return Response.json([
          {
            id: "provider-1",
            name: "Local gateway",
            type: "anthropic-messages",
            base_url: "http://127.0.0.1:3425",
            models: ["model-1"],
            has_api_key: false,
          },
        ]);
      if (url.startsWith("/api/v1/search?"))
        return Response.json(
          refs.map((ref, index) => ({
            ref,
            type: "field",
            name: "carrier_id",
            score: 0.03 - 0.01 * index,
            sources: ["graph"],
            confidence: "low",
            ambiguous: false,
            ambiguity_refs: [],
            concept_matches: [
              {
                name: "承运人",
                concept_ref: conceptRefs[index],
                description: index === 0 ? "销售订单承运商" : "运营发运承运商",
                condition:
                  index === 0
                    ? "order_id IS NOT NULL"
                    : "shipment_id IS NOT NULL",
                is_primary: index === 0,
              },
              ...(index === 1
                ? [
                    {
                      name: "承运人",
                      concept_ref: "concept:dispatch-carrier",
                      description: "调度承运商",
                      condition: null,
                      is_primary: true,
                    },
                  ]
                : []),
            ],
          })),
        );
      if (
        url.startsWith("/api/v1/categories?") ||
        url.startsWith("/api/v1/tables?") ||
        url.startsWith("/api/v1/conversations?")
      )
        return Response.json([]);
      if (url === "/api/v1/conversations/ask" && init?.method === "POST") {
        const conversationEvent =
          completeConversation && !created
            ? 'event: conversation\ndata: {"conversation_id":"conv-carrier","turn_id":1}\n\n'
            : "";
        created ||= completeConversation;
        return new Response(
          conversationEvent +
            'event: done\ndata: {"text":"查询完成","sql":[],"citations":[]}\n\n',
          {
            headers: { "Content-Type": "text/event-stream" },
          },
        );
      }
      return Response.json({});
    },
  );
  vi.stubGlobal("fetch", fetcher);
  render(<App />);
  expect(await screen.findByText("旧项目问题")).toBeTruthy();
  fireEvent.click(screen.getByRole("link", { name: "治理队列" }));
  fireEvent.click(await screen.findByRole("link", { name: "检索调试" }));
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "项目" }));
  fireEvent.click(await screen.findByTitle("零售数据"));
  fireEvent.change(await screen.findByLabelText("查询内容"), {
    target: { value: "承运人" },
  });
  fireEvent.click(screen.getByRole("button", { name: /检\s*索/ }));
  expect(
    await screen.findAllByRole("heading", { name: "业务术语命中" }),
  ).toHaveLength(2);
  for (const text of [
    "运营发运承运商",
    "shipment_id IS NOT NULL",
    refs[1],
    "主映射",
    "非主映射",
  ]) {
    expect(screen.getAllByText(text, { exact: true }).length).toBeGreaterThan(
      0,
    );
  }
  const first = screen.getByRole<HTMLInputElement>("radio", {
    name: /concept:sales-carrier/,
  });
  const second = screen.getByRole<HTMLInputElement>("radio", {
    name: /concept:ops-carrier/,
  });
  const sameField = screen.getByRole<HTMLInputElement>("radio", {
    name: /concept:dispatch-carrier/,
  });
  fireEvent.click(first);
  fireEvent.click(sameField);
  expect(sameField.checked).toBe(true);
  fireEvent.click(second);
  expect(first.checked).toBe(false);
  expect(sameField.checked).toBe(false);
  expect(second.checked).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "按所选口径提问" }));
  expect(location.pathname).toBe("/chat");
  const composer = await screen.findByLabelText<HTMLTextAreaElement>("问题");
  expect(composer.value).toBe("承运人");
  return { composer, fetcher };
}

test.each(["保留", "切换", "切换后返回"])(
  "排名第二的同名概念按 ref 带入问数，项目操作=%s",
  async (projectAction) => {
    const { composer, fetcher } = await openSelectedCarrierMapping();
    if (projectAction !== "保留") {
      await act(async () => {
        window.dispatchEvent(
          new CustomEvent("dataagent:project-change", { detail: "default" }),
        );
      });
    }
    if (projectAction === "切换后返回") {
      await act(async () => {
        window.dispatchEvent(
          new CustomEvent("dataagent:project-change", { detail: "retail" }),
        );
      });
    }
    fireEvent.change(composer, { target: { value: "各承运人发运量是多少？" } });
    const ask = screen.getByRole<HTMLButtonElement>("button", {
      name: /提\s*问/,
    });
    await waitFor(() => expect(ask.disabled).toBe(false));
    fireEvent.click(ask);
    await waitFor(() =>
      expect(fetcher).toHaveBeenCalledWith(
        "/api/v1/conversations/ask",
        expect.any(Object),
      ),
    );
    const request = fetcher.mock.calls.find(
      ([url]) => url === "/api/v1/conversations/ask",
    );
    const payload = JSON.parse(String(request?.[1]?.body));
    expect(payload.project).toBe(
      projectAction === "切换" ? "default" : "retail",
    );
    expect(payload.conversation_id).toBeUndefined();
    expect(payload.question).toBe(
      projectAction !== "保留"
        ? "各承运人发运量是多少？"
        : [
            "澄清选择：请只针对当前问题按所选口径继续回答，不要把它作为全局规则。",
            "问题：各承运人发运量是多少？",
            "选项 id：concept:ops-carrier",
            "选项：承运人 · field:retail.dw.shipments.carrier_id · shipment_id IS NOT NULL",
            "证据：field:retail.dw.shipments.carrier_id",
          ].join("\n"),
    );
  },
);

async function submitQuestion(question: string) {
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: question },
  });
  const ask = screen.getByRole<HTMLButtonElement>("button", {
    name: /提\s*问/,
  });
  await waitFor(() => expect(ask.disabled).toBe(false));
  fireEvent.click(ask);
}

type AskPayload = {
  question: string;
  conversation_id?: string;
};

function conceptAskRequests(
  fetcher: Awaited<ReturnType<typeof openSelectedCarrierMapping>>["fetcher"],
): AskPayload[] {
  return fetcher.mock.calls
    .filter(
      ([url, init]) =>
        url === "/api/v1/conversations/ask" && init?.method === "POST",
    )
    .map(([, init]) => JSON.parse(String(init?.body)) as AskPayload);
}

test("C2 离开对话再返回时保留会话和新草稿，已消费的搜索口径不会再次带入", async () => {
  const { fetcher } = await openSelectedCarrierMapping(true);
  await submitQuestion("各承运人发运量是多少？");
  expect(await screen.findByText("承运人会话回答")).toBeTruthy();
  expect(location.pathname).toBe("/chat/conv-carrier");

  const draft = "把发运量按月汇总";
  fireEvent.change(screen.getByLabelText("问题"), { target: { value: draft } });
  fireEvent.click(screen.getByRole("link", { name: "本体语义" }));
  expect(await screen.findByRole("link", { name: "合并视图" })).toBeTruthy();
  expect(location.pathname).not.toMatch(/^\/chat/);
  act(() => window.history.back());

  await waitFor(() => expect(location.pathname).toBe("/chat/conv-carrier"));
  expect(
    (await screen.findByRole<HTMLTextAreaElement>("textbox", { name: "问题" }))
      .value,
  ).toBe(draft);
  expect(screen.getByText("承运人会话回答")).toBeTruthy();
  expect(screen.queryByText(/已选口径/)).toBeNull();
  await submitQuestion(draft);
  await waitFor(() =>
    expect(conceptAskRequests(fetcher)[1]).toMatchObject({
      question: draft,
      conversation_id: "conv-carrier",
    }),
  );
});

test("C4 按口径首问成功后，同一会话的第二问只提交普通问题", async () => {
  const { fetcher } = await openSelectedCarrierMapping(true);
  expect(screen.getByText(/已选口径/)).toBeTruthy();
  await submitQuestion("各承运人发运量是多少？");
  expect(await screen.findByText("承运人会话回答")).toBeTruthy();
  expect(conceptAskRequests(fetcher)[0].question).toContain(
    "证据：field:retail.dw.shipments.carrier_id",
  );

  const question = "哪些月份的发运量最高？";
  await submitQuestion(question);

  await waitFor(() =>
    expect(conceptAskRequests(fetcher)[1]).toMatchObject({
      question,
      conversation_id: "conv-carrier",
    }),
  );
  expect(screen.queryByText(/已选口径/)).toBeNull();
});

const knowledgeRouteTerm = {
  ref: "concept:retail-orders",
  name: "零售订单",
  description: "订单统计口径",
  source: "overrides",
  maps_to: [],
  metrics: [],
};

test("从带 ref 的合并视图网址直接打开术语详情", async () => {
  history.replaceState(
    null,
    "",
    "/model/effective?ref=concept%3Aretail-orders",
  );
  localStorage.setItem("token", "token");
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), window.location.origin);
    if (url.pathname === "/api/v1/me") return Response.json({ role: "user" });
    if (url.pathname === "/api/v1/projects")
      return Response.json([
        {
          id: "default",
          name: "业务数据",
          type: "warehouse",
          status: "active",
          my_role: "member",
        },
      ]);
    if (url.pathname.startsWith("/api/v1/concepts/"))
      return Response.json(knowledgeRouteTerm);
    if (url.pathname === "/api/v1/concepts")
      return Response.json({ items: [], total: 0 });
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetcher);
  try {
    render(<App />);
    expect(
      await screen.findByRole("heading", { name: "零售订单" }),
    ).toBeTruthy();
    expect(screen.queryByRole("link", { name: "返回原问答" })).toBeNull();
    expect(fetcher).toHaveBeenCalledWith(
      "/api/v1/concepts/concept%3Aretail-orders?project=default",
      expect.any(Object),
    );
  } finally {
    history.replaceState(null, "", "/chat");
  }
});

test("合并视图网址的非法 ref 安全回退到普通视图", async () => {
  history.replaceState(null, "", "/model/effective?ref=javascript%3Aalert(1)");
  localStorage.setItem("token", "token");
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), window.location.origin);
    if (url.pathname === "/api/v1/me") return Response.json({ role: "user" });
    if (url.pathname === "/api/v1/projects")
      return Response.json([
        {
          id: "default",
          name: "业务数据",
          type: "warehouse",
          status: "active",
          my_role: "member",
        },
      ]);
    if (url.pathname === "/api/v1/concepts")
      return Response.json({ items: [], total: 0 });
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetcher);
  try {
    render(<App />);
    expect(await screen.findByText("从左侧选择一张表或一份文档")).toBeTruthy();
    expect(
      fetcher.mock.calls.some(([input]) =>
        String(input).includes("javascript"),
      ),
    ).toBe(false);
  } finally {
    history.replaceState(null, "", "/chat");
  }
});

test.each([
  ["concept:retail-orders", "零售订单", "提出纠错"],
  ["document:metrics/sales.md#营收", "metrics/sales.md", "提出纠错"],
])("从答案引用 %s 打开原项目只读合并视图", async (ref, title, action) => {
  const conversation = conversationFixture(
    "conv-reference",
    "引用知识",
    "营收如何定义？",
  );
  const detail = {
    ...conversation.detail,
    project_id: "retail",
    turns: [
      {
        ...conversation.detail.turns[0],
        question: "上一轮问题",
        citations: [{ ref, type: ref.split(":")[0] }],
      },
      {
        ...conversation.detail.turns[0],
        id: 17,
        sequence: 2,
        citations: [{ ref, type: ref.split(":")[0] }],
      },
    ],
  };
  const table = {
    ref: "table:hive.dw.orders",
    catalog: "hive",
    database: "dw",
    name: "orders",
    fields: [
      { name: "id", type: "bigint", comment: "订单编号", partition: false },
    ],
    documents: [],
  };
  history.replaceState(null, "", "/chat/conv-reference");
  localStorage.setItem("token", "token");
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), window.location.origin);
    switch (url.pathname) {
      case "/api/v1/me":
        return Response.json({ role: "user" });
      case "/api/v1/projects":
        return Response.json(
          ["default", "retail"].map((id) => ({
            id,
            name: id,
            type: "warehouse",
            status: "active",
            my_role: "member",
          })),
        );
      case "/api/v1/conversations":
        return Response.json([{ ...conversation.row, project_id: "retail" }]);
      case "/api/v1/conversations/conv-reference":
        return Response.json(detail);
      case "/api/v1/concepts":
        return Response.json({ items: [], total: 0 });
      case "/api/v1/concepts/concept%3Aretail-orders":
        return Response.json(knowledgeRouteTerm);
      case "/api/v1/tables/dw/orders":
        return Response.json(table);
      case "/api/v1/document":
        if (url.searchParams.get("doc_id") !== "document:metrics/sales.md")
          return new Response(null, { status: 404 });
        return Response.json({
          ref: "document:metrics/sales.md",
          path: "metrics/sales.md",
          content: "营收定义",
          category: "metrics",
          start_line: 1,
          generated: false,
        });
      case "/api/v1/table-lineage":
      case "/api/v1/column-lineage":
        return Response.json({ upstream: [], downstream: [], tasks: [] });
      default:
        return Response.json([]);
    }
  });
  vi.stubGlobal("fetch", fetcher);
  try {
    const view = render(<App />);
    const originalQuestion = await screen.findByText("营收如何定义？");
    const answerTurn = originalQuestion.closest("article")!;
    fireEvent.click(within(answerTurn).getByRole("button", { name: ref }));
    fireEvent.click(
      await screen.findByRole("button", { name: "打开知识详情" }),
    );
    if (ref.startsWith("field:")) {
      // F1 后物理对象归 B 区：field 引用经合并视图转跳数据源区表详情。
      await waitFor(() =>
        expect(window.location.pathname).toBe("/datasource/tables/dw/orders"),
      );
      expect(await screen.findByText("id")).toBeTruthy();
      return;
    }
    expect(window.location.pathname).toBe("/model/effective");
    expect(new URLSearchParams(window.location.search).get("ref")).toBe(ref);
    expect(new URLSearchParams(window.location.search).get("project")).toBe(
      "retail",
    );
    expect(await screen.findByText("三层叠加结果 · 不可编辑")).toBeTruthy();
    expect(await screen.findByRole("heading", { name: title })).toBeTruthy();
    expect(screen.queryByRole("button", { name: action })).toBeNull();
    view.unmount();
    render(<App />);
    fireEvent.click(await screen.findByRole("link", { name: "返回原问答" }));
    expect(window.location.pathname).toBe("/chat/conv-reference");
    expect(window.location.hash).toBe("#turn-17");
    const restoredQuestion = await screen.findByText("营收如何定义？");
    const originalTurn = restoredQuestion.closest("article")!;
    await waitFor(() => expect(document.activeElement).toBe(originalTurn));
    fireEvent.click(within(originalTurn).getByRole("button", { name: ref }));
    fireEvent.click(
      await screen.findByRole("button", { name: "打开知识详情" }),
    );
    expect(await screen.findByRole("heading", { name: title })).toBeTruthy();
    expect(screen.queryByRole("button", { name: action })).toBeNull();
  } finally {
    history.replaceState(null, "", "/chat");
  }
});

function zoneFetcher(projects: unknown[]) {
  return vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/api/v1/me") return Response.json({ role: "user" });
    if (url === "/api/v1/projects") return Response.json(projects);
    if (url === "/healthz") return Response.json({});
    if (url.startsWith("/api/v1/categories")) return Response.json([]);
    if (url.startsWith("/api/v1/tables"))
      return Response.json({ items: [], total: 0, next_cursor: null });
    return Response.json([]);
  });
}

test("本体规范在二级导航中位于合并视图之后并打开独立页面", async () => {
  history.replaceState(null, "", "/model");
  localStorage.setItem("token", "schema-token");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === "/api/v1/me") return Response.json({ role: "user" });
      if (url.pathname === "/api/v1/projects")
        return Response.json([
          {
            id: "default",
            name: "业务数据",
            type: "warehouse",
            status: "active",
            my_role: "member",
          },
        ]);
      if (url.pathname === "/healthz") return Response.json({});
      if (url.pathname === "/api/v1/ontology-graph")
        return Response.json({
          generation: "",
          nodes: [],
          edges: [],
          truncated: false,
          total_nodes: 0,
          hidden_edges: 0,
          focus_found: true,
        });
      if (url.pathname === "/api/v1/settings/ontology-schema")
        return Response.json({
          ontology_template: null,
          semantic_template: null,
        });
      if (url.pathname === "/api/v1/tables")
        return Response.json({ items: [], total: 0, next_cursor: null });
      return Response.json([]);
    }),
  );
  try {
    render(<App />);
    const merged = await screen.findByRole("link", { name: "合并视图" });
    const schema = screen.getByRole("link", { name: "本体规范" });
    expect(schema.getAttribute("href")).toBe("/model/schema");
    expect(
      merged.compareDocumentPosition(schema) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    fireEvent.click(schema);
    expect(window.location.pathname).toBe("/model/schema");
    expect(
      await screen.findByRole("heading", { name: "本体规范" }),
    ).toBeTruthy();
    expect(await screen.findByText("规范尚未配置")).toBeTruthy();
    expect(screen.getByRole("tab", { name: /本体层/ })).toBeTruthy();
    expect(screen.getByRole("tab", { name: /语义层/ })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "本体规范" })).toBeNull();
  } finally {
    history.replaceState(null, "", "/chat");
  }
});

test("layer spine shows the three zones and the merged read-only view", async () => {
  history.replaceState(null, "", "/chat");
  localStorage.setItem("token", "zone-token");
  vi.stubGlobal(
    "fetch",
    zoneFetcher([
      {
        id: "default",
        name: "业务数据",
        type: "warehouse",
        status: "active",
        my_role: "member",
      },
    ]),
  );
  render(<App />);
  expect(await screen.findByRole("link", { name: "本体语义" })).toBeTruthy();
  expect(screen.getByRole("link", { name: "业务文档" })).toBeTruthy();
  expect(screen.getByRole("link", { name: "DTB 数据" })).toBeTruthy();
  const links = Array.from(document.querySelectorAll("a[href]")).filter(
    (link) =>
      ["/chat", "/documents", "/datasource", "/model"].includes(
        link.getAttribute("href") ?? "",
      ),
  );
  expect(links.map((link) => link.getAttribute("href"))).toEqual([
    "/chat",
    "/documents",
    "/datasource",
    "/model",
  ]);
  expect(screen.queryByRole("link", { name: "合并视图" })).toBeNull();
  expect(screen.getByRole("link", { name: "治理队列" })).toBeTruthy();
});

test("迁移记录位于文档区二级导航并打开记录页", async () => {
  history.replaceState(null, "", "/documents");
  localStorage.setItem("token", "records-nav-token");
  vi.stubGlobal(
    "fetch",
    zoneFetcher([
      {
        id: "default",
        name: "业务数据",
        type: "warehouse",
        status: "active",
        my_role: "member",
      },
    ]),
  );
  render(<App />);
  const records = await screen.findByRole("link", { name: "迁移记录" });
  expect(records.getAttribute("href")).toBe("/migration-records");
  fireEvent.click(records);
  await waitFor(() =>
    expect(window.location.pathname).toBe("/migration-records"),
  );
  expect(await screen.findByRole("heading", { name: "迁移记录" })).toBeTruthy();
});

test("document projects disable ontology and datasource with a stated reason", async () => {
  history.replaceState(null, "", "/documents");
  localStorage.setItem("token", "document-zone-token");
  vi.stubGlobal(
    "fetch",
    zoneFetcher([
      {
        id: "default",
        name: "文档项目",
        type: "document",
        status: "active",
        my_role: "member",
      },
    ]),
  );
  render(<App />);
  const ontology = await screen.findByRole("link", { name: "本体语义" });
  await waitFor(() =>
    expect(ontology.getAttribute("aria-disabled")).toBe("true"),
  );
  expect(ontology.getAttribute("title")).toBe(
    "当前是 document 型项目：DTB 数据与本体语义不可用。请切换到数仓型项目，或留在业务文档区。",
  );
  expect(
    screen
      .getByRole("link", { name: "DTB 数据" })
      .getAttribute("aria-disabled"),
  ).toBe("true");
  expect(
    screen
      .getByRole("link", { name: "业务文档" })
      .getAttribute("aria-disabled"),
  ).toBeNull();
});

test("g chords switch zones and slash focuses the zone search", async () => {
  history.replaceState(null, "", "/chat");
  localStorage.setItem("token", "chord-token");
  vi.stubGlobal("fetch", zoneFetcher([]));
  render(<App />);
  fireEvent.keyDown(window, { key: "g" });
  fireEvent.keyDown(window, { key: "2" });
  await waitFor(() => expect(window.location.pathname).toBe("/documents"));
  const search = await screen.findByLabelText("搜索文档");
  expect(document.activeElement).not.toBe(search);
  fireEvent.keyDown(window, { key: "/" });
  expect(document.activeElement).toBe(search);
});

test("the workbench root opens the documents zone", async () => {
  history.replaceState(null, "", "/");
  localStorage.setItem("token", "root-test");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/api/v1/me") return Response.json({});
      return Response.json([]);
    }),
  );
  render(<App />);
  await waitFor(() => expect(window.location.pathname).toBe("/documents"));
});

test("focus deep link lands on the model zone and focuses the engineering graph", async () => {
  history.replaceState(null, "", "/model?focus=concept%3Aorders");
  localStorage.setItem("token", "focus-token");
  const graphRequests: URL[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), window.location.origin);
      if (url.pathname === "/api/v1/me") return Response.json({ role: "user" });
      if (url.pathname === "/api/v1/projects")
        return Response.json([
          {
            id: "default",
            name: "业务数据",
            type: "warehouse",
            status: "active",
            my_role: "member",
          },
        ]);
      if (url.pathname === "/healthz") return Response.json({});
      if (url.pathname === "/api/v1/generations")
        return Response.json({ generations: [] });
      if (url.pathname === "/api/v1/me/dtb-token")
        return Response.json({ configured: false });
      if (url.pathname === "/api/v1/concepts")
        return Response.json({ items: [], total: 0 });
      if (url.pathname === "/api/v1/concepts/concept%3Aorders")
        return Response.json({
          ref: "concept:orders",
          name: "订单",
          source: "ossie",
          maps_to: [],
          documents: [],
          metrics: [],
          mapping_state: "mapped",
          dangling_targets: [],
        });
      if (url.pathname === "/api/v1/ontology-graph") {
        graphRequests.push(url);
        return Response.json({
          generation: "",
          nodes: [],
          edges: [],
          truncated: false,
          total_nodes: 0,
          hidden_edges: 0,
          focus_found: true,
        });
      }
      if (url.pathname === "/api/v1/tables")
        return Response.json({ items: [], total: 0, next_cursor: null });
      return Response.json([]);
    }),
  );
  try {
    render(<App />);
    const drawer = await screen.findByRole("complementary", { name: "详情" });
    expect(await within(drawer).findByText("订单")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "工程视图" }));
    await waitFor(() =>
      expect(
        graphRequests.some(
          (url) => url.searchParams.get("focus") === "concept:orders",
        ),
      ).toBe(true),
    );
  } finally {
    history.replaceState(null, "", "/chat");
  }
});
