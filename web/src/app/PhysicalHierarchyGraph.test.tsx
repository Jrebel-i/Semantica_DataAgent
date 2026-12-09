// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { clearTableDetailCache } from "../tableDetail";
import { PhysicalHierarchyGraph } from "./PhysicalHierarchyGraph";

vi.mock("@xyflow/react", () => ({
  ReactFlow: ({ nodes, onNodeClick }: any) => (
    <div>
      {nodes.map((node: any) => (
        <button key={node.id} onClick={() => onNodeClick({}, node)}>
          {node.data.label}
        </button>
      ))}
    </div>
  ),
  Background: () => null,
  Controls: () => null,
}));
const table = {
  name: "orders",
  database: "db",
  ref: "table:db.orders",
  field_count: 1,
  catalog: null,
};
afterEach(() => {
  cleanup();
  clearTableDetailCache();
  vi.unstubAllGlobals();
});
test("生产量级仅渲染实例和数据库节点，点击数据库", async () => {
  const onDatabaseClick = vi.fn();
  const tables = Array.from({ length: 1816 }, (_, index) => ({
    ...table,
    name: `table_${index}`,
    ref: `table:db.table_${index}`,
    field_count: index < 1100 ? 26 : 25,
  }));
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      Response.json({
        instances: [
          {
            id: "i",
            display_name: "实例",
            databases: [{ name: "db", tables }],
          },
        ],
        truncated: false,
        total_tables: 1816,
      }),
    ),
  );
  render(
    <PhysicalHierarchyGraph
      token="t"
      project="p"
      onDatabaseClick={onDatabaseClick}
    />,
  );
  fireEvent.click(await screen.findByText("db (1816)"));
  expect(screen.getAllByRole("button")).toHaveLength(2);
  expect(onDatabaseClick).toHaveBeenCalledWith(
    expect.objectContaining({ name: "db", tables }),
  );
});
test("空数据", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        instances: [],
        truncated: false,
        total_tables: 0,
      }),
    }),
  );
  render(<PhysicalHierarchyGraph token="t" project="p" />);
  expect(await screen.findByText("暂无物理层次数据")).toBeTruthy();
});
test("截断提示", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        instances: [],
        truncated: true,
        total_tables: 2001,
      }),
    }),
  );
  render(<PhysicalHierarchyGraph token="t" project="p" />);
  expect(await screen.findByText("已截断，共 2001 表")).toBeTruthy();
});

function deferredResponse() {
  let resolve!: (response: Response) => void;
  const promise = new Promise<Response>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

function graphResponse(instance: string) {
  return Response.json({
    instances: [
      {
        id: instance,
        display_name: instance,
        databases: [{ name: "db", tables: [table] }],
      },
    ],
    truncated: false,
    total_tables: 1,
  });
}

test("项目切换后忽略迟到的旧图", async () => {
  const oldGraph = deferredResponse();
  vi.stubGlobal(
    "fetch",
    vi
      .fn()
      .mockReturnValueOnce(oldGraph.promise)
      .mockResolvedValueOnce(graphResponse("新项目实例")),
  );
  const { rerender } = render(
    <PhysicalHierarchyGraph token="t" project="old-project" />,
  );
  rerender(<PhysicalHierarchyGraph token="t" project="new-project" />);
  expect(await screen.findByText("新项目实例")).toBeTruthy();

  await act(async () => oldGraph.resolve(graphResponse("旧项目实例")));

  expect(screen.queryByText("旧项目实例")).toBeNull();
  expect(screen.getByText("新项目实例")).toBeTruthy();
});

test("跨库表名搜索打开匹配库", async () => {
  const onDatabaseClick = vi.fn();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(graphResponse("i")));
  const { rerender } = render(
    <PhysicalHierarchyGraph
      token="t"
      project="p"
      onDatabaseClick={onDatabaseClick}
    />,
  );
  await screen.findByText("db (1)");
  rerender(
    <PhysicalHierarchyGraph
      token="t"
      project="p"
      search="ord"
      onDatabaseClick={onDatabaseClick}
    />,
  );
  expect(onDatabaseClick).toHaveBeenCalledWith(
    expect.objectContaining({ name: "db" }),
    "ord",
  );
});

test("未归属分组可打开表列表", async () => {
  const onDatabaseClick = vi.fn();
  vi.stubGlobal(
    "fetch",
    vi
      .fn()
      .mockResolvedValue(
        Response.json({
          instances: [
            {
              id: null,
              display_name: "未归属",
              databases: [{ name: "db", tables: [table] }],
            },
          ],
          total_tables: 1,
          truncated: false,
        }),
      ),
  );
  render(
    <PhysicalHierarchyGraph
      token="t"
      project="p"
      onDatabaseClick={onDatabaseClick}
    />,
  );
  expect(await screen.findByText("未归属")).toBeTruthy();
  fireEvent.click(screen.getByText("db (1)"));
  expect(onDatabaseClick).toHaveBeenCalledWith(
    expect.objectContaining({ name: "db", tables: [table] }),
  );
});
