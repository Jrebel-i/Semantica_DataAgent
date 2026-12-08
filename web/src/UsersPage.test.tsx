// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { UsersPage } from "./UsersPage";
import { getMessages } from "./i18n";

const ts = "2026-12-02T10:00:00Z";
const originalExecCommand = Object.getOwnPropertyDescriptor(
  document,
  "execCommand",
);

function installCopyEventFallback(result = true) {
  const execCommand = vi.fn(() => {
    const data = new Map<string, string>();
    const event = new Event("copy", { bubbles: true, cancelable: true });
    Object.defineProperty(event, "clipboardData", {
      value: {
        setData: (type: string, value: string) => data.set(type, value),
        getData: (type: string) => data.get(type) ?? "",
      },
    });
    document.dispatchEvent(event);
    return result;
  });
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    value: execCommand,
  });
  return execCommand;
}

async function createUserAndShowToken() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, options?: RequestInit) => {
      if (url === "/api/v1/admin/users" && options?.method === "POST") {
        return Response.json(
          { ...userRow({ id: "u-2", name: "Bob" }), token: "issued-token" },
          { status: 201 },
        );
      }
      if (url === "/api/v1/admin/users") return Response.json([userRow()]);
      if (url === "/api/v1/admin/roles") return Response.json({ roles: [] });
      return Response.json([]);
    }),
  );
  const messages = getMessages("zh");
  render(<UsersPage token="admin" messages={messages} />);
  fireEvent.click(
    await screen.findByRole("button", { name: messages.createUser }),
  );
  fireEvent.change(await screen.findByLabelText("名称"), {
    target: { value: "Bob" },
  });
  fireEvent.click(screen.getByRole("button", { name: messages.create }));
  expect(await screen.findByText("issued-token")).toBeTruthy();
  return messages;
}

function userRow(overrides: Record<string, unknown> = {}) {
  return {
    id: "u-1",
    name: "Alice",
    role: "user",
    status: "active",
    credential_version: 1,
    issued_at: ts,
    last_used_at: null,
    created_at: ts,
    projects: [{ project_id: "default", role: "member" }],
    ...overrides,
  };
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
  if (originalExecCommand) {
    Object.defineProperty(document, "execCommand", originalExecCommand);
  } else {
    delete (document as unknown as Record<string, unknown>).execCommand;
  }
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: undefined,
  });
});

test("creates a user and shows one-time plaintext token with copy", async () => {
  const writeText = vi.fn(async () => undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
  let users = [userRow()];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, options?: RequestInit) => {
      if (url === "/api/v1/admin/users" && options?.method === "POST") {
        const created = userRow({ id: "u-2", name: "Bob" });
        users = [...users, created];
        return Response.json(
          { ...created, token: "one-time-user-token" },
          { status: 201 },
        );
      }
      if (url === "/api/v1/admin/users") return Response.json(users);
      if (url === "/api/v1/admin/roles") return Response.json({ roles: [] });
      if (url === "/api/v1/projects") return Response.json([]);
      return Response.json([]);
    }),
  );

  render(<UsersPage token="admin" messages={getMessages("zh")} />);
  expect(await screen.findByText("Alice")).toBeTruthy();
  expect(screen.getByText("v1")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "创建用户" }));
  fireEvent.change(await screen.findByLabelText("名称"), {
    target: { value: "Bob" },
  });
  fireEvent.click(screen.getByRole("button", { name: "创建" }));

  expect(await screen.findByText("one-time-user-token")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "复制" }));
  await waitFor(() =>
    expect(writeText).toHaveBeenCalledWith("one-time-user-token"),
  );
  fireEvent.click(screen.getByRole("button", { name: "关闭" }));
  await waitFor(() =>
    expect(screen.queryByText("one-time-user-token")).toBeNull(),
  );
});

test("reports a one-time token copy as successful when the fallback copy command succeeds", async () => {
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: undefined,
  });
  const execCommand = installCopyEventFallback();
  const messages = await createUserAndShowToken();
  fireEvent.click(screen.getByRole("button", { name: messages.copy }));
  expect(await screen.findByText(messages.agentProfileCopied)).toBeTruthy();
  expect(screen.queryByText(messages.copyUnverified)).toBeNull();
  expect(execCommand).toHaveBeenCalledWith("copy");
});

test("shows a copy failure when the fallback cannot confirm the write", async () => {
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: undefined,
  });
  installCopyEventFallback(false);
  const messages = await createUserAndShowToken();
  fireEvent.click(screen.getByRole("button", { name: messages.copy }));
  expect(await screen.findByText(messages.copyError)).toBeTruthy();
});

test.skip("handles 409 version conflict on reset-token, refreshes version, and retries", async () => {
  const calls: { url: string; method: string; body?: string }[] = [];
  let serverVersion = 2;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, options?: RequestInit) => {
      const method = options?.method ?? "GET";
      calls.push({ url, method, body: options?.body as string | undefined });
      if (url === "/api/v1/admin/users/u-1/reset-token" && method === "POST") {
        const parsed = JSON.parse(String(options?.body)) as {
          expected_credential_version: number;
        };
        if (parsed.expected_credential_version !== serverVersion) {
          return Response.json(
            { detail: "Credential version conflict" },
            { status: 409 },
          );
        }
        serverVersion += 1;
        return Response.json({
          ...userRow({ credential_version: serverVersion }),
          token: "rotated-v3-secret",
        });
      }
      if (url === "/api/v1/admin/users/u-1") {
        return Response.json(userRow({ credential_version: serverVersion }));
      }
      if (url === "/api/v1/admin/users") {
        return Response.json([userRow({ credential_version: 1 })]);
      }
      if (url === "/api/v1/admin/roles") return Response.json({ roles: [] });
      return Response.json([]);
    }),
  );

  render(<UsersPage token="admin" messages={getMessages("zh")} />);
  fireEvent.click(await screen.findByRole("button", { name: "重置令牌" }));
  fireEvent.click(await screen.findByRole("button", { name: "确认重置令牌" }));

  expect(await screen.findByText(/409 冲突/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "刷新最新版本" }));
  expect(await screen.findByText(/v2/)).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "确认重置令牌" }));
  expect(await screen.findByText("rotated-v3-secret")).toBeTruthy();
  const resetCalls = calls.filter(
    (c) => c.url === "/api/v1/admin/users/u-1/reset-token",
  );
  expect(resetCalls.map((c) => JSON.parse(c.body!))).toEqual([
    { expected_credential_version: 1 },
    { expected_credential_version: 2 },
  ]);
});

test("disables user with 409 guard and restores disabled user with rotated token", async () => {
  let rows = [
    userRow({ id: "u-admin", name: "Admin", role: "admin", status: "active" }),
    userRow({
      id: "u-disabled",
      name: "DisabledUser",
      status: "disabled",
      credential_version: 2,
    }),
  ];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, options?: RequestInit) => {
      if (url === "/api/v1/admin/users/u-admin/disable") {
        return Response.json(
          { detail: "Cannot disable the last active admin user" },
          { status: 409 },
        );
      }
      if (url === "/api/v1/admin/users/u-disabled/restore") {
        rows = rows.map((r) =>
          r.id === "u-disabled"
            ? { ...r, status: "active", credential_version: 3 }
            : r,
        );
        return Response.json({
          ...rows[1],
          token: "restored-fresh-token",
        });
      }
      if (url === "/api/v1/admin/users") return Response.json(rows);
      if (url === "/api/v1/admin/roles") return Response.json({ roles: [] });
      return Response.json([]);
    }),
  );

  render(<UsersPage token="admin" messages={getMessages("zh")} />);
  fireEvent.click(await screen.findByRole("button", { name: "停用" }));
  fireEvent.click(await screen.findByRole("button", { name: "确认停用用户" }));
  expect(
    await screen.findByText("Cannot disable the last active admin user"),
  ).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "恢复启用" }));
  fireEvent.click(
    await screen.findByRole("button", { name: "确认恢复用户并签发新令牌" }),
  );
  expect(await screen.findByText("restored-fresh-token")).toBeTruthy();
});

test("saving platform roles preserves an existing knowledge maintainer binding", async () => {
  const save = vi.fn();
  const t = getMessages("zh");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, options?: RequestInit) => {
      const row = userRow({ platform_role_ids: ["knowledge_maintainer"] });
      if (url === "/api/v1/admin/users/u-1/roles") {
        save(JSON.parse(String(options?.body)));
        return Response.json(row);
      }
      if (url === "/api/v1/admin/users") return Response.json([row]);
      if (url === "/api/v1/admin/roles") {
        return Response.json({
          roles: [
            {
              id: "knowledge_maintainer",
              name: "知识库维护者",
              scope: "platform",
            },
          ],
        });
      }
      return Response.json([]);
    }),
  );
  render(<UsersPage token="admin" messages={t} />);
  fireEvent.click(await screen.findByRole("button", { name: t.platformRoles }));
  fireEvent.click(screen.getByRole("button", { name: t.save }));
  await waitFor(() =>
    expect(save).toHaveBeenCalledWith({ role_ids: ["knowledge_maintainer"] }),
  );
});
