// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { DatabaseTableList } from "./DatabaseTableList";

const table = {
  name: "orders",
  database: "db",
  ref: "table:db.orders",
  field_count: 26,
  catalog: null,
};
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
test("库表列表过滤、分页并选择表", async () => {
  const onTableClick = vi.fn();
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const query = new URL(String(input), "http://localhost").searchParams;
    return Response.json({
      items:
        query.get("search") === "missing"
          ? []
          : [table, { ref: "table:db.other-instance" }],
      next_cursor: query.has("cursor") ? null : "next",
    });
  });
  vi.stubGlobal("fetch", fetcher);
  render(
    <DatabaseTableList
      database={{ name: "db", tables: [table] }}
      initialSearch=""
      token="t"
      project="p"
      onTableClick={onTableClick}
    />,
  );
  fireEvent.click(await screen.findByText("orders"));
  expect(onTableClick).toHaveBeenCalledWith(table);
  expect(screen.queryByText("other-instance")).toBeNull();
  fireEvent.click(screen.getByText("下一页"));
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(([input]) =>
        String(input).includes("cursor=next"),
      ),
    ).toBe(true),
  );
  fireEvent.change(screen.getByLabelText("过滤表名"), {
    target: { value: "missing" },
  });
  await waitFor(() => expect(screen.queryByText("orders")).toBeNull());
  expect(
    fetcher.mock.calls.some(
      ([input]) =>
        String(input).includes("database=db") &&
        String(input).includes("search=missing"),
    ),
  ).toBe(true);
});
