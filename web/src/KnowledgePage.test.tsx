// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { CorrectionsPage } from "./CorrectionsPage";
import { KnowledgePage, warehouseLayer } from "./KnowledgePage";
import { getMessages } from "./i18n";
import { PROJECT_STORAGE_KEY } from "./ProjectSelector";
import { clearTableDetailCache } from "./tableDetail";

type TableRow = {
  database: string;
  name: string;
  comment: string;
  ref: string;
  field_count: number;
  document_count: number;
  has_partition: boolean;
  documents: {
    ref: string;
    path: string;
    category: string;
  }[];
  fields: {
    name: string;
    type: string;
    comment: string;
    partition: boolean;
  }[];
};

type ProjectRow = {
  id: string;
  name: string;
  type: "warehouse" | "document";
  status: "active" | "archived" | "deleting";
  created_at: string;
  my_role: "admin" | "member";
};

function project(
  id: string,
  name: string,
  type: ProjectRow["type"] = "warehouse",
  status: ProjectRow["status"] = "active",
): ProjectRow {
  return {
    id,
    name,
    type,
    status,
    created_at: "2026-01-01T00:00:00Z",
    my_role: "admin",
  };
}

const projects = [
  project("default", "业务数据"),
  project("docs", "Platform Docs", "document"),
];

function table(database: string, name: string): TableRow {
  return {
    database,
    name,
    comment: `${name} 说明`,
    ref: `table:${database}.${name}`,
    field_count: 1,
    document_count: 0,
    has_partition: false,
    documents: [],
    fields: [
      {
        name: "dt",
        type: "string",
        comment: "日期分区",
        partition: true,
      },
      {
        name: "air_segment_income_cny",
        type: "decimal(18,2)",
        comment: "航段收入",
        partition: false,
      },
      {
        name: "manual_markup_cny",
        type: "decimal(18,2)",
        comment: "手工加价",
        partition: false,
      },
      {
        name: "service_shopping_request_count",
        type: "bigint",
        comment: "服务购物请求数",
        partition: false,
      },
    ],
  };
}

function installFetch(
  tables: TableRow[] | ((project: string) => TableRow[]),
  categories: unknown[] = [],
  detailFailure?: () => boolean,
  projectRows: ProjectRow[] = projects,
  concepts?: (url: URL) => Response | Promise<Response>,
) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/api/v1/projects") return Response.json(projectRows);
      if (url.startsWith("/api/v1/concepts"))
        return (
          concepts?.(new URL(url, "http://localhost")) ??
          Response.json({ items: [], total: 0 })
        );
      if (url.startsWith("/api/v1/categories"))
        return Response.json(categories);
      if (url.startsWith("/api/v1/tables?")) {
        const projectId =
          new URL(url, "http://localhost").searchParams.get("project") ?? "";
        return Response.json(
          typeof tables === "function" ? tables(projectId) : tables,
        );
      }
      const detail = url.match(
        /^\/api\/v1\/tables\/([^/?]+)\/([^/?]+)(?:\?.*)?$/,
      );
      if (detail) {
        if (detailFailure?.()) return new Response("", { status: 500 });
        const database = decodeURIComponent(detail[1]);
        const name = decodeURIComponent(detail[2]);
        const projectId =
          new URL(url, "http://localhost").searchParams.get("project") ?? "";
        const rows = typeof tables === "function" ? tables(projectId) : tables;
        const row = rows.find(
          (item) => item.database === database && item.name === name,
        );
        return row ? Response.json(row) : new Response("", { status: 404 });
      }
      if (url.startsWith("/api/v1/table-lineage"))
        return Response.json({ upstream: [], downstream: [], tasks: [] });
      if (url.startsWith("/api/v1/column-lineage"))
        return Response.json({ upstream: [], downstream: [] });
      if (url.startsWith("/api/v1/document"))
        return Response.json({
          path: "metrics/sales.md",
          category: "metrics",
          content: "订单定义",
          start_line: 1,
          generated: false,
        });
      return Response.json({});
    }),
  );
}

function deferredResponse() {
  let resolve!: (value: Response) => void;
  const promise = new Promise<Response>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

function treeTitles(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll(".ant-tree-title")).map(
    (node) => node.textContent?.trim() ?? "",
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
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  clearTableDetailCache();
});

test("按数仓层次分组，层和库都显示表数", async () => {
  const tables = [
    table("ods", "ods_order"),
    table("ods", "ods_user"),
    table("dwd", "dwd_order"),
    table("dws", "dws_order"),
    table("dwt", "dwt_order"),
    table("dm", "dm_sales"),
    table("app", "app_report"),
    table("dimensions", "dim_date"),
    table("tmp", "tmp_import"),
    table("quick", "quick_lookup"),
  ];
  installFetch(tables);
  const { container } = render(
    <KnowledgePage token="token" messages={getMessages("zh")} />,
  );

  expect(await screen.findByText("数据表 (10)")).toBeTruthy();
  await waitFor(() => expect(treeTitles(container)).toContain("ods (2)"));
  const titles = treeTitles(container);
  expect(titles).toEqual(
    expect.arrayContaining([
      "原始层 (2)",
      "ods (2)",
      "明细层 (1)",
      "dwd (1)",
      "汇总层 (2)",
      "dws (1)",
      "dwt (1)",
      "集市层 (1)",
      "dm (1)",
      "应用层 (1)",
      "app (1)",
      "维度层 (1)",
      "dimensions (1)",
      "临时层 (1)",
      "tmp (1)",
      "其他层 (1)",
      "quick (1)",
    ]),
  );
  expect(titles).not.toContain("其他层 (9)");

  const order = [
    "原始层 (2)",
    "明细层 (1)",
    "汇总层 (2)",
    "集市层 (1)",
    "应用层 (1)",
    "维度层 (1)",
    "临时层 (1)",
    "其他层 (1)",
  ].map((title) => titles.indexOf(title));
  expect(order).toEqual([...order].sort((left, right) => left - right));
});

test("库名到数仓层的映射固定，未知库名归入其他层", () => {
  expect(warehouseLayer("ods")).toBe("raw");
  expect(warehouseLayer("ods_archive")).toBe("raw");
  expect(warehouseLayer("dwd")).toBe("detail");
  expect(warehouseLayer("dws")).toBe("summary");
  expect(warehouseLayer("dwt")).toBe("summary");
  expect(warehouseLayer("dm")).toBe("mart");
  expect(warehouseLayer("app")).toBe("application");
  expect(warehouseLayer("dimensions")).toBe("dimension");
  expect(warehouseLayer("tmp")).toBe("temporary");
  expect(warehouseLayer("quick")).toBe("other");
  expect(warehouseLayer("test")).toBe("other");
});

test("默认只展开选中表所在的库，折叠的库不渲染子节点", async () => {
  installFetch([table("ods", "ods_selected"), table("app", "app_hidden")]);
  const { container } = render(
    <KnowledgePage token="token" messages={getMessages("zh")} />,
  );

  expect(
    await screen.findByRole("button", { name: "ods_selected" }),
  ).toBeTruthy();
  expect(screen.queryByRole("button", { name: "app_hidden" })).toBeNull();

  fireEvent.click(screen.getByText("app (1)"));
  expect(
    await screen.findByRole("button", { name: "app_hidden" }),
  ).toBeTruthy();
  expect(container.querySelectorAll("*").length).toBeGreaterThan(0);
});

test("大量表时首次只渲染选中库，DOM 节点低于 3000", async () => {
  const distribution: [string, number][] = [
    ["quick", 518],
    ["app", 462],
    ["dm", 265],
    ["tmp", 118],
    ["dimensions", 114],
    ["ods", 63],
    ["dwd", 24],
    ["test", 14],
    ["dws", 9],
    ["dwt", 207],
  ];
  const tables = distribution.flatMap(([database, count]) =>
    Array.from({ length: count }, (_, index) =>
      table(database, `${database}_table_${index}`),
    ),
  );
  expect(tables).toHaveLength(1794);
  installFetch(tables);
  const { container } = render(
    <KnowledgePage token="token" messages={getMessages("zh")} />,
  );

  expect(await screen.findByText("数据表 (1794)")).toBeTruthy();
  await waitFor(() =>
    expect(container.querySelectorAll("*").length).toBeLessThan(3000),
  );
  expect(screen.getByRole("button", { name: "quick_table_0" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "app_table_0" })).toBeNull();
  expect(screen.getByRole("button", { name: "quick_table_99" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "quick_table_100" })).toBeNull();
  fireEvent.click(screen.getByText("更多 (418)"));
  expect(
    await screen.findByRole("button", { name: "quick_table_199" }),
  ).toBeTruthy();
});

test("搜索在树数据层过滤，并展开命中的库", async () => {
  installFetch([table("quick", "quick_orders"), table("dm", "dm_customers")]);
  const { container } = render(
    <KnowledgePage token="token" messages={getMessages("zh")} />,
  );

  expect(
    await screen.findByRole("button", { name: "quick_orders" }),
  ).toBeTruthy();
  fireEvent.change(screen.getByLabelText(getMessages("zh").searchKnowledge), {
    target: { value: "customer" },
  });

  expect(
    await screen.findByRole("button", { name: "dm_customers" }),
  ).toBeTruthy();
  expect(screen.queryByRole("button", { name: "quick_orders" })).toBeNull();
  await waitFor(() => expect(treeTitles(container)).toContain("数据表 (1)"));
  expect(treeTitles(container)).toContain("集市层 (1)");
  expect(treeTitles(container)).toContain("dm (1)");
  expect(treeTitles(container)).not.toContain("quick (1)");
});

test("文档分组仍可展开并打开文档", async () => {
  installFetch(
    [],
    [
      {
        ref: "category:metrics",
        name: "指标",
        description: "",
        documents: [
          { ref: "document:metrics/sales.md", path: "metrics/sales.md" },
        ],
      },
    ],
  );
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  fireEvent.click(await screen.findByText("知识文档 (1)"));
  fireEvent.click(await screen.findByText("指标"));
  fireEvent.click(
    await screen.findByRole("button", { name: "metrics/sales.md" }),
  );
  expect(await screen.findByText(/订单定义/)).toBeTruthy();
});

test.each([true, false])(
  "transitions the document write entry when mapped=%s",
  async (mapped) => {
    const ref = "document:model/orders/policy.md";
    const coexistence = mapped
      ? {
          divergent: true,
          entries: ["knowledge:orders/policy@0123456789abcdef0123456789abcdef"],
        }
      : undefined;
    const row = { ref, path: "policy.md", coexistence };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (url === "/api/v1/projects") return Response.json(projects);
        if (url.startsWith("/api/v1/categories"))
          return Response.json([
            {
              ref: "category:model",
              name: "规则",
              description: "",
              documents: [row],
            },
          ]);
        if (url.startsWith("/api/v1/document"))
          return Response.json({
            ...row,
            category: "model",
            content: "口径正文",
            start_line: 1,
            generated: false,
          });
        if (url.startsWith("/api/v1/concepts"))
          return Response.json({ items: [], total: 0 });
        return Response.json([]);
      }),
    );
    const messages = getMessages("zh");
    render(<KnowledgePage token={`migration-${mapped}`} messages={messages} />);
    await expandKnowledgeGroup("知识文档 (1)");
    await expandKnowledgeGroup("规则");
    const rowButton = await screen.findByRole("button", { name: "policy.md" });
    expect(rowButton.textContent?.includes(messages.documentDivergence)).toBe(
      mapped,
    );
    fireEvent.click(rowButton);
    expect(await screen.findByText("口径正文")).toBeTruthy();
    expect(screen.queryAllByText(messages.documentDivergence)).toHaveLength(
      mapped ? 2 : 0,
    );
    expect(
      screen.getByRole<HTMLButtonElement>("button", {
        name: messages.proposeCorrection,
      }).disabled,
    ).toBe(mapped);
  },
);

test("列表请求带 summary 视图，点击表后请求详情并按 ref 缓存", async () => {
  const tables = [table("shop", "orders"), table("shop", "customers")];
  installFetch(tables);
  const fetcher = fetch as unknown as ReturnType<typeof vi.fn>;
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  expect(await screen.findByRole("button", { name: "orders" })).toBeTruthy();
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(([url]) => {
        if (!String(url).startsWith("/api/v1/tables?")) return false;
        const params = new URL(String(url), "http://localhost").searchParams;
        return (
          params.get("view") === "summary" &&
          params.get("project") === "default"
        );
      }),
    ).toBe(true),
  );
  await screen.findByText("日期分区");
  const detailCalls = () =>
    fetcher.mock.calls.filter(
      ([url]) =>
        String(url).startsWith("/api/v1/tables/shop/orders?") ||
        String(url).startsWith("/api/v1/tables/shop/customers?"),
    );
  await waitFor(() => expect(detailCalls()).toHaveLength(1));

  fireEvent.click(screen.getByRole("button", { name: "customers" }));
  await waitFor(() => expect(detailCalls()).toHaveLength(2));
  fireEvent.click(screen.getByRole("button", { name: "orders" }));
  fireEvent.click(screen.getByRole("button", { name: "customers" }));
  await waitFor(() => expect(detailCalls()).toHaveLength(2));
});

test("详情请求失败显示错误，重试后恢复", async () => {
  let fail = true;
  installFetch([table("shop", "orders")], [], () => fail);
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  expect(await screen.findByText("表详情加载失败")).toBeTruthy();
  expect(screen.getByRole("button", { name: /重\s*试/ })).toBeTruthy();
  fail = false;
  fireEvent.click(screen.getByRole("button", { name: /重\s*试/ }));
  expect(await screen.findByText("日期分区")).toBeTruthy();
  expect(screen.queryByRole("button", { name: /重\s*试/ })).toBeNull();
});

test("字段表放在横向滚动容器里", async () => {
  installFetch([table("shop", "orders")]);
  const { container } = render(
    <KnowledgePage token="token" messages={getMessages("zh")} />,
  );

  expect(await screen.findByText("日期分区")).toBeTruthy();
  const scroll = container.querySelector(".knowledge-table-scroll");
  expect(scroll).not.toBeNull();
  expect(scroll?.querySelector("table.data-table")).not.toBeNull();
  expect(scroll?.getAttribute("tabindex")).toBe("0");
  expect(scroll?.getAttribute("role")).toBe("region");
  expect(scroll?.getAttribute("aria-label")).toBe("字段");
});

test("长字段名和类型列使用不换行的列标记", async () => {
  installFetch([table("shop", "orders")]);
  const { container } = render(
    <KnowledgePage token="token" messages={getMessages("zh")} />,
  );

  expect(
    await screen.findByRole("button", { name: "air_segment_income_cny" }),
  ).toBeTruthy();
  expect(
    screen.getByRole("button", { name: "service_shopping_request_count" }),
  ).toBeTruthy();
  const headers = container.querySelectorAll("th.field-name, th.field-type");
  expect(headers.length).toBe(2);
  const nameCell = screen
    .getByRole("button", { name: "air_segment_income_cny" })
    .closest("td");
  expect(nameCell?.classList.contains("field-name")).toBe(true);
  const typeCell = container.querySelector("td.field-type");
  expect(typeCell?.textContent).toBe("string");
  expect(typeCell?.getAttribute("title")).toBeNull();
  expect(
    container.querySelector("td.field-comment")?.getAttribute("title"),
  ).toBeNull();
});

test("搜索仍按表名过滤，并继续使用 summary 视图", async () => {
  const tables = [table("quick", "quick_orders"), table("dm", "dm_customers")];
  installFetch(tables);
  const fetcher = fetch as unknown as ReturnType<typeof vi.fn>;
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  expect(
    await screen.findByRole("button", { name: "quick_orders" }),
  ).toBeTruthy();
  fireEvent.change(screen.getByLabelText(getMessages("zh").searchKnowledge), {
    target: { value: "customer" },
  });
  expect(
    await screen.findByRole("button", { name: "dm_customers" }),
  ).toBeTruthy();
  expect(screen.queryByRole("button", { name: "quick_orders" })).toBeNull();
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(([url]) => {
        const value = String(url);
        return (
          value.includes("search=customer") && value.includes("view=summary")
        );
      }),
    ).toBe(true),
  );
});

test("切换项目后请求带新项目并清空已选表、详情和纠错草稿", async () => {
  installFetch(
    (projectId) =>
      projectId === "finance"
        ? [table("dwd", "finance_orders")]
        : [table("shop", "orders")],
    [],
    undefined,
    [project("default", "业务数据"), project("finance", "财务数据")],
  );
  const fetcher = fetch as unknown as ReturnType<typeof vi.fn>;
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  expect(await screen.findByRole("button", { name: "orders" })).toBeTruthy();
  expect(await screen.findByText("日期分区")).toBeTruthy();

  fireEvent.mouseDown(screen.getByRole("combobox", { name: "项目" }));
  fireEvent.click(await screen.findByTitle("财务数据"));

  expect(await screen.findByText("dwd (1)")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "orders" })).toBeNull();
  expect(await screen.findByText("从左侧选择一张表或一份文档")).toBeTruthy();
  expect(screen.queryByText("日期分区")).toBeNull();
  fireEvent.click(screen.getByText("dwd (1)"));
  expect(
    await screen.findByRole("button", { name: "finance_orders" }),
  ).toBeTruthy();

  await waitFor(() => {
    const urls = fetcher.mock.calls.map(([url]) => String(url));
    const tableList = urls.filter((url) => url.startsWith("/api/v1/tables?"));
    const categories = urls.filter((url) =>
      url.startsWith("/api/v1/categories"),
    );
    expect(tableList.at(-1)).toContain("project=finance");
    expect(categories.at(-1)).toContain("project=finance");
  });

  fireEvent.click(screen.getByRole("button", { name: "finance_orders" }));
  expect(await screen.findByText("日期分区")).toBeTruthy();
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(
        ([url]) =>
          String(url).startsWith("/api/v1/tables/dwd/finance_orders?") &&
          String(url).includes("project=finance"),
      ),
    ).toBe(true),
  );
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(
        ([url]) =>
          String(url).startsWith("/api/v1/table-lineage?") &&
          String(url).includes("project=finance"),
      ),
    ).toBe(true),
  );
  fireEvent.click(
    screen.getByRole("button", { name: "air_segment_income_cny" }),
  );
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(
        ([url]) =>
          String(url).startsWith("/api/v1/column-lineage?") &&
          String(url).includes("project=finance"),
      ),
    ).toBe(true),
  );

  fireEvent.click(screen.getByRole("button", { name: "提出纠错" }));
  const dialog = await screen.findByRole("dialog");
  fireEvent.change(within(dialog).getByLabelText("替换后的说明"), {
    target: { value: "新说明" },
  });
  fireEvent.change(within(dialog).getByLabelText("纠错理由"), {
    target: { value: "项目切换后仍应带项目" },
  });
  fireEvent.click(within(dialog).getByRole("button", { name: "提出纠错" }));
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(
        ([url, init]) =>
          String(url) === "/api/v1/corrections?project=finance" &&
          init?.method === "POST",
      ),
    ).toBe(true),
  );
});

test("切换项目后重置表分页与树的展开状态", async () => {
  const many = Array.from({ length: 101 }, (_, index) =>
    table("quick", `quick_${index}`),
  );
  installFetch(
    (projectId) =>
      projectId === "finance" ? [table("dwd", "finance_orders")] : many,
    [],
    undefined,
    [project("default", "业务数据"), project("finance", "财务数据")],
  );
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  expect(await screen.findByText("更多 (1)")).toBeTruthy();
  fireEvent.click(screen.getByText("更多 (1)"));
  expect(await screen.findByRole("button", { name: "quick_100" })).toBeTruthy();

  fireEvent.mouseDown(screen.getByRole("combobox", { name: "项目" }));
  fireEvent.click(await screen.findByTitle("财务数据"));
  expect(await screen.findByText("dwd (1)")).toBeTruthy();

  fireEvent.mouseDown(screen.getByRole("combobox", { name: "项目" }));
  fireEvent.click(await screen.findByTitle("业务数据"));
  expect(await screen.findByText("quick (101)")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "quick_100" })).toBeNull();
  fireEvent.click(screen.getByText("quick (101)"));
  expect(await screen.findByText("更多 (1)")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "quick_100" })).toBeNull();
}, 15_000);

test("文档型项目不渲染数据表，知识文档请求带项目", async () => {
  localStorage.setItem(PROJECT_STORAGE_KEY, "docs");
  installFetch(
    [table("shop", "orders")],
    [
      {
        ref: "category:platform",
        name: "平台",
        description: "",
        documents: [{ ref: "document:platform/a.md", path: "platform/a.md" }],
      },
    ],
  );
  const fetcher = fetch as unknown as ReturnType<typeof vi.fn>;
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  expect(await screen.findByText("Platform Docs")).toBeTruthy();
  expect(await screen.findByText("知识文档 (1)")).toBeTruthy();
  expect(screen.queryByText(/数据表/)).toBeNull();
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(
        ([url]) =>
          String(url).startsWith("/api/v1/categories?") &&
          String(url).includes("project=docs"),
      ),
    ).toBe(true),
  );
  expect(
    fetcher.mock.calls.some(([url]) =>
      String(url).startsWith("/api/v1/tables?"),
    ),
  ).toBe(false);

  fireEvent.click(screen.getByText("平台"));
  fireEvent.click(await screen.findByRole("button", { name: "platform/a.md" }));
  expect(await screen.findByText(/订单定义/)).toBeTruthy();
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(
        ([url]) =>
          String(url).startsWith("/api/v1/document?") &&
          String(url).includes("project=docs"),
      ),
    ).toBe(true),
  );
});

test("切换项目后丢弃旧项目迟到的文档响应", async () => {
  const pendingDocument = deferredResponse();
  const fetcher = vi.fn(async (url: string) => {
    if (url === "/api/v1/projects")
      return Response.json([
        project("docs", "Platform Docs", "document"),
        project("finance", "财务数据"),
      ]);
    if (url.startsWith("/api/v1/categories"))
      return Response.json([
        {
          ref: "category:platform",
          name: "平台",
          description: "",
          documents: [{ ref: "document:platform/a.md", path: "platform/a.md" }],
        },
      ]);
    if (url.startsWith("/api/v1/tables?")) return Response.json([]);
    if (url.startsWith("/api/v1/document")) return pendingDocument.promise;
    return Response.json({});
  });
  vi.stubGlobal("fetch", fetcher);
  localStorage.setItem(PROJECT_STORAGE_KEY, "docs");
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  fireEvent.click(await screen.findByText("平台"));
  fireEvent.click(await screen.findByRole("button", { name: "platform/a.md" }));
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(([url]) =>
        String(url).startsWith("/api/v1/document"),
      ),
    ).toBe(true),
  );

  fireEvent.mouseDown(screen.getByRole("combobox", { name: "项目" }));
  fireEvent.click(await screen.findByTitle("财务数据"));

  await act(async () => {
    pendingDocument.resolve(
      Response.json({
        path: "platform/a.md",
        category: "platform",
        content: "旧项目文档",
        start_line: 1,
        generated: false,
      }),
    );
    await pendingDocument.promise;
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

  expect(screen.queryByText("旧项目文档")).toBeNull();
  expect(screen.getByText("从左侧选择一张表或一份文档")).toBeTruthy();
});

test("切换项目后丢弃旧项目迟到的表列表响应", async () => {
  const pendingTables = deferredResponse();
  const fetcher = vi.fn(async (url: string) => {
    if (url === "/api/v1/projects")
      return Response.json([
        project("default", "业务数据"),
        project("finance", "财务数据"),
      ]);
    if (url.startsWith("/api/v1/categories")) return Response.json([]);
    if (url.startsWith("/api/v1/tables?")) {
      const projectId =
        new URL(url, "http://localhost").searchParams.get("project") ?? "";
      return projectId === "default"
        ? pendingTables.promise
        : Response.json([table("dwd", "finance_orders")]);
    }
    return Response.json({});
  });
  vi.stubGlobal("fetch", fetcher);
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(
        ([url]) =>
          String(url).startsWith("/api/v1/tables?") &&
          String(url).includes("project=default"),
      ),
    ).toBe(true),
  );
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "项目" }));
  fireEvent.click(await screen.findByTitle("财务数据"));
  expect(await screen.findByText("dwd (1)")).toBeTruthy();
  fireEvent.click(screen.getByText("dwd (1)"));
  expect(
    await screen.findByRole("button", { name: "finance_orders" }),
  ).toBeTruthy();

  await act(async () => {
    pendingTables.resolve(Response.json([table("dwd", "orders")]));
    await pendingTables.promise;
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

  expect(screen.queryByRole("button", { name: "orders" })).toBeNull();
  expect(screen.getByRole("button", { name: "finance_orders" })).toBeTruthy();
});

test("切换项目后丢弃旧项目迟到的关联文档响应", async () => {
  const pendingDocument = deferredResponse();
  const rowWithDocs: TableRow = {
    ...table("dwd", "orders"),
    documents: [
      {
        ref: "document:metrics/sales.md",
        path: "metrics/sales.md",
        category: "metrics",
      },
    ],
  };
  const financeRow = table("dwd", "finance_orders");
  const fetcher = vi.fn(async (url: string) => {
    if (url === "/api/v1/projects")
      return Response.json([
        project("default", "业务数据"),
        project("finance", "财务数据"),
      ]);
    if (url.startsWith("/api/v1/categories")) return Response.json([]);
    if (url.startsWith("/api/v1/tables?")) {
      const projectId =
        new URL(url, "http://localhost").searchParams.get("project") ?? "";
      return Response.json(
        projectId === "default" ? [rowWithDocs] : [financeRow],
      );
    }
    const detail = url.match(
      /^\/api\/v1\/tables\/([^/?]+)\/([^/?]+)(?:\?.*)?$/,
    );
    if (detail) {
      const projectId =
        new URL(url, "http://localhost").searchParams.get("project") ?? "";
      return Response.json(projectId === "default" ? rowWithDocs : financeRow);
    }
    if (url.startsWith("/api/v1/document")) return pendingDocument.promise;
    if (url.startsWith("/api/v1/table-lineage"))
      return Response.json({ upstream: [], downstream: [], tasks: [] });
    if (url.startsWith("/api/v1/column-lineage"))
      return Response.json({ upstream: [], downstream: [] });
    return Response.json({});
  });
  vi.stubGlobal("fetch", fetcher);
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  fireEvent.click(
    await screen.findByRole("button", { name: "metrics/sales.md" }),
  );
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(([url]) =>
        String(url).startsWith("/api/v1/document"),
      ),
    ).toBe(true),
  );

  fireEvent.mouseDown(screen.getByRole("combobox", { name: "项目" }));
  fireEvent.click(await screen.findByTitle("财务数据"));
  expect(await screen.findByText("dwd (1)")).toBeTruthy();
  fireEvent.click(screen.getByText("dwd (1)"));
  fireEvent.click(
    await screen.findByRole("button", { name: "finance_orders" }),
  );
  expect(await screen.findByText("日期分区")).toBeTruthy();

  await act(async () => {
    pendingDocument.resolve(
      Response.json({
        path: "metrics/sales.md",
        category: "metrics",
        content: "旧关联文档",
        start_line: 1,
        generated: false,
      }),
    );
    await pendingDocument.promise;
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

  expect(screen.queryByText("旧关联文档")).toBeNull();
});

function projectRequests(fetcher: ReturnType<typeof vi.fn>, project: string) {
  return fetcher.mock.calls
    .map(([url]) => String(url))
    .filter((url) => {
      if (!url.startsWith("/api/")) return false;
      return (
        new URL(url, "http://localhost").searchParams.get("project") === project
      );
    });
}

test("切换项目后不用旧项目选中的表向新项目请求详情、血缘和字段血缘", async () => {
  const oldTable = "app_air_abtest_markup_di";
  installFetch(
    (projectId) => (projectId === "docs" ? [] : [table("app", oldTable)]),
    [],
    undefined,
    projects,
  );
  const fetcher = fetch as unknown as ReturnType<typeof vi.fn>;
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  expect(await screen.findByRole("button", { name: oldTable })).toBeTruthy();
  expect(await screen.findByText("日期分区")).toBeTruthy();
  fireEvent.click(
    await screen.findByRole("button", { name: "air_segment_income_cny" }),
  );
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(
        ([url]) =>
          String(url).startsWith("/api/v1/column-lineage?") &&
          String(url).includes("project=default"),
      ),
    ).toBe(true),
  );

  fireEvent.mouseDown(screen.getByRole("combobox", { name: "项目" }));
  fireEvent.click(await screen.findByTitle("Platform Docs"));
  expect(await screen.findByText("从左侧选择一张表或一份文档")).toBeTruthy();

  await waitFor(() => {
    const stale = projectRequests(fetcher, "docs").filter((url) =>
      decodeURIComponent(url).includes(oldTable),
    );
    expect(stale).toEqual([]);
  });
});

test("切换到另一个数仓项目也不复用旧项目选中的表", async () => {
  const oldTable = "app_air_abtest_markup_di";
  installFetch(
    (projectId) =>
      projectId === "finance"
        ? [table("dwd", "finance_orders")]
        : [table("app", oldTable)],
    [],
    undefined,
    [project("default", "业务数据"), project("finance", "财务数据")],
  );
  const fetcher = fetch as unknown as ReturnType<typeof vi.fn>;
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  expect(await screen.findByRole("button", { name: oldTable })).toBeTruthy();
  expect(await screen.findByText("日期分区")).toBeTruthy();

  fireEvent.mouseDown(screen.getByRole("combobox", { name: "项目" }));
  fireEvent.click(await screen.findByTitle("财务数据"));
  expect(await screen.findByText("dwd (1)")).toBeTruthy();
  expect(await screen.findByText("从左侧选择一张表或一份文档")).toBeTruthy();

  await waitFor(() => {
    const stale = projectRequests(fetcher, "finance").filter((url) =>
      decodeURIComponent(url).includes(oldTable),
    );
    expect(stale).toEqual([]);
  });
});

test("切换项目后不用旧项目已选文档向新项目请求文档", async () => {
  installFetch(
    [],
    [
      {
        ref: "category:metrics",
        name: "指标",
        description: "",
        documents: [
          { ref: "document:metrics/sales.md", path: "metrics/sales.md" },
        ],
      },
    ],
  );
  const fetcher = fetch as unknown as ReturnType<typeof vi.fn>;
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  fireEvent.click(await screen.findByText("知识文档 (1)"));
  fireEvent.click(await screen.findByText("指标"));
  fireEvent.click(
    await screen.findByRole("button", { name: "metrics/sales.md" }),
  );
  expect(await screen.findByText(/订单定义/)).toBeTruthy();

  fireEvent.mouseDown(screen.getByRole("combobox", { name: "项目" }));
  fireEvent.click(await screen.findByTitle("Platform Docs"));
  expect(await screen.findByText("从左侧选择一张表或一份文档")).toBeTruthy();

  await waitFor(() => {
    const stale = projectRequests(fetcher, "docs").filter((url) =>
      url.includes("doc_id=metrics%2Fsales.md"),
    );
    expect(stale).toEqual([]);
  });
});

test("切换项目后不再用旧项目的关联文档向新项目请求文档", async () => {
  const rowWithDocs: TableRow = {
    ...table("dwd", "orders"),
    documents: [
      {
        ref: "document:metrics/sales.md",
        path: "metrics/sales.md",
        category: "metrics",
      },
    ],
  };
  installFetch(
    (projectId) => (projectId === "docs" ? [] : [rowWithDocs]),
    [],
    undefined,
    projects,
  );
  const fetcher = fetch as unknown as ReturnType<typeof vi.fn>;
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  fireEvent.click(
    await screen.findByRole("button", { name: "metrics/sales.md" }),
  );
  expect(await screen.findByText(/订单定义/)).toBeTruthy();

  fireEvent.mouseDown(screen.getByRole("combobox", { name: "项目" }));
  fireEvent.click(await screen.findByTitle("Platform Docs"));
  expect(await screen.findByText("从左侧选择一张表或一份文档")).toBeTruthy();

  await waitFor(() => {
    const stale = projectRequests(fetcher, "docs").filter((url) =>
      url.includes("doc_id=metrics%2Fsales.md"),
    );
    expect(stale).toEqual([]);
  });
  expect(screen.queryByText(/订单定义/)).toBeNull();
});

test("展示 catalog 前缀、外键关系跳转、Markdown 文档及派生只读标识", async () => {
  const orders: TableRow & {
    catalog: string;
    relationships: {
      name: string;
      ref: string;
      from_table: string;
      from_columns: string[];
      to_table: string;
      to_columns: string[];
    }[];
  } = {
    ...table("dwd", "orders"),
    catalog: "lake",
    documents: [
      {
        ref: "document:ossie/orders.md",
        path: "ossie/orders.md",
        category: "ossie",
      },
    ],
    relationships: [
      {
        name: "fk_orders_city",
        ref: "rel:orders_city",
        from_table: "lake.dwd.orders",
        from_columns: ["city_code"],
        to_table: "dim.city",
        to_columns: ["code"],
      },
      {
        name: "fk_other_orders",
        ref: "rel:other_orders",
        from_table: "dwd.orders",
        from_columns: ["id"],
        to_table: "lake.dwd.orders",
        to_columns: ["id"],
      },
    ],
  };
  const dimCity: TableRow & { catalog?: string; relationships?: [] } = {
    ...table("dim", "city"),
    comment: "城市维度表",
    relationships: [],
  };

  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/api/v1/projects") return Response.json(projects);
      if (url.startsWith("/api/v1/categories"))
        return Response.json([
          {
            ref: "category:ossie",
            name: "ossie",
            description: "",
            documents: [
              { ref: "document:ossie/orders.md", path: "ossie/orders.md" },
            ],
          },
        ]);
      if (url.startsWith("/api/v1/tables?"))
        return Response.json(url.includes("search=") ? [] : [orders, dimCity]);
      if (url.startsWith("/api/v1/tables/dwd/orders?"))
        return Response.json(orders);
      if (url.startsWith("/api/v1/tables/dim/city?"))
        return Response.json(dimCity);
      if (url.startsWith("/api/v1/document?"))
        return Response.json({
          ref: "document:ossie/orders.md",
          path: "ossie/orders.md",
          category: "ossie",
          content: "## 指标定义\n- **GMV**：成交总额",
          start_line: 1,
          generated: true,
        });
      if (url.startsWith("/api/v1/table-lineage?"))
        return Response.json({ upstream: [], downstream: [], tasks: [] });
      return Response.json({});
    }),
  );

  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  expect(
    await screen.findByRole("heading", { level: 1, name: "lake.dwd.orders" }),
  ).toBeTruthy();
  expect(await screen.findByText("外键关系")).toBeTruthy();
  expect(screen.getByText(/fk_orders_city/)).toBeTruthy();
  expect(screen.getByRole("button", { name: "dwd.orders" })).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "dim.city" }));
  expect(
    await screen.findByRole("heading", { level: 1, name: "dim.city" }),
  ).toBeTruthy();

  await expandKnowledgeGroup("知识文档 (1)");
  await expandKnowledgeGroup("ossie");
  fireEvent.click(
    await screen.findByRole("button", { name: "ossie/orders.md" }),
  );

  expect(await screen.findByText("语义模型自动生成（只读）")).toBeTruthy();
  expect(
    screen.getByRole("heading", { level: 2, name: "指标定义" }),
  ).toBeTruthy();
  expect(screen.queryByRole("button", { name: "提出纠错" })).toBeNull();
  expect(screen.getByRole("button", { name: "语义覆盖纠错" })).toBeTruthy();

  fireEvent.change(screen.getByLabelText(getMessages("zh").searchKnowledge), {
    target: { value: "不存在的过滤词" },
  });
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "导出 Ossie" })).toBeTruthy(),
  );
});

test("支持在字段、表关联与派生文档上通过语义覆盖草案发起纠错", async () => {
  const requests: { url: string; method?: string; body?: unknown }[] = [];
  const ordersTable: TableRow & {
    relationships?: {
      name: string;
      ref: string;
      from_table: string;
      from_columns: string[];
      to_table: string;
      to_columns: string[];
    }[];
  } = {
    ...table("dwd", "orders"),
    relationships: [
      {
        ref: "relationship:fk_orders_city",
        name: "fk_orders_city",
        from_table: "dwd.orders",
        from_columns: ["city_id"],
        to_table: "dim.city",
        to_columns: ["id"],
      },
    ],
    documents: [
      {
        ref: "document:linked_rule",
        path: "knowledge/metrics/linked_rule.md",
        category: "metrics",
      },
    ],
  };

  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      requests.push({ url, method: init?.method, body });
      if (url === "/api/v1/projects") return Response.json(projects);
      if (url.startsWith("/api/v1/categories")) {
        return Response.json([
          {
            ref: "category:ossie",
            name: "ossie",
            description: "Derived Ossie docs",
            documents: [
              {
                ref: "document:ossie_orders",
                path: "ossie/orders.md",
                title: "订单语义文档",
                generated: true,
              },
            ],
          },
        ]);
      }
      if (url.startsWith("/api/v1/tables?"))
        return Response.json([ordersTable]);
      if (url.startsWith("/api/v1/tables/dwd/orders?"))
        return Response.json(ordersTable);
      if (url.startsWith("/api/v1/table-lineage"))
        return Response.json({ upstream: [], downstream: [], tasks: [] });
      if (url.startsWith("/api/v1/document")) {
        if (url.includes("linked_rule")) {
          return Response.json({
            ref: "document:linked_rule",
            category: "knowledge",
            path: "knowledge/metrics/linked_rule.md",
            title: "关联规则",
            content: "# 关联规则\n\n仅计入有效订单。",
            start_line: 1,
            end_line: 3,
            generated: false,
          });
        }
        return Response.json({
          ref: "document:ossie_orders",
          category: "ossie",
          path: "ossie/orders.md",
          title: "订单语义文档",
          content: "## 指标定义\n自动生成内容",
          start_line: 1,
          end_line: 2,
          generated: true,
        });
      }
      if (url === "/api/v1/corrections/draft" && init?.method === "POST") {
        const target = (body as { target?: string })?.target;
        if (target === "relationship:fk_orders_city") {
          return Response.json({
            target: "relationship:fk_orders_city",
            target_kind: "override",
            patch: "version: 1",
            structured_patch: {
              version: 1,
              relationships: {
                fk_orders_city: {
                  name: "fk_orders_city",
                  from_database: "dwd",
                  from_table: "orders",
                  from_columns: ["city_id"],
                  to_database: "dim",
                  to_table: "city",
                  to_columns: ["id"],
                  instructions: "仅关联有效城市记录",
                },
              },
            },
            diff: "--- overrides/semantic_overrides.yaml\n+++ overrides/semantic_overrides.yaml\n+fk_orders_city",
            gate_report: { passed: true, checks: [], errors: [] },
            resolved_path: "overrides/semantic_overrides.yaml",
            reason: "补充外键过滤规则",
            source_generated: false,
            used_llm: false,
          });
        }
        return Response.json({
          target: "document:ossie_orders",
          target_kind: "override",
          patch: "version: 1",
          structured_patch: {
            version: 1,
            tables: {
              "dwd.orders": {
                database: "dwd",
                name: "orders",
                instructions: "排除取消订单",
              },
            },
          },
          diff: "--- overrides/semantic_overrides.yaml\n+++ overrides/semantic_overrides.yaml\n+instructions: 排除取消订单",
          gate_report: { passed: true, checks: [], errors: [] },
          resolved_path: "overrides/semantic_overrides.yaml",
          reason: "补充订单模型排除条件",
          source_generated: true,
          used_llm: false,
        });
      }
      if (
        url === "/api/v1/corrections?project=default" &&
        init?.method === "POST"
      ) {
        return Response.json({ id: "prop-ossie", status: "pending" });
      }
      return Response.json({});
    }),
  );

  render(<KnowledgePage token="token" messages={getMessages("zh")} />);

  expect(
    await screen.findByRole("button", { name: /提出纠错 dt/ }),
  ).toBeTruthy();
  expect(
    screen.getByRole("button", { name: /提出纠错 fk_orders_city/ }),
  ).toBeTruthy();

  // Open linked document and verify inline correction button appears
  fireEvent.click(
    screen.getByRole("button", { name: "knowledge/metrics/linked_rule.md" }),
  );
  expect(
    await screen.findByRole("button", {
      name: /提出纠错 knowledge\/metrics\/linked_rule\.md/,
    }),
  ).toBeTruthy();

  // Trigger relationship correction draft and submit structured override
  fireEvent.click(
    screen.getByRole("button", { name: /提出纠错 fk_orders_city/ }),
  );
  const relDialog = await screen.findByRole("dialog");
  expect(
    (within(relDialog).getByLabelText("目标引用（可选）") as HTMLInputElement)
      .value,
  ).toBe("relationship:fk_orders_city");
  // Relationships disallow un-drafted direct submission
  expect(
    (
      within(relDialog).getByRole("button", {
        name: "提出纠错",
      }) as HTMLButtonElement
    ).disabled,
  ).toBe(true);
  fireEvent.change(within(relDialog).getByLabelText("纠错问题描述"), {
    target: { value: "仅关联有效城市记录" },
  });
  fireEvent.click(
    within(relDialog).getByRole("button", { name: "生成草稿预览" }),
  );
  expect(await within(relDialog).findByText("L1 预检通过")).toBeTruthy();
  fireEvent.click(within(relDialog).getByRole("button", { name: "提出纠错" }));
  await waitFor(() =>
    expect(
      requests.some(
        (req) =>
          req.url === "/api/v1/corrections?project=default" &&
          req.method === "POST" &&
          (req.body as { target?: string; target_kind?: string })?.target ===
            "relationship:fk_orders_city" &&
          (req.body as { target_kind?: string })?.target_kind === "override",
      ),
    ).toBe(true),
  );

  // Open generated Ossie doc and verify override draft & submit
  await waitFor(
    () => {
      if (!screen.queryByText("ossie")) {
        fireEvent.click(screen.getByText("知识文档 (1)"));
      }
      expect(screen.getByText("ossie")).toBeTruthy();
    },
    { timeout: 5_000 },
  );
  await waitFor(
    () => {
      if (!screen.queryByRole("button", { name: "ossie/orders.md" })) {
        fireEvent.click(screen.getByText("ossie"));
      }
      expect(
        screen.getByRole("button", { name: "ossie/orders.md" }),
      ).toBeTruthy();
    },
    { timeout: 5_000 },
  );
  fireEvent.click(screen.getByRole("button", { name: "ossie/orders.md" }));

  fireEvent.click(await screen.findByRole("button", { name: "语义覆盖纠错" }));
  const ossieDialog = await screen.findByRole("dialog");
  expect(
    within(ossieDialog).getByText(/overrides\/semantic_overrides\.yaml/),
  ).toBeTruthy();
  fireEvent.change(within(ossieDialog).getByLabelText("纠错问题描述"), {
    target: { value: "排除已取消的订单" },
  });
  fireEvent.click(
    within(ossieDialog).getByRole("button", { name: "生成草稿预览" }),
  );
  expect(await within(ossieDialog).findByText("L1 预检通过")).toBeTruthy();
  fireEvent.click(
    within(ossieDialog).getByRole("button", { name: "提出纠错" }),
  );

  await waitFor(() =>
    expect(
      requests.some(
        (req) =>
          req.url === "/api/v1/corrections?project=default" &&
          req.method === "POST" &&
          (req.body as { target_kind?: string })?.target_kind === "override",
      ),
    ).toBe(true),
  );
}, 15_000);

test("表详情歧义时显示候选并按所选 catalog 加载", async () => {
  const row = table("shop", "orders");
  installFetch([row]);
  const fallback = vi.mocked(fetch).getMockImplementation()!;
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.startsWith("/api/v1/tables/shop/orders")) {
      const catalog = new URL(url, "http://localhost").searchParams.get(
        "catalog",
      );
      if (catalog === null)
        return Response.json(
          {
            detail:
              "Ambiguous table; specify catalog. Candidates: hive.shop.orders, lake.shop.orders",
            candidates: [
              { catalog: "hive", database: "shop", name: "orders" },
              { catalog: "lake", database: "shop", name: "orders" },
            ],
          },
          { status: 422 },
        );
      return Response.json({ ...row, catalog, comment: `${catalog} chosen` });
    }
    return fallback(url, init);
  });
  vi.stubGlobal("fetch", fetcher);
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);
  fireEvent.click(
    await screen.findByRole("button", { name: "lake.shop.orders" }),
  );
  expect(await screen.findByText("lake chosen")).toBeTruthy();
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(
        ([url]) =>
          String(url).includes("table-lineage?") &&
          new URL(String(url), "http://localhost").searchParams.get("table") ===
            "lake.shop.orders",
      ),
    ).toBe(true),
  );
});

test("选择含逗号空格的目录时完整传递 catalog", async () => {
  const row = table("shop", "orders");
  installFetch([row]);
  const fallback = vi.mocked(fetch).getMockImplementation()!;
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.startsWith("/api/v1/tables/shop/orders")) {
      const catalog = new URL(url, "http://localhost").searchParams.get(
        "catalog",
      );
      if (catalog === null)
        return Response.json(
          {
            detail: "Ambiguous",
            candidates: [
              { catalog: "hive, lake", database: "shop", name: "orders" },
              { catalog: "internal", database: "shop", name: "orders" },
            ],
          },
          { status: 422 },
        );
      return Response.json({ ...row, catalog, comment: `${catalog} chosen` });
    }
    return fallback(url, init);
  });
  vi.stubGlobal("fetch", fetcher);
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);
  fireEvent.click(
    await screen.findByRole("button", { name: "hive, lake.shop.orders" }),
  );
  expect(await screen.findByText("hive, lake chosen")).toBeTruthy();
  expect(
    fetcher.mock.calls.some(
      ([url]) =>
        String(url).startsWith("/api/v1/tables/shop/orders?") &&
        new URL(String(url), "http://localhost").searchParams.get("catalog") ===
          "hive, lake",
    ),
  ).toBe(true);
});

test("外键跳转的重名候选使用各自原始库名", async () => {
  const origin = {
    ...table("src", "orders"),
    relationships: [
      {
        name: "fk",
        ref: "rel:fk",
        from_table: "src.orders",
        from_columns: ["id"],
        to_table: "db.with.dot.orders",
        to_columns: ["id"],
      },
    ],
  };
  const targets = ["hive", "lake"].map((catalog) => ({
    ...table("db.with.dot", "orders"),
    catalog,
    comment: `${catalog} selected`,
  }));
  const fetcher = vi.fn(async (url: string) => {
    if (url === "/api/v1/projects") return Response.json(projects);
    if (url.startsWith("/api/v1/categories")) return Response.json([]);
    if (url.startsWith("/api/v1/tables?"))
      return Response.json([origin, ...targets]);
    if (url.startsWith("/api/v1/tables/src/orders?"))
      return Response.json(origin);
    if (url.startsWith("/api/v1/tables/db.with.dot/orders?")) {
      const catalog = new URL(url, "http://localhost").searchParams.get(
        "catalog",
      );
      return Response.json(targets.find((row) => row.catalog === catalog));
    }
    if (url.startsWith("/api/v1/table-lineage?"))
      return Response.json({ upstream: [], downstream: [], tasks: [] });
    return Response.json({});
  });
  vi.stubGlobal("fetch", fetcher);
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);
  fireEvent.click(
    await screen.findByRole("button", { name: "db.with.dot.orders" }),
  );
  fireEvent.click(
    await screen.findByRole("button", { name: "hive.db.with.dot.orders" }),
  );
  expect(await screen.findByText("hive selected")).toBeTruthy();
  expect(
    fetcher.mock.calls.some(
      ([url]) =>
        url.startsWith("/api/v1/tables/db.with.dot/orders?") &&
        new URL(url, "http://localhost").searchParams.get("catalog") === "hive",
    ),
  ).toBe(true);
});

const retailOrders = {
  ref: "concept:retail-orders",
  name: "零售订单",
  source: "overrides",
  maps_to_count: 3,
  metric_count: 1,
  synonyms: ["交易", "Retail Purchases", "零售交易", "业务订单", "商店订单"],
};

const ossieOrders = {
  ...retailOrders,
  ref: "concept:sales__orders",
  name: "Sales Orders",
  source: "ossie",
  synonyms: [],
};

const retailDetail = {
  ...retailOrders,
  description: "订单统计口径",
  maps_to: [
    {
      ref: "field:retail.dw.orders.id",
      name: "retail.dw.orders.id",
      is_primary: true,
      description: "订单编号",
      condition: "id IS NOT NULL",
    },
    {
      ref: "field:wholesale.dw.orders.id",
      name: "wholesale.dw.orders.id",
      is_primary: false,
    },
    {
      ref: "table:retail.dw.orders",
      name: "retail.dw.orders",
      is_primary: false,
    },
  ],
  metrics: [
    {
      ref: "metric:retail-order-count",
      name: "零售订单数",
      expression: "COUNT(*)",
      dialect: "hive",
      grain: "order",
    },
  ],
};

async function expandKnowledgeGroup(name: string) {
  await waitFor(
    () => {
      const title = screen.getByText(name);
      const row = title.closest('[role="treeitem"]');
      if (row?.getAttribute("aria-expanded") !== "true") fireEvent.click(title);
      expect(row?.getAttribute("aria-expanded")).toBe("true");
    },
    { timeout: 5_000 },
  );
}

async function switchKnowledgeProject(name: string) {
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "项目" }));
  fireEvent.click(await screen.findByTitle(name));
}

test("概念相关文档按当前项目和文档 ref 打开阅读", async () => {
  localStorage.setItem(PROJECT_STORAGE_KEY, "retail");
  const docRef = "document:metrics/sales.md";
  installFetch([], [], undefined, [project("retail", "Retail")], (url) =>
    url.pathname.endsWith("/concepts")
      ? Response.json({ total: 1, items: [retailOrders] })
      : Response.json({
          ...retailDetail,
          documents: [{ ref: docRef, name: "销售口径" }],
        }),
  );
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);
  await expandKnowledgeGroup("业务术语 (1)");
  fireEvent.click(await screen.findByRole("button", { name: /零售订单/ }));
  const detail = within(screen.getByRole("main"));
  expect(await detail.findByRole("heading", { name: "相关文档" })).toBeTruthy();
  fireEvent.click(detail.getByRole("button", { name: "销售口径" }));
  expect(await detail.findByText("订单定义")).toBeTruthy();
  expect(vi.mocked(fetch)).toHaveBeenCalledWith(
    "/api/v1/document?doc_id=document%3Ametrics%2Fsales.md&project=retail",
    expect.any(Object),
  );
});

test("业务术语展示详情，按 ref 跳转到表与字段，未匹配映射保留文本", async () => {
  const orders = {
    ...table("dw", "orders"),
    catalog: "retail",
    ref: "table:retail.dw.orders",
    fields: [{ name: "id", type: "bigint", comment: "", partition: false }],
  };
  const category = {
    ref: "category:metrics",
    name: "指标文档",
    documents: [{ ref: "document:metrics/sales.md", path: "metrics/sales.md" }],
  };
  installFetch([orders], [category], undefined, projects, (url) =>
    url.pathname.endsWith("/concepts")
      ? Response.json({
          total: 4,
          items: [
            retailOrders,
            ossieOrders,
            {
              ...ossieOrders,
              ref: "concept:null",
              name: "Unknown Orders",
              source: null,
            },
            {
              ...ossieOrders,
              ref: "concept:discovery",
              name: "Discovered Orders",
              source: "discovery",
            },
          ],
        })
      : Response.json(retailDetail),
  );
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);
  const detail = within(screen.getByRole("main"));
  expect(
    await detail.findByRole("heading", { name: "retail.dw.orders" }),
  ).toBeTruthy();
  await expandKnowledgeGroup("业务术语 (4)");
  const concept = await screen.findByRole("button", { name: /零售订单/ });
  expect(within(concept).getByText("人工")).toBeTruthy();
  expect(
    within(screen.getByRole("button", { name: /Sales Orders/ })).getByText(
      "Ossie 派生",
    ),
  ).toBeTruthy();
  for (const name of [/Unknown Orders/, /Discovered Orders/]) {
    expect(
      within(screen.getByRole("button", { name })).getByText("其他"),
    ).toBeTruthy();
  }
  fireEvent.click(concept);
  expect(await detail.findByRole("heading", { name: "零售订单" })).toBeTruthy();
  expect(concept.closest('[aria-selected="true"]')).toBeTruthy();
  for (const text of [
    "订单统计口径",
    "人工",
    "交易",
    "映射字段",
    "首选字段",
    "映射说明",
    "订单编号",
    "id IS NOT NULL",
    "关联指标",
    "零售订单数",
    "COUNT(*)",
    "表达式",
    "方言",
    "hive",
    "粒度",
    "order",
    "wholesale.dw.orders.id",
  ]) {
    expect(detail.getByText(text)).toBeTruthy();
  }
  expect(detail.queryByText("商店订单")).toBeNull();
  fireEvent.click(detail.getByRole("button", { name: /展开/ }));
  expect(detail.getByText("商店订单")).toBeTruthy();
  fireEvent.click(detail.getByRole("button", { name: /收起/ }));
  expect(detail.queryByText("商店订单")).toBeNull();
  expect(detail.queryByRole("button", { name: /wholesale|编辑/ })).toBeNull();
  const propose = detail.getByRole("button", { name: "提出纠错" });
  expect(propose).toBeTruthy();
  fireEvent.click(propose);
  expect(await screen.findByRole("dialog")).toBeTruthy();
  expect(
    detail.queryByRole("link", { name: "wholesale.dw.orders.id" }),
  ).toBeNull();
  expect(detail.queryByRole("textbox")).toBeNull();

  fireEvent.click(detail.getByRole("button", { name: "retail.dw.orders.id" }));
  expect(
    await detail.findByRole("heading", { name: "retail.dw.orders" }),
  ).toBeTruthy();
  expect(
    (await detail.findByRole("button", { name: "id" })).getAttribute(
      "aria-expanded",
    ),
  ).toBe("true");
  fireEvent.click(await screen.findByRole("button", { name: /零售订单/ }));
  await expandKnowledgeGroup("知识文档 (1)");
  await expandKnowledgeGroup("指标文档");
  const document = await screen.findByRole("button", {
    name: "metrics/sales.md",
  });
  fireEvent.click(document);
  expect(await detail.findByText("订单定义")).toBeTruthy();
  fireEvent.click(await screen.findByRole("button", { name: /零售订单/ }));
  expect(await detail.findByRole("heading", { name: "零售订单" })).toBeTruthy();
  expect(detail.queryByText("订单定义")).toBeNull();
  fireEvent.click(detail.getByRole("button", { name: "retail.dw.orders" }));
  expect(
    await detail.findByRole("heading", { name: "retail.dw.orders" }),
  ).toBeTruthy();
});

test("搜索业务术语按归一化关键词查找名称和同义词，并显示匹配数", async () => {
  const request = vi.fn((url: URL) => {
    const keyword = url.searchParams.get("name");
    if (keyword === null)
      return Response.json({ total: 202, items: [ossieOrders] });
    if (keyword === "sales orders")
      return Response.json({ total: 1, items: [ossieOrders] });
    // This term appears after page one of the unfiltered list.
    if (keyword === "retail purchases")
      return Response.json({ total: 1, items: [retailOrders] });
    return Response.json({ total: 0, items: [] });
  });
  installFetch([], [], undefined, projects, request);
  render(<KnowledgePage token="token" messages={getMessages("en")} />);
  expect(await screen.findByText("Business Terms (202)")).toBeTruthy();
  const search = screen.getByRole("textbox");
  fireEvent.change(search, { target: { value: "  SALES ORDERS  " } });
  expect(await screen.findByText("Business Terms (1)")).toBeTruthy();
  expect(
    within(screen.getByRole("button", { name: /Sales Orders/ })).getByText(
      "Ossie",
    ),
  ).toBeTruthy();
  fireEvent.change(search, { target: { value: "rEtAiL pUrChAsEs" } });
  expect(
    within(await screen.findByRole("button", { name: /零售订单/ })).getByText(
      "Manual",
    ),
  ).toBeTruthy();
  expect(screen.queryByRole("button", { name: /Sales Orders/ })).toBeNull();
  fireEvent.change(search, { target: { value: "missing concept" } });
  expect(await screen.findByText("Business Terms (0)")).toBeTruthy();
  expect(screen.queryByRole("button", { name: /零售订单/ })).toBeNull();
  await waitFor(() =>
    expect(
      request.mock.calls.map(([url]) => url.searchParams.get("name")),
    ).toEqual([null, "sales orders", "retail purchases", "missing concept"]),
  );
});

test("文档型项目既不请求也不列出业务术语", async () => {
  localStorage.setItem(PROJECT_STORAGE_KEY, "docs");
  installFetch([], [], undefined, projects);
  const fetcher = vi.mocked(fetch);
  render(<KnowledgePage token="token" messages={getMessages("en")} />);
  expect(await screen.findByText("Platform Docs")).toBeTruthy();
  expect(screen.queryByText(/Business Terms/)).toBeNull();
  expect(
    fetcher.mock.calls.some(([url]) =>
      String(url).includes("/api/v1/concepts"),
    ),
  ).toBe(false);
});

test.each([400, 500, "network"])(
  "业务术语首页请求失败 (%s) 可重试，表与文档仍可用",
  async (failure) => {
    const category = {
      ref: "category:metrics",
      name: "指标文档",
      documents: [
        { ref: "document:metrics/sales.md", path: "metrics/sales.md" },
      ],
    };
    const request = vi.fn((url: URL) => {
      if (url.searchParams.get("page") === "1" && request.mock.calls.length > 1)
        return Response.json({ total: 1, items: [ossieOrders] });
      if (typeof failure !== "number")
        return Promise.reject(new Error("network"));
      return new Response("", { status: failure });
    });
    installFetch(
      [table("app", "orders")],
      [category],
      undefined,
      projects,
      request,
    );
    render(<KnowledgePage token="token" messages={getMessages("zh")} />);
    expect(await screen.findByText("业务术语加载失败，请重试")).toBeTruthy();
    fireEvent.click(await screen.findByRole("button", { name: "orders" }));
    expect(
      await screen.findByRole("heading", { name: "app.orders" }),
    ).toBeTruthy();
    await expandKnowledgeGroup("知识文档 (1)");
    await expandKnowledgeGroup("指标文档");
    fireEvent.click(
      await screen.findByRole("button", { name: "metrics/sales.md" }),
    );
    expect(await screen.findByText("订单定义")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /^重\s*试$/ }));
    await expandKnowledgeGroup("业务术语 (1)");
    expect(
      await screen.findByRole("button", { name: /Sales Orders/ }),
    ).toBeTruthy();
    expect(screen.queryByText("业务术语加载失败，请重试")).toBeNull();
  },
);

test("搜索业务术语的首页失败后以相同关键词重试", async () => {
  const pendingSearch = deferredResponse();
  const request = vi.fn((url: URL) => {
    const name = url.searchParams.get("name");
    if (name === "stale") return pendingSearch.promise;
    if (name === "sales orders" && request.mock.calls.length === 3)
      return new Response("", { status: 500 });
    return Response.json({ total: 1, items: [ossieOrders] });
  });
  installFetch([], [], undefined, projects, request);
  render(<KnowledgePage token="token" messages={getMessages("en")} />);
  expect(await screen.findByText("Business Terms (1)")).toBeTruthy();
  const search = screen.getByRole("textbox", { name: "Search knowledge" });
  fireEvent.change(search, { target: { value: "stale" } });
  fireEvent.change(search, { target: { value: "  Sales Orders  " } });
  expect(
    await screen.findByText("Could not load business terms. Try again"),
  ).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(
    await screen.findByRole("button", { name: /Sales Orders/ }),
  ).toBeTruthy();
  await act(async () =>
    pendingSearch.resolve(new Response("", { status: 500 })),
  );
  expect(
    screen.queryByText("Could not load business terms. Try again"),
  ).toBeNull();
  expect(
    request.mock.calls.map(([url]) => [
      url.searchParams.get("name"),
      url.searchParams.get("page"),
    ]),
  ).toEqual([
    [null, "1"],
    ["stale", "1"],
    ["sales orders", "1"],
    ["sales orders", "1"],
  ]);
});

test("切换项目清空知识搜索，按完整 ref 链接映射字段", async () => {
  const orders = {
    ...table("dw", "orders"),
    catalog: "retail",
    ref: "table:retail.dw.orders",
    fields: [{ name: "id", type: "bigint", comment: "", partition: false }],
  };
  const sameName = {
    ...orders,
    catalog: "other",
    ref: "table:other.dw.orders",
  };
  installFetch(
    (id) => (id === "retail" ? [sameName, orders] : [table("dw", "legacy")]),
    [],
    undefined,
    [...projects, project("retail", "Retail")],
    (url) => {
      if (!url.pathname.endsWith("/concepts"))
        return Response.json(retailDetail);
      return Response.json(
        url.searchParams.get("project") === "retail" &&
          !url.searchParams.has("name")
          ? { total: 1, items: [retailOrders] }
          : { total: 0, items: [] },
      );
    },
  );
  const fetcher = vi.mocked(fetch);
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);
  expect(
    await screen.findByRole("heading", { name: "dw.legacy" }),
  ).toBeTruthy();
  const search = screen.getByRole<HTMLInputElement>("textbox", {
    name: "搜索知识",
  });
  fireEvent.change(search, { target: { value: "legacy" } });
  await waitFor(() =>
    expect(
      projectRequests(fetcher, "default").some(
        (url) =>
          url.startsWith("/api/v1/tables?") &&
          new URL(url, "http://localhost").searchParams.get("search") ===
            "legacy",
      ),
    ).toBe(true),
  );
  await switchKnowledgeProject("Retail");
  await waitFor(() => {
    const firstRequest = projectRequests(fetcher, "retail").find((url) =>
      url.startsWith("/api/v1/tables?"),
    );
    expect(firstRequest).toBeDefined();
    expect(
      new URL(firstRequest!, "http://localhost").searchParams.has("search"),
    ).toBe(false);
  });
  expect(search.value).toBe("");
  await expandKnowledgeGroup("业务术语 (1)");
  fireEvent.click(await screen.findByRole("button", { name: /零售订单/ }));
  const detail = within(screen.getByRole("main"));
  fireEvent.click(
    await detail.findByRole("button", { name: "retail.dw.orders.id" }),
  );
  expect(
    await detail.findByRole("heading", { name: "retail.dw.orders" }),
  ).toBeTruthy();
  expect(detail.queryByRole("heading", { name: "other.dw.orders" })).toBeNull();
});

test.each(["表", "概念"])(
  "离开关联文档所属表，切换到%s后忽略迟到响应",
  async (destination) => {
    const pendingDocument = deferredResponse();
    const orders = {
      ...table("dwd", "orders"),
      documents: [
        {
          ref: "document:metrics/sales.md",
          path: "metrics/sales.md",
          category: "metrics",
        },
      ],
    };
    installFetch(
      [orders, table("dwd", "returns")],
      [],
      undefined,
      projects,
      (url) =>
        url.pathname.endsWith("/concepts")
          ? Response.json({ total: 1, items: [retailOrders] })
          : Response.json(retailDetail),
    );
    const fetcher = vi.mocked(fetch);
    const mockFetch = fetcher.getMockImplementation()!;
    fetcher.mockImplementation((url, options) =>
      String(url).startsWith("/api/v1/document?")
        ? pendingDocument.promise
        : mockFetch(url, options),
    );
    render(<KnowledgePage token="token" messages={getMessages("zh")} />);
    fireEvent.click(
      await screen.findByRole("button", { name: "metrics/sales.md" }),
    );
    expect(
      projectRequests(fetcher, "default").some((url) =>
        url.startsWith("/api/v1/document?"),
      ),
    ).toBe(true);

    const detail = within(screen.getByRole("main"));
    if (destination === "表") {
      fireEvent.click(screen.getByRole("button", { name: "returns" }));
      expect(await detail.findByText("日期分区")).toBeTruthy();
    } else {
      await expandKnowledgeGroup("业务术语 (1)");
      fireEvent.click(await screen.findByRole("button", { name: /零售订单/ }));
      expect(
        await detail.findByRole("heading", { name: "零售订单" }),
      ).toBeTruthy();
    }
    await act(async () =>
      pendingDocument.resolve(
        destination === "表"
          ? Response.json({
              path: "metrics/sales.md",
              category: "metrics",
              content: "迟到的关联文档内容",
              start_line: 1,
              generated: false,
            })
          : new Response("", { status: 500 }),
      ),
    );
    expect(detail.queryByText("迟到的关联文档内容")).toBeNull();
    expect(screen.queryByText("无法获取状态")).toBeNull();
  },
);

test("术语列表按 200 条追加，保留已加载术语", async () => {
  const firstPage = [
    retailOrders,
    ...Array.from({ length: 199 }, (_, i) => ({
      ...ossieOrders,
      ref: `concept:term-${i}`,
      name: `Term ${i}`,
    })),
  ];
  const request = vi.fn((url: URL) =>
    Response.json({
      total: 201,
      items: url.searchParams.get("page") === "2" ? [ossieOrders] : firstPage,
    }),
  );
  installFetch([], [], undefined, projects, request);
  render(<KnowledgePage token="token" messages={getMessages("en")} />);
  await expandKnowledgeGroup("Business Terms (201)");
  fireEvent.click(await screen.findByRole("button", { name: "More (1)" }));
  expect(
    await screen.findByRole("button", { name: /Sales Orders/ }),
  ).toBeTruthy();
  expect(screen.getByRole("button", { name: /零售订单/ })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "More (1)" })).toBeNull();
  expect(
    request.mock.calls.map(([url]) => [
      url.searchParams.get("page"),
      url.searchParams.get("page_size"),
    ]),
  ).toEqual([
    ["1", "200"],
    ["2", "200"],
  ]);
});

test("切换项目丢弃迟到的概念列表，快速点击只展示最后选中的详情", async () => {
  const oldList = deferredResponse();
  const oldDetail = deferredResponse();
  const secondDetail = deferredResponse();
  const request = vi.fn((url: URL) => {
    if (url.pathname.endsWith("/concepts")) {
      return url.searchParams.get("project") === "default"
        ? oldList.promise
        : Response.json({ total: 2, items: [ossieOrders, retailOrders] });
    }
    return decodeURIComponent(url.pathname).endsWith(ossieOrders.ref)
      ? oldDetail.promise
      : secondDetail.promise;
  });
  installFetch(
    [],
    [],
    undefined,
    [...projects, project("retail", "Retail")],
    request,
  );
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);
  await waitFor(() => expect(request).toHaveBeenCalledTimes(1));
  await switchKnowledgeProject("Retail");
  await expandKnowledgeGroup("业务术语 (2)");
  await act(async () =>
    oldList.resolve(Response.json({ total: 0, items: [] })),
  );
  expect(screen.getByText("业务术语 (2)")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: /Sales Orders/ }));
  fireEvent.click(screen.getByRole("button", { name: /零售订单/ }));
  await act(async () => secondDetail.resolve(Response.json(retailDetail)));
  expect(await screen.findByRole("heading", { name: "零售订单" })).toBeTruthy();
  await act(async () =>
    oldDetail.resolve(Response.json({ ...retailDetail, ...ossieOrders })),
  );
  expect(screen.getByRole("heading", { name: "零售订单" })).toBeTruthy();
  expect(screen.queryByRole("heading", { name: "Sales Orders" })).toBeNull();

  await switchKnowledgeProject("业务数据");
  expect(screen.queryByRole("heading", { name: "零售订单" })).toBeNull();
  expect(await screen.findByText("业务术语 (0)")).toBeTruthy();
});

test("概念详情已移除时显示友好空态", async () => {
  installFetch([], [], undefined, projects, (url) =>
    url.pathname.endsWith("/concepts")
      ? Response.json({ total: 1, items: [ossieOrders] })
      : new Response("", { status: 404 }),
  );
  render(<KnowledgePage token="token" messages={getMessages("en")} />);
  await expandKnowledgeGroup("Business Terms (1)");
  fireEvent.click(screen.getByRole("button", { name: /Sales Orders/ }));
  expect(
    await within(screen.getByRole("main")).findByText(
      "Business term details are unavailable.",
    ),
  ).toBeTruthy();
});

test("映射到无 catalog 的表时，详情请求仍限定该 catalog", async () => {
  const orders = table("dw", "orders");
  const sibling = {
    ...orders,
    catalog: "retail",
    ref: "table:retail.dw.orders",
  };
  installFetch([], [], undefined, projects, (url) =>
    url.pathname.endsWith("/concepts")
      ? Response.json({ total: 1, items: [retailOrders] })
      : Response.json({
          ...retailDetail,
          maps_to: [{ ref: orders.ref, name: "dw.orders", is_primary: false }],
        }),
  );
  const baseFetch = vi.mocked(fetch).getMockImplementation()!;
  const exactRequests: (string | null)[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/tables")
        return Response.json([sibling, orders]);
      if (url.pathname === "/api/v1/tables/dw/orders") {
        const catalog = url.searchParams.get("catalog");
        exactRequests.push(catalog);
        // The unqualified table disappeared after loading the summaries.
        return catalog === ""
          ? new Response("", { status: 404 })
          : Response.json(sibling);
      }
      return baseFetch(input);
    }),
  );
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);
  await screen.findByText("日期分区");
  await expandKnowledgeGroup("业务术语 (1)");
  fireEvent.click(screen.getByRole("button", { name: /零售订单/ }));
  fireEvent.click(
    await within(screen.getByRole("main")).findByRole("button", {
      name: "dw.orders",
    }),
  );
  expect(
    await screen.findByText(getMessages("zh").tableDetailError),
  ).toBeTruthy();
  expect(exactRequests).toEqual(["retail", ""]);
  expect(
    screen.queryByRole("heading", { name: "retail.dw.orders" }),
  ).toBeNull();
});

test("复制指标表达式保留服务端的换行和缩进", async () => {
  const expression = "COUNT(*)\n  + COUNT(id)";
  let clipboardValue = "";
  const writeText = vi.fn(async (value: string) => {
    clipboardValue = value;
  });
  vi.stubGlobal("navigator", {
    clipboard: { writeText, readText: async () => clipboardValue },
  });
  installFetch([], [], undefined, projects, (url) =>
    url.pathname.endsWith("/concepts")
      ? Response.json({ total: 1, items: [retailOrders] })
      : Response.json({
          ...retailDetail,
          metrics: [{ ...retailDetail.metrics[0], expression }],
        }),
  );
  render(<KnowledgePage token="token" messages={getMessages("en")} />);
  await expandKnowledgeGroup("Business Terms (1)");
  fireEvent.click(screen.getByRole("button", { name: /零售订单/ }));
  const detail = within(screen.getByRole("main"));
  fireEvent.click(
    await detail.findByRole("button", { name: "Copy expression" }),
  );
  expect(await detail.findByText("Expression copied")).toBeTruthy();
  expect(writeText).toHaveBeenCalledExactlyOnceWith(expression);
});

test("从术语详情提交结构化纠错并更新待审批角标", async () => {
  installFetch([], [], undefined, projects, (url) =>
    url.pathname.endsWith("/concepts")
      ? Response.json({ total: 1, items: [retailOrders] })
      : Response.json(retailDetail),
  );
  const fetcher = vi.mocked(fetch);
  const fallback = fetcher.getMockImplementation()!;
  const structuredPatch = {
    version: 1,
    concepts: { "retail-orders": { description: "已支付零售订单" } },
  };
  const proposals: Record<string, unknown>[] = [];
  fetcher.mockImplementation(async (input, init) => {
    const url = new URL(String(input), window.location.origin);
    if (url.pathname === "/api/v1/corrections/draft") {
      return Response.json({
        target: retailOrders.ref,
        target_kind: "override",
        patch: "",
        structured_patch: structuredPatch,
        reason: "补充已支付口径",
        resolved_path: "overrides/semantic_overrides.yaml",
        gate_report: { passed: true },
      });
    }
    if (url.pathname === "/api/v1/corrections") {
      if (init?.method !== "POST") return Response.json(proposals);
      const proposal = {
        ...JSON.parse(String(init.body)),
        diff: "",
        id: "prop-term-1",
        project_id: "default",
        status: "pending",
        source: "manual",
        created_at: "2026-01-01T00:00:00Z",
      };
      if (!proposal.structured_patch)
        return Response.json(
          { detail: "Concept corrections require structured_patch" },
          { status: 422 },
        );
      proposals.push(proposal);
      return Response.json(proposal, { status: 201 });
    }
    return fallback(input, init);
  });

  const messages = getMessages("zh");
  const { rerender } = render(
    <KnowledgePage token="token" messages={messages} />,
  );
  await expandKnowledgeGroup("业务术语 (1)");
  const term = await screen.findByRole("button", { name: /零售订单/ });
  expect(within(term).queryByLabelText(/^待审批 /)).toBeNull();
  fireEvent.click(term);
  fireEvent.click(
    await within(screen.getByRole("main")).findByRole("button", {
      name: "提出纠错",
    }),
  );
  const drawer = await screen.findByRole("dialog");
  expect(within(drawer).getByText(/· 零售订单/)).toBeTruthy();
  expect(
    (within(drawer).getByLabelText("目标引用（可选）") as HTMLInputElement)
      .value,
  ).toBe(retailOrders.ref);
  expect(
    within(drawer).queryByRole("button", { name: "切换为手工编辑" }),
  ).toBeNull();
  fireEvent.change(within(drawer).getByLabelText("纠错问题描述"), {
    target: { value: "补充已支付口径" },
  });
  fireEvent.click(within(drawer).getByRole("button", { name: "生成草稿预览" }));
  await within(drawer).findByText("override");
  fireEvent.click(within(drawer).getByRole("button", { name: "提出纠错" }));
  expect(await screen.findByText("纠错提案已提交")).toBeTruthy();
  expect(fetcher).toHaveBeenCalledWith(
    "/api/v1/corrections?project=default",
    expect.objectContaining({ method: "POST" }),
  );
  expect(proposals).toEqual([
    expect.objectContaining({
      target: "concept:retail-orders",
      target_kind: "override",
      structured_patch: structuredPatch,
      status: "pending",
    }),
  ]);
  await waitFor(() =>
    expect(
      within(screen.getByRole("button", { name: /零售订单/ })).getByLabelText(
        /^待审批 /,
      ).textContent,
    ).toBe("1"),
  );

  rerender(<CorrectionsPage token="token" messages={messages} />);
  fireEvent.click(
    await screen.findByRole("button", { name: /concept:retail-orders/ }),
  );
  expect(await screen.findAllByText("补充已支付口径")).not.toHaveLength(0);
});

test("术语树待审批角标按项目和目标计数，分组包含尚未展示的术语", async () => {
  installFetch(
    [],
    [],
    undefined,
    [projects[0], project("retail", "Retail")],
    (url) => Response.json({ total: 3, items: [retailOrders, ossieOrders] }),
  );
  const fetcher = vi.mocked(fetch);
  const fallback = fetcher.getMockImplementation()!;
  fetcher.mockImplementation(async (input, init) => {
    const url = new URL(String(input), window.location.origin);
    if (url.pathname !== "/api/v1/corrections") return fallback(input, init);
    return Response.json(
      url.searchParams.get("project") === "default"
        ? [
            { target: retailOrders.ref, status: "pending", source: "manual" },
            {
              target: retailOrders.ref,
              status: "pending",
              source: "discovery",
            },
            {
              target: retailOrders.ref,
              status: "approved",
              source: "discovery",
            },
            {
              target: ossieOrders.ref,
              status: "rejected",
              source: "evolution",
            },
            {
              target: "concept:not-yet-listed",
              status: "pending",
              source: "evolution",
            },
            {
              target: "field:dw.orders.id",
              status: "pending",
              source: "manual",
            },
          ]
        : [{ target: ossieOrders.ref, status: "pending", source: "manual" }],
    );
  });
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);
  const group = "业务术语 (3)";
  await expandKnowledgeGroup(group);
  const groupTitle = () => within(screen.getByText(group).parentElement!);
  const retail = () => within(screen.getByRole("button", { name: /零售订单/ }));
  const ossie = () =>
    within(screen.getByRole("button", { name: /Sales Orders/ }));
  expect((await groupTitle().findByLabelText(/^待审批 /)).textContent).toBe(
    "3",
  );
  expect(retail().getByLabelText(/^待审批 /).textContent).toBe("2");
  expect(ossie().queryByLabelText(/^待审批 /)).toBeNull();

  fireEvent.change(screen.getByRole("textbox", { name: "搜索知识" }), {
    target: { value: "orders" },
  });
  expect(
    fetcher.mock.calls.filter(([url]) =>
      String(url).startsWith("/api/v1/corrections?"),
    ),
  ).toHaveLength(1);
  await switchKnowledgeProject("Retail");
  await expandKnowledgeGroup(group);
  expect((await ossie().findByLabelText(/^待审批 /)).textContent).toBe("1");
  expect(groupTitle().getByLabelText(/^待审批 /).textContent).toBe("1");
  expect(retail().queryByLabelText(/^待审批 /)).toBeNull();
  expect(
    fetcher.mock.calls
      .filter(([url]) => String(url).startsWith("/api/v1/corrections?"))
      .map(([url]) => url),
  ).toEqual([
    "/api/v1/corrections?project=default",
    "/api/v1/corrections?project=retail",
  ]);
});

test.each([
  [
    {
      entity_keys: ["field:orders.id"],
      time: { unit: "day", timezone: "Asia/Shanghai" },
    },
    "field:orders.id · day (Asia/Shanghai)",
  ],
  ["order", "order"],
  [{ description: "按订单", legacy_unstructured: true }, "按订单"],
  [{ entity_keys: [], time: null }, "全局标量"],
  ["{malformed grain JSON", "{malformed grain JSON"],
  [{ entity_keys: [{ invalid: true }], time: { unit: {} } }, "粒度未知"],
])("概念详情可安全展示粒度 %j", async (grain, expected) => {
  localStorage.setItem(PROJECT_STORAGE_KEY, "retail");
  installFetch([], [], undefined, [project("retail", "Retail")], (url) =>
    url.pathname.endsWith("/concepts")
      ? Response.json({ total: 1, items: [retailOrders] })
      : Response.json({
          ...retailDetail,
          metrics: [{ ...retailDetail.metrics[0], grain }],
        }),
  );
  render(<KnowledgePage token="token" messages={getMessages("zh")} />);
  await expandKnowledgeGroup("业务术语 (1)");
  fireEvent.click(await screen.findByRole("button", { name: /零售订单/ }));
  expect(
    await within(screen.getByRole("main")).findByText(expected),
  ).toBeTruthy();
});

test("effective knowledge tree omits tables while keeping the document group", async () => {
  const requests: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      requests.push(url);
      if (url === "/api/v1/projects") return Response.json(projects);
      if (url.startsWith("/api/v1/categories"))
        return Response.json([
          {
            ref: "category:rules",
            name: "规则",
            description: "",
            documents: [{ ref: "document:rules/policy.md", path: "policy.md" }],
          },
        ]);
      if (url.startsWith("/api/v1/concepts"))
        return Response.json({ items: [], total: 0 });
      if (url.startsWith("/api/v1/tables?"))
        return Response.json({ items: [table("shop", "orders")], total: 1 });
      return Response.json({});
    }),
  );
  const messages = getMessages("zh");
  render(
    <KnowledgePage
      token="effective-tree"
      messages={messages}
      initialProject="default"
      readOnly
      showTables={false}
    />,
  );
  await expandKnowledgeGroup("知识文档 (1)");
  expect(screen.getByText("知识文档 (1)")).toBeTruthy();
  expect(screen.queryByText(/数据表/)).toBeNull();
  expect(requests.some((url) => url.startsWith("/api/v1/tables?"))).toBe(false);
});

test("an old table ref on the effective page redirects to the L0a location", async () => {
  installFetch([]);
  const navigate = vi.fn();
  render(
    <KnowledgePage
      token="effective-table-ref"
      messages={getMessages("zh")}
      initialProject="default"
      initialRef="table:shop.orders"
      readOnly
      showTables={false}
      onNavigate={navigate}
    />,
  );
  await waitFor(() =>
    expect(navigate).toHaveBeenCalledWith(
      "/model/tables/shop/orders?project=default",
    ),
  );
});
