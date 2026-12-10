// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { DatasourceSummary } from "./DatasourceSummary";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});
test("统计与最近三次记录和源文件分组来自现有接口", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("pull-instances"))
        return Response.json([{ id: "a" }, { id: "b" }]);
      if (url.includes("/pulls?"))
        return Response.json(
          [1, 2, 3, 4].map((id) => ({
            id,
            started_at: `2026-12-0${id}T00:00:00Z`,
            instance_id: `instance-${id}`,
            tables: id,
            status: "succeeded",
          })),
        );
      expect(
        new URL(url, "http://localhost").searchParams.getAll("prefix"),
      ).toEqual(["ossie/"]);
      return Response.json([
        "ossie/a/one.yaml",
        "ossie/a/two.yaml",
        "pulls/a/manifest.json",
        "knowledge/a.md",
      ]);
    }),
  );
  const open = vi.fn();
  const { container } = render(
    <DatasourceSummary
      token="t"
      project="p"
      total={42}
      canTriggerPull
      onShowPulls={open}
    />,
  );
  expect(await screen.findByText("ossie/a · 2 文件")).toBeTruthy();
  expect(screen.queryByText(/pulls\/a/)).toBeNull();
  const href = new URL(
    screen.getByRole("link", { name: "浏览源文件" }).getAttribute("href")!,
    "http://localhost",
  );
  expect(href.searchParams.getAll("prefix")).toEqual(["ossie/", "pulls/"]);
  expect(container.querySelector(".datasource-stats")?.textContent).toContain(
    "2 拉取实例",
  );
  expect(container.querySelector(".datasource-stats")?.textContent).toContain(
    "42 表",
  );
  const history = screen.getByText("拉取历史").parentElement!;
  expect(within(history).getByText(/instance-4/)).toBeTruthy();
  expect(within(history).queryByText(/instance-1/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "发起拉取" }));
  expect(open).toHaveBeenCalledOnce();
});
