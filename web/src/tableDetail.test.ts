import { afterEach, expect, test, vi } from "vitest";
import {
  clearTableDetailCache,
  loadTableDetail,
  tableDetailUrl,
  tablePartsFromRef,
} from "./tableDetail";

afterEach(() => {
  vi.unstubAllGlobals();
  clearTableDetailCache();
});

test("catalog distinguishes detail URLs, cached requests, and refs", async () => {
  expect(tableDetailUrl("shop", "orders", "p", "hive")).toBe(
    "/api/v1/tables/shop/orders?project=p&catalog=hive",
  );
  expect(tablePartsFromRef("field:hive.shop.orders.code")).toEqual({
    catalog: "hive",
    database: "shop",
    name: "orders",
  });
  expect(tablePartsFromRef("field:shop.orders.code")).toEqual({
    database: "shop",
    name: "orders",
  });
  expect(tablePartsFromRef("table:shop.orders@3")).toEqual({
    database: "shop",
    name: "orders",
  });
  expect(tablePartsFromRef("field:hive.shop.orders.code@4")).toEqual({
    catalog: "hive",
    database: "shop",
    name: "orders",
  });
  expect(tablePartsFromRef("table:shop")).toBeNull();
  expect(tablePartsFromRef("metric:shop.orders")).toBeNull();
  expect(tablePartsFromRef("table:shop.%ZZ")).toBeNull();
  const fetcher = vi.fn(async (url: string) =>
    Response.json({
      catalog: new URL(url, "http://localhost").searchParams.get("catalog"),
    }),
  );
  vi.stubGlobal("fetch", fetcher);
  expect(
    (await loadTableDetail("token", "shop", "orders", "p", "hive")).catalog,
  ).toBe("hive");
  expect(
    (await loadTableDetail("token", "shop", "orders", "p", "lake")).catalog,
  ).toBe("lake");
  expect(fetcher).toHaveBeenCalledTimes(2);
});

test("422 的结构化候选保留 catalog 内逗号和空格", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json(
        {
          detail:
            "Ambiguous table; specify catalog. Candidates: hive, lake.shop.orders, internal.shop.orders",
          candidates: [
            { catalog: "hive, lake", database: "shop", name: "orders" },
            { catalog: "internal", database: "shop", name: "orders" },
          ],
        },
        { status: 422 },
      ),
    ),
  );
  await expect(
    loadTableDetail("token", "shop", "orders"),
  ).rejects.toMatchObject({
    candidates: [
      { catalog: "hive, lake", database: "shop", name: "orders" },
      { catalog: "internal", database: "shop", name: "orders" },
    ],
  });
});

test("a published generation gets a fresh table detail", async () => {
  const fetcher = vi
    .fn(async () => Response.json({}))
    .mockResolvedValueOnce(Response.json({ comment: "previous generation" }))
    .mockResolvedValueOnce(Response.json({ comment: "current generation" }));
  vi.stubGlobal("fetch", fetcher);

  const first = await loadTableDetail(
    "token",
    "shop",
    "orders",
    "p",
    "hive",
    "p_old",
  );
  const current = await loadTableDetail(
    "token",
    "shop",
    "orders",
    "p",
    "hive",
    "p_new",
  );
  expect(first.comment).toBe("previous generation");
  expect(current.comment).toBe("current generation");
  expect(fetcher).toHaveBeenCalledTimes(2);
});
