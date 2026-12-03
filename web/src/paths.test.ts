import { expect, test } from "vitest";
import { isKnowledgeDetailRef } from "./paths";

test.each([
  ["concept:retail-orders", true],
  ["document:knowledge/metrics/refund_caliber.md", true],
  ["field:shop.orders.status", true],
  ["table:shop.orders", true],
  ["table:", false],
  ["concept:", false],
  ["metric:refund-rate", false],
  ["", false],
])("isKnowledgeDetailRef(%j) returns %s", (ref, expected) => {
  expect(isKnowledgeDetailRef(ref)).toBe(expected);
});
