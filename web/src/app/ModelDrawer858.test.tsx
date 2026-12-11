// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { getMessages } from "../i18n";
import { ZonePage } from "./ZonePage";
vi.mock("./OntologyGraph", () => ({
  OntologyGraph: ({ onSelect }: { onSelect: (node: object) => void }) => (
    <>
      <button
        onClick={() =>
          onSelect({
            kind: "metric",
            ref: "metric:count",
            name: "订单量",
            layer: "L1",
            status: "active",
          })
        }
      >
        指标节点
      </button>
      <button
        onClick={() =>
          onSelect({
            kind: "concept",
            ref: "concept:orders",
            name: "订单",
            layer: "L1",
            status: "active",
          })
        }
      >
        概念节点
      </button>
    </>
  ),
}));
vi.mock("./ModelObjectDetail", () => ({
  ModelObjectDetail: ({ from }: { from?: string }) => (
    <div>指标来源 {from}</div>
  ),
}));
vi.mock("../KnowledgeConcepts", () => ({
  useKnowledgeConcepts: () => ({ items: [], total: 0, remaining: 0 }),
  KnowledgeConceptDetail: () => <div>概念详情内容</div>,
}));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
test("概念节点打开详情抽屉", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ projects: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    ),
  );
  render(
    <ZonePage
      zone="model"
      modelSection="graph"
      token="token"
      project="default"
      messages={getMessages("zh")}
      onProjectChange={() => {}}
      navigate={() => {}}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "工程视图" }));
  fireEvent.click(screen.getByRole("button", { name: "概念节点" }));
  expect(await screen.findByText("概念详情内容")).toBeTruthy();
});

test("指标抽屉从关联概念获取映射", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      if (url.pathname === "/api/v1/ontology-graph")
        return Response.json({
          nodes: [{ kind: "concept", ref: "concept:orders" }],
          edges: [
            {
              kind: "depends_on",
              source: "concept:orders",
              target: "metric:count",
            },
          ],
        });
      return Response.json([]);
    }),
  );
  render(
    <ZonePage
      zone="model"
      modelSection="graph"
      token="token"
      project="default"
      messages={getMessages("zh")}
      onProjectChange={() => {}}
      navigate={() => {}}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "工程视图" }));
  fireEvent.click(screen.getByRole("button", { name: "指标节点" }));
  expect(await screen.findByText("指标来源 concept:orders")).toBeTruthy();
  expect(screen.getByText("概念详情内容")).toBeTruthy();
});
