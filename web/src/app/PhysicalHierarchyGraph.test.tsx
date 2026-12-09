// @vitest-environment jsdom
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import { beforeEach, expect, test, vi } from "vitest";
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
beforeEach(() => {
  vi.restoreAllMocks();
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
    vi
      .fn()
      .mockResolvedValue({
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
    vi
      .fn()
      .mockResolvedValue({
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
