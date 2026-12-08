// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import type { TableSummary } from "../tableDetail";
import { useTablePage } from "./useTablePage";

function row(ref: string, database = "dw"): TableSummary {
  return {
    ref,
    database,
    name: ref.split(".").at(-1) ?? ref,
    comment: ref,
    field_count: 1,
    document_count: 0,
    has_partition: false,
  } as TableSummary;
}

function Harness({
  project,
  search = "",
}: {
  project: string;
  search?: string;
}) {
  const page = useTablePage({ token: "token", project, search });
  return (
    <>
      <span data-testid="items">
        {page.items.map((item) => item.ref).join(",")}
      </span>
      <span data-testid="total">{page.total}</span>
      <span data-testid="next">{page.nextCursor ?? ""}</span>
      <span data-testid="loading">{String(page.loading)}</span>
      <span data-testid="first-failed">{String(page.firstPageFailed)}</span>
      <span data-testid="more-failed">{String(page.moreFailed)}</span>
      <span data-testid="forbidden">{String(page.forbidden)}</span>
      <button type="button" onClick={page.loadMore}>
        more
      </button>
    </>
  );
}

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("useTablePage", () => {
  test("403 is surfaced as forbidden instead of an empty table count", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        Response.json({ code: "retrieval_mode_forbidden" }, { status: 403 }),
      ),
    );
    render(<Harness project="p" />);
    await waitFor(() =>
      expect(screen.getByTestId("forbidden").textContent).toBe("true"),
    );
    expect(screen.getByTestId("items").textContent).toBe("");
    expect(screen.getByTestId("first-failed").textContent).toBe("false");
  });

  test("first page failure keeps the count unknown instead of claiming zero results", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("boom", { status: 500 })),
    );
    render(<Harness project="p" />);
    await waitFor(() =>
      expect(screen.getByTestId("first-failed").textContent).toBe("true"),
    );
    expect(screen.getByTestId("items").textContent).toBe("");
    expect(screen.getByTestId("loading").textContent).toBe("false");
  });

  test("next page failure preserves the loaded rows and exposes the cursor", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.searchParams.get("cursor") === "1")
        return new Response("boom", { status: 500 });
      return Response.json({
        items: [row("table:dw.one")],
        total: 2,
        next_cursor: "1",
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<Harness project="p" />);
    await waitFor(() =>
      expect(screen.getByTestId("next").textContent).toBe("1"),
    );
    act(() => screen.getByRole("button", { name: "more" }).click());
    await waitFor(() =>
      expect(screen.getByTestId("more-failed").textContent).toBe("true"),
    );
    expect(screen.getByTestId("items").textContent).toBe("table:dw.one");
    const second = String(fetchMock.mock.calls.at(-1)?.[0]);
    expect(second).toContain("cursor=1");
    expect(second).toContain("page_size=100");
  });

  test("switching project discards a late response from the previous scope", async () => {
    const resolvers = new Map<string, (response: Response) => void>();
    vi.stubGlobal(
      "fetch",
      vi.fn(
        (input: RequestInfo | URL) =>
          new Promise<Response>((resolve) => {
            const project = new URL(
              String(input),
              "http://localhost",
            ).searchParams.get("project")!;
            resolvers.set(project, resolve);
          }),
      ),
    );
    const view = render(<Harness project="alpha" />);
    await waitFor(() => expect(resolvers.has("alpha")).toBe(true));
    view.rerender(<Harness project="beta" />);
    await waitFor(() => expect(resolvers.has("beta")).toBe(true));

    act(() =>
      resolvers.get("beta")!(
        Response.json({ items: [row("table:dw.beta")], total: 1 }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId("items").textContent).toBe("table:dw.beta"),
    );

    act(() =>
      resolvers.get("alpha")!(
        Response.json({ items: [row("table:dw.late")], total: 1 }),
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId("items").textContent).toBe("table:dw.beta"),
    );
  });
});
