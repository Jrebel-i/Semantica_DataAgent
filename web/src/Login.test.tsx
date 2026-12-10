// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { Login } from "./Login";
import { getMessages } from "./i18n";

beforeEach(() => {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: vi.fn((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("renders DingTalk login, admin password login, and token fallback", async () => {
  const onLogin = vi.fn();
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/auth/status") {
        return Response.json({
          dingtalk_enabled: true,
          admin_password_configured: true,
        });
      }
      if (url === "/api/v1/auth/admin/login" && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as {
          username: string;
          password: string;
        };
        if (body.username === "admin" && body.password === "Secret123!") {
          return Response.json({
            token: "sda_sess_admin_ok",
            user_id: "u-admin",
            name: "initial admin",
            role: "admin",
            expires_at: "2026-12-15T00:00:00Z",
          });
        }
        return Response.json({ detail: "用户名或密码错误" }, { status: 401 });
      }
      return new Response(null, { status: 404 });
    },
  );
  vi.stubGlobal("fetch", fetcher);

  render(<Login messages={getMessages("zh")} onLogin={onLogin} />);

  expect(
    await screen.findByRole("button", { name: "钉钉扫码登录" }),
  ).toBeTruthy();

  fireEvent.change(screen.getByLabelText("管理员密码"), {
    target: { value: "WrongPass" },
  });
  fireEvent.click(screen.getByRole("button", { name: /管理员进入/ }));
  expect(await screen.findByText("用户名或密码错误")).toBeTruthy();
  expect(onLogin).not.toHaveBeenCalled();

  const submitBtn = await screen.findByRole("button", { name: /管理员进入/ });
  fireEvent.change(screen.getByLabelText("管理员密码"), {
    target: { value: "Secret123!" },
  });
  fireEvent.click(submitBtn);
  await waitFor(() =>
    expect(onLogin).toHaveBeenCalledWith("sda_sess_admin_ok"),
  );
}, 15_000);
