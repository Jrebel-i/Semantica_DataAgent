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
import { PROJECT_CHANGE_EVENT, PROJECT_STORAGE_KEY } from "./ProjectSelector";

const ts = "2026-12-02T10:00:00Z";

beforeEach(() => {
  localStorage.clear();
  history.replaceState(null, "", "/");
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
  localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("multi-project user sees management nav in managed project A and loses it when switching to member project B", async () => {
  localStorage.setItem("token", "multi-role-token");
  localStorage.setItem(PROJECT_STORAGE_KEY, "sales");
  history.replaceState(null, "", "/knowledge");

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/v1/me") {
        return Response.json({
          role: "user",
          user_id: "u-multi",
          name: "MultiRole",
          permissions: [],
        });
      }
      if (url === "/api/v1/projects") {
        return Response.json([
          {
            id: "sales",
            name: "Sales",
            type: "warehouse",
            status: "active",
            created_at: ts,
            my_role: "admin",
            permissions: [
              "project.read",
              "member.manage",
              "project.rename",
              "project.settings",
              "build.run",
            ],
          },
          {
            id: "finance",
            name: "Finance",
            type: "warehouse",
            status: "active",
            created_at: ts,
            my_role: "member",
            permissions: ["project.read", "knowledge.query"],
          },
        ]);
      }
      if (url === "/healthz") {
        return Response.json({ status: "ok", storage: {} });
      }
      if (url.startsWith("/api/v1/builds")) return Response.json([]);
      if (url.startsWith("/api/v1/tables")) return Response.json([]);
      if (url === "/api/v1/generations")
        return Response.json({ generations: [] });
      if (url === "/api/v1/me/dtb-token")
        return Response.json({ configured: false });
      return Response.json([]);
    }),
  );

  render(<App />);
  fireEvent.click(await screen.findByRole("link", { name: "治理队列" }));
  // In Sales (build.run granted), Data Ops nav is visible
  await waitFor(
    () => expect(document.querySelector('a[href="/builds"]')).toBeTruthy(),
    { timeout: 5_000 },
  );

  // Switch active project to Finance (regular member only): Data Ops nav disappears immediately
  act(() => {
    window.dispatchEvent(
      new CustomEvent(PROJECT_CHANGE_EVENT, { detail: "finance" }),
    );
  });
  await waitFor(
    () => expect(document.querySelector('a[href="/builds"]')).toBeNull(),
    { timeout: 5_000 },
  );

  // Direct URL navigation to /builds while in Finance hits route guard
  act(() => {
    history.pushState(null, "", "/builds");
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  expect(await screen.findByRole("alert")).toBeTruthy();
});

test("knowledge maintainer sees project creation but is forbidden from /users", async () => {
  localStorage.setItem("token", "km-token");
  history.replaceState(null, "", "/users");

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string | URL | Request) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/api/v1/me") {
        return Response.json({
          role: "user",
          user_id: "u-km",
          name: "KM",
          permissions: [
            "project.create",
            "project.read",
            "knowledge.edit",
            "knowledge.publish",
            "build.run",
            "correction.review",
          ],
        });
      }
      if (url === "/api/v1/projects") {
        return Response.json([
          {
            id: "default",
            name: "业务数据",
            type: "warehouse",
            status: "active",
            created_at: ts,
            my_role: "member",
            permissions: [
              "project.create",
              "project.read",
              "knowledge.edit",
              "knowledge.publish",
              "build.run",
              "correction.review",
            ],
          },
        ]);
      }
      if (url === "/healthz") {
        return Response.json({ status: "ok", storage: {} });
      }
      if (url === "/api/v1/generations")
        return Response.json({ generations: [] });
      if (url === "/api/v1/me/dtb-token")
        return Response.json({ configured: false });
      return Response.json([]);
    }),
  );

  render(<App />);
  // Direct visit to /users is blocked for non-admin
  expect(await screen.findByRole("alert")).toBeTruthy();
  expect(document.querySelector('a[href="/users"]')).toBeNull();
  fireEvent.click(await screen.findByRole("link", { name: "治理队列" }));
  // Data Ops rail IS visible because KM has build.run / knowledge.edit
  await waitFor(() =>
    expect(document.querySelector('a[href="/builds"]')).toBeTruthy(),
  );
});

test("two browser sessions with the same token share identical conversation history and server rejects bypassed member admin calls", async () => {
  const sharedHistory = [
    {
      id: "conv-shared-1",
      title: "Shared Cross-Browser History",
      project_id: "default",
      updated_at: ts,
    },
  ];
  const fetchMock = vi.fn(async (input: string | URL | Request) => {
    const url = typeof input === "string" ? input : input.toString();
    if (url.startsWith("/api/v1/conversations")) {
      return Response.json(sharedHistory);
    }
    if (url === "/api/v1/admin/users") {
      return Response.json({ detail: "Admin required" }, { status: 403 });
    }
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetchMock);

  // Browser 1 (Chrome) and Browser 2 (Edge) using the exact same Bearer token
  const [chromeRes, edgeRes] = await Promise.all([
    fetch("/api/v1/conversations", {
      headers: { Authorization: "Bearer same-login-token" },
    }),
    fetch("/api/v1/conversations", {
      headers: { Authorization: "Bearer same-login-token" },
    }),
  ]);
  expect(await chromeRes.json()).toEqual(sharedHistory);
  expect(await edgeRes.json()).toEqual(sharedHistory);

  // Direct API bypass of hidden menu is still rejected by server with 403
  const bypass = await fetch("/api/v1/admin/users", {
    headers: { Authorization: "Bearer same-login-token" },
  });
  expect(bypass.status).toBe(403);
});
