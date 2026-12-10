// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { ModelObjectDetail } from "./ModelObjectDetail";
import { getMessages } from "../i18n";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
async function setup(extra: Record<string, unknown>) {
  const fetcher = vi
    .fn()
    .mockResolvedValue({
      ok: true,
      json: async () => ({ ref: "metric:test", name: "Test", ...extra }),
    });
  vi.stubGlobal("fetch", fetcher);
  render(
    <ModelObjectDetail
      token="t"
      project="p"
      modelRef="metric:test"
      messages={getMessages("zh")}
      onKnowledgeRef={() => {}}
      metricTabs
    />,
  );
  expect(
    screen.getByRole("tab", { name: "属性详情" }).getAttribute("aria-selected"),
  ).toBe("true");
  await screen.findByText("Test");
  fireEvent.click(screen.getByRole("tab", { name: "语义规范" }));
  return fetcher;
}
test("展示数据源及必须筛选，切换不重复请求", async () => {
  const fetcher = await setup({
    aggregation: "sum",
    expression: "SUM(amount)",
    source_tables: [{ table_ref: "orders", engine: "db" }],
    filter_conditions: [
      { field: "status", operator: "eq", value: "paid", is_mandatory: true },
    ],
  });
  expect(await screen.findByText("orders")).toBeTruthy();
  expect(screen.getByText("status")).toBeTruthy();
  fireEvent.click(screen.getByRole("tab", { name: "属性详情" }));
  fireEvent.click(screen.getByRole("tab", { name: "语义规范" }));
  expect(fetcher).toHaveBeenCalledTimes(2);
});
test("空规范展示占位并隐藏缺失分区", async () => {
  await setup({});
  expect(await screen.findByText("语义规范未配置")).toBeTruthy();
  expect(screen.queryByText("数据源")).toBeNull();
});
test("fallback 显示警示", async () => {
  await setup({ generation_status: "fallback", generation_note: "原因" });
  expect(await screen.findByText(/原因/)).toBeTruthy();
  expect(screen.getByText(/回退/)).toBeTruthy();
});
