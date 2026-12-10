// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { DocumentTaskSnapshot } from "./DocumentTaskSnapshot";
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
test("显示任务快照义务和裁决状态且不提供终局裁决", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) =>
      String(input).endsWith("/obligations")
        ? Response.json([
            {
              doc_ref: "doc:a",
              obligation_key: "key-a",
              category: "sales",
              statement: "规则 A",
              status: "unexpressed",
              resolved_by: null,
            },
          ])
        : Response.json([
            {
              id: "r1",
              kind: "hash_semantic",
              category: "sales",
              reason: "原因",
              active: true,
              effective: false,
            },
          ]),
    ),
  );
  render(<DocumentTaskSnapshot snapshotId="snap" token="token" />);
  expect(await screen.findByText(/规则 A/)).toBeTruthy();
  expect(screen.getByText(/未生效/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: /裁决/ })).toBeNull();
});
