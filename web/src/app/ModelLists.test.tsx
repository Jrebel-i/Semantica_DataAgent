// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { getMessages } from "../i18n";
import { ModelLists } from "./ModelLists";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

test("loads metric pages and displays their mapping state", async () => {
  const fetcher = vi.fn().mockResolvedValueOnce({ ok: true, json: async () => ({ items: [{ ref: "metric:a", name: "Revenue", expression: "sum(x)", dialect: "sql", mapping_state: "mapped" }], total: 2 }) }).mockResolvedValueOnce({ ok: true, json: async () => ({ items: [{ ref: "metric:b", name: "Orders", expression: "count(*)", dialect: "sql", mapping_state: "unmapped" }], total: 2 }) });
  vi.stubGlobal("fetch", fetcher);
  render(<ModelLists section="metrics" token="token" project="default" messages={getMessages("en")} />);
  expect(await screen.findByText("Revenue")).toBeTruthy();
  expect(screen.getByText(/Mapped/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /Load more/i }));
  expect(await screen.findByText("Orders")).toBeTruthy();
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
  expect(fetcher.mock.calls[1][0]).toContain("page=2");
});

test("renders an applied override", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, json: async () => ({ items: [{ section: "concepts", target: "customer", source: "model/overrides/customer.yaml", status: "applied" }], total: 1 }) }));
  render(<ModelLists section="overrides" token="token" project="default" messages={getMessages("en")} />);
  expect(await screen.findByText("customer")).toBeTruthy();
  expect(screen.getByText(/Applied/)).toBeTruthy();
});
