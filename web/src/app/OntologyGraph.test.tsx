// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { getMessages } from "../i18n";
import { OntologyGraph } from "./OntologyGraph";
import type { OntologyGraphView } from "./ontologyGraphModel";

const messages = getMessages("zh");

const overview: OntologyGraphView = {
  generation: "g1",
  nodes: [
    {
      ref: "concept:sales",
      kind: "concept",
      name: "销售",
      layer: "L1",
      status: "active",
    },
    {
      ref: "metric:gmv",
      kind: "metric",
      name: "GMV",
      layer: "L2",
      status: "active",
    },
    {
      ref: "table:shop.orders",
      kind: "table",
      name: "orders",
      layer: "L0a",
      status: "active",
    },
    {
      ref: "table:shop.customers",
      kind: "table",
      name: "customers",
      layer: "L0a",
      status: "active",
    },
    {
      ref: "field:shop.orders.id",
      kind: "field",
      name: "id",
      layer: "L0a",
      status: "active",
    },
  ],
  edges: [
    { kind: "maps_to", source: "concept:sales", target: "table:shop.orders" },
    {
      kind: "join",
      source: "table:shop.orders",
      target: "table:shop.customers",
      ref: "relationship:orders_customers",
      cardinality: "many_to_one",
    },
    {
      kind: "has_field",
      source: "table:shop.orders",
      target: "field:shop.orders.id",
    },
  ],
  truncated: false,
  total_nodes: 5,
  hidden_edges: 0,
  focus_found: true,
};

function reply(value: OntologyGraphView) {
  return Response.json(value);
}

function requestUrl(input: RequestInfo | URL) {
  return new URL(String(input), "http://localhost");
}

beforeEach(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      private callback: ResizeObserverCallback;
      constructor(callback: ResizeObserverCallback) {
        this.callback = callback;
      }
      observe(target: Element) {
        queueMicrotask(() =>
          this.callback(
            [{ target } as ResizeObserverEntry],
            this as unknown as ResizeObserver,
          ),
        );
      }
      unobserve() {}
      disconnect() {}
    },
  );
  Object.defineProperty(HTMLElement.prototype, "offsetWidth", {
    configurable: true,
    get: () => 210,
  });
  Object.defineProperty(HTMLElement.prototype, "offsetHeight", {
    configurable: true,
    get: () => 82,
  });
  vi.stubGlobal(
    "DOMMatrixReadOnly",
    class {
      m22 = 1;
      constructor(_transform?: string) {}
    },
  );
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    value: () => ({
      matches: false,
      addListener() {},
      removeListener() {},
      addEventListener() {},
      removeEventListener() {},
    }),
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  delete (HTMLElement.prototype as { offsetWidth?: number }).offsetWidth;
  delete (HTMLElement.prototype as { offsetHeight?: number }).offsetHeight;
});

function renderGraph(
  overrides: Partial<Parameters<typeof OntologyGraph>[0]> = {},
) {
  return render(
    <OntologyGraph
      token="token"
      project="default"
      messages={messages}
      generation="g1"
      onlyRenderVisibleElements={false}
      {...overrides}
    />,
  );
}

describe("graph states", () => {
  test("shows a loading skeleton", () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>(() => {})),
    );
    renderGraph();
    expect(
      screen.getByRole("status", { name: messages.ontologyGraphLoading }),
    ).toBeTruthy();
  });

  test("shows a retryable failure", async () => {
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce(new Response("failed", { status: 500 }))
      .mockResolvedValueOnce(reply(overview));
    vi.stubGlobal("fetch", fetcher);
    renderGraph();
    expect(
      await screen.findByText(messages.ontologyGraphLoadFailed),
    ).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", { name: messages.ontologyGraphRetry }),
    );
    expect(await screen.findByText("orders")).toBeTruthy();
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  test("shows build guidance for an empty generation", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        reply({
          generation: "g1",
          nodes: [],
          edges: [],
          truncated: false,
          total_nodes: 0,
          hidden_edges: 0,
          focus_found: true,
        }),
      ),
    );
    renderGraph();
    expect(await screen.findByText(messages.ontologyGraphEmpty)).toBeTruthy();
  });

  test("shows truncation and hidden-edge guidance", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        reply({
          ...overview,
          truncated: true,
          total_nodes: 1816,
          hidden_edges: 7,
        }),
      ),
    );
    renderGraph({ limit: 4 });
    expect(
      await screen.findByText(/仅显示前 5 个节点.*全量 1816 个/),
    ).toBeTruthy();
    expect(
      screen.getByText(
        messages.ontologyGraphHiddenEdges.replace("{count}", "7"),
      ),
    ).toBeTruthy();
  });
});

test("sends the requested kinds and table flag to the graph API", async () => {
  const fetcher = vi.fn(async (_input: RequestInfo | URL) => reply(overview));
  vi.stubGlobal("fetch", fetcher);
  renderGraph({
    kinds: "concept,metric,table",
    includeTables: true,
    onlyMapped: true,
  });
  expect(await screen.findByText("orders")).toBeTruthy();
  const url = requestUrl(fetcher.mock.calls[0][0] as RequestInfo);
  expect(url.searchParams.get("kinds")).toBe("concept,metric,table");
  expect(url.searchParams.get("include_tables")).toBe("true");
  expect(url.searchParams.get("mapped")).toBe("only");
});

test("renders the node and edge legend with the existing node colors", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => reply(overview)),
  );
  renderGraph();
  expect(await screen.findByText("orders")).toBeTruthy();
  const legend = screen.getByRole("group", {
    name: messages.ontologyGraphLegend,
  });
  expect(
    within(legend).getByText(messages.ontologyGraphLegendConceptMetric),
  ).toBeTruthy();
  expect(
    within(legend).getByText(messages.ontologyGraphLegendTable),
  ).toBeTruthy();
  expect(
    within(legend).getByText(messages.ontologyGraphLegendDocument),
  ).toBeTruthy();
  expect(
    within(legend).getByText(messages.ontologyGraphLegendEdgeMapsTo),
  ).toBeTruthy();
  expect(
    within(legend).getByText(messages.ontologyGraphLegendEdgeDerivedFrom),
  ).toBeTruthy();
  expect(
    within(legend).getByText(messages.ontologyGraphLegendEdgeSuppressed),
  ).toBeTruthy();
  expect(
    legend.querySelector(".ontology-graph-legend-node--concept"),
  ).toBeTruthy();
  expect(
    legend.querySelector(".ontology-graph-legend-node--document"),
  ).toBeTruthy();
});

test("shows stale, retired and conflicted node statuses", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      reply({
        ...overview,
        nodes: [
          { ...overview.nodes[0], status: "stale" },
          { ...overview.nodes[1], status: "retired" },
          { ...overview.nodes[2], status: "conflicted" },
        ],
        edges: [],
        total_nodes: 3,
      }),
    ),
  );
  const { container } = renderGraph();
  expect(await screen.findByText("销售")).toBeTruthy();
  expect(screen.getByText(messages.ontologyGraphStatusStale)).toBeTruthy();
  expect(screen.getByText(messages.ontologyGraphStatusRetired)).toBeTruthy();
  expect(screen.getByText(messages.ontologyGraphStatusConflicted)).toBeTruthy();
  expect(
    container.querySelectorAll(".ontology-node-status[data-status]"),
  ).toHaveLength(3);
});

test("hides the hidden-edge notice when no node was cut off", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      reply({
        ...overview,
        truncated: true,
        hidden_edges: 7,
      }),
    ),
  );
  renderGraph();
  expect(await screen.findByText("orders")).toBeTruthy();
  expect(
    screen.queryByText(
      messages.ontologyGraphHiddenEdges.replace("{count}", "7"),
    ),
  ).toBeNull();
  expect(screen.queryByText(/仅显示前/)).toBeNull();
});

test("renders nodes, edges and layer labels from the payload", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => reply(overview)),
  );
  const { container } = renderGraph();
  expect(await screen.findByText("orders")).toBeTruthy();
  expect(
    screen.getByText(
      messages.ontologyGraphSummary
        .replace("{nodes}", "5")
        .replace("{edges}", "3"),
    ),
  ).toBeTruthy();
  expect(screen.getAllByText("L0a").length).toBeGreaterThanOrEqual(2);
  expect(screen.getByText("L1")).toBeTruthy();
  expect(screen.getByText("L2")).toBeTruthy();
  expect(container.querySelectorAll('[data-testid^="rf__node-"]')).toHaveLength(
    5,
  );
  expect(container.querySelectorAll('[data-testid^="rf__edge-"]')).toHaveLength(
    3,
  );
});

test("disables node animation when reduced motion is preferred", async () => {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    value: () => ({
      matches: true,
      addListener() {},
      removeListener() {},
      addEventListener() {},
      removeEventListener() {},
    }),
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => reply(overview)),
  );
  const { container } = renderGraph();
  expect(await screen.findByText("orders")).toBeTruthy();
  expect(
    container
      .querySelector(".ontology-graph")
      ?.classList.contains("ontology-graph--reduced-motion"),
  ).toBe(true);
});

test("click opens the inspector and double-click expands fields incrementally", async () => {
  const collapsed: OntologyGraphView = {
    ...overview,
    nodes: overview.nodes.filter((node) => node.kind !== "field"),
    edges: overview.edges.filter((edge) => edge.kind !== "has_field"),
    total_nodes: 4,
  };
  const expanded: OntologyGraphView = {
    ...overview,
    nodes: [
      ...overview.nodes,
      {
        ref: "field:shop.orders.customer_id",
        kind: "field",
        name: "customer_id",
        layer: "L0a",
        status: "active",
      },
    ],
    edges: [
      ...overview.edges,
      {
        kind: "has_field",
        source: "table:shop.orders",
        target: "field:shop.orders.customer_id",
      },
    ],
  };
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce(reply(collapsed))
    .mockResolvedValueOnce(reply(expanded));
  vi.stubGlobal("fetch", fetcher);
  const onSelect = vi.fn();
  renderGraph({ onSelect });
  const table = await screen.findByRole("button", {
    name: /L0a orders table/,
  });
  fireEvent.click(table);
  expect(onSelect).toHaveBeenCalledWith(
    expect.objectContaining({ ref: "table:shop.orders" }),
  );
  fireEvent.doubleClick(table);
  expect(await screen.findByText("customer_id")).toBeTruthy();
  expect(fetcher).toHaveBeenCalledTimes(2);
  const second = requestUrl(fetcher.mock.calls[1][0] as RequestInfo);
  expect(second.searchParams.get("expand")).toBe("table:shop.orders");
});

test("discards a late response after the project or generation changes", async () => {
  const other = {
    ...overview,
    generation: "g2",
    nodes: [
      {
        ref: "table:new.orders",
        kind: "table",
        name: "new-orders",
        layer: "L0a",
        status: "active",
      },
    ],
    edges: [],
    total_nodes: 1,
  };
  const pending: Array<(value: Response) => void> = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(
      () =>
        new Promise<Response>((resolve) => {
          pending.push(resolve);
        }),
    ),
  );
  const view = renderGraph();
  await waitFor(() => expect(pending).toHaveLength(1));
  view.rerender(
    <OntologyGraph
      token="token"
      project="default"
      messages={messages}
      generation="g2"
      onlyRenderVisibleElements={false}
    />,
  );
  await waitFor(() => expect(pending).toHaveLength(2));
  expect(screen.queryByText("orders")).toBeNull();
  act(() => pending[1](reply(other)));
  expect(await screen.findByText("new-orders")).toBeTruthy();
  await act(async () => {
    pending[0](reply(overview));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(screen.queryByText("orders")).toBeNull();

  const projectPending: Array<(value: Response) => void> = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(
      () =>
        new Promise<Response>((resolve) => {
          projectPending.push(resolve);
        }),
    ),
  );
  view.rerender(
    <OntologyGraph
      token="token"
      project="next"
      messages={messages}
      generation="g3"
      onlyRenderVisibleElements={false}
    />,
  );
  await waitFor(() => expect(projectPending).toHaveLength(1));
  act(() =>
    projectPending[0](
      reply({
        ...other,
        generation: "g3",
        nodes: [
          {
            ref: "table:next.orders",
            kind: "table",
            name: "next-orders",
            layer: "L0a",
            status: "active",
          },
        ],
      }),
    ),
  );
  expect(await screen.findByText("next-orders")).toBeTruthy();
  const latest = requestUrl(
    (vi.mocked(fetch).mock.calls.at(-1) as [RequestInfo])[0],
  );
  expect(latest.searchParams.get("project")).toBe("next");
});

test("nodes are tabbable and Enter opens the inspector", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => reply(overview)),
  );
  const onSelect = vi.fn();
  renderGraph({ onSelect });
  const table = await screen.findByRole("button", {
    name: /L0a orders table/,
  });
  expect(table.tabIndex).toBe(0);
  table.focus();
  expect(document.activeElement).toBe(table);
  fireEvent.keyDown(table, { key: "Enter" });
  expect(onSelect).toHaveBeenCalledWith(
    expect.objectContaining({ ref: "table:shop.orders" }),
  );
});

test("a focus request asks only for the neighborhood at the requested depth", async () => {
  const fetcher = vi.fn(async (_input: RequestInfo | URL) =>
    reply({
      ...overview,
      nodes: overview.nodes.filter((node) => node.ref === "table:shop.orders"),
      edges: [],
      total_nodes: 1,
    }),
  );
  vi.stubGlobal("fetch", fetcher);
  renderGraph({ focus: "table:shop.orders", depth: 2 });
  expect(await screen.findByText("orders")).toBeTruthy();
  const url = requestUrl(fetcher.mock.calls[0][0] as RequestInfo);
  expect(url.searchParams.get("focus")).toBe("table:shop.orders");
  expect(url.searchParams.get("depth")).toBe("2");
});
