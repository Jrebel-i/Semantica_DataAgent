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

function renderModelTables(
  token: string,
  extra: Partial<Parameters<typeof ZonePage>[0]> = {},
) {
  return render(
    <ZonePage
      zone="model"
      modelSection="tables"
      token={token}
      messages={messages}
      project="default"
      onProjectChange={() => {}}
      navigate={() => {}}
      {...extra}
    />,
  );
}

async function switchToList() {
  fireEvent.click(await screen.findByRole("button", { name: /列\s*表/ }));
}

function defer<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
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

describe("ontology L0a tables", () => {
  test("shows the read-only annotation and data-source exits without write controls", async () => {
    const seen: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        seen.push(url.pathname + url.search);
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse", "p")]);
        if (url.pathname === "/api/v1/tables")
          return Response.json({
            items: [tableRow("dw", "orders")],
            total: 1,
            next_cursor: null,
          });
        if (url.pathname === "/api/v1/tables/dw/orders") {
          return Response.json({
            ...tableRow("dw", "orders"),
            fields: [
              {
                name: "amount",
                type: "decimal(18,2)",
                comment: "金额",
                partition: false,
              },
            ],
            relationships: [],
            documents: [],
          });
        }
        if (url.pathname === "/api/v1/ontology-graph")
          return Response.json(emptyOntologyGraph);
        return Response.json([]);
      }),
    );
    const view = renderModelTables("l0a-readonly-token", {
      project: "p",
      generation: "gen-1",
    });

    await switchToList();
    expect(await screen.findByText(messages.l0aReadonlyBadge)).toBeTruthy();
    expect(
      screen.getByRole("link", { name: messages.goToDatasourceObjection }),
    ).toBeTruthy();
    expect(
      screen.getByRole("link", { name: messages.viewPullHistory }),
    ).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(
      screen.queryByRole("button", { name: messages.proposeCorrection }),
    ).toBeNull();

    fireEvent.click(await screen.findByRole("option", { name: /dw\.orders/ }));
    await waitFor(() =>
      expect(
        seen.some((url) => url.startsWith("/api/v1/tables/dw/orders")),
      ).toBe(true),
    );
    expect(await screen.findByText("amount")).toBeTruthy();
    expect(screen.getByText("decimal(18,2)")).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: messages.goToDatasourceObjection })
        .getAttribute("href"),
    ).toBe("/datasource/tables/dw/orders?project=p");
    expect(
      screen
        .getByRole("link", { name: messages.viewPullHistory })
        .getAttribute("href"),
    ).toBe("/datasource?project=p&ref=table%3Adw.orders");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(
      screen.queryByRole("button", { name: messages.proposeCorrection }),
    ).toBeNull();
    expect(
      view.container.querySelectorAll(
        ".zone-detail button, .zone-detail [role='dialog']",
      ),
    ).toHaveLength(0);
    expect(seen.some((url) => url.startsWith("/api/v1/tables?"))).toBe(true);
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
    renderModelTables("token", {
      zone: "datasource",
      project: "p",
      initialRef: "table:dw.orders",
    });
    expect(await screen.findByText("amount")).toBeTruthy();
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

  test("options are keyboard reachable and Enter opens table detail", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse", "p")]);
        if (url.pathname === "/api/v1/tables")
          return Response.json({
            items: [tableRow("dw", "one"), tableRow("dw", "two")],
            total: 2,
            next_cursor: null,
          });
        if (url.pathname === "/api/v1/tables/dw/two") {
          return Response.json({
            ...tableRow("dw", "two"),
            fields: [
              {
                name: "amount",
                type: "decimal(18,2)",
                comment: "金额",
                partition: false,
              },
            ],
            relationships: [],
            documents: [],
          });
        }
        if (url.pathname === "/api/v1/ontology-graph")
          return Response.json(emptyOntologyGraph);
        return Response.json([]);
      }),
    );
    renderModelTables("l0a-keyboard-token", {
      project: "p",
      generation: "gen-1",
    });

    await switchToList();
    const options = await screen.findAllByRole("option");
    options[0].focus();
    fireEvent.keyDown(options[0], { key: "ArrowDown" });
    expect(document.activeElement).toBe(options[1]);
    fireEvent.keyDown(options[1], { key: "Enter" });

    expect(await screen.findByText("amount")).toBeTruthy();
    expect(screen.getByText("decimal(18,2)")).toBeTruthy();
    expect(
      screen
        .getByRole("option", { name: /dw\.two/ })
        .getAttribute("aria-selected"),
    ).toBe("true");
  });

  test("a table deep link opens the new L0a location with a data-source exit", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse", "p")]);
        if (url.pathname === "/api/v1/tables")
          return Response.json({ items: [], total: 0, next_cursor: null });
        if (url.pathname === "/api/v1/tables/dw/orders") {
          return Response.json({
            ...tableRow("dw", "orders"),
            fields: [
              {
                name: "amount",
                type: "decimal(18,2)",
                comment: "金额",
                partition: false,
              },
            ],
            relationships: [],
            documents: [],
          });
        }
        if (url.pathname === "/api/v1/ontology-graph")
          return Response.json(emptyOntologyGraph);
        return Response.json([]);
      }),
    );
    renderModelTables("l0a-deep-link-token", {
      project: "p",
      generation: "gen-1",
      initialRef: "table:dw.orders",
    });
    await switchToList();
    expect(await screen.findByText("amount")).toBeTruthy();
    expect(
      screen.getByRole("link", { name: messages.goToDatasourceObjection }),
    ).toBeTruthy();
  });

  test("first page failure is not rendered as zero tables", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse", "p")]);
        if (url.pathname === "/api/v1/tables")
          return new Response("boom", { status: 500 });
        if (url.pathname === "/api/v1/ontology-graph")
          return Response.json(emptyOntologyGraph);
        return Response.json([]);
      }),
    );
    const view = renderModelTables("l0a-fail-token", {
      project: "p",
      generation: "gen-1",
    });
    await switchToList();
    expect(await screen.findByText(messages.listFirstPageFailed)).toBeTruthy();
    expect(view.container.querySelector(".zone-total")).toBeNull();
    expect(screen.queryByText("0")).toBeNull();
  });

  test("next page failure keeps the loaded rows", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse", "p")]);
        if (url.pathname === "/api/v1/tables") {
          if (url.searchParams.get("cursor"))
            return new Response("boom", { status: 500 });
          return Response.json({
            items: [tableRow("dw", "one")],
            total: 2,
            next_cursor: "next-page",
          });
        }
        if (url.pathname === "/api/v1/ontology-graph")
          return Response.json(emptyOntologyGraph);
        return Response.json([]);
      }),
    );
    renderModelTables("l0a-more-token", {
      project: "p",
      generation: "gen-1",
    });
    await switchToList();
    expect(await screen.findByText(/dw\.one/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: messages.loadMore }));
    expect(await screen.findByText(messages.listMoreFailed)).toBeTruthy();
    expect(screen.getByText(/dw\.one/)).toBeTruthy();
  });

  test("empty search offers a clear action that restores the L0a list", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/api/v1/projects")
          return Response.json([project("warehouse", "p")]);
        if (url.pathname === "/api/v1/tables") {
          if (url.searchParams.get("search"))
            return Response.json({ items: [], total: 0, next_cursor: null });
          return Response.json({
            items: [tableRow("dw", "one")],
            total: 1,
            next_cursor: null,
          });
        }
        if (url.pathname === "/api/v1/ontology-graph")
          return Response.json(emptyOntologyGraph);
        return Response.json([]);
      }),
    );
    renderModelTables("l0a-search-token", {
      project: "p",
      generation: "gen-1",
    });
    await switchToList();
    expect(await screen.findByText(/dw\.one/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText(messages.searchKnowledge), {
      target: { value: "zzz" },
    });
    expect(await screen.findByText(messages.listEmpty)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: messages.clearSearch }));
    await waitFor(() =>
      expect(
        (screen.getByLabelText(messages.searchKnowledge) as HTMLInputElement)
          .value,
      ).toBe(""),
    );
    expect(await screen.findByText(/dw\.one/)).toBeTruthy();
  });
});

describe("ontology scope switching", () => {
  test.each([
    ["project", "alpha", "beta", "gen-1", "gen-1"],
    ["generation", "alpha", "alpha", "gen-1", "gen-2"],
  ] as const)(
    "%s switch clears search, selection and paging and drops a late response",
    async (label, fromProject, toProject, fromGeneration, toGeneration) => {
      const lateSearch = defer<Response>();
      const requests: URL[] = [];
      let currentGeneration: string = fromGeneration;
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL) => {
          const url = new URL(String(input), "http://localhost");
          requests.push(url);
          if (url.pathname === "/api/v1/projects")
            return Response.json([
              project("warehouse", fromProject),
              project("warehouse", toProject),
            ]);
          if (url.pathname === "/api/v1/tables") {
            if (
              url.searchParams.get("project") === fromProject &&
              url.searchParams.get("search") === "needle"
            ) {
              return lateSearch.promise;
            }
            if (
              url.searchParams.get("project") === toProject &&
              currentGeneration === toGeneration
            ) {
              return Response.json({
                items: [tableRow("dw", `${toProject}_visible`)],
                total: 1,
                next_cursor: null,
              });
            }
            if (
              url.searchParams.get("project") === fromProject &&
              url.searchParams.get("cursor") === "old-cursor"
            ) {
              return Response.json({
                items: [tableRow("dw", `${fromProject}_page2`)],
                total: 3,
                next_cursor: null,
              });
            }
            return Response.json({
              items: [tableRow("dw", `${fromProject}_selected`)],
              total: 2,
              next_cursor: "old-cursor",
            });
          }
          if (
            url.pathname === `/api/v1/tables/dw/${fromProject}_selected` ||
            url.pathname === `/api/v1/tables/dw/${toProject}_visible`
          ) {
            const name = url.pathname.split("/").at(-1)!;
            return Response.json({
              ...tableRow("dw", name),
              fields: [
                {
                  name: "amount",
                  type: "decimal(18,2)",
                  comment: "金额",
                  partition: false,
                },
              ],
              relationships: [],
              documents: [],
            });
          }
          if (url.pathname === "/api/v1/ontology-graph")
            return Response.json(emptyOntologyGraph);
          return Response.json([]);
        }),
      );

      const view = renderModelTables(`scope-${label}`, {
        project: fromProject,
        generation: fromGeneration,
      });
      await switchToList();
      fireEvent.click(
        await screen.findByRole("button", { name: messages.loadMore }),
      );
      expect(
        await screen.findByRole("option", { name: /alpha_page2/ }),
      ).toBeTruthy();
      const selectedName = `${fromProject}_selected`;
      fireEvent.click(
        await screen.findByRole("option", { name: new RegExp(selectedName) }),
      );
      expect(await screen.findByText("amount")).toBeTruthy();

      fireEvent.change(screen.getByLabelText(messages.searchKnowledge), {
        target: { value: "needle" },
      });
      await waitFor(() =>
        expect(
          requests.some(
            (url) =>
              url.pathname === "/api/v1/tables" &&
              url.searchParams.get("project") === fromProject &&
              url.searchParams.get("search") === "needle",
          ),
        ).toBe(true),
      );

      currentGeneration = toGeneration;
      const switchStart = requests.length;
      view.rerender(
        <ZonePage
          zone="model"
          modelSection="tables"
          token={`scope-${label}`}
          messages={messages}
          project={toProject}
          onProjectChange={() => {}}
          generation={toGeneration}
          navigate={() => {}}
        />,
      );

      await waitFor(() =>
        expect(
          (screen.getByLabelText(messages.searchKnowledge) as HTMLInputElement)
            .value,
        ).toBe(""),
      );
      await switchToList();
      expect(
        await screen.findByRole("option", {
          name: new RegExp(`${toProject}_visible`),
        }),
      ).toBeTruthy();
      expect(screen.queryByText(selectedName)).toBeNull();
      expect(screen.queryByRole("option", { name: /alpha_page2/ })).toBeNull();
      expect(screen.queryByText("amount")).toBeNull();
      await waitFor(() =>
        expect(
          requests
            .slice(switchStart)
            .some(
              (url) =>
                url.pathname === "/api/v1/tables" &&
                url.searchParams.get("project") === toProject &&
                !url.searchParams.get("search") &&
                !url.searchParams.get("cursor"),
            ),
        ).toBe(true),
      );
      expect(
        requests
          .slice(switchStart)
          .some(
            (url) =>
              url.pathname === "/api/v1/tables" &&
              url.searchParams.get("project") === toProject &&
              url.searchParams.get("cursor") === "old-cursor",
          ),
      ).toBe(false);

      await act(async () => {
        lateSearch.resolve(
          Response.json({
            items: [tableRow("dw", "late_search_result")],
            total: 1,
            next_cursor: null,
          }),
        );
        await lateSearch.promise;
      });
      await waitFor(() =>
        expect(screen.queryByText(/late_search_result/)).toBeNull(),
      );
    },
  );
});
