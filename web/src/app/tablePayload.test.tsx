// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { getMessages } from "../i18n";
import { ZonePage } from "./ZonePage";

const messages = getMessages("zh");
const TOTAL = 1_816;
const PAGE_SIZE = 100;

function payloadRow(index: number) {
  const ordinal = String(index).padStart(4, "0");
  return {
    ref: `table:dw.table_${ordinal}`,
    database: "dw",
    name: `table_${ordinal}`,
    comment: `合成表 ${ordinal}：订单、支付、履约与渠道明细的宽表摘要`,
    field_count: 18,
    document_count: 2,
    has_partition: index % 3 === 0,
  };
}

const rows = Array.from({ length: TOTAL }, (_, index) => payloadRow(index));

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

test("1,816-table project renders only one page and appends the next page", async () => {
  let firstPageBytes = 0;
  let secondPageBytes = 0;
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://localhost");
    if (url.pathname === "/api/v1/projects") {
      return Response.json([
        {
          id: "default",
          name: "大型数仓",
          type: "warehouse",
          status: "active",
          my_role: "member",
        },
      ]);
    }
    if (url.pathname === "/api/v1/tables") {
      const size = Number(url.searchParams.get("page_size") ?? PAGE_SIZE);
      const start = Number(url.searchParams.get("cursor") ?? 0);
      const body = JSON.stringify({
        items: rows.slice(start, start + size),
        total: TOTAL,
        next_cursor: start + size < TOTAL ? String(start + size) : null,
      });
      const bytes = new TextEncoder().encode(body).length;
      if (start === 0) firstPageBytes = bytes;
      else secondPageBytes = bytes;
      return new Response(body, {
        headers: { "Content-Type": "application/json" },
      });
    }
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetcher);

  const startedAt = performance.now();
  const view = render(
    <ZonePage
      zone="datasource"
      token="large-token"
      messages={messages}
      project="default"
      onProjectChange={() => {}}
      navigate={() => {}}
    />,
  );
  await waitFor(() =>
    expect(screen.getAllByRole("option")).toHaveLength(PAGE_SIZE),
  );
  const firstRenderMs = performance.now() - startedAt;
  expect(view.container.querySelector(".zone-total")?.textContent).toBe("1816");
  expect(screen.getByText(/dw\.table_0000/)).toBeTruthy();
  expect(screen.queryByText(/dw\.table_0100/)).toBeNull();

  const moreStartedAt = performance.now();
  fireEvent.click(screen.getByRole("button", { name: messages.loadMore }));
  await waitFor(() =>
    expect(screen.getAllByRole("option")).toHaveLength(PAGE_SIZE * 2),
  );
  const loadMoreMs = performance.now() - moreStartedAt;
  expect(screen.getByText(/dw\.table_0100/)).toBeTruthy();

  const totalBytes = new TextEncoder().encode(
    JSON.stringify({ items: rows, total: TOTAL, next_cursor: null }),
  ).length;
  console.info(
    `#701 table payload: rows=${TOTAL} page=${PAGE_SIZE} firstPageBytes=${firstPageBytes} secondPageBytes=${secondPageBytes} totalPayloadBytes=${totalBytes} firstRenderMs=${firstRenderMs.toFixed(1)} loadMoreMs=${loadMoreMs.toFixed(1)}`,
  );
});
