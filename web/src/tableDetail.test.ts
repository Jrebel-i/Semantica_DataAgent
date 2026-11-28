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
