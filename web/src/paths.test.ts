import { expect, test } from "vitest";
import { isKnowledgeDetailRef } from "./paths";

test.each([
  ["concept:retail-orders", true],
  ["document:knowledge/metrics/refund_caliber.md", true],
  ["document:knowledge/metrics/refund_caliber.md#chunk-3", true],
  ["field:shop.orders.status", true],
  ["table:shop.orders", true],
  ["dataset:shop.orders", true],
  ["metric:refund-rate", true],
  ["knowledge:orders/policy@0123456789abcdef0123456789abcdef", true],
  ["relationship:shop.orders:shop.orders:fk", true],
  ["override:metrics/revenue", true],
  ["entry:model.entry", true],
  ["table:", false],
  ["concept:", false],
  ["document:knowledge/%ZZ.md", false],
  ["unknown-kind:retail-orders", false],
  ["", false],
])("isKnowledgeDetailRef(%j) returns %s", (ref, expected) => {
  expect(isKnowledgeDetailRef(ref)).toBe(expected);
});
