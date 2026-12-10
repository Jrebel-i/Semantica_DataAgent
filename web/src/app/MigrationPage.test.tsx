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
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { getMessages } from "../i18n";
import { MigrationPage } from "./MigrationPage";
import type {
  Adjudication,
  MigrationStatus,
  Obligation,
} from "./migrationStatus";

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
    if (url.pathname.endsWith("/migration-snapshot"))
      return Response.json({ snapshot_id: null });
    if (init?.method === "POST") return Response.json({});
    return Response.json([]);
  });
}

function renderPage(
  fetcher: ReturnType<typeof vi.fn>,
  canManageDiscovery = true,
) {
  vi.stubGlobal("fetch", fetcher);
  return render(page("default", canManageDiscovery));
}

function page(project: string, canManageDiscovery = true) {
  return (
    <MigrationPage
      token="token"
      messages={messages}
      project={project}
      onProjectChange={() => {}}
      canManageDiscovery={canManageDiscovery}
      onNavigateInbox={() => {}}
    />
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
  vi.stubGlobal("matchMedia", () => ({
    matches: false,
    addListener() {},
    removeListener() {},
    addEventListener() {},
    removeEventListener() {},
  }));
  const originalGetComputedStyle = window.getComputedStyle;
  vi.stubGlobal("getComputedStyle", (element: Element) =>
    originalGetComputedStyle(element),
  );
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

    const unfreeze = await screen.findByRole<HTMLButtonElement>("button", {
      name: /解\s*冻/,
    });
    await waitFor(() => expect(unfreeze.disabled).toBe(false));
    fireEvent.click(unfreeze);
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

function inventory(count: number, name = "warehouse"): Obligation[] {
  return Array.from({ length: count }, (_, index) => {
    const path = name + "-" + String(index).padStart(4, "0");
    return {
      category: "sales",
      doc_ref: "document:sales/" + path + ".md",
      obligation_key: (index + 1).toString(16).padStart(64, "0"),
      status: "expressed",
      resolved_by: null,
      statement: "订单金额以支付金额为准 " + path,
      unit_ref: "chunk:sales/" + path + ":0",
      can_confirm: true,
      review: null,
    };
  });
}

function snapshotStatus(
  rows: Obligation[],
  id = "a".repeat(32),
): MigrationStatus {
  const generation = "scan_generation";
  const missing = rows.filter(({ status }) => status === "unsettled");
  const bound = rows.filter(({ resolved_by }) => resolved_by !== null).length;
  return {
    snapshot_id: id,
    generation,
    snapshot_hash: "b".repeat(64),
    parent_snapshot: null,
    run_id: "c".repeat(32),
    next_page:
      missing.length > 0
        ? Math.floor((rows.length - missing.length) / 20)
        : null,
    snapshot_rescan_required: false,
    overall: missing.length > 0 ? "scanning" : "scanned",
    read_decision: {
      generation,
      mode: "hybrid",
      source_doc_readable: true,
      reason: "non_exclusive",
      category_state: null,
    },
    categories: [
      {
        category: "sales",
        scope: "snapshot",
        input: {
          total: rows.length,
          by_kind: { chunk: rows.length },
          by_scan_state: {
            done: rows.length - missing.length,
            pending: missing.length,
          },
          missing_units: missing.map(({ doc_ref, unit_ref }) => [
            doc_ref,
            unit_ref,
          ]),
          unscanned_reasons: missing.length > 0 ? ["missing_unit"] : [],
        },
        obligations: {
          total: rows.length,
          settled: rows.length - missing.length,
          unsettled: missing.length,
        },
        effective: {
          total: rows.length - bound,
          expressed: rows.length - missing.length - bound,
          unexpressed: missing.length,
        },
        adjudications: { terminal: bound, empty_category: 0, hash_semantic: 0 },
        status: {
          scan_complete: missing.length === 0,
          all_expressed: missing.length === 0,
          all_settled: missing.length === 0,
          empty_category: false,
          freeze_state: "frozen",
          admitted: missing.length === 0,
        },
        blockers:
          missing.length > 0
            ? ["completion_incomplete", "unscanned_or_incomplete"]
            : [],
      },
    ],
  };
}

function snapshotFetcher(
  status: MigrationStatus,
  rows: Obligation[],
  adjudications: Adjudication[] = [],
) {
  const base = baseFetcher();
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    if (url.pathname.endsWith("/migration-snapshot"))
      return Response.json({ snapshot_id: status.snapshot_id });
    if (url.pathname.endsWith("/status")) return Response.json(status);
    if (url.pathname.endsWith("/obligations")) return Response.json(rows);
    if (init?.method === "POST" && url.pathname.endsWith("/adjudications"))
      return Response.json(
        { detail: "Active adjudication already exists" },
        { status: 409 },
      );
    if (url.pathname.endsWith("/adjudications"))
      return Response.json(adjudications);
    if (url.pathname.endsWith("/reviews")) {
      rows[0].review = {
        conclusion: "rejected",
        evidence: JSON.parse(String(init?.body)).evidence,
      };
      rows[0].status = "unsettled";
    }
    return base(input, init);
  });
}

describe("migration workspace", () => {
  test("shows first-page failure and retries the migration snapshot lookup", async () => {
    const base = baseFetcher();
    let fail = true;
    renderPage(
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        if (fail && String(input).endsWith("/migration-snapshot"))
          return Promise.resolve(Response.json({}, { status: 503 }));
        return base(input, init);
      }),
    );

    expect(await screen.findByText(messages.listFirstPageFailed)).toBeTruthy();
    expect(screen.queryByText(messages.listEmpty)).toBeNull();
    expect(screen.queryByText(messages.migrationNoSnapshot)).toBeNull();
    fail = false;
    fireEvent.click(screen.getByRole("button", { name: messages.listRetry }));
    expect(await screen.findByText(messages.migrationNoSnapshot)).toBeTruthy();
  });

  test("shows an empty page after successful reads with no categories or snapshot", async () => {
    renderPage(
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input);
        if (path.includes("/coverage?"))
          return Response.json({ ...coverage, categories: {} });
        if (path.endsWith("/category-freezes"))
          return Response.json({ ...matrix, categories: [] });
        if (path.endsWith("/migration-snapshot"))
          return Response.json({ snapshot_id: null });
        return Response.json([]);
      }),
    );
    expect(await screen.findByText(messages.listEmpty)).toBeTruthy();
    expect(screen.queryByText(messages.listFirstPageFailed)).toBeNull();
    expect(
      screen.queryByRole("button", { name: messages.migrationRestart }),
    ).toBeNull();
  });

  test("clears project data and ignores a late response after switching projects", async () => {
    const old = inventory(1, "old");
    const current = inventory(1, "current");
    const oldStatus = snapshotStatus(old);
    const currentStatus = snapshotStatus(current, "d".repeat(32));
    const fromOld = snapshotFetcher(oldStatus, old);
    const fromCurrent = snapshotFetcher(currentStatus, current);
    let complete: (value: Response) => void = () => {
      throw new Error("Expected a pending request");
    };
    let oldRequest: AbortSignal | null | undefined;
    const delayed = new Promise<Response>((resolve) => {
      complete = resolve;
    });
    let delayOldStatus = false;
    const fetcher = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      if (delayOldStatus && path.endsWith(oldStatus.snapshot_id + "/status")) {
        oldRequest = init?.signal;
        return delayed;
      }
      return path.includes("/projects/next/") ||
        path.includes(currentStatus.snapshot_id)
        ? fromCurrent(input, init)
        : fromOld(input, init);
    });

    const view = renderPage(fetcher);
    expect(await screen.findByText(old[0].doc_ref)).toBeTruthy();
    fireEvent.change(
      screen.getByRole("textbox", { name: messages.migrationSearch }),
      {
        target: { value: "old" },
      },
    );
    delayOldStatus = true;
    fireEvent.click(
      screen.getByRole("button", { name: messages.migrationRestart }),
    );
    await waitFor(() => expect(oldRequest).toBeDefined());
    view.rerender(page("next"));
    expect(screen.queryByText(old[0].doc_ref)).toBeNull();
    expect(await screen.findByText(current[0].doc_ref)).toBeTruthy();
    expect(
      screen.getByRole<HTMLInputElement>("textbox", {
        name: messages.migrationSearch,
      }).value,
    ).toBe("");
    expect(oldRequest?.aborted).toBe(true);
    await act(async () => complete(Response.json(oldStatus)));
    expect(screen.getByText(current[0].doc_ref)).toBeTruthy();
    expect(screen.queryByText(old[0].doc_ref)).toBeNull();
  });

  test("renders backend-shaped inventory of 1,816 obligations and finds items across pages", async () => {
    const rows = inventory(1816);
    for (const row of rows.slice(1600)) {
      row.status = "unsettled";
      row.can_confirm = false;
    }
    const status = snapshotStatus(rows);
    renderPage(snapshotFetcher(status, rows));

    const list = await screen.findByRole("region", {
      name: messages.migrationObligations,
    });
    expect(within(list).getAllByRole("row")).toHaveLength(16);
    expect(screen.getAllByText("共 1816 条")).toHaveLength(3);
    expect(screen.getByText(/待处置 216/)).toBeTruthy();
    expect(screen.getByText(/缺失单元 216/)).toBeTruthy();
    expect(screen.getByText(/扫描或陈述结算未完成/)).toBeTruthy();
    expect(within(list).queryByText(rows[1815].doc_ref)).toBeNull();
    fireEvent.change(
      within(list).getByRole("textbox", { name: messages.migrationSearch }),
      {
        target: { value: rows[1815].obligation_key },
      },
    );
    expect(within(list).getByText(rows[1815].doc_ref)).toBeTruthy();
    expect(within(list).getAllByRole("row")).toHaveLength(2);
  });

  test("rescan starts page zero with restart and the current run ID", async () => {
    const status = {
      ...snapshotStatus([]),
      snapshot_rescan_required: true,
      next_page: 0,
    };
    const fetcher = snapshotFetcher(status, []);
    renderPage(fetcher);
    expect(
      await screen.findByText(messages.migrationRescanRequired),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "扫描第 0 页" })).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: messages.migrationRestart }),
    );
    expect(fetcher).toHaveBeenCalledWith(
      "/api/v1/migrations/" + status.snapshot_id + "/scan",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ run_id: status.run_id, page: 0, restart: true }),
      }),
    );
  });

  test("posts terminal adjudication, displays duplicate 409, and records a review", async () => {
    const rows = inventory(1);
    const status = snapshotStatus(rows);
    const fetcher = snapshotFetcher(status, rows);
    renderPage(fetcher);
    fireEvent.click(
      await screen.findByRole("button", { name: messages.migrationAdjudicate }),
    );
    const adjudicate = within(await screen.findByRole("dialog"));
    fireEvent.change(
      adjudicate.getByLabelText(messages.migrationAdjudicationKind),
      { target: { value: "merged" } },
    );
    fireEvent.change(
      adjudicate.getByRole("textbox", { name: messages.migrationReason }),
      { target: { value: "合并到主口径" } },
    );
    fireEvent.click(
      adjudicate.getByRole("button", { name: messages.migrationAdjudicate }),
    );
    expect(
      await adjudicate.findByText(messages.migrationDuplicate),
    ).toBeTruthy();
    expect(fetcher).toHaveBeenCalledWith(
      "/api/v1/migrations/" + status.snapshot_id + "/adjudications",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          doc_ref: rows[0].doc_ref,
          obligation_key: rows[0].obligation_key,
          category: "sales",
          kind: "merged",
          reason: "合并到主口径",
        }),
      }),
    );
    fireEvent.click(adjudicate.getByRole("button", { name: /取\s*消/ }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    fireEvent.click(
      screen.getByRole("button", { name: messages.migrationReview }),
    );
    const review = within(await screen.findByRole("dialog"));
    fireEvent.change(
      review.getByLabelText(messages.migrationReviewConclusion),
      { target: { value: "rejected" } },
    );
    fireEvent.change(
      review.getByRole("textbox", { name: messages.migrationReviewEvidence }),
      { target: { value: "定义遗漏边界" } },
    );
    fireEvent.click(
      review.getByRole("button", { name: messages.migrationReview }),
    );
    expect(await screen.findByText("拒绝 · 定义遗漏边界")).toBeTruthy();
    expect(fetcher).toHaveBeenCalledWith(
      "/api/v1/migrations/" + status.snapshot_id + "/reviews",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          doc_ref: rows[0].doc_ref,
          obligation_key: rows[0].obligation_key,
          conclusion: "rejected",
          evidence: "定义遗漏边界",
        }),
      }),
    );
  });

  test("shows a settled binding, blocks review, and requires confirmation before reopen", async () => {
    const rows = inventory(1);
    const row = rows[0];
    row.resolved_by = "e".repeat(32);
    row.status = "adjudicated";
    row.can_confirm = false;
    const status = snapshotStatus(rows);
    const ruling: Adjudication = {
      id: row.resolved_by,
      project_id: "default",
      snapshot_id: status.snapshot_id,
      category: "sales",
      kind: "non_semantic",
      doc_ref: row.doc_ref,
      obligation_key: row.obligation_key,
      unit_ref: null,
      reviewer_id: "a-user-id",
      reason: "仅为示例",
      created_at: "2026-01-01T00:00:00Z",
      scope: "project",
      active: true,
      effective: true,
    };
    const fetcher = snapshotFetcher(status, rows, [ruling]);
    renderPage(fetcher);

    const obligations = await screen.findByRole("region", {
      name: messages.migrationObligations,
    });
    expect(
      within(obligations).getByText(messages.migrationAdjudicated),
    ).toBeTruthy();
    expect(
      within(obligations).queryByRole("button", {
        name: messages.migrationReview,
      }),
    ).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: messages.migrationReopen }),
    );
    const reopen = within(await screen.findByRole("dialog"));
    expect(reopen.getByText(messages.migrationReopenConfirm)).toBeTruthy();
    const submit = reopen.getByRole<HTMLButtonElement>("button", {
      name: messages.migrationReopen,
    });
    expect(submit.disabled).toBe(true);
    expect(
      fetcher.mock.calls.filter(([, init]) => init?.method === "POST"),
    ).toEqual([]);
    fireEvent.change(
      reopen.getByRole("textbox", { name: messages.migrationReason }),
      {
        target: { value: "补充事实后重新评估" },
      },
    );
    fireEvent.click(submit);
    expect(fetcher).toHaveBeenCalledWith(
      "/api/v1/migrations/" +
        status.snapshot_id +
        "/adjudications/" +
        ruling.id +
        "/reopen",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ reason: "补充事实后重新评估" }),
      }),
    );
  });
});

test("document migration snapshots expose adjudication", async () => {
  const rows = inventory(1);
  const base = baseFetcher();
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path.endsWith("/migrate-documents"))
        return Response.json({
          items: [{ task_id: "doc-task" }],
          next_cursor: null,
        });
      if (path.endsWith("/migrate-documents/doc-task"))
        return Response.json({ snapshot_id: "doc-task" });
      if (path.endsWith("/doc-task/obligations")) return Response.json(rows);
      if (path.endsWith("/doc-task/adjudications"))
        return Response.json(init?.method === "POST" ? {} : []);
      return base(input, init);
    },
  );
  renderPage(fetcher);
  expect(await screen.findByText(/文档迁移快照/)).toBeTruthy();
  fireEvent.click(
    await screen.findByRole("button", { name: messages.migrationAdjudicate }),
  );
  const dialog = within(await screen.findByRole("dialog"));
  fireEvent.change(
    dialog.getByRole("textbox", { name: messages.migrationReason }),
    { target: { value: "撤回" } },
  );
  fireEvent.click(
    dialog.getByRole("button", { name: messages.migrationAdjudicate }),
  );
  await waitFor(() =>
    expect(fetcher).toHaveBeenCalledWith(
      "/api/v1/migrations/doc-task/adjudications",
      expect.objectContaining({
        method: "POST",
        body: expect.stringContaining(rows[0].obligation_key),
      }),
    ),
  );
});
