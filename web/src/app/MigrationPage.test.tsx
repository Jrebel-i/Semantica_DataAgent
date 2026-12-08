// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { getMessages } from "../i18n";
import { MigrationPage } from "./MigrationPage";

const messages = getMessages("zh");

const coverage = {
  project_id: "default",
  generation: "gen-701",
  statement_manifest_commit: "fedcba9876543210",
  statement_manifest_version: "2026.12",
  complete_scan_rounds: 2,
  categories: {
    policy: {
      denominator: 10,
      reconciled_statement_ratio: 0.8,
      narrative_limit_exceeded: false,
      counts: { expressed: 8 },
      admission_blockers: ["缺少主键"],
    },
    metrics: {
      denominator: 20,
      reconciled_statement_ratio: 0.5,
      narrative_limit_exceeded: false,
      counts: { expressed: 10 },
      admission_blockers: ["映射未确认"],
    },
  },
};

const matrix = {
  project_id: "default",
  source_head: "abc123def4567890",
  build: { effective_source_commit: "abc123def4567890" },
  categories: [
    {
      category: "policy",
      state: "frozen",
      write_locked: true,
      source_commit: "abc123def4567890",
    },
    {
      category: "metrics",
      state: "structured_authority",
      write_locked: false,
      source_commit: "def456abc1237890",
    },
  ],
};

function baseFetcher(report: unknown = coverage) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    if (url.pathname === "/api/v1/coverage") return Response.json(report);
    if (url.pathname.endsWith("/category-freezes"))
      return Response.json(matrix);
    if (init?.method === "POST") return Response.json({});
    return Response.json([]);
  });
}

function renderPage(
  fetcher: ReturnType<typeof vi.fn>,
  canManageDiscovery = true,
) {
  vi.stubGlobal("fetch", fetcher);
  return render(
    <MigrationPage
      token="token"
      messages={messages}
      project="default"
      onProjectChange={() => {}}
      canManageDiscovery={canManageDiscovery}
      onNavigateInbox={() => {}}
    />,
  );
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
  vi.unstubAllGlobals();
});

describe("MigrationPage", () => {
  test("shows manifest identity, coverage and admission blockers", async () => {
    renderPage(baseFetcher());
    expect(await screen.findByText("fedcba987654")).toBeTruthy();
    expect(screen.getByText(/2026\.12/)).toBeTruthy();
    expect(screen.getByText("gen-701")).toBeTruthy();
    expect(screen.getByText("缺少主键")).toBeTruthy();
    expect(screen.getByText("映射未确认")).toBeTruthy();
    expect(screen.getByText("80%")).toBeTruthy();
    expect(screen.getByText("50%")).toBeTruthy();
  });

  test("freeze and unfreeze post to the freeze API with the rendered source commit", async () => {
    const fetcher = baseFetcher({
      ...coverage,
      categories: {
        ...coverage.categories,
        metrics: {
          ...coverage.categories.metrics,
          admission_blockers: [],
        },
      },
    });
    renderPage(fetcher);
    fireEvent.click(await screen.findByRole("button", { name: /冻\s*结/ }));
    await waitFor(() =>
      expect(
        fetcher.mock.calls.some(([input, init]) => {
          const url = new URL(String(input), "http://localhost");
          return (
            url.pathname.endsWith("/category-freezes/metrics/freeze") &&
            init?.method === "POST" &&
            String(init.body) ===
              JSON.stringify({ source_commit: "def456abc1237890" })
          );
        }),
      ).toBe(true),
    );

    fireEvent.click(await screen.findByRole("button", { name: /解\s*冻/ }));
    await waitFor(() =>
      expect(
        fetcher.mock.calls.some(([input, init]) => {
          const url = new URL(String(input), "http://localhost");
          return (
            url.pathname.endsWith("/category-freezes/policy/unfreeze") &&
            init?.method === "POST"
          );
        }),
      ).toBe(true),
    );
  });

  test("without discovery.manage every mutate control is disabled with a reason", async () => {
    renderPage(baseFetcher(), false);
    const freeze = await screen.findByRole("button", {
      name: /冻\s*结/,
    });
    const unfreeze = screen.getByRole("button", {
      name: /解\s*冻/,
    });
    expect((freeze as HTMLButtonElement).disabled).toBe(true);
    expect((unfreeze as HTMLButtonElement).disabled).toBe(true);
    expect(freeze.getAttribute("title")).toBe(messages.listNoPermission);
    expect(unfreeze.getAttribute("title")).toBe(messages.listNoPermission);
  });

  test("admission blockers disable freezing and explain why", async () => {
    renderPage(baseFetcher());
    const freeze = await screen.findByRole("button", {
      name: /冻\s*结/,
    });
    expect((freeze as HTMLButtonElement).disabled).toBe(true);
    expect(freeze.getAttribute("title")).toBe("映射未确认");
  });
});
