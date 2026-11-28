// @vitest-environment jsdom
import { cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { ContextDrawer } from "./ContextDrawer";
import { getMessages } from "../i18n";
import type { TableDetail } from "../tableDetail";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test.each(["table:hive.shop.orders", "field:hive.shop.orders.id"])(
  "抽屉血缘保留项目 %s",
  async (ref) => {
    const fetcher = vi.fn(async (_url: string) =>
      Response.json({ upstream: [], downstream: [], tasks: [] }),
    );
    vi.stubGlobal("fetch", fetcher);
    const table = {
      catalog: "hive",
      database: "shop",
      name: "orders",
      comment: "",
      ref: "table:hive.shop.orders",
      fields: [],
      documents: [],
    } as TableDetail;
    render(
      <ContextDrawer
        messages={getMessages("zh")}
        citationRef={ref}
        citationHeading={null}
        citationDetail={null}
        selectedTable={table}
        citationLoading={false}
        citationError=""
        citationCandidates={[]}
        onChooseCandidate={() => {}}
        token="t"
        project="project-b"
        onClose={() => {}}
      />,
    );
    await waitFor(() => expect(fetcher.mock.calls.length).toBeGreaterThan(0));
    const params = new URL(fetcher.mock.calls[0][0], "http://localhost")
      .searchParams;
    expect(params.get("project")).toBe("project-b");
    expect(params.get("table")).toBe("hive.shop.orders");
  },
);
