// @vitest-environment jsdom
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import type { components } from "./api";
import { getMessages } from "./i18n";
import { UploadProgress, uploadBuildState } from "./UploadProgress";

type Job = components["schemas"]["JobView"];

function job(
  id: number,
  doc_path: string,
  status: Job["status"],
  build_state: Job["build_state"],
  source_commit = "upload",
): Job {
  return {
    id,
    doc_path,
    source_commit,
    status,
    build_state,
    generation: build_state === "pending" ? null : "g18",
    build_id: build_state === "pending" ? null : 18,
    change_type: "A",
    old_doc_path: null,
    batch_id: null,
    created_at: "2026-12-09T00:00:00Z",
    updated_at: "2026-12-09T00:00:00Z",
    message: status === "failed" ? "模型不可用" : null,
    stage: status === "pending" ? "build" : "extraction",
  };
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

test("按上传提交显示六种抽取状态，构建关闭时提示等待发布", async () => {
  const states = [
    "pending",
    "queued",
    "running",
    "succeeded",
    "failed",
    "skipped",
  ] as const;
  const paths = states.map((state) => `knowledge/${state}.md`);
  const jobs = states.map((status, index) =>
    job(
      10 + index,
      paths[index],
      status,
      status === "pending" ? "pending" : "effective",
      "upload-commit",
    ),
  );
  const unrelated = {
    ...jobs[0],
    source_commit: "other-commit",
    doc_path: "other.md",
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json([unrelated, ...jobs])),
  );
  render(
    <UploadProgress
      commit="upload-commit"
      paths={paths}
      truncated={false}
      project="docs"
      token="token"
      status={null}
      autoBuild={false}
      t={getMessages("zh")}
    />,
  );

  expect(await screen.findByText("等待构建发布")).toBeTruthy();
  for (const label of [
    "待构建",
    "排队中",
    "抽取中",
    "抽取成功",
    "抽取失败",
    "已跳过",
  ]) {
    expect(await screen.findByText(label)).toBeTruthy();
  }
  expect(screen.getByText(/模型不可用/)).toBeTruthy();
  expect(screen.queryByText("other.md")).toBeNull();
  expect(screen.getByRole("progressbar", { name: "增量构建" })).toHaveProperty(
    "value",
    5,
  );
  expect(screen.getByRole("progressbar", { name: "智能抽取" })).toHaveProperty(
    "value",
    3,
  );
});

test("构建长时间待定时显示发布提示并继续轮询", async () => {
  vi.useFakeTimers();
  const path = "knowledge/definitions.md";
  let current = job(1, path, "pending", "pending");
  const fetcher = vi.fn(async () => Response.json([current]));
  vi.stubGlobal("fetch", fetcher);
  render(
    <UploadProgress
      commit="upload"
      paths={[path]}
      truncated={false}
      project="docs"
      token="token"
      status={null}
      autoBuild={true}
      t={getMessages("zh")}
    />,
  );
  await act(async () => vi.advanceTimersByTimeAsync(60_000));
  expect(screen.getByText("等待构建发布")).toBeTruthy();
  current = job(1, path, "succeeded", "effective");
  await act(async () => vi.advanceTimersByTimeAsync(3_000));
  expect(screen.getByText("抽取成功")).toBeTruthy();
  expect(screen.queryByText("等待构建发布")).toBeNull();
  expect(screen.getByRole("progressbar", { name: "智能抽取" })).toHaveProperty(
    "value",
    1,
  );
  const calls = fetcher.mock.calls.length;
  await act(async () => vi.advanceTimersByTimeAsync(6_000));
  expect(fetcher).toHaveBeenCalledTimes(calls);
});

test("源提交即使已生效，缺少上传任务覆盖也仍在等待", async () => {
  const path = "knowledge/missing.md";
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json([])),
  );
  render(
    <UploadProgress
      commit="upload"
      paths={[path]}
      truncated={false}
      project="docs"
      token="token"
      status={{
        auto_build: true,
        due_in_seconds: null,
        error: null,
        last_build_id: 1,
        source_commit: "upload",
        serving_commit: "upload",
        candidate_commit: null,
        candidate_pending: false,
        state: "effective",
      }}
      autoBuild={true}
      t={getMessages("zh")}
    />,
  );

  expect(await screen.findAllByText("源文件待构建")).toHaveLength(2);
  expect(screen.queryByText("源文件已构建")).toBeNull();
  expect(screen.getByRole("progressbar", { name: "增量构建" })).toHaveProperty(
    "value",
    0,
  );
  expect(screen.getByRole("progressbar", { name: "智能抽取" })).toHaveProperty(
    "value",
    0,
  );
});

test.each<{
  states: Parameters<typeof uploadBuildState>[0];
  expected: Job["build_state"];
}>([
  { states: [], expected: "pending" },
  { states: ["effective", undefined], expected: "pending" },
  { states: ["candidate_ready", "pending"], expected: "pending" },
  { states: ["effective", "candidate_ready"], expected: "candidate_ready" },
  { states: ["effective", "effective"], expected: "effective" },
])("build coverage $states gives $expected", ({ states, expected }) => {
  expect(uploadBuildState(states)).toBe(expected);
});

test("已完成抽取的候选任务仍轮询各自构建何时上线", async () => {
  vi.useFakeTimers();
  const paths = ["knowledge/a.md", "knowledge/b.md"];
  let rows = [
    job(2, paths[1], "succeeded", "candidate_ready"),
    job(1, paths[0], "succeeded", "effective"),
  ];
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json(rows)),
  );
  render(
    <UploadProgress
      commit="upload"
      paths={paths}
      truncated={false}
      project="docs"
      token="token"
      status={null}
      autoBuild={true}
      t={getMessages("zh")}
    />,
  );
  await act(async () => vi.advanceTimersByTimeAsync(0));
  expect(screen.getByText("已构建，待上线")).toBeTruthy();
  expect(screen.getByRole("progressbar", { name: "增量构建" })).toHaveProperty(
    "value",
    1,
  );
  rows = [{ ...rows[0], build_state: "effective" }, rows[1]];
  await act(async () => vi.advanceTimersByTimeAsync(3000));
  expect(screen.getByText("源文件已构建")).toBeTruthy();
  expect(screen.getByRole("progressbar", { name: "增量构建" })).toHaveProperty(
    "value",
    2,
  );
});

test("按上传提交分页读取 1000 个文件的构建任务", async () => {
  const rows = Array.from({ length: 1000 }, (_, index) =>
    job(
      1000 - index,
      `knowledge/项目定义/markdown-${index}.md`,
      "succeeded",
      "effective",
    ),
  );
  const fetcher = vi.fn(async (url: string) => {
    const params = new URL(url, "http://localhost").searchParams;
    const cursor = Number(params.get("before") ?? 1001);
    return Response.json(
      rows
        .filter(({ id }) => id < cursor)
        .slice(0, Number(params.get("limit"))),
    );
  });
  vi.stubGlobal("fetch", fetcher);
  const { container } = render(
    <UploadProgress
      commit="upload"
      paths={rows.slice(0, 200).map(({ doc_path }) => doc_path)}
      truncated
      project="docs"
      token="token"
      status={null}
      autoBuild={true}
      t={getMessages("zh")}
    />,
  );
  expect(await screen.findByText(rows[999].doc_path)).toBeTruthy();
  expect(container.querySelectorAll("li")).toHaveLength(1000);
  expect(screen.getByRole("progressbar", { name: "增量构建" })).toHaveProperty(
    "value",
    1000,
  );
  expect(
    fetcher.mock.calls.map(([url]) =>
      Object.fromEntries(new URL(url, "http://localhost").searchParams),
    ),
  ).toEqual(
    [null, "801", "601", "401", "201", "1"].map((before) => ({
      project: "docs",
      source_commit: "upload",
      limit: "200",
      ...(before === null ? {} : { before }),
    })),
  );
});
