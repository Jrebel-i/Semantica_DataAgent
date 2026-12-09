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
test("展开和折叠字段", async () => {
  vi.stubGlobal(
    "fetch",
    vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          instances: [
            {
              id: "i",
              display_name: "实例",
              databases: [{ name: "db", tables: [table] }],
            },
          ],
          truncated: false,
          total_tables: 1,
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ fields: [{ name: "id" }] }),
      }),
  );
  render(<PhysicalHierarchyGraph token="t" project="p" />);
  fireEvent.click(await screen.findByText("orders"));
  expect(await screen.findByText("id")).toBeTruthy();
  fireEvent.click(screen.getByText("orders"));
  await waitFor(() => expect(screen.queryByText("id")).toBeNull());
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

test.each(["项目", "代"])("%s切换后忽略迟到的旧字段", async (change) => {
  const oldDetail = deferredResponse();
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce(graphResponse("旧实例"))
    .mockReturnValueOnce(oldDetail.promise)
    .mockResolvedValueOnce(graphResponse("新实例"))
    .mockResolvedValueOnce(Response.json({ fields: [{ name: "新字段" }] }));
  vi.stubGlobal("fetch", fetcher);
  const token = `race-${change}`;
  const { rerender } = render(
    <PhysicalHierarchyGraph token={token} project="p" generation="old" />,
  );
  fireEvent.click(await screen.findByText("orders"));
  expect(fetcher.mock.calls[1][0]).toContain("/api/v1/tables/db/orders");
  rerender(
    <PhysicalHierarchyGraph
      token={token}
      project={change === "项目" ? "new-project" : "p"}
      generation={change === "代" ? "new" : "old"}
    />,
  );
  expect(await screen.findByText("新实例")).toBeTruthy();

  await act(async () => {
    oldDetail.resolve(Response.json({ fields: [{ name: "旧字段" }] }));
  });

  expect(screen.queryByText("旧字段")).toBeNull();
  fireEvent.click(screen.getByText("orders"));
  expect(await screen.findByText("新字段")).toBeTruthy();
});

test("点击表和字段通知所属表，定位与实例过滤生效", async () => {
  const onTableClick = vi.fn();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) =>
      String(input).includes("datasource-graph")
        ? graphResponse("i")
        : Response.json({ fields: [{ name: "id" }] }),
    ),
  );
  const { rerender } = render(
    <PhysicalHierarchyGraph
      token="click"
      project="p"
      instanceId="i"
      search="ord"
      onTableClick={onTableClick}
    />,
  );
  fireEvent.click(await screen.findByText("orders"));
  expect(onTableClick).toHaveBeenCalledWith(
    expect.objectContaining({ ref: "table:db.orders" }),
  );
  fireEvent.click(await screen.findByText("id"));
  expect(onTableClick).toHaveBeenCalledTimes(2);
  rerender(
    <PhysicalHierarchyGraph
      token="click"
      project="p"
      instanceId="other"
      onTableClick={onTableClick}
    />,
  );
  expect(screen.queryByText("orders")).toBeNull();
});
