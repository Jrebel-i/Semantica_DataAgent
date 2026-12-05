// @vitest-environment jsdom
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { getMessages } from "./i18n";
import { UploadProgress } from "./UploadProgress";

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
  ];
  const paths = states.map((state) => `knowledge/${state}.md`);
  const jobs = states.map((status, index) => ({
    id: 10 + index,
    source_commit: "upload-commit",
    doc_path: paths[index],
    status,
    message: status === "failed" ? "模型不可用" : null,
  }));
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
  let status = "pending";
  const fetcher = vi.fn(async () =>
    Response.json([{ id: 1, source_commit: "upload", doc_path: path, status }]),
  );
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
  status = "succeeded";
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

test("构建已发布但抽取任务尚未登记时显示等待任务", async () => {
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
        state: "effective",
      }}
      autoBuild={true}
      t={getMessages("zh")}
    />,
  );

  expect(await screen.findByText("等待抽取任务")).toBeTruthy();
  expect(screen.getByRole("progressbar", { name: "增量构建" })).toHaveProperty(
    "value",
    1,
  );
  expect(screen.getByRole("progressbar", { name: "智能抽取" })).toHaveProperty(
    "value",
    0,
  );
});
