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
import { ZonePage } from "./ZonePage";
import { modelSectionForPath } from "./routes";

const t = getMessages("zh");
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function stubZoneGlobals() {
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
}

test("shows null placeholders and keeps tab switching", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      Response.json({ ontology_template: null, semantic_template: null }),
    ),
  );
  render(<OntologySchemaPanel project="default" token="token" messages={t} />);
  expect(await screen.findByText("规范尚未配置")).toBeTruthy();
  fireEvent.click(screen.getByRole("tab", { name: /语义层/ }));
  expect(screen.getByText("规范尚未配置")).toBeTruthy();
  expect(
    screen.getByRole("tab", { name: /语义层/ }).getAttribute("aria-selected"),
  ).toBe("true");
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
  render(<OntologySchemaPanel project="default" token="token" messages={t} />);
  await waitFor(() => expect(screen.getByText("业务名称")).toBeTruthy());
  expect(screen.getByText("extra")).toBeTruthy();
  expect(screen.getByText("必填")).toBeTruthy();
});

test("schema section renders as a page with title, intro and tabs", async () => {
  stubZoneGlobals();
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
      modelSection="schema"
    />,
  );
  expect(await screen.findByRole("heading", { name: "本体规范" })).toBeTruthy();
  expect(screen.getByText(t.ontologySchemaIntro)).toBeTruthy();
  expect(await screen.findByText("规范尚未配置")).toBeTruthy();
  expect(screen.getByRole("tab", { name: /本体层/ })).toBeTruthy();
  expect(screen.getByRole("tab", { name: /语义层/ })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "本体规范" })).toBeNull();
  expect(
    fetcher.mock.calls.some(([url]) =>
      String(url).includes("/api/v1/ontology-graph"),
    ),
  ).toBe(false);
  expect(
    fetcher.mock.calls.some(([url]) =>
      String(url).includes("/api/v1/settings/ontology-schema"),
    ),
  ).toBe(true);
});

test("graph toolbar no longer offers the schema drawer and /model stays the graph", async () => {
  stubZoneGlobals();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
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
      if (path === "/api/v1/tables")
        return Response.json({ items: [], total: 0, next_cursor: null });
      return Response.json([]);
    }),
  );
  render(
    <ZonePage
      zone="model"
      token="token"
      messages={t}
      project="default"
      onProjectChange={() => {}}
      navigate={() => {}}
      modelSection={modelSectionForPath("/model")}
    />,
  );
  await waitFor(() =>
    expect(screen.getByRole("heading", { name: "概念映射图" })).toBeTruthy(),
  );
  expect(screen.queryByRole("button", { name: "本体规范" })).toBeNull();
  expect(modelSectionForPath("/model")).toBe("graph");
  expect(modelSectionForPath("/model/schema")).toBe("schema");
});
