// @vitest-environment jsdom
import { readFileSync } from "node:fs";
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
import type { TableSummary } from "../tableDetail";
import { ZonePage } from "./ZonePage";

const messages = getMessages("zh");

function project(type: "warehouse" | "document", id = "default") {
  return {
    id,
    name: id,
    type,
    status: "active",
    created_at: "2026-01-01T00:00:00Z",
    my_role: "member",
  };
}

function tableRow(name: string): TableSummary {
  return {
    ref: `table:dw.${name}`,
    database: "dw",
    name,
    comment: `${name} comment`,
    field_count: 1,
    document_count: 0,
    has_partition: false,
  } as TableSummary;
}

function renderZone(
  zone: "model" | "documents" | "datasource",
  token: string,
  extra: Partial<Parameters<typeof ZonePage>[0]> = {},
) {
  return render(
    <ZonePage
      zone={zone}
      token={token}
      messages={messages}
      project="default"
      onProjectChange={() => {}}
      navigate={() => {}}
      {...extra}
    />,
  );
}

beforeEach(() => {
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
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  delete (HTMLElement.prototype as { offsetWidth?: number }).offsetWidth;
  delete (HTMLElement.prototype as { offsetHeight?: number }).offsetHeight;
});

const graphReply = {
  generation: "g1",
  nodes: [
    {
      ref: "concept:dw.one",
      kind: "concept",
      name: "one concept",
      layer: "L1",
      status: "active",
    },
    {
      ref: "table:dw.one",
      kind: "table",
      name: "one",
      layer: "L0a",
      status: "active",
    },
  ],
  edges: [],
  truncated: false,
  total_nodes: 1,
  hidden_edges: 0,
  focus_found: true,
};

describe("business concept cards", () => {
  test("searches names and synonyms, filters loaded pages, and opens the selected concept drawer", async () => {
    const concept = {
      ref: "concept:orders",
      name: "订单量",
      synonyms: ["成交笔数", "订单数", "成交量", "第四个别名"],
      origin: "md",
      class: 2,
      mapping_state: "mapped",
      metric_count: 3,
      maps_to_count: 5,
    };
    const other = {
      ...concept,
      ref: "concept:gross",
      name: "销售额",
      synonyms: [],
      origin: "dtb",
      class: 1,
      mapping_state: "dangling",
    };
    const requests: URL[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse")]);
        if (url.pathname === "/api/v1/concepts/concept%3Aorders")
          return Response.json({
            ...concept,
            description: "详情定义",
            maps_to: [],
            metrics: [],
            documents: [],
          });
        if (url.pathname === "/api/v1/concepts") {
          requests.push(url);
          const needle = url.searchParams.get("name") ?? "";
          const items = [concept, other].filter((item) =>
            [item.name, ...item.synonyms].some((value) =>
              value.includes(needle),
            ),
          );
          return Response.json({ items, total: items.length });
        }
        return Response.json([], { status: 404 });
      }),
    );
    renderZone("model", "business-filters", { modelSection: "graph" });
    const card = () => screen.getByRole("button", { name: /订单量/ });
    const otherCard = () => screen.queryByRole("button", { name: /销售额/ });
    await screen.findByRole("button", { name: /订单量/ }, { timeout: 3000 });
    expect(within(card()).getByText(messages.modelMapped)).toBeTruthy();
    expect(within(card()).getByText(/成交笔数 · 订单数 · 成交量/)).toBeTruthy();
    expect(within(card()).queryByText(/第四个别名/)).toBeNull();
    expect(within(card()).getByText("关联指标：3")).toBeTruthy();
    expect(within(card()).getByText("映射目标：5")).toBeTruthy();
    for (const [label, value] of [
      [messages.conceptOrigin, "md"],
      ["映射状态", "mapped"],
      ["分类", "2"],
    ]) {
      const filter = screen.getByRole("combobox", { name: label });
      fireEvent.change(filter, { target: { value } });
      expect(card()).toBeTruthy();
      expect(otherCard()).toBeNull();
      fireEvent.change(filter, { target: { value: "" } });
      expect(otherCard()).toBeTruthy();
    }
    expect(requests).toHaveLength(1);
    const search = screen.getByRole("textbox", { name: "搜索概念名或同义词" });
    for (const needle of ["订单量", "第四个别名"]) {
      fireEvent.change(search, { target: { value: needle } });
      await screen.findByRole("button", { name: /订单量/ });
      expect(requests.at(-1)?.searchParams.get("name")).toBe(needle);
      expect(otherCard()).toBeNull();
    }
    fireEvent.click(card());
    const drawer = screen.getByRole("complementary", { name: "详情" });
    expect(await within(drawer).findByText("详情定义")).toBeTruthy();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("complementary", { name: "详情" })).toBeNull();
  });

  test("loads the next 200-row page even when the current filter has no matches", async () => {
    const concept = {
      ref: "concept:orders",
      name: "订单量",
      origin: "md",
      mapping_state: "mapped",
      metric_count: 0,
      maps_to_count: 1,
    };
    const firstPage = Array.from({ length: 200 }, (_, index) => ({
      ...concept,
      ref: `concept:first-${index}`,
      name: `概念 ${index}`,
      origin: "dtb",
    }));
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse")]);
        if (url.pathname === "/api/v1/concepts") {
          expect(url.searchParams.get("page_size")).toBe("200");
          return Response.json({
            items: url.searchParams.get("page") === "2" ? [concept] : firstPage,
            total: 201,
          });
        }
        return Response.json([]);
      }),
    );
    renderZone("model", "business-paging", { modelSection: "graph" });
    fireEvent.change(await screen.findByLabelText(messages.conceptOrigin), {
      target: { value: "md" },
    });
    expect(
      await screen.findByText("已加载 200 条概念，匹配 0 条。"),
    ).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", { name: `${messages.loadMore} (1)` }),
    );
    expect(await screen.findByRole("button", { name: /订单量/ })).toBeTruthy();
    expect(screen.getByText("已加载 201 条概念，匹配 1 条。")).toBeTruthy();
  });

  test("reports a forbidden concept list without showing the empty-state guidance", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse")]);
        return new Response(null, { status: 403 });
      }),
    );
    renderZone("model", "business-forbidden", { modelSection: "graph" });
    expect(await screen.findByText(messages.listNoPermission)).toBeTruthy();
    expect(screen.queryByText(/暂无概念/)).toBeNull();
  });
});

describe("ontology graph integration", () => {
  test("focus deep link opens the concept in business view and focuses the engineering graph", async () => {
    const fetcher = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/projects")
        return Response.json([project("warehouse")]);
      if (url.pathname === "/api/v1/concepts")
        return Response.json({ items: [], total: 0 });
      if (url.pathname === "/api/v1/concepts/concept%3Aorders")
        return Response.json({
          ref: "concept:orders",
          name: "订单",
          source: "ossie",
          maps_to: [],
          documents: [],
          metrics: [],
          mapping_state: "mapped",
          dangling_targets: [],
        });
      if (url.pathname === "/api/v1/ontology-graph")
        return Response.json(graphReply);
      return Response.json([]);
    });
    vi.stubGlobal("fetch", fetcher);
    renderZone("model", "focus-link", {
      modelSection: "graph",
      focus: "concept:orders",
    });

    expect(
      screen.getByRole("button", { name: "业务视图", pressed: true }),
    ).toBeTruthy();
    const drawer = await screen.findByRole("complementary", { name: "详情" });
    expect(await within(drawer).findByText("订单")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "工程视图" }));
    await waitFor(() => {
      const graphUrls = fetcher.mock.calls
        .map(([input]) => new URL(String(input), "http://localhost"))
        .filter((url) => url.pathname === "/api/v1/ontology-graph");
      expect(
        graphUrls.some(
          (url) => url.searchParams.get("focus") === "concept:orders",
        ),
      ).toBe(true);
    });
  });

  test("metric list rows navigate to the metric detail route", async () => {
    const navigate = vi.fn();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse")]);
        if (url.pathname === "/api/v1/metrics")
          return Response.json({
            items: [
              {
                ref: "metric:revenue",
                name: "Revenue",
                expression: "sum(x)",
                dialect: "sql",
                mapping_state: "mapped",
              },
            ],
            total: 1,
          });
        return Response.json([]);
      }),
    );
    renderZone("model", "metric-list", {
      modelSection: "metrics",
      navigate,
    });
    fireEvent.click(await screen.findByRole("button", { name: /Revenue/ }));
    expect(navigate).toHaveBeenCalledWith(
      "/model/metric/revenue?project=default",
    );
  });

  test("the concept mapping page opens in business view and switches to engineering", async () => {
    const fetcher = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/projects")
        return Response.json([project("warehouse")]);
      if (url.pathname === "/api/v1/concepts")
        return Response.json({ items: [], total: 0 });
      if (url.pathname === "/api/v1/ontology-graph")
        return Response.json(graphReply);
      return Response.json([]);
    });
    vi.stubGlobal("fetch", fetcher);
    renderZone("model", "business-default", { modelSection: "graph" });

    expect(await screen.findByText(/暂无概念/)).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "业务视图", pressed: true }),
    ).toBeTruthy();
    expect(
      fetcher.mock.calls.some(([input]) =>
        String(input).includes("/api/v1/ontology-graph?"),
      ),
    ).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "工程视图" }));
    expect(
      await screen.findByRole("checkbox", {
        name: messages.ontologyGraphOnlyMappedConcepts,
      }),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "业务视图" }));
    expect(await screen.findByText(/暂无概念/)).toBeTruthy();
    expect(
      screen.queryByRole("checkbox", {
        name: messages.ontologyGraphOnlyMappedConcepts,
      }),
    ).toBeNull();
  });

  test("model shows the graph without a list view", async () => {
    const fetcher = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/projects")
        return Response.json([project("warehouse")]);
      if (url.pathname === "/api/v1/tables")
        return Response.json({
          items: [tableRow("one")],
          total: 1,
          next_cursor: null,
        });
      if (url.pathname === "/api/v1/ontology-graph")
        return Response.json(graphReply);
      return Response.json([]);
    });
    vi.stubGlobal("fetch", fetcher);
    renderZone("model", "graph-token", { modelSection: "tables" });

    expect(
      await screen.findByText(
        messages.ontologyGraphSummary
          .replace("{nodes}", "2")
          .replace("{edges}", "0"),
      ),
    ).toBeTruthy();
    expect(await screen.findByText(/1 概念 · 1 映射表/)).toBeTruthy();
    expect(screen.queryByText(/dw\.one/)).toBeNull();
    const checkbox = screen.getByRole("checkbox", {
      name: messages.ontologyGraphOnlyMappedConcepts,
    });
    expect((checkbox as HTMLInputElement).checked).toBe(true);
    const graphRequests = () =>
      fetcher.mock.calls
        .map(([input]) => new URL(String(input), "http://localhost"))
        .filter((url) => url.pathname === "/api/v1/ontology-graph");
    expect(
      graphRequests().map((url) => url.searchParams.get("mapped")),
    ).toEqual(["only", "only"]);
    expect(graphRequests().map((url) => url.searchParams.get("kinds"))).toEqual(
      ["concept,metric,table", "concept,metric,table"],
    );
    expect(
      graphRequests().map((url) => url.searchParams.get("include_tables")),
    ).toEqual(["true", "true"]);
    fireEvent.click(checkbox);
    await waitFor(() => {
      const unmapped = graphRequests().filter(
        (url) => url.searchParams.get("mapped") === null,
      );
      expect(
        unmapped.map((url) => url.searchParams.get("limit")).sort(),
      ).toEqual(["200", "500"]);
      expect(
        unmapped.every(
          (url) =>
            url.searchParams.get("kinds") === "concept,metric,table" &&
            url.searchParams.get("include_tables") === "true",
        ),
      ).toBe(true);
    });

    expect(screen.queryByRole("button", { name: /列\s*表/ })).toBeNull();
  });

  test("source documents are opt-in and open the original document from the drawer", async () => {
    Object.defineProperty(HTMLElement.prototype, "offsetWidth", {
      configurable: true,
      get(this: HTMLElement) {
        return this.classList.contains("react-flow__renderer") ? 1024 : 210;
      },
    });
    Object.defineProperty(HTMLElement.prototype, "offsetHeight", {
      configurable: true,
      get(this: HTMLElement) {
        return this.classList.contains("react-flow__renderer") ? 2000 : 82;
      },
    });
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(private callback: ResizeObserverCallback) {}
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
    const ref = "document:sales/orders.md";
    const navigate = vi.fn();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse")]);
        if (url.pathname === "/api/v1/ontology-graph")
          return Response.json(
            url.searchParams.get("include_documents") === "true"
              ? {
                  ...graphReply,
                  nodes: [
                    ...graphReply.nodes,
                    {
                      ref,
                      kind: "document",
                      name: "orders.md",
                      layer: "L0b",
                      status: "active",
                    },
                  ],
                }
              : graphReply,
          );
        return Response.json([]);
      }),
    );
    renderZone("model", "graph-token", { modelSection: "graph", navigate });

    fireEvent.click(screen.getByRole("button", { name: "工程视图" }));
    const toggle = screen.getByRole<HTMLInputElement>("checkbox", {
      name: "显示来源文档",
    });
    expect(toggle.checked).toBe(false);
    expect(toggle.disabled).toBe(false);
    expect(screen.queryByRole("button", { name: /orders.md/ })).toBeNull();
    fireEvent.click(toggle);
    fireEvent.click(await screen.findByRole("button", { name: /orders.md/ }));

    const link = await screen.findByRole("link", { name: "打开原文档" });
    expect(link.getAttribute("href")).toBe(
      "/documents/sales/orders.md?project=default",
    );
    fireEvent.click(link);
    expect(navigate).toHaveBeenCalledWith(
      "/documents/sales/orders.md?project=default",
    );

    fireEvent.click(toggle);
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: /orders.md/ })).toBeNull(),
    );
    expect(screen.queryByRole("link", { name: "打开原文档" })).toBeNull();
  });

  test("datasource shows the graph and summary without a table list", async () => {
    const fetcher = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/projects")
        return Response.json([project("warehouse")]);
      if (url.pathname === "/api/v1/datasource-graph")
        return Response.json({
          instances: [],
          total_tables: 0,
          truncated: false,
        });
      if (url.pathname === "/api/v1/tables")
        return Response.json({
          items: [tableRow("one")],
          total: 1,
          next_cursor: null,
        });
      return Response.json([]);
    });
    vi.stubGlobal("fetch", fetcher);
    renderZone("datasource", "graph-token");
    expect(await screen.findByText("暂无物理层次数据")).toBeTruthy();
    expect(
      screen.getByRole("link", { name: "浏览源文件" }).getAttribute("href"),
    ).toBe("/source?project=default&prefix=ossie%2F&prefix=pulls%2F");
    expect(
      screen.queryByRole("listbox", { name: messages.navigationDatasource }),
    ).toBeNull();
    expect(screen.getByText("拉取历史")).toBeTruthy();
    expect(screen.getByPlaceholderText("定位表名")).toBeTruthy();
    expect(
      fetcher.mock.calls.some(([input]) =>
        String(input).includes("/api/v1/datasource-graph?"),
      ),
    ).toBe(true);
  });

  test("库节点打开表抽屉，过滤后打开字段详情", async () => {
    const row = tableRow("one");
    const tables = Array.from({ length: 1816 }, (_, index) => ({
      ...row,
      name: index ? `table_${index}` : "one",
      ref: index ? `table:dw.table_${index}` : row.ref,
      field_count: index < 1100 ? 26 : 25,
      catalog: null,
    }));
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse")]);
        if (url.pathname === "/api/v1/datasource-graph")
          return Response.json({
            instances: [
              {
                id: "i",
                display_name: "实例",
                databases: [{ name: "dw", tables }],
              },
            ],
            total_tables: 1816,
            truncated: false,
          });
        if (url.pathname === "/api/v1/tables")
          return Response.json({ items: [row], total: 1, next_cursor: null });
        if (url.pathname === "/api/v1/tables/dw/one")
          return Response.json({
            ...row,
            fields: [{ name: "field_id", type: "int" }],
            documents: [],
            relationships: [],
          });
        return Response.json([]);
      }),
    );
    const { container } = renderZone("datasource", "drawer-integration");
    fireEvent.click(await screen.findByText("dw (1816)"));
    expect(container.querySelectorAll(".react-flow__node")).toHaveLength(2);
    const filter = await screen.findByLabelText("过滤表名");
    fireEvent.change(filter, { target: { value: "one" } });
    fireEvent.click(await screen.findByRole("button", { name: "one" }));
    expect(await screen.findByText("field_id")).toBeTruthy();
    expect(screen.queryByLabelText("过滤表名")).toBeNull();
  });

  test("Ossie instance pages show the physical graph and source entry", async () => {
    const fetcher = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/projects")
        return Response.json([project("warehouse")]);
      if (url.pathname === "/api/v1/datasource-graph")
        return Response.json({
          instances: [],
          total_tables: 0,
          truncated: false,
        });
      return Response.json([]);
    });
    vi.stubGlobal("fetch", fetcher);
    renderZone("datasource", "instance-token", { instanceId: "ossie_shop" });
    expect(await screen.findByText("暂无物理层次数据")).toBeTruthy();
    expect(
      screen.getByRole("link", { name: "浏览源文件" }).getAttribute("href"),
    ).toBe("/source?project=default&prefix=ossie%2F&prefix=pulls%2F");
    expect(
      fetcher.mock.calls.some(([input]) =>
        String(input).includes("/api/v1/datasource-graph?"),
      ),
    ).toBe(true);
    expect(
      fetcher.mock.calls.some(([input]) =>
        String(input).includes("/api/v1/ontology-graph?"),
      ),
    ).toBe(false);
  });
});

describe("document projects", () => {
  test.each(["model", "datasource"] as const)(
    "%s zone explains why it is unavailable",
    async (zone) => {
      const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("document")]);
        return Response.json([]);
      });
      vi.stubGlobal("fetch", fetchMock);
      renderZone(zone, `doc-${zone}`);

      expect(
        await screen.findByText(messages.zoneDocumentProjectUnavailable),
      ).toBeTruthy();
      expect(
        fetchMock.mock.calls.some(([input]) =>
          String(input).includes("/api/v1/tables?"),
        ),
      ).toBe(false);
      expect(
        fetchMock.mock.calls.some(([input]) =>
          String(input).includes("/api/v1/concepts?"),
        ),
      ).toBe(false);
    },
  );
});

test("a deep-linked document does not cancel the category list request", async () => {
  let releaseCategories: ((response: Response) => void) | undefined;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/projects")
        return Response.json([project("warehouse")]);
      if (url.pathname === "/api/v1/categories") {
        return new Promise<Response>((resolve) => {
          releaseCategories = resolve;
        });
      }
      if (url.pathname === "/api/v1/document") {
        return Response.json({
          ref: "document:policy/a.md",
          path: "a.md",
          content: "深链文档",
          category: "策略",
          start_line: 1,
          generated: false,
        });
      }
      return Response.json([]);
    }),
  );
  renderZone("documents", "deep-link-token", {
    initialRef: "document:policy/a.md",
  });
  expect(await screen.findByText("深链文档")).toBeTruthy();
  act(() => {
    releaseCategories!(
      Response.json([
        {
          ref: "category:policy",
          name: "策略",
          description: "策略文档",
          documents: [{ ref: "document:policy/a.md", path: "a.md" }],
        },
      ]),
    );
  });
  expect(await screen.findByRole("option", { name: /策略/ })).toBeTruthy();
});

describe("frozen units", () => {
  test("document write entry is disabled and names the frozen source commit", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse")]);
        if (url.pathname === "/api/v1/categories") {
          return Response.json([
            {
              ref: "category:policy",
              name: "策略",
              description: "策略文档",
              documents: [
                {
                  ref: "document:policy/a.md",
                  path: "a.md",
                  start_line: 1,
                  generated: false,
                },
              ],
            },
          ]);
        }
        if (url.pathname.endsWith("/category-freezes")) {
          return Response.json({
            categories: [
              {
                category: "策略",
                state: "frozen",
                write_locked: true,
                source_commit: "abc123def456",
              },
            ],
          });
        }
        if (url.pathname === "/api/v1/document") {
          return Response.json({
            ref: "document:policy/a.md",
            path: "a.md",
            content: "冻结文档",
            category: "策略",
            start_line: 1,
            generated: false,
          });
        }
        return Response.json([]);
      }),
    );
    renderZone("documents", "frozen-token");
    fireEvent.click(await screen.findByRole("option", { name: /策略/ }));
    fireEvent.click(await screen.findByRole("button", { name: "a.md" }));

    const propose = await screen.findByRole("button", {
      name: messages.proposeCorrection,
    });
    expect((propose as HTMLButtonElement).disabled).toBe(true);
    expect(propose.getAttribute("title")).toBe(messages.frozenEntryDisabled);
    expect(screen.getByText(/冻结源提交：abc123def456/)).toBeTruthy();
  });
});

describe("keyboard navigation", () => {
  test("ArrowDown moves between options and Enter opens the focused one", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse")]);
        if (url.pathname === "/api/v1/categories") {
          return Response.json([
            {
              ref: "category:alpha",
              name: "Alpha",
              description: "first",
              documents: [{ ref: "document:a/a.md", path: "a.md" }],
            },
            {
              ref: "category:beta",
              name: "Beta",
              description: "second",
              documents: [{ ref: "document:b/b.md", path: "b.md" }],
            },
          ]);
        }
        if (url.pathname.endsWith("/category-freezes"))
          return Response.json({ categories: [] });
        return Response.json([]);
      }),
    );
    renderZone("documents", "keyboard-token");
    const options = await screen.findAllByRole("option");
    expect(options).toHaveLength(2);
    options[0].focus();
    fireEvent.keyDown(options[0], { key: "ArrowDown" });
    expect(document.activeElement).toBe(options[1]);
    fireEvent.keyDown(options[1], { key: "Enter" });
    expect(await screen.findByRole("heading", { name: "Beta" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "b.md" })).toBeTruthy();
  });
});

describe("datasource list states", () => {
  test("first page failure is not rendered as zero tables", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse")]);
        if (url.pathname === "/api/v1/tables")
          return new Response("boom", { status: 500 });
        return Response.json([]);
      }),
    );
    const view = renderZone("datasource", "fail-token");
    await waitFor(() =>
      expect(
        view.container.querySelector(".datasource-stats")?.textContent,
      ).toContain("— 表"),
    );
    expect(view.container.querySelector(".zone-total")).toBeNull();
  });

  test("forbidden replaces the count with a permission message", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse")]);
        if (url.pathname === "/api/v1/tables")
          return Response.json({ code: "forbidden" }, { status: 403 });
        return Response.json([]);
      }),
    );
    const view = renderZone("datasource", "forbidden-token");
    await waitFor(() =>
      expect(
        view.container.querySelector(".datasource-stats")?.textContent,
      ).toContain("— 表"),
    );
    expect(view.container.querySelector(".zone-total")).toBeNull();
  });

  test("table total does not require loading the remaining pages", async () => {
    const fetcher = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/projects")
        return Response.json([project("warehouse")]);
      if (url.pathname === "/api/v1/tables")
        return Response.json({
          items: [tableRow("one")],
          total: 2,
          next_cursor: "1",
        });
      if (url.pathname === "/api/v1/datasource-graph")
        return Response.json({
          instances: [],
          total_tables: 0,
          truncated: false,
        });
      return Response.json([]);
    });
    vi.stubGlobal("fetch", fetcher);
    const view = renderZone("datasource", "more-token");
    await waitFor(() =>
      expect(
        view.container.querySelector(".datasource-stats")?.textContent,
      ).toContain("2 表"),
    );
    expect(
      screen.queryByRole("button", { name: messages.loadMore }),
    ).toBeNull();
    expect(
      fetcher.mock.calls.filter(([input]) =>
        String(input).includes("/api/v1/tables?"),
      ).length,
    ).toBe(1);
  });

  test("empty datasource list has no shared search or clear action", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse")]);
        if (url.pathname === "/api/v1/tables")
          return Response.json({ items: [], total: 0, next_cursor: null });
        return Response.json([]);
      }),
    );
    renderZone("datasource", "empty-token");
    await waitFor(() =>
      expect(screen.getByPlaceholderText("定位表名")).toBeTruthy(),
    );
    expect(screen.queryByLabelText(messages.searchKnowledge)).toBeNull();
    expect(
      screen.queryByRole("button", { name: messages.clearSearch }),
    ).toBeNull();
  });
});

test("document retry reuses the selected deep link and project", async () => {
  const requests: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/projects") {
        return Response.json([project("warehouse", "linked")]);
      }
      if (url.pathname === "/api/v1/document") {
        requests.push(url.search);
        if (requests.length === 1) return new Response(null, { status: 503 });
        return Response.json({
          ref: "document:policy/a.md",
          path: "a.md",
          content: "重试成功",
          category: "policy",
        });
      }
      return Response.json([]);
    }),
  );
  renderZone("documents", "retry-document", {
    project: "linked",
    initialRef: "document:policy/a.md@3",
  });

  fireEvent.click(
    await screen.findByRole("button", { name: messages.listRetry }),
  );
  expect(requests).toEqual([
    "?doc_id=document%3Apolicy%2Fa.md&project=linked&rev=3",
    "?doc_id=document%3Apolicy%2Fa.md&project=linked&rev=3",
  ]);
  expect(await screen.findByText("重试成功")).toBeTruthy();
  expect(screen.getByText("3", { selector: "code" })).toBeTruthy();
});

test("model override renders the resolved entry and its declared attribute provenance", async () => {
  const ref = "knowledge:override-abc@0123456789abcdef0123456789abcdef";
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/projects")
        return Response.json([project("warehouse")]);
      if (url.pathname === "/api/v1/concepts")
        return Response.json({ items: [], total: 0 });
      if (
        url.pathname === "/api/v1/document" &&
        url.searchParams.get("doc_id") === "knowledge:override-abc" &&
        url.searchParams.get("rev") === "0123456789abcdef0123456789abcdef"
      ) {
        return Response.json({
          knowledge_ref: ref,
          state: {
            lifecycle: "retired",
            credibility: "verified",
            review: { status: "none" },
          },
          content: JSON.stringify({
            section: "metrics",
            key: "orders",
            value: {
              description: "Verified orders",
              provenance: {
                attributes: {
                  description: { layer: "L1", origin: "human", verified: true },
                },
              },
            },
          }),
        });
      }
      return Response.json([]);
    }),
  );
  renderZone("model", "model-provenance", {
    initialRef: "override:override-abc@0123456789abcdef0123456789abcdef",
  });
  expect(await screen.findByText("Verified orders")).toBeTruthy();
  expect(screen.getByText("retired")).toBeTruthy();
  expect(screen.getByText("L1", { selector: "td" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "L1 · human" })).toBeTruthy();
  expect(screen.getByText(messages.objectConfirmed)).toBeTruthy();
});

test.each([
  [
    "metric:orders",
    "concept:sales",
    "/api/v1/concepts/concept%3Asales",
    { metrics: [{ ref: "metric:orders", expression: "count(order_id)" }] },
    "count(order_id)",
  ],
  [
    "relationship:join",
    "table:hive.dw.orders",
    "/api/v1/tables/dw/orders",
    {
      relationships: [
        { ref: "relationship:join", description: "Order-to-store join" },
      ],
    },
    "Order-to-store join",
  ],
] as const)(
  "loads %s through its source object",
  async (ref, from, path, payload, value) => {
    const fetcher = vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/projects")
        return Response.json([project("warehouse")]);
      if (url.pathname === "/api/v1/concepts")
        return Response.json({ items: [], total: 0 });
      if (url.pathname === path) return Response.json(payload);
      return Response.json([], { status: 404 });
    });
    vi.stubGlobal("fetch", fetcher);
    renderZone("model", `model-${ref}`, { initialRef: ref, initialFrom: from });
    expect(await screen.findByText(value)).toBeTruthy();
    if (from.startsWith("table:")) {
      expect(fetcher).toHaveBeenCalledWith(
        "/api/v1/tables/dw/orders?catalog=hive&project=default",
        expect.anything(),
      );
    }
  },
);

test.each([
  [
    "divergent",
    {
      divergent: true,
      entries: ["knowledge:orders/policy@0123456789abcdef0123456789abcdef"],
    },
    false,
    true,
  ],
  [
    "matching",
    {
      divergent: false,
      entries: ["knowledge:orders/policy@0123456789abcdef0123456789abcdef"],
    },
    false,
    false,
  ],
  ["unmapped", undefined, false, false],
  ["historical", undefined, true, false],
] as const)(
  "%s document exposes the correct migration and write state",
  async (label, coexistence, historical, divergent) => {
    const ref = "document:model/orders/policy.md";
    const revision = "0123456789abcdef0123456789abcdef";
    const row = { ref, path: "orders/policy.md", coexistence };
    const requests: URL[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        requests.push(url);
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse")]);
        if (url.pathname === "/api/v1/categories")
          return Response.json([
            {
              ref: "category:model",
              name: "model",
              description: "",
              documents: [row],
            },
          ]);
        if (url.pathname.endsWith("/category-freezes"))
          return Response.json({ categories: [] });
        if (url.pathname === "/api/v1/document")
          return Response.json({
            ...row,
            category: "model",
            content: "历史或当前正文",
            generated: historical,
            state: historical ? { lifecycle: "retired" } : undefined,
          });
        return Response.json([]);
      }),
    );
    renderZone(
      "documents",
      `coexistence-${label}`,
      historical ? { initialRef: `${ref}@${revision}` } : {},
    );
    if (!historical) {
      fireEvent.click(await screen.findByRole("option", { name: /model/ }));
      const rowButton = screen.getByRole("button", {
        name: /policy\.md/,
      });
      expect(rowButton.textContent?.includes(messages.documentDivergence)).toBe(
        divergent,
      );
      fireEvent.click(rowButton);
    }
    expect(await screen.findByText("历史或当前正文")).toBeTruthy();
    expect(Boolean(screen.queryByText(messages.documentRetired))).toBe(
      historical,
    );
    expect(screen.queryAllByText("Markdown 与结构化条目存在分歧")).toHaveLength(
      divergent ? 2 : 0,
    );
    const writeButtons = screen.queryAllByRole<HTMLButtonElement>("button", {
      name: messages.proposeCorrection,
    });
    expect(writeButtons.map((button) => button.disabled)).toEqual(
      historical ? [] : [Boolean(coexistence)],
    );
    expect(screen.queryAllByText("已结构化，修改走条目/纠错")).toHaveLength(
      coexistence ? 1 : 0,
    );
    expect(
      requests
        .filter((url) => url.pathname === "/api/v1/document")
        .map((url) => url.searchParams.get("rev")),
    ).toEqual([historical ? revision : null]);
  },
);

test("documents upload entry is available to editors", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => ({
      ok: true,
      json: async () =>
        url === "/api/v1/projects"
          ? [{ ...project("warehouse"), permissions: ["knowledge.edit"] }]
          : [],
    })),
  );
  renderZone("documents", "token");
  expect(await screen.findByRole("button", { name: "上传文档" })).toBeTruthy();
});

test("新增分类打开上传窗口并聚焦新分类字段", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      Response.json(
        url === "/api/v1/projects"
          ? [{ ...project("warehouse"), permissions: ["knowledge.edit"] }]
          : [],
      ),
    ),
  );
  renderZone("documents", "new-category");
  fireEvent.click(await screen.findByRole("button", { name: "新增分类" }));
  const input = await screen.findByRole("textbox", {
    name: messages.sourceNewCategory,
  });
  await waitFor(() => expect(document.activeElement).toBe(input));
});

test("documents upload respects permissions and disables document projects", async () => {
  const rows = [{ ...project("document"), permissions: ["knowledge.edit"] }];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) =>
      Response.json(url === "/api/v1/projects" ? rows : []),
    ),
  );
  const view = renderZone("documents", "token");
  const button = (await screen.findByRole("button", {
    name: "上传文档",
  })) as HTMLButtonElement;
  expect(button.disabled).toBe(true);
  expect(button.parentElement?.title).toBe(
    messages.zoneDocumentProjectUnavailable,
  );
  view.unmount();
  rows[0].permissions = [];
  renderZone("documents", "token");
  await screen.findByText("没有匹配的对象。");
  expect(screen.queryByRole("button", { name: "上传文档" })).toBeNull();
});

test.each([false, true])(
  "documents upload defaults to category and handles conflict=%s",
  async (conflict) => {
    let uploads = 0;
    let categoryLoads = 0;
    const bodies: any[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([
            { ...project("warehouse"), permissions: ["knowledge.edit"] },
          ]);
        if (url.pathname === "/api/v1/categories") {
          categoryLoads++;
          return Response.json([
            {
              ref: "category:policy",
              name: "策略",
              description: "",
              documents: uploads
                ? [{ ref: "document:policy/new.md", path: "new.md" }]
                : [],
            },
          ]);
        }
        if (url.pathname.endsWith("/upload/preview")) {
          bodies.push(JSON.parse(String(init?.body)));
          return Response.json({
            category: "policy",
            target: "knowledge/policy",
            added: ["new.md"],
            overwritten: [],
            unchanged: [],
            deleted: [],
            counts: { added: 1, overwritten: 0, unchanged: 0, deleted: 0 },
            truncated: false,
          });
        }
        if (url.pathname.endsWith("/upload")) {
          if (conflict)
            return Response.json({ detail: "文件发生冲突" }, { status: 409 });
          uploads++;
          return Response.json({ commit: "abc", skipped_generated: [] });
        }
        return Response.json([]);
      }),
    );
    renderZone("documents", "token");
    fireEvent.click(await screen.findByRole("option", { name: /策略/ }));
    fireEvent.click(await screen.findByRole("button", { name: "上传文档" }));
    await waitFor(() =>
      expect(
        (screen.getByLabelText(messages.sourceCategory) as HTMLSelectElement)
          .value,
      ).toBe("policy"),
    );
    fireEvent.change(screen.getByLabelText(messages.sourceFiles), {
      target: { files: [new File(["内容"], "new.md")] },
    });
    fireEvent.click(
      screen.getByRole("button", { name: messages.sourcePreview }),
    );
    await screen.findByText("新增 1 个");
    expect(bodies[0].category).toBe("policy");
    const before = categoryLoads;
    fireEvent.click(
      screen.getByRole("button", { name: messages.sourceConfirm }),
    );
    if (conflict) expect(await screen.findByText("文件发生冲突")).toBeTruthy();
    else {
      expect(await screen.findByText("new.md")).toBeTruthy();
      expect(categoryLoads).toBeGreaterThan(before);
    }
  },
);

test("文档树按列表状态多选，搜索可清除，三个区不显示常驻检查器", async () => {
  const rows = [
    { ref: "document:policy/a.md", path: "a.md", migration_status: "pending" },
    {
      ref: "document:policy/b.md",
      migration_status: "scanned",
      path: "b.md",
      coexistence: { entries: [], divergent: false },
    },
    {
      ref: "document:policy/old.md",
      path: "old.md",
      migration_status: "retired",
    },
  ];
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://localhost");
    if (url.pathname === "/api/v1/projects")
      return Response.json([project("warehouse")]);
    if (url.pathname === "/api/v1/categories")
      return Response.json([
        {
          ref: "category:policy",
          name: "Policy",
          description: "",
          documents: rows,
        },
      ]);
    if (url.pathname.endsWith("/category-freezes"))
      return Response.json({ categories: [] });
    if (url.pathname === "/api/v1/document") {
      const ref = url.searchParams.get("doc_id");
      return Response.json({
        ref,
        path: "old.md",
        category: "policy",
        content: "正文",
        generated: false,
        state: { lifecycle: "retired" },
      });
    }
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetcher);
  const view = renderZone("documents", "token");
  const pending = await screen.findByRole<HTMLInputElement>("checkbox", {
    name: "选择 a.md",
  });
  expect(pending.disabled).toBe(false);
  expect(
    fetcher.mock.calls.some(([input]) =>
      String(input).startsWith("/api/v1/document?"),
    ),
  ).toBe(false);
  fireEvent.change(screen.getByLabelText(messages.searchDocuments), {
    target: { value: "zzz" },
  });
  expect(await screen.findByText(messages.listEmpty)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: messages.clearSearch }));
  const restored = await screen.findByRole<HTMLInputElement>("checkbox", {
    name: "选择 a.md",
  });
  expect(
    screen.getByRole<HTMLInputElement>("checkbox", { name: "选择 b.md" })
      .disabled,
  ).toBe(true);
  fireEvent.click(screen.getByRole("checkbox", { name: "全选 Policy" }));
  expect(restored.checked).toBe(true);
  expect(screen.getByText("已选 1 篇")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "old.md" }));
  expect(await screen.findByText("正文")).toBeTruthy();
  const oldRow = screen
    .getByRole<HTMLInputElement>("checkbox", { name: "选择 old.md" })
    .closest(".documents-row") as HTMLElement;
  expect(oldRow).toBeTruthy();
  expect(
    within(oldRow).getByText(messages.documentMigrationRetired),
  ).toBeTruthy();
  expect(
    screen.getByRole<HTMLInputElement>("checkbox", { name: "选择 old.md" })
      .disabled,
  ).toBe(true);
  expect(
    screen.queryByRole("complementary", { name: messages.inspector }),
  ).toBeNull();
  view.unmount();
  for (const zone of ["datasource", "model"] as const) {
    const next = renderZone(zone, "token");
    expect(
      screen.queryByRole("complementary", { name: messages.inspector }),
    ).toBeNull();
    next.unmount();
  }
});

test("文档树按目录层级渲染并缩进，长文件名省略且保留完整路径", async () => {
  const longPath =
    "orders/a-very-long-document-name-that-needs-ellipsis-in-the-tree.md";
  const rows = [
    { ref: "document:policy/orders/policy.md", path: "orders/policy.md" },
    {
      ref: `document:policy/${longPath}`,
      path: longPath,
    },
    {
      ref: "document:policy/orders/payment/rules.md",
      path: "orders/payment/rules.md",
    },
    { ref: "document:policy/readme.md", path: "readme.md" },
  ];
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://localhost");
    if (url.pathname === "/api/v1/projects")
      return Response.json([project("warehouse")]);
    if (url.pathname === "/api/v1/categories")
      return Response.json([
        {
          ref: "category:policy",
          name: "Policy",
          description: "",
          documents: rows,
        },
      ]);
    if (url.pathname.endsWith("/category-freezes"))
      return Response.json({ categories: [] });
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetcher);
  const view = renderZone("documents", "token");
  await screen.findByRole("checkbox", { name: "选择 orders/policy.md" });

  const directories = Array.from(
    view.container.querySelectorAll<HTMLElement>(".documents-directory"),
  );
  expect(directories.map((node) => node.textContent)).toEqual([
    expect.stringContaining("orders"),
    expect.stringContaining("payment"),
  ]);
  const [orders, payment] = directories;
  expect(orders.dataset.depth).toBe("0");
  expect(payment.dataset.depth).toBe("1");
  expect(orders.style.paddingLeft).toBe("6px");
  expect(payment.style.paddingLeft).toBe("20px");
  expect(orders.textContent).toContain("3 篇");
  expect(payment.textContent).toContain("1 篇");

  const row = (path: string) =>
    view.container.querySelector<HTMLElement>(
      `[data-document-path="${path}"]`,
    )!;
  expect(row("orders/policy.md").dataset.depth).toBe("1");
  expect(row("orders/payment/rules.md").dataset.depth).toBe("2");
  expect(row("readme.md").dataset.depth).toBe("0");
  expect(row("orders/policy.md").style.paddingLeft).toBe("20px");
  expect(row("orders/payment/rules.md").style.paddingLeft).toBe("34px");
  expect(
    Array.from(
      view.container.querySelectorAll<HTMLElement>(
        ".documents-directory, .documents-row",
      ),
    ).map(
      (node) =>
        node.dataset.documentPath ??
        node.querySelector(".documents-directory-name")?.textContent,
    ),
  ).toEqual([
    "orders",
    "payment",
    "orders/payment/rules.md",
    longPath,
    "orders/policy.md",
    "readme.md",
  ]);

  const longName = row(longPath).querySelector<HTMLElement>(
    ".zone-document-name",
  )!;
  expect(longName.textContent).toBe(longPath.split("/").pop());
  expect(longName.getAttribute("title")).toBe(longPath);
  const css = readFileSync(`${process.cwd()}/src/workbench.css`, "utf8");
  const nameRule =
    css.match(/\.documents-row \.zone-document-name\s*\{([^}]*)\}/)?.[1] ?? "";
  expect(nameRule).toContain("white-space: nowrap");
  expect(nameRule).toContain("overflow: hidden");
  expect(nameRule).toContain("text-overflow: ellipsis");
  expect(css).toMatch(/\.documents-row\s*\{\s*border:\s*0;/);
  expect(css).toMatch(/\.documents-row:hover\s*\{[^}]*background:/);

  fireEvent.click(
    screen.getByRole("checkbox", { name: "选择 orders/policy.md" }),
  );
  expect(row("orders/policy.md").className).toContain("is-selected");
  view.unmount();
});
