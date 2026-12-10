// @vitest-environment jsdom
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import type { components } from "../api";
import { getMessages } from "../i18n";
import type { TableSummary } from "../tableDetail";
import { ZonePage } from "./ZonePage";

vi.mock("./PhysicalHierarchyGraph", () => ({
  PhysicalHierarchyGraph: ({
    onDatabaseClick,
  }: {
    onDatabaseClick?: (database: {
      name: string;
      tables: {
        name: string;
        database: string;
        ref: string;
        field_count: number;
        catalog: null;
      }[];
    }) => void;
  }) => (
    <button
      onClick={() =>
        onDatabaseClick?.({
          name: "dw",
          tables: [
            {
              name: "orders",
              database: "dw",
              ref: "table:dw.orders",
              field_count: 1,
              catalog: null,
            },
          ],
        })
      }
    >
      物理库 dw
    </button>
  ),
}));

const messages = getMessages("zh");
const emptyOntologyGraph: components["schemas"]["OntologyGraphView"] = {
  generation: "gen-1",
  nodes: [],
  edges: [],
  truncated: false,
  total_nodes: 0,
  hidden_edges: 0,
  focus_found: true,
};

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

function tableRow(database: string, name: string): TableSummary {
  return {
    ref: `table:${database}.${name}`,
    database,
    name,
    comment: `${name} comment`,
    field_count: 1,
    document_count: 0,
    has_partition: false,
  } as TableSummary;
}

function modelPage(
  token: string,
  extra: Partial<Parameters<typeof ZonePage>[0]> = {},
) {
  return (
    <ZonePage
      zone="model"
      modelSection="tables"
      token={token}
      messages={messages}
      project="default"
      onProjectChange={() => {}}
      navigate={() => {}}
      {...extra}
    />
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
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("ontology graph and DTB table details", () => {
  test("model shows graph controls without a table list", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse", "p")]);
        if (url.pathname === "/api/v1/ontology-graph")
          return Response.json(emptyOntologyGraph);
        return Response.json({ items: [], total: 0, next_cursor: null });
      }),
    );
    render(modelPage("token", { project: "p", generation: "gen-1" }));
    expect(
      await screen.findByRole("checkbox", {
        name: messages.ontologyGraphOnlyMappedConcepts,
      }),
    ).toBeTruthy();
    expect(screen.getByRole("checkbox", { name: "显示来源文档" })).toBeTruthy();
    // #863 已实现来源文档展示，复选框可用（#918 修复的等效承载）。
    expect(
      screen
        .getByRole("checkbox", { name: "显示来源文档" })
        .hasAttribute("disabled"),
    ).toBe(false);
    expect(screen.queryByRole("button", { name: /列\s*表/ })).toBeNull();
    expect(
      screen.queryByRole("listbox", { name: messages.modelTables }),
    ).toBeNull();
  });

  test.each([
    ["project", "p2", "gen-1"],
    ["generation", "p1", "gen-2"],
  ])(
    "ignores the old graph response after a %s switch",
    async (_, projectId, generation) => {
      let finishOldGraph!: (response: Response) => void;
      const oldGraph = new Promise<Response>((resolve) => {
        finishOldGraph = resolve;
      });
      const signals: AbortSignal[] = [];
      const fetcher = vi.fn(
        async (input: RequestInfo | URL, init?: RequestInit) => {
          const url = new URL(String(input), "http://localhost");
          if (url.pathname === "/api/v1/projects")
            return Response.json([
              project("warehouse", "p1"),
              project("warehouse", "p2"),
            ]);
          if (url.pathname === "/api/v1/ontology-graph") {
            if (url.searchParams.get("limit") === "500")
              return Response.json(emptyOntologyGraph);
            signals.push(init!.signal!);
            return signals.length === 1
              ? oldGraph
              : Response.json(emptyOntologyGraph);
          }
          return Response.json([]);
        },
      );
      vi.stubGlobal("fetch", fetcher);
      const { rerender } = render(
        modelPage("token", { project: "p1", generation: "gen-1" }),
      );
      await waitFor(() => expect(signals).toHaveLength(1));

      rerender(modelPage("token", { project: projectId, generation }));
      await waitFor(() => expect(signals).toHaveLength(2));
      expect(signals[0].aborted).toBe(true);
      const summary = (nodes: number) =>
        messages.ontologyGraphSummary
          .replace("{nodes}", String(nodes))
          .replace("{edges}", "0");
      expect(await screen.findByText(messages.ontologyGraphEmpty)).toBeTruthy();

      await act(async () => {
        finishOldGraph(
          Response.json({
            ...emptyOntologyGraph,
            nodes: [{ ref: "concept:old", name: "Old", kind: "concept" }],
            total_nodes: 1,
          }),
        );
      });
      expect(screen.getByText(messages.ontologyGraphEmpty)).toBeTruthy();
      expect(screen.queryByText(summary(1))).toBeNull();
      expect(
        fetcher.mock.calls.some(
          ([input]) =>
            new URL(String(input), "http://localhost").pathname ===
            "/api/v1/tables",
        ),
      ).toBe(false);
    },
  );

  test("a table focus keeps the DTB table and pull history links", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse", "p")]);
        if (url.pathname === "/api/v1/tables/dw/orders")
          return Response.json({
            ...tableRow("dw", "orders"),
            fields: [],
            relationships: [],
            documents: [],
          });
        if (url.pathname === "/api/v1/ontology-graph")
          return Response.json(emptyOntologyGraph);
        return Response.json([]);
      }),
    );
    render(
      modelPage("token", {
        project: "p",
        generation: "gen-1",
        initialRef: "table:dw.orders",
      }),
    );
    expect(
      (
        await screen.findByRole("link", { name: messages.viewInDtbData })
      ).getAttribute("href"),
    ).toBe("/datasource/tables/dw/orders?project=p");
    expect(
      screen
        .getByRole("link", { name: messages.viewPullHistory })
        .getAttribute("href"),
    ).toBe("/datasource?project=p&ref=table%3Adw.orders");
  });

  test("data source table and field objections open the drawer with their targets", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse", "p")]);
        if (url.pathname === "/api/v1/tables")
          return Response.json({
            items: [tableRow("dw", "orders")],
            total: 1,
            next_cursor: null,
          });
        if (url.pathname === "/api/v1/tables/dw/orders")
          return Response.json({
            ...tableRow("dw", "orders"),
            fields: [
              {
                name: "amount",
                type: "decimal",
                comment: "",
                partition: false,
              },
            ],
            relationships: [],
            documents: [],
          });
        if (url.pathname === "/api/v1/datasource-graph")
          return Response.json({
            instances: [],
            total_tables: 0,
            truncated: false,
          });
        return Response.json([]);
      }),
    );
    render(modelPage("token", { zone: "datasource", project: "p" }));
    fireEvent.click(await screen.findByRole("button", { name: "物理库 dw" }));
    fireEvent.click(await screen.findByRole("button", { name: "orders" }));
    expect(await screen.findByText("amount")).toBeTruthy();
    expect(screen.getByRole("complementary", { name: "详情" })).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "查看语义映射（本体语义）" })
        .getAttribute("href"),
    ).toBe("/model?project=p&focus=table%3Adw.orders");
    fireEvent.click(
      screen.getByRole("button", { name: messages.proposeCorrection }),
    );
    expect(
      (
        (await screen.findByLabelText(
          messages.draftTargetLabel,
        )) as HTMLInputElement
      ).value,
    ).toBe("table:dw.orders");
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    fireEvent.click(
      screen.getByRole("button", {
        name: `${messages.proposeCorrection} amount`,
      }),
    );
    await waitFor(() =>
      expect(
        (screen.getByLabelText(messages.draftTargetLabel) as HTMLInputElement)
          .value,
      ).toBe("field:dw.orders.amount"),
    );
  });
});
