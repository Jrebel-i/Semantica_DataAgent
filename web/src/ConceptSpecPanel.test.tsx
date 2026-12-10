// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { KnowledgeConceptDetail } from "./KnowledgeConcepts";
import { getMessages } from "./i18n";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function setup(extra: Record<string, unknown>) {
  const fetchMock = vi
    .fn()
    .mockResolvedValue({
      ok: true,
      json: async () => ({
        ref: "concept:test",
        name: "test",
        source: "ossie",
        maps_to: [],
        documents: [],
        metrics: [],
        ...extra,
      }),
    });
  vi.stubGlobal("fetch", fetchMock);
  render(
    <KnowledgeConceptDetail
      conceptRef="concept:test"
      token="token"
      project="p"
      tables={[]}
      onSelectTable={() => {}}
      onOpenDocument={() => {}}
      onProposeCorrection={() => {}}
      messages={getMessages("zh")}
      showSpecTabs
    />,
  );
  await screen.findByText("test");
  fireEvent.click(screen.getByRole("tab", { name: "本体规范" }));
  return fetchMock;
}

test("切换规范时复用请求并展示身份和边界", async () => {
  const fetchMock = await setup({
    synonyms: ["别名"],
    platform_scope: ["ADP"],
    boundary_notes: ["边界说明"],
  });
  expect(screen.getByText("别名")).toBeTruthy();
  expect(screen.getByText("ADP")).toBeTruthy();
  expect(screen.getByText(/边界说明/)).toBeTruthy();
  fireEvent.click(screen.getByRole("tab", { name: "概念详情" }));
  fireEvent.click(screen.getByRole("tab", { name: "本体规范" }));
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

test("占位警示和缺省字段", async () => {
  await setup({ generation_status: "fallback", generation_note: "提取失败" });
  expect(
    screen.getByText("此概念为占位条目，口径尚未补全，不参与问答检索主路径"),
  ).toBeTruthy();
  expect(screen.getByText("提取失败")).toBeTruthy();
  expect(screen.queryByText("口径边界")).toBeNull();
  expect(screen.getByText("通用")).toBeTruthy();
});
