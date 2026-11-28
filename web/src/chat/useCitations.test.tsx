// @vitest-environment jsdom
import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { getMessages } from "../i18n";
import { clearTableDetailCache } from "../tableDetail";
import { useCitations } from "./useCitations";

afterEach(() => {
  vi.unstubAllGlobals();
  clearTableDetailCache();
});

test("引用保留 catalog 并能选择歧义候选", async () => {
  const fetcher = vi.fn(async (url: string) => {
    const catalog = new URL(url, "http://localhost").searchParams.get(
      "catalog",
    );
    if (catalog === null)
      return Response.json(
        {
          detail:
            "Ambiguous table; specify catalog. Candidates: hive.shop.orders, lake.shop.orders",
          candidates: [
            { catalog: "hive", database: "shop", name: "orders" },
            { catalog: "lake", database: "shop", name: "orders" },
          ],
        },
        { status: 422 },
      );
    return Response.json({
      database: "shop",
      name: "orders",
      catalog,
      fields: [],
      documents: [],
    });
  });
  vi.stubGlobal("fetch", fetcher);
  const { result } = renderHook(() =>
    useCitations({
      token: "t",
      messages: getMessages("zh"),
      setError: vi.fn(),
    }),
  );
  await act(() => result.current.openCitation("field:shop.orders.code"));
  expect(result.current.citationCandidates).toEqual([
    { catalog: "hive", database: "shop", name: "orders" },
    { catalog: "lake", database: "shop", name: "orders" },
  ]);
  await act(() =>
    result.current.openCitation("field:shop.orders.code", "lake"),
  );
  await waitFor(() =>
    expect(result.current.citationDetail?.kind).toBe("table"),
  );
  expect(fetcher.mock.calls.some(([url]) => url.includes("catalog=lake"))).toBe(
    true,
  );
  await act(() => result.current.openCitation("field:hive.shop.orders.code"));
  expect(fetcher.mock.calls.some(([url]) => url.includes("catalog=hive"))).toBe(
    true,
  );
});

test("引用详情查询保留非默认项目", async () => {
  const fetcher = vi.fn(async (_url: string) =>
    Response.json({
      catalog: "hive",
      database: "shop",
      name: "orders",
      fields: [],
      documents: [],
    }),
  );
  vi.stubGlobal("fetch", fetcher);
  const { result } = renderHook(() =>
    useCitations({
      token: "t",
      project: "project-b",
      messages: getMessages("zh"),
      setError: vi.fn(),
    }),
  );
  await act(() => result.current.openCitation("table:hive.shop.orders"));
  const url = String(fetcher.mock.calls[0][0]);
  expect(new URL(url, "http://localhost").searchParams.get("project")).toBe(
    "project-b",
  );
});
