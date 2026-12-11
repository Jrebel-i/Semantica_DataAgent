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
  const fetchMock = vi.fn().mockResolvedValue({
    ok: true,
    json: async () => ({
      ref: "concept:test",
      name: "test",
      source: "ossie",
      maps_to: [],
      documents: [],
      metrics: [],
      mapping_state: "mapped",
      dangling_targets: [],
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

test("概念详情展示映射状态、悬空目标、人工校验与来源", async () => {
  await setup({
    mapping_state: "dangling",
    dangling_targets: ["table:dw.missing"],
    verified_by_human: false,
    origin: "md",
  });
  fireEvent.click(screen.getByRole("tab", { name: "概念详情" }));
  expect(screen.getByText("映射悬空")).toBeTruthy();
  expect(screen.getByText("table:dw.missing")).toBeTruthy();
  expect(screen.getByText("未校验")).toBeTruthy();
  expect(screen.getByText("文档迁移")).toBeTruthy();
  expect(screen.queryByText("md")).toBeNull();
});

test.each([
  ["dtb", "数据源"],
  ["md", "文档迁移"],
  ["human", "人工"],
  ["llm", "模型抽取"],
])("origin %s 显示为 %s", async (origin, label) => {
  await setup({ origin });
  fireEvent.click(screen.getByRole("tab", { name: "概念详情" }));
  expect(screen.getByText(label)).toBeTruthy();
});

test("规范面板只读契约真实字段，缺失时显示尚未配置且不再展示认证空壳", async () => {
  await setup({});
  expect(screen.getByText("test")).toBeTruthy();
  expect(screen.getAllByText("该字段尚未配置").length).toBeGreaterThanOrEqual(
    4,
  );
  expect(screen.queryByText("认证状态")).toBeNull();
  expect(screen.queryByText("适用平台")).toBeNull();
  expect(screen.queryByText("口径边界")).toBeNull();
});

test("规范面板展示真实存在的来源、同义词、人工校验与证据状态", async () => {
  await setup({
    synonyms: ["别名"],
    origin: "dtb",
    verified_by_human: true,
    evidence: [
      {
        owner_kind: "concept",
        owner_ref: "concept:test",
        attribute: "definition",
        doc_ref: "document:policy/fin.md",
        category: "policy",
        project_id: "p",
        generation: "g",
        status: "fresh",
      },
    ],
  });
  expect(screen.getByText("别名")).toBeTruthy();
  expect(screen.getByText("数据源")).toBeTruthy();
  expect(screen.getByText("已校验")).toBeTruthy();
  expect(screen.getByText("原文一致")).toBeTruthy();
});

test("概念详情按出处列出来源章节并带锚点跳转", async () => {
  const onOpenDocument = vi.fn();
  const fetchMock = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/document")
        return Response.json({
          content: "毛利率应保持在 30% 以上。",
          start_line: 10,
          end_line: 12,
        });
      void init;
      return Response.json({
        ref: "concept:test",
        name: "test",
        source: "ossie",
        maps_to: [],
        documents: [],
        metrics: [],
        mapping_state: "mapped",
        dangling_targets: [],
        evidence: [
          {
            owner_kind: "concept",
            owner_ref: "concept:test",
            attribute: "definition",
            doc_ref: "document:policy/fin.md",
            category: "policy",
            project_id: "p",
            generation: "g",
            section_ref: "section:abc",
            section_path: ["财务", "经营指标"],
            line_start: 10,
            line_end: 12,
            anchor_sha256: "deadbeef",
            status: "fresh",
          },
        ],
      });
    },
  );
  vi.stubGlobal("fetch", fetchMock);
  render(
    <KnowledgeConceptDetail
      conceptRef="concept:test"
      token="token"
      project="p"
      tables={[]}
      onSelectTable={() => {}}
      onOpenDocument={onOpenDocument}
      onProposeCorrection={() => {}}
      messages={getMessages("zh")}
    />,
  );
  expect(await screen.findByText("来源证据")).toBeTruthy();
  expect(screen.getByText("财务 / 经营指标")).toBeTruthy();
  expect(screen.getByText("第 10–12 行")).toBeTruthy();
  expect(await screen.findByText("毛利率应保持在 30% 以上。")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "policy/fin.md" }));
  expect(onOpenDocument).toHaveBeenCalledWith(
    "document:policy/fin.md",
    "经营指标",
  );
});
