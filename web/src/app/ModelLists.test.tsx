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
import { ModelLists } from "./ModelLists";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("loads metric pages and displays their mapping state", async () => {
  const fetcher = vi
    .fn()
    .mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        items: [
          {
            ref: "metric:a",
            name: "Revenue",
            expression: "sum(x)",
            dialect: "sql",
            mapping_state: "mapped",
          },
        ],
        total: 2,
      }),
    })
    .mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        items: [
          {
            ref: "metric:b",
            name: "Orders",
            expression: "count(*)",
            dialect: "sql",
            mapping_state: "unmapped",
          },
        ],
        total: 2,
      }),
    });
  vi.stubGlobal("fetch", fetcher);
  render(
    <ModelLists
      section="metrics"
      token="token"
      project="default"
      messages={getMessages("en")}
    />,
  );
  expect(await screen.findByText("Revenue")).toBeTruthy();
  expect(screen.getByText(/Mapped/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /Load more/i }));
  expect(await screen.findByText("Orders")).toBeTruthy();
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
  expect(fetcher.mock.calls[1][0]).toContain("page=2");
});

test("renders an applied override", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        items: [
          {
            section: "concepts",
            target: "customer",
            source: "model/overrides/customer.yaml",
            status: "applied",
          },
        ],
        total: 1,
      }),
    }),
  );
  render(
    <ModelLists
      section="overrides"
      token="token"
      project="default"
      messages={getMessages("en")}
    />,
  );
  expect(await screen.findByText("customer")).toBeTruthy();
  expect(screen.getByText(/Applied/)).toBeTruthy();
});

test("filters loaded metrics by name or ref and opens the selected detail", async () => {
  const onOpen = vi.fn();
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        items: [
          {
            ref: "metric:revenue",
            name: "Revenue",
            expression: "sum(x)",
            dialect: "sql",
            mapping_state: "mapped",
          },
          {
            ref: "metric:orders",
            name: "Orders",
            expression: "count(*)",
            dialect: "sql",
            mapping_state: "unmapped",
          },
        ],
        total: 2,
      }),
    }),
  );
  render(
    <ModelLists
      section="metrics"
      token="token"
      project="default"
      messages={getMessages("en")}
      onOpen={onOpen}
    />,
  );
  expect(await screen.findByText("Revenue")).toBeTruthy();
  const search = screen.getByRole("textbox", {
    name: getMessages("en").modelListSearch,
  });
  fireEvent.change(search, { target: { value: "metric:orders" } });
  expect(screen.queryByText("Revenue")).toBeNull();
  expect(screen.getByText("Orders")).toBeTruthy();
  expect(screen.getByText("1 of 2 loaded items match.")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /Orders/ }));
  expect(onOpen).toHaveBeenCalledWith("metric:orders");
});

test("opens an override row by its stable override ref", async () => {
  const onOpen = vi.fn();
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        items: [
          {
            section: "metrics",
            target: "revenue",
            source: "model/overrides/override-abc.yaml",
            status: "applied",
          },
        ],
        total: 1,
      }),
    }),
  );
  render(
    <ModelLists
      section="overrides"
      token="token"
      project="default"
      messages={getMessages("en")}
      onOpen={onOpen}
    />,
  );
  fireEvent.click(await screen.findByRole("button", { name: /revenue/ }));
  expect(onOpen).toHaveBeenCalledWith("override:override-abc");
});
