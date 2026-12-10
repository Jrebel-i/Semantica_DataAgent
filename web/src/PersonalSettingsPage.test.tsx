// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { PersonalSettingsPage } from "./PersonalSettingsPage";
import { getMessages } from "./i18n";

beforeEach(() => {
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
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

test("个人设置页支持个人环境变量 K=V 增删改且仅展示脱敏前后缀", async () => {
  const t = getMessages("zh");
  const envStore = new Map<string, { name: string; masked_preview: string }>();

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url === "/api/v1/me/dtb-token") {
        return Response.json({ configured: false, masked_preview: null });
      }
      if (url === "/api/v1/me/llm-key") {
        return Response.json({ configured: false, masked_preview: null });
      }
      if (url === "/api/v1/me/sa") {
        return Response.json({ configured: false });
      }
      if (url === "/api/v1/me/env-vars" && method === "GET") {
        return Response.json(Array.from(envStore.values()));
      }
      if (url.startsWith("/api/v1/me/env-vars/") && method === "PUT") {
        const name = decodeURIComponent(url.split("/").pop() ?? "");
        const item = { name, masked_preview: "jev-****8899" };
        envStore.set(name, item);
        return Response.json(item);
      }
      if (url.startsWith("/api/v1/me/env-vars/") && method === "DELETE") {
        const name = decodeURIComponent(url.split("/").pop() ?? "");
        envStore.delete(name);
        return new Response(null, { status: 204 });
      }
      return new Response("", { status: 404 });
    }),
  );

  render(
    <PersonalSettingsPage
      token="user-token"
      messages={t}
      language="zh"
      onChangeLanguage={() => undefined}
    />,
  );

  expect(await screen.findByText(t.personalEnvEmpty)).toBeTruthy();
  const keyInput = screen.getByLabelText(t.personalEnvKeyPlaceholder);
  const valInput = screen.getByLabelText(t.personalEnvValuePlaceholder);
  fireEvent.change(keyInput, { target: { value: "JEV_SK" } });
  fireEvent.change(valInput, { target: { value: "jev-secret-8899" } });
  fireEvent.click(screen.getByRole("button", { name: t.personalEnvAdd }));

  expect(await screen.findByText("JEV_SK")).toBeTruthy();
  expect(await screen.findByText("jev-****8899")).toBeTruthy();
  expect(screen.queryByText("jev-secret-8899")).toBeNull();

  const deleteButtons = screen.getAllByRole("button", { name: /删\s*除/ });
  const envDeleteBtn = deleteButtons[deleteButtons.length - 1];
  fireEvent.click(envDeleteBtn);
  await waitFor(() => expect(screen.queryByText("JEV_SK")).toBeNull());
}, 15_000);

test("个人设置页支持绑定与清空个人大模型 SK 且不回显明文", async () => {
  const t = getMessages("zh");
  let llmConfigured = false;
  let savedKey = "";

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url === "/api/v1/me/dtb-token") {
        return Response.json({
          configured: true,
          masked_preview: "dev-****9012",
        });
      }
      if (url === "/api/v1/me/llm-key" && method === "GET") {
        return Response.json({
          configured: llmConfigured,
          masked_preview: llmConfigured ? "sk-p****-123" : null,
        });
      }
      if (url === "/api/v1/me/llm-key" && method === "PUT") {
        const body = JSON.parse(String(init?.body)) as { api_key: string };
        savedKey = body.api_key;
        llmConfigured = Boolean(body.api_key);
        return Response.json({
          configured: llmConfigured,
          masked_preview: llmConfigured ? "sk-p****-123" : null,
        });
      }
      if (url === "/api/v1/me/env-vars" && method === "GET") {
        return Response.json([]);
      }
      if (url.startsWith("/api/v1/me/env-vars/") && method === "PUT") {
        const name = decodeURIComponent(url.split("/").pop() ?? "");
        return Response.json({ name, masked_preview: "jev-****8899" });
      }
      if (url.startsWith("/api/v1/me/env-vars/") && method === "DELETE") {
        return new Response(null, { status: 204 });
      }
      if (url === "/api/v1/projects") {
        return Response.json([]);
      }
      return new Response("", { status: 404 });
    }),
  );

  render(
    <PersonalSettingsPage
      token="user-token"
      messages={t}
      language="zh"
      onChangeLanguage={() => undefined}
    />,
  );

  const llmInput = (await screen.findByLabelText(t.llmKey)) as HTMLInputElement;
  fireEvent.change(llmInput, { target: { value: "sk-personal-secret-123" } });
  const saveButtons = screen.getAllByRole("button", { name: t.saveSettings });
  fireEvent.click(saveButtons[1]);

  await waitFor(() => expect(savedKey).toBe("sk-personal-secret-123"));
  await waitFor(() => expect(llmInput.value).toBe(""));
  expect(screen.queryByText("sk-personal-secret-123")).toBeNull();
  expect(await screen.findByText("dev-****9012")).toBeTruthy();
  expect(await screen.findByText("sk-p****-123")).toBeTruthy();

  const deleteButtons = screen.getAllByRole("button", { name: /删\s*除/ });
  await waitFor(() => {
    expect((deleteButtons[1] as HTMLButtonElement).disabled).toBe(false);
    expect(deleteButtons[1].className).not.toContain("ant-btn-loading");
  });
  fireEvent.click(deleteButtons[1]);
  await waitFor(() => expect(savedKey).toBe(""));
}, 15_000);

test("manages 1:1 personal SA and admin password change", async () => {
  let saConfigured = false;
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (url === "/api/v1/me/dtb-token") {
        return Response.json({ configured: false, masked_preview: null });
      }
      if (url === "/api/v1/me/llm-key") {
        return Response.json({ configured: false, masked_preview: null });
      }
      if (url === "/api/v1/me/env-vars") {
        return Response.json([]);
      }
      if (url === "/api/v1/projects") {
        return Response.json([]);
      }
      if (url === "/api/v1/me/sa" && method === "GET") {
        return Response.json({ configured: saConfigured });
      }
      if (url === "/api/v1/me/sa" && method === "POST") {
        saConfigured = true;
        return Response.json(
          {
            configured: true,
            id: "sa-1",
            token: "sda_sa_generated_once",
            masked_preview: "sda_sa_gener...once",
            created_at: "2026-12-08T10:00:00Z",
            last_used_at: null,
          },
          { status: 201 },
        );
      }
      if (url === "/api/v1/me/sa" && method === "DELETE") {
        saConfigured = false;
        return new Response(null, { status: 204 });
      }
      if (url === "/api/v1/auth/admin/password" && method === "PUT") {
        return new Response(null, { status: 204 });
      }
      return new Response(null, { status: 404 });
    },
  );
  vi.stubGlobal("fetch", fetcher);

  render(
    <PersonalSettingsPage
      token="admin-token"
      messages={getMessages("zh")}
      language="zh"
      role="admin"
      onChangeLanguage={() => {}}
    />,
  );

  fireEvent.click(await screen.findByRole("button", { name: "生成个人 SA" }));
  expect(await screen.findByText("sda_sa_generated_once")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "吊销 SA" }));
  expect(await screen.findByText("个人 SA 已吊销")).toBeTruthy();

  fireEvent.change(screen.getByLabelText("原密码"), {
    target: { value: "OldPass123!" },
  });
  fireEvent.change(screen.getByLabelText("新密码"), {
    target: { value: "NewPass123!" },
  });
  fireEvent.change(screen.getByLabelText("确认新密码"), {
    target: { value: "NewPass123!" },
  });
  fireEvent.click(screen.getByRole("button", { name: "修改密码" }));
  expect(await screen.findByText("管理员密码已更新")).toBeTruthy();
});
