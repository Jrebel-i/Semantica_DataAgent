// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { getMessages } from "../i18n";
import { OntologySchemaPanel } from "./OntologySchemaPanel";

const t = getMessages("zh");
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("shows null placeholders and closes with Escape", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({ ontology_template: null, semantic_template: null }),
    ),
  );
  const close = vi.fn();
  render(
    <OntologySchemaPanel
      open
      project="default"
      token="token"
      messages={t}
      onClose={close}
    />,
  );
  expect(await screen.findByText("规范尚未配置")).toBeTruthy();
  fireEvent.click(screen.getByRole("tab", { name: /语义层/ }));
  expect(screen.getByText("规范尚未配置")).toBeTruthy();
  fireEvent.keyDown(window, { key: "Escape" });
  expect(close).toHaveBeenCalledOnce();
});

test("renders schema fields and descriptions", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({
        ontology_template: {
          schema: {
            $defs: {
              Concept: {
                properties: { name: { description: "业务名称" }, extra: {} },
                required: ["name"],
              },
            },
          },
        },
        semantic_template: null,
      }),
    ),
  );
  render(
    <OntologySchemaPanel
      open
      project="default"
      token="token"
      messages={t}
      onClose={() => {}}
    />,
  );
  await waitFor(() => expect(screen.getByText("业务名称")).toBeTruthy());
  expect(screen.getByText("extra")).toBeTruthy();
  expect(screen.getByText("必填")).toBeTruthy();
});

test("model toolbar opens panel without requesting the graph again", async () => {
  const { ZonePage } = await import("./ZonePage");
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
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input), "http://localhost").pathname;
    if (path === "/api/v1/projects")
      return Response.json([
        {
          id: "default",
          name: "default",
          type: "warehouse",
          status: "active",
          my_role: "member",
        },
      ]);
    if (path === "/api/v1/ontology-graph")
      return Response.json({
        generation: "",
        nodes: [],
        edges: [],
        truncated: false,
        total_nodes: 0,
        hidden_edges: 0,
        focus_found: true,
      });
    if (path === "/api/v1/settings/ontology-schema")
      return Response.json({
        ontology_template: null,
        semantic_template: null,
      });
    if (path === "/api/v1/tables")
      return Response.json({ items: [], total: 0, next_cursor: null });
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetcher);
  render(
    <ZonePage
      zone="model"
      token="token"
      messages={t}
      project="default"
      onProjectChange={() => {}}
      navigate={() => {}}
      modelSection="graph"
    />,
  );
  await waitFor(() =>
    expect(
      fetcher.mock.calls.filter(([url]) =>
        String(url).includes("/ontology-graph"),
      ).length,
    ).toBeGreaterThan(0),
  );
  const count = fetcher.mock.calls.filter(([url]) =>
    String(url).includes("/ontology-graph"),
  ).length;
  fireEvent.click(screen.getByRole("button", { name: "本体规范" }));
  expect(await screen.findByText("规范尚未配置")).toBeTruthy();
  expect(
    fetcher.mock.calls.filter(([url]) =>
      String(url).includes("/ontology-graph"),
    ),
  ).toHaveLength(count);
});
