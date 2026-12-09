// @vitest-environment jsdom
import { createElement, type ReactElement } from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { getMessages } from "../i18n";
import { hrefFor } from "../refs";
import { clearTableDetailCache } from "../tableDetail";

const captured = vi.hoisted(() => ({
  props: [] as Record<string, unknown>[],
  renderReal: false,
}));

vi.mock("../KnowledgePage", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../KnowledgePage")>();
  const Real = actual.KnowledgePage as unknown as (
    props: Record<string, unknown>,
  ) => ReactElement;
  return {
    KnowledgePage: (props: Record<string, unknown>) => {
      captured.props.push(props);
      return captured.renderReal ? createElement(Real, props) : null;
    },
  };
});

import { EffectivePage } from "./EffectivePage";

const messages = getMessages("zh");

const project = {
  id: "default",
  name: "业务数据",
  type: "warehouse",
  status: "active",
  created_at: "2026-01-01T00:00:00Z",
  my_role: "member",
};

const tableRow = {
  database: "shop",
  name: "orders",
  comment: "交易订单",
  ref: "table:shop.orders",
  field_count: 2,
  document_count: 0,
  has_partition: true,
  documents: [],
  fields: [
    {
      name: "dt",
      type: "string",
      comment: "日期分区",
      partition: true,
      provenance: {
        attributes: {
          name: {
            origin: "dtb",
            layer: "L0a",
            verified: true,
          },
          type: {
            origin: "dtb",
            layer: "L0a",
            verified: true,
          },
          comment: {
            origin: "human",
            layer: "L1",
            verified: true,
            evidence_refs: ["doc:metrics/sales.md#L3-L5"],
          },
        },
      },
    },
    {
      name: "amount",
      type: "decimal(18,2)",
      comment: "金额",
      partition: false,
    },
  ],
};

function stubTableFetch() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/projects") return Response.json([project]);
      if (url.startsWith("/api/v1/categories")) return Response.json([]);
      if (url.startsWith("/api/v1/concepts"))
        return Response.json({ items: [], total: 0 });
      if (url.startsWith("/api/v1/tables/shop/orders"))
        return Response.json(tableRow);
      if (url.startsWith("/api/v1/tables?"))
        return Response.json({ items: [tableRow], total: 1 });
      if (url.startsWith("/api/v1/table-lineage"))
        return Response.json({ upstream: [], downstream: [], tasks: [] });
      if (url.startsWith("/api/v1/column-lineage"))
        return Response.json({ upstream: [], downstream: [] });
      return Response.json([]);
    }),
  );
}

beforeEach(() => {
  localStorage.clear();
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
  captured.props.length = 0;
  captured.renderReal = false;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  clearTableDetailCache();
});

test("effective page is a read-only three-layer overlay with an explicit banner", () => {
  const view = render(
    <EffectivePage
      token="token"
      messages={messages}
      project="retail"
      generation="gen-701"
      onNavigate={() => {}}
    />,
  );
  expect(screen.getByText(messages.effectiveBanner)).toBeTruthy();
  expect(screen.getByText(messages.effectiveWriteRemoved)).toBeTruthy();
  expect(screen.getByText(/gen-701/)).toBeTruthy();
  expect(view.container.querySelectorAll(".effective-rule span")).toHaveLength(
    3,
  );
  expect(captured.props[0]).toMatchObject({
    token: "token",
    initialProject: "retail",
    readOnly: true,
    generation: "gen-701",
  });
  expect(captured.props[0].showTables ?? true).toBe(true);
});

test("effective page keeps the table group and opens table details inline", async () => {
  captured.renderReal = true;
  const navigate = vi.fn();
  stubTableFetch();

  render(
    <EffectivePage
      token="token"
      messages={messages}
      project="default"
      generation="gen-1"
      onNavigate={navigate}
    />,
  );

  expect(await screen.findByText("数据表 (1)")).toBeTruthy();
  fireEvent.click(await screen.findByRole("button", { name: "orders" }));
  expect(await screen.findByText("日期分区")).toBeTruthy();
  expect(
    screen.queryByRole("button", { name: messages.proposeCorrection }),
  ).toBeNull();
  expect(hrefFor("table:shop.orders", { project: "default" })).toBe(
    "/model/tables/shop/orders?project=default",
  );
  expect(navigate).not.toHaveBeenCalled();
});

test.each([
  ["table:shop.orders", null],
  [
    "field:shop.orders.amount",
    "/model/tables/shop/orders?project=default&field=amount",
  ],
])("effective page handles %s deep links", async (ref, expected) => {
  const navigate = vi.fn();
  if (ref.startsWith("table:")) {
    captured.renderReal = true;
    stubTableFetch();
  }
  render(
    <EffectivePage
      token="token"
      messages={messages}
      project="default"
      initialRef={ref}
      onNavigate={navigate}
    />,
  );
  if (expected) {
    expect(navigate).toHaveBeenCalledWith(expected);
  } else {
    expect(await screen.findByText("日期分区")).toBeTruthy();
    expect(navigate).not.toHaveBeenCalled();
  }
  expect(
    navigate.mock.calls.every(
      ([path]) => !String(path).startsWith("/datasource"),
    ),
  ).toBe(true);
});

test("effective page opens a direct table ref inline without navigating", async () => {
  captured.renderReal = true;
  stubTableFetch();
  const navigate = vi.fn();
  render(
    <EffectivePage
      token="token"
      messages={messages}
      project="default"
      initialRef="table:shop.orders"
      onNavigate={navigate}
    />,
  );
  expect(await screen.findByText("日期分区")).toBeTruthy();
  expect(navigate).not.toHaveBeenCalled();
});

test("effective field rows show provenance ticks, evidence and an unknown fallback", async () => {
  captured.renderReal = true;
  stubTableFetch();

  const { container } = render(
    <EffectivePage
      token="token"
      messages={messages}
      project="default"
      generation="gen-1"
      onNavigate={() => {}}
    />,
  );

  const dtButton = await screen.findByRole("button", { name: "dt" });
  const dtRow = dtButton.closest("tr");
  expect(dtRow).not.toBeNull();
  const ticks = Array.from(
    dtRow?.querySelectorAll<HTMLElement>(".sda-provenance__tick") ?? [],
  ).map((tick) => tick.getAttribute("data-filled"));
  expect(ticks).toEqual(["true", "true", "false"]);

  const trigger = dtRow?.querySelector<HTMLElement>(".sda-provenance__trigger");
  expect(trigger).not.toBeNull();
  fireEvent.click(trigger as HTMLElement);
  expect(
    within(dtRow as HTMLElement).getByRole("region", {
      name: messages.inspectorEvidence,
    }).textContent,
  ).toContain("doc:metrics/sales.md#L3-L5");

  const amountRow = screen.getByText("金额").closest("tr");
  expect(amountRow?.querySelector(".field-source")?.textContent).toBe(
    "来源未知",
  );
  expect(amountRow?.querySelector(".sda-provenance")).toBeNull();

  const table = container.querySelector(".knowledge-table-scroll table");
  const headers = Array.from(table?.querySelectorAll("thead th") ?? []).map(
    (header) => header.textContent?.trim(),
  );
  expect(headers).toEqual([
    messages.field,
    messages.dataType,
    messages.comment,
    messages.dimStatus,
    messages.partition,
    "来源",
    messages.actions,
  ]);
});
