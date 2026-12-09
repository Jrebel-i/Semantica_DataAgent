import { expect, test } from "vitest";
import { datasourceHrefFor, hrefFor, parseRef, zoneOf } from "./refs";

test.each([
  [
    "document:cat/path.md#chunk-1",
    { kind: "document", id: "cat/path.md", fragment: "chunk-1" },
  ],
  [
    "document:cat/path.md@rev#chunk-2",
    { kind: "document", id: "cat/path.md", rev: "rev", fragment: "chunk-2" },
  ],
  ["dataset:shop.orders", { kind: "dataset", id: "shop.orders" }],
  ["table:shop.orders@3", { kind: "table", id: "shop.orders", rev: "3" }],
  [
    "field:shop.orders.amount@3",
    { kind: "field", id: "shop.orders.amount", rev: "3" },
  ],
  ["metric:refund-rate@abc", { kind: "metric", id: "refund-rate", rev: "abc" }],
  ["concept:retail-orders", { kind: "concept", id: "retail-orders" }],
  [
    "knowledge:orders/policy@0123456789abcdef0123456789abcdef",
    {
      kind: "knowledge",
      id: "orders/policy",
      rev: "0123456789abcdef0123456789abcdef",
    },
  ],
  [
    "relationship:shop.orders:shop.orders:fk@rev",
    { kind: "relationship", id: "shop.orders:shop.orders:fk", rev: "rev" },
  ],
  [
    "override:metrics/revenue@7",
    { kind: "override", id: "metrics/revenue", rev: "7" },
  ],
  ["entry:model.entry@9", { kind: "entry", id: "model.entry", rev: "9" }],
  ["unknown-kind:some/id", { kind: "unknown-kind", id: "some/id" }],
])("parseRef(%j) splits kind/id/rev/fragment", (ref, expected) => {
  expect(parseRef(ref)).toEqual(expected);
});

test.each([
  "",
  "orders",
  ":orders",
  "table:",
  "table:@3",
  "table:db.tbl@",
  "document:cat/%ZZ.md#chunk-1",
  "document:cat/ok.md#chunk-%ZZ",
])("parseRef(%j) rejects malformed references", (ref) => {
  expect(parseRef(ref)).toBeNull();
});

test.each([
  ["dataset", "datasource"],
  ["table", "datasource"],
  ["field", "datasource"],
  ["metric", "model"],
  ["concept", "model"],
  ["knowledge", "model"],
  ["relationship", "model"],
  ["override", "model"],
  ["entry", "model"],
  ["document", "documents"],
  ["task", null],
  ["lineage", null],
  ["unknown-kind", null],
])("zoneOf(%j) returns %j", (kind, expected) => {
  expect(zoneOf(kind)).toBe(expected);
});

test.each([
  [
    "table:shop.orders",
    { project: "p" },
    "/model/tables/shop/orders?project=p",
  ],
  [
    "table:shop.orders@3",
    { project: "p" },
    "/model/tables/shop/orders?project=p&rev=3",
  ],
  [
    "field:hive.shop.orders.amount@4",
    { project: "p" },
    "/model/tables/shop/orders?project=p&rev=4&field=amount&catalog=hive",
  ],
  [
    "metric:refund-rate@abc",
    { project: "p", from: "chat" },
    "/model/metric/refund-rate?project=p&rev=abc&from=chat",
  ],
  [
    "concept:retail-orders",
    { project: "p" },
    "/model/concept/retail-orders?project=p",
  ],
  [
    "relationship:shop.orders:shop.orders:fk",
    { project: "p" },
    "/model/relationship/shop.orders%3Ashop.orders%3Afk?project=p",
  ],
  [
    "override:metrics/revenue@7",
    { project: "p" },
    "/model/override/metrics%2Frevenue?project=p&rev=7",
  ],
  [
    "knowledge:orders%20policy@deadbeefdeadbeefdeadbeefdeadbeef",
    { project: "p", rev: "cafebabecafebabecafebabecafebabe" },
    "/model/knowledge/orders%20policy?project=p&rev=cafebabecafebabecafebabecafebabe",
  ],
  [
    "document:metrics/definitions/sales.md#chunk-2",
    { project: "p" },
    "/documents/metrics/definitions/sales.md?project=p#chunk-2",
  ],
  [
    "document:metrics/definitions/sales.md@9#chunk-2",
    { project: "p" },
    "/documents/metrics/definitions/sales.md?project=p&rev=9#chunk-2",
  ],
  [
    "dataset:shop.orders",
    { project: "p" },
    "/datasource?ref=dataset%3Ashop.orders&project=p",
  ],
])("hrefFor(%j, %j) returns the matching route", (ref, options, expected) => {
  expect(hrefFor(ref, options)).toBe(expected);
});

test.each([
  [
    "table:shop.orders@3",
    { project: "p" },
    "/datasource/tables/shop/orders?project=p&rev=3",
  ],
  [
    "field:hive.shop.orders.amount",
    { project: "p" },
    "/datasource/tables/shop/orders?project=p&field=amount&catalog=hive",
  ],
  [
    "dataset:shop.orders",
    { project: "p" },
    "/datasource?ref=dataset%3Ashop.orders&project=p",
  ],
] as const)(
  "datasourceHrefFor(%j, %j) keeps data-source deep links",
  (ref, options, expected) => {
    expect(datasourceHrefFor(ref, options)).toBe(expected);
  },
);

test.each([
  ["unknown-kind:some/id", { project: "p" }],
  ["document:cat/%ZZ.md", { project: "p" }],
  ["metric:refund-rate", { project: "" }],
  ["knowledge:orders@3", { project: "p" }],
])("hrefFor(%j, %j) degrades instead of jumping", (ref, options) => {
  expect(hrefFor(ref, options)).toBeNull();
});
