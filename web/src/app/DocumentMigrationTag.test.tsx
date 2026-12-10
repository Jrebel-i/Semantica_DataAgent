// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { getMessages } from "../i18n";
import { ZonePage } from "./ZonePage";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("document list and reading header show their migration states", async () => {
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
  const row = {
    ref: "document:policy/a.md",
    path: "a.md",
    coexistence: { entries: [], divergent: false },
    migration_state: "scanned",
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/projects")
        return Response.json([
          {
            id: "default",
            name: "default",
            type: "warehouse",
            status: "active",
            my_role: "member",
          },
        ]);
      if (path === "/api/v1/categories")
        return Response.json([
          {
            ref: "category:policy",
            name: "Policy",
            description: "",
            documents: [
              row,
              { ref: "document:policy/b.md", path: "b.md", migration_state: "settled" },
              { ref: "document:policy/c.md", path: "c.md" },
            ],
          },
        ]);
      if (path.endsWith("/category-freezes"))
        return Response.json({ categories: [] });
      if (path === "/api/v1/document")
        return Response.json({
          ...row,
          category: "Policy",
          content: "Document body",
          generated: false,
          state: { lifecycle: "retired" },
        });
      return Response.json([]);
    }),
  );
  render(
    <ZonePage
      zone="documents"
      token="token"
      messages={getMessages("zh")}
      project="default"
      onProjectChange={() => {}}
      navigate={() => {}}
    />,
  );
  fireEvent.click(await screen.findByRole("option", { name: /Policy/ }));
  expect(screen.getByText("已扫描")).toBeTruthy();
  expect(screen.getByText("已结算")).toBeTruthy();
  expect(screen.getByText("未扫描")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "a.md" }));
  const article = (await screen.findByText("Document body")).closest(
    "article",
  )!;
  expect(within(article).getByText("已废弃")).toBeTruthy();
});
