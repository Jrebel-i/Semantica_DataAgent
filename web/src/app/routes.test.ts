import { describe, expect, test } from "vitest";
import {
  focusFromRoute,
  isFillRoute,
  modelSectionForPath,
  refFromRoute,
  routeForPath,
  zoneForPath,
} from "./routes";

test("focusFromRoute parses C-zone focus refs and rejects anything else", () => {
  expect(focusFromRoute("/model", "?project=p&focus=concept%3Aorders")).toBe(
    "concept:orders",
  );
  expect(focusFromRoute("/model", "?focus=metric%3Arevenue")).toBe(
    "metric:revenue",
  );
  expect(focusFromRoute("/model", "?focus=table%3Adw.orders")).toBe(
    "table:dw.orders",
  );
  expect(focusFromRoute("/model", "?focus=document%3Apolicy%2Fa.md")).toBe(
    undefined,
  );
  expect(focusFromRoute("/model", "?focus=not-a-ref")).toBe(undefined);
  expect(focusFromRoute("/model/concepts", "?focus=concept%3Aorders")).toBe(
    undefined,
  );
});

describe("routeForPath", () => {
  test.each([
    ["/", "documents"],
    ["/chat", "chat"],
    ["/chat/conversation-1", "chat"],
    ["/effective", "model"],
    ["/knowledge", "documents"],
    ["/model", "model"],
    ["/model/effective", "model"],
    ["/model/concept/retail-orders", "model"],
    ["/documents", "documents"],
    ["/migration-records", "documents"],
    ["/documents/metrics/definitions/sales.md", "documents"],
    ["/datasource", "datasource"],
    ["/datasource/tables/shop/orders", "datasource"],
    ["/source", "datasource"],
    ["/inbox", "inbox"],
    ["/corrections", "inbox"],
    ["/knowledge-gaps", "inbox"],
    ["/migration", "migration"],
    ["/builds", "builds"],
    ["/projects", "projects"],
    ["/status", "status"],
  ] as const)("%s resolves to %s", (path, route) => {
    expect(routeForPath(path).id).toBe(route);
  });

  test("unknown paths fall back to status instead of matching a nested ternary", () => {
    expect(routeForPath("/not-a-route").id).toBe("status");
  });
});

test.each([
  ["/effective", "model"],
  ["/model/metric/revenue", "model"],
  ["/documents/metrics/sales.md", "documents"],
  ["/datasource/tables/shop/orders", "datasource"],
  ["/inbox", "governance"],
  ["/projects", null],
] as const)("zoneForPath(%s) is %s", (path, zone) => {
  expect(zoneForPath(path)).toBe(zone);
});

test("three-zone pages use the fill layout", () => {
  expect(isFillRoute(routeForPath("/effective"))).toBe(true);
  expect(isFillRoute(routeForPath("/model"))).toBe(true);
  expect(isFillRoute(routeForPath("/documents/foo/a.md"))).toBe(true);
  expect(isFillRoute(routeForPath("/datasource"))).toBe(true);
  expect(isFillRoute(routeForPath("/builds"))).toBe(false);
});

test("deep-link routes reconstruct refs without trusting malformed IDs", () => {
  expect(
    refFromRoute(
      "/model/concept/retail-orders",
      "?project=p&rev=0123456789abcdef0123456789abcdef",
    ),
  ).toEqual({
    kind: "concept",
    id: "concept:retail-orders@0123456789abcdef0123456789abcdef",
    project: "p",
  });
  expect(refFromRoute("/migration-records", "?project=p")).toBeNull();
  expect(
    refFromRoute("/documents/metrics/definitions/sales.md", "?project=p&rev=3"),
  ).toEqual({
    kind: "document",
    id: "document:metrics/definitions/sales.md@3",
    project: "p",
  });
  expect(
    refFromRoute("/datasource/tables/shop/orders", "?project=p&field=amount"),
  ).toEqual({
    kind: "table",
    id: "table:shop.orders",
    project: "p",
    field: "amount",
  });
  expect(
    refFromRoute(
      "/model/tables/shop/orders",
      "?project=p&field=amount&catalog=hive",
    ),
  ).toEqual({
    kind: "table",
    id: "table:hive.shop.orders",
    project: "p",
    field: "amount",
  });
  expect(
    refFromRoute("/model/effective", "?ref=concept%3Aorders&project=p"),
  ).toEqual({
    kind: "concept",
    id: "concept:orders",
    project: "p",
  });
  expect(refFromRoute("/model/concept/%ZZ", "")).toBeNull();
});

test.each([
  ["/effective", "effective"],
  ["/model/effective", "effective"],
  ["/model", "tables"],
  ["/model/tables", "tables"],
  ["/model/tables/shop/orders", "tables"],
  ["/model/concepts", "concepts"],
  ["/model/concept/retail-orders", "concepts"],
  ["/model/metrics", "metrics"],
  ["/model/metric/revenue", "metrics"],
  ["/model/overrides", "overrides"],
  ["/model/override/metrics%2Frevenue", "overrides"],
  ["/model/knowledge", "knowledge"],
  ["/model/knowledge/orders/policy", "knowledge"],
] as const)("modelSectionForPath(%s) is %s", (path, section) => {
  expect(modelSectionForPath(path)).toBe(section);
});

test.each([
  ["metrics", "metric"],
  ["relationships", "relationship"],
  ["knowledge", "knowledge"],
  ["overrides", "override"],
])("parses %s model links as %s refs", (segment, kind) => {
  expect(refFromRoute(`/model/${segment}/item`, "?project=p")).toEqual({
    kind,
    id: `${kind}:item`,
    project: "p",
  });
});
