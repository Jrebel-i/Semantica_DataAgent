// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { components } from "./api";
import { EvolutionPage } from "./EvolutionPage";
import { getMessages } from "./i18n";

beforeEach(() => {
  localStorage.clear();
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    value: () => ({
      matches: false,
      addListener() {},
      removeListener() {},
      addEventListener() {},
      removeEventListener() {},
    }),
  });
  Object.defineProperty(globalThis, "ResizeObserver", {
    configurable: true,
    value: class ResizeObserver {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const projects = [
  {
    id: "default",
    name: "业务数据",
    type: "warehouse",
    status: "active",
    created_at: "2026-01-01T00:00:00Z",
    my_role: "admin",
  },
  {
    id: "alpha",
    name: "项目 Alpha",
    type: "warehouse",
    status: "active",
    created_at: "2026-01-01T00:00:00Z",
    my_role: "admin",
  },
];

const providers = [
  {
    id: "prov-1",
    name: "OpenAI",
    type: "openai",
    base_url: "https://api.example.com",
    models: ["gpt-4.1", "gpt-4.1-mini"],
    model_capabilities: {},
    has_api_key: true,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  },
];

const traceSourcePlugins = [
  {
    id: "langfuse",
    version: "1.0.0",
    display_name: "Langfuse",
    secret_parameter_keys: ["secret_key"],
    parameters_schema: {
      type: "object",
      properties: {
        base_url: {
          type: "string",
          format: "uri",
          title: "Langfuse Base URL",
        },
        public_key: {
          type: "string",
          title: "Public Key",
        },
        secret_key: {
          type: "string",
          format: "password",
          title: "Secret Key",
        },
      },
      required: ["base_url", "public_key", "secret_key"],
    },
  },
];

const captureHintZh = "演化需要对话内容，开启后问答正文会上报到 Langfuse";
const captureHintEn =
  "Evolution requires conversation content. Turning on content capture sends question and answer text to Langfuse.";

function renderCaptureStatus({
  captureEnabled,
  traceSource = "langfuse",
  globalLangfuseConfigured = false,
  isSystemAdmin = false,
  language = "zh",
}: {
  captureEnabled?: boolean;
  traceSource?: string | null;
  globalLangfuseConfigured?: boolean;
  isSystemAdmin?: boolean;
  language?: "zh" | "en";
}) {
  const responses: Record<string, unknown> = {
    "/api/v1/projects": projects,
    "/api/v1/providers": [],
    "/api/v1/trace-source-plugins": [
      ...traceSourcePlugins,
      {
        id: "other-trace-source",
        version: "1.0.0",
        display_name: "Other trace source",
        secret_parameter_keys: [],
        parameters_schema: { type: "object", properties: {} },
      },
    ],
    "/api/v1/projects/default/evolution/config": {
      project_id: "default",
      enabled: false,
      trace_source_plugin: traceSource,
      trace_source_parameters: {},
      trace_source_secrets: {},
      configured_secrets: [],
      secret_configured: false,
      schedule_cron: null,
      timezone: "Asia/Shanghai",
      evolution_provider_id: null,
      evolution_model: null,
      max_traces_per_run: 200,
      last_trace_timestamp: null,
      last_triggered_at: null,
      next_run_at: null,
      global_langfuse_configured: globalLangfuseConfigured,
      capture_content_enabled: captureEnabled,
    },
    "/api/v1/projects/default/evolution/runs": [],
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string) => {
      if (Object.hasOwn(responses, input))
        return Response.json(responses[input]);
      throw new Error(`Unexpected request: ${input}`);
    }),
  );
  render(
    <EvolutionPage
      token="token"
      messages={getMessages(language)}
      isSystemAdmin={isSystemAdmin}
    />,
  );
}

test("shows disabled capture guidance to a project admin when the setting is absent", async () => {
  renderCaptureStatus({});

  expect(await screen.findByText(captureHintZh)).toBeTruthy();
  expect(screen.getByText("全局内容采集：已关闭")).toBeTruthy();
  expect(screen.queryByRole("link", { name: "前往插件设置" })).toBeNull();
});

test("shows disabled capture guidance and the plugin settings link to a system admin in English", async () => {
  renderCaptureStatus({
    captureEnabled: false,
    isSystemAdmin: true,
    language: "en",
  });

  expect(await screen.findByText(captureHintEn)).toBeTruthy();
  expect(screen.getByText("Global content capture: Disabled")).toBeTruthy();
  expect(
    screen
      .getByRole("link", { name: "Go to plugin settings" })
      .getAttribute("href"),
  ).toBe("/plugins");
});

test("shows enabled content capture without guidance or a settings link", async () => {
  renderCaptureStatus({ captureEnabled: true, isSystemAdmin: true });

  expect(await screen.findByText("全局内容采集：已开启")).toBeTruthy();
  expect(screen.queryByText(captureHintZh)).toBeNull();
  expect(screen.queryByRole("link", { name: "前往插件设置" })).toBeNull();
});

test("shows global Langfuse capture guidance to a project admin without a settings link", async () => {
  renderCaptureStatus({
    captureEnabled: false,
    traceSource: null,
    globalLangfuseConfigured: true,
  });

  expect(await screen.findByText(captureHintZh)).toBeTruthy();
  expect(screen.queryByRole("link", { name: "前往插件设置" })).toBeNull();
});

test("shows global Langfuse capture guidance and the settings link to a system admin", async () => {
  renderCaptureStatus({
    captureEnabled: false,
    traceSource: null,
    globalLangfuseConfigured: true,
    isSystemAdmin: true,
  });

  expect(await screen.findByText(captureHintZh)).toBeTruthy();
  expect(
    screen.getByRole("link", { name: "前往插件设置" }).getAttribute("href"),
  ).toBe("/plugins");
});

test("shows capture status without guidance when no trace source is configured", async () => {
  renderCaptureStatus({
    captureEnabled: false,
    traceSource: null,
    globalLangfuseConfigured: false,
    isSystemAdmin: true,
  });

  expect(await screen.findByText("全局内容采集：已关闭")).toBeTruthy();
  expect(screen.queryByText(captureHintZh)).toBeNull();
  expect(screen.queryByRole("link", { name: "前往插件设置" })).toBeNull();
});

test("shows capture status without Langfuse guidance for a different trace source", async () => {
  renderCaptureStatus({
    captureEnabled: false,
    traceSource: "other-trace-source",
    globalLangfuseConfigured: true,
    isSystemAdmin: true,
  });

  await waitFor(() => {
    expect(
      (
        screen.getByRole("combobox", {
          name: "对话追踪源插件",
        }) as HTMLSelectElement
      ).value,
    ).toBe("other-trace-source");
  });
  expect(screen.getByText("全局内容采集：已关闭")).toBeTruthy();
  expect(screen.queryByText(captureHintZh)).toBeNull();
  expect(screen.queryByRole("link", { name: "前往插件设置" })).toBeNull();
});

test("configures TraceSource plugin with masked secrets, Cron schedule, watermark, manual window trigger, and proposal link", async () => {
  let config = {
    project_id: "default",
    enabled: false,
    trace_source_plugin: "langfuse" as string | null,
    trace_source_parameters: {
      base_url: "https://langfuse.example.com",
      public_key: "pk-lf-1",
    },
    trace_source_secrets: {
      secret_key: "***",
    },
    configured_secrets: ["secret_key"],
    secret_configured: true,
    schedule_cron: "02:30" as string | null,
    timezone: "Asia/Shanghai",
    evolution_provider_id: null as string | null,
    evolution_model: null as string | null,
    max_traces_per_run: 200,
    last_trace_timestamp: "2026-06-01T02:00:00Z",
    last_triggered_at: "2026-06-01T02:30:00Z",
    next_run_at: "2026-06-02T02:30:00Z",
    global_langfuse_configured: false,
  };
  const runs = [
    {
      id: "run-1",
      project_id: "default",
      trigger_type: "manual",
      status: "succeeded" as const,
      trace_source_plugin: "langfuse",
      traces_fetched: 12,
      trace_total: 20,
      no_content_count: 5,
      conversations_after_filter: 14,
      proposals_generated: 3,
      stop_reason: "completed",
      proposals_created: 1,
      duplicates_skipped: 2,
      l1_rejected: 0,
      proposal_ids: ["prop-88"] as string[],
      proposal_id: "prop-88" as string | null,
      window_since: "2026-06-01T00:00:00Z",
      window_until: "2026-06-01T02:00:00Z",
      summary:
        "已分析 12 条对话追踪记录，生成 1 条待审批纠错提案，跳过 2 条重复提案。",
      error: null,
      created_by: "admin",
      started_at: "2026-06-01T02:01:00Z",
      finished_at: "2026-06-01T02:02:00Z",
      created_at: "2026-06-01T02:01:00Z",
    },
  ];

  const requests: { url: string; method: string; body?: unknown }[] = [];
  let failNextTrigger = false;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string, options?: RequestInit) => {
      const method = options?.method ?? "GET";
      const body = options?.body ? JSON.parse(String(options.body)) : undefined;
      requests.push({ url: input, method, body });

      if (input === "/api/v1/projects") return Response.json(projects);
      if (input === "/api/v1/providers") return Response.json(providers);
      if (input === "/api/v1/trace-source-plugins") {
        return Response.json(traceSourcePlugins);
      }
      if (
        input === "/api/v1/projects/default/evolution/config" &&
        method === "GET"
      ) {
        return Response.json(config);
      }
      if (
        input === "/api/v1/projects/default/evolution/config" &&
        method === "PUT"
      ) {
        config = {
          ...config,
          ...(body as Partial<typeof config>),
          trace_source_secrets: { secret_key: "***" },
          configured_secrets: ["secret_key"],
        };
        return Response.json(config);
      }
      if (
        input === "/api/v1/projects/default/evolution/runs" &&
        method === "GET"
      ) {
        return Response.json(runs);
      }
      if (
        input === "/api/v1/projects/default/evolution/runs" &&
        method === "POST"
      ) {
        if (failNextTrigger) {
          return Response.json(
            { detail: "该项目已有正在进行的演化运行" },
            { status: 409 },
          );
        }
        const created = {
          ...runs[0],
          id: "run-2",
          status: "succeeded" as const,
          traces_fetched: 0,
          trace_total: 2,
          no_content_count: 2,
          conversations_after_filter: 0,
          proposals_generated: 0,
          stop_reason: "no_content",

          proposals_created: 0,
          duplicates_skipped: 0,
          proposal_ids: [],
          proposal_id: null,
          summary:
            "追踪记录没有可用对话内容，可检查 langfuse_capture_content 设置。",
        };
        runs.unshift(created);
        return Response.json(created, { status: 202 });
      }
      return Response.json({});
    }),
  );

  const onNavigateCorrections = vi.fn();
  render(
    <EvolutionPage
      token="token"
      messages={getMessages("zh")}
      onNavigateCorrections={onNavigateCorrections}
    />,
  );

  expect(await screen.findByText(/已分析 12 条对话追踪记录/)).toBeTruthy();
  expect(screen.getByText(/拉取 Trace: 12/)).toBeTruthy();
  expect(screen.getByText("Trace 总数: 20")).toBeTruthy();
  expect(screen.getByText("无内容 Trace: 5")).toBeTruthy();
  expect(screen.getByText("过滤后对话: 14")).toBeTruthy();
  expect(screen.getByText("模型提案: 3")).toBeTruthy();
  expect(screen.getAllByText(/生成提案: 1/).length).toBeGreaterThan(0);
  expect(screen.getByText(/跳过重复: 2/)).toBeTruthy();
  expect(screen.getByText(/水位线时间:/)).toBeTruthy();
  expect(screen.getByText(/下次定时运行:/)).toBeTruthy();

  // Masked secret preserves "***"
  const secretInput = screen.getByLabelText("Secret Key *") as HTMLInputElement;
  expect(secretInput.value).toBe("***");

  // Navigate to generated proposal
  fireEvent.click(screen.getByRole("button", { name: "查看产出纠错提案" }));
  expect(onNavigateCorrections).toHaveBeenCalledWith("prop-88");

  // Update schedule, max_traces_per_run, provider/model, and save
  const autoCheckbox = screen.getByLabelText(
    "启用定时演化",
  ) as HTMLInputElement;
  expect(autoCheckbox.checked).toBe(false);
  fireEvent.click(autoCheckbox);
  fireEvent.change(screen.getByLabelText("定时规则"), {
    target: { value: "03:00" },
  });
  fireEvent.change(screen.getByLabelText("单次最大拉取 Trace 数"), {
    target: { value: "100" },
  });
  fireEvent.change(screen.getByLabelText("演化模型供应方"), {
    target: { value: "prov-1" },
  });
  fireEvent.change(screen.getByLabelText("演化模型"), {
    target: { value: "gpt-4.1" },
  });
  fireEvent.click(screen.getByRole("button", { name: "保存演化配置" }));

  await waitFor(() =>
    expect(
      requests.some(
        (r) =>
          r.url === "/api/v1/projects/default/evolution/config" &&
          r.method === "PUT" &&
          (r.body as Record<string, unknown>)?.enabled === true &&
          (r.body as Record<string, unknown>)?.schedule_cron === "03:00" &&
          (r.body as Record<string, unknown>)?.max_traces_per_run === 100 &&
          (r.body as Record<string, unknown>)?.evolution_provider_id ===
            "prov-1" &&
          (r.body as Record<string, unknown>)?.evolution_model === "gpt-4.1" &&
          (r.body as Record<string, Record<string, unknown>>)
            ?.trace_source_secrets?.secret_key === "***",
      ),
    ).toBe(true),
  );
  expect(await screen.findByText("演化配置已保存")).toBeTruthy();

  // Manual trigger with optional time window & max_traces
  fireEvent.change(screen.getByLabelText("开始时间 (since)"), {
    target: { value: "2026-06-01T00:00" },
  });
  fireEvent.change(screen.getByLabelText("结束时间 (until)"), {
    target: { value: "2026-06-01T06:00" },
  });
  fireEvent.change(screen.getByLabelText("本次最大 Trace 数（可选）"), {
    target: { value: "50" },
  });
  fireEvent.click(screen.getByRole("button", { name: /立即演化/ }));

  await waitFor(() =>
    expect(
      requests.some((r) => {
        if (
          r.url !== "/api/v1/projects/default/evolution/runs" ||
          r.method !== "POST"
        ) {
          return false;
        }
        const b = r.body as Record<string, unknown>;
        return (
          typeof b.since === "string" &&
          typeof b.until === "string" &&
          b.max_traces === 50
        );
      }),
    ).toBe(true),
  );
  expect(await screen.findByText("run-2")).toBeTruthy();
  expect(await screen.findByText("Trace 无可用内容")).toBeTruthy();
  expect(screen.getByText(/langfuse_capture_content/)).toBeTruthy();

  // Conflict 409 displays error alert
  failNextTrigger = true;
  await waitFor(() =>
    expect(
      (screen.getByRole("button", { name: /立即演化/ }) as HTMLButtonElement)
        .disabled,
    ).toBe(false),
  );
  fireEvent.click(screen.getByRole("button", { name: /立即演化/ }));
  expect(await screen.findByText("该项目已有正在进行的演化运行")).toBeTruthy();
}, 15_000);

const historicalRun = {
  id: "historical-run",
  project_id: "default",
  trigger_type: "manual",
  status: "succeeded",
  trace_source_plugin: "langfuse",
  traces_fetched: 12,
  proposals_created: 1,
  summary: "已生成 1 条待审批纠错提案。",
  created_at: "2026-06-01T02:01:00Z",
  started_at: "2026-06-01T02:01:00Z",
  finished_at: "2026-06-01T02:02:00Z",
} satisfies components["schemas"]["EvolutionRunView"];

function renderRunHistory(run: components["schemas"]["EvolutionRunView"]) {
  const responses: Record<string, unknown> = {
    "/api/v1/projects": projects,
    "/api/v1/providers": [],
    "/api/v1/trace-source-plugins": traceSourcePlugins,
    "/api/v1/projects/default/evolution/config": { project_id: "default" },
    "/api/v1/projects/default/evolution/runs": [run],
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string) => {
      if (Object.hasOwn(responses, input))
        return Response.json(responses[input]);
      throw new Error(`Unexpected request: ${input}`);
    }),
  );
  render(<EvolutionPage token="token" messages={getMessages("zh")} />);
}

test("displays a dash for each unknown historical run count", async () => {
  renderRunHistory({
    ...historicalRun,
    trace_total: null,
    no_content_count: null,
    conversations_after_filter: null,
    proposals_generated: null,
    duplicates_skipped: null,
    l1_rejected: null,
  });

  await screen.findByRole("heading", { name: "historical-run" });
  for (const label of [
    "Trace 总数",
    "无内容 Trace",
    "过滤后对话",
    "模型提案",
    "跳过重复",
    "L1 拦截",
  ]) {
    expect.soft(screen.queryByText(`${label}: —`)).not.toBeNull();
    expect.soft(screen.queryByText(`${label}: 0`)).toBeNull();
  }
});

test("displays model unavailability as a failed run without an outcome label", async () => {
  renderRunHistory({
    ...historicalRun,
    status: "failed",
    stop_reason: "llm_unavailable",
    error: "演化模型服务暂不可用",
    summary: "模型不可用，演化未完成。",
  });

  const heading = await screen.findByRole("heading", {
    name: "historical-run",
  });
  const details = within(heading.closest("section")!);
  expect(details.getByText("失败")).toBeTruthy();
  expect(details.getByRole("alert").textContent).toContain(
    "演化模型服务暂不可用",
  );
  expect(details.getByText("模型不可用，演化未完成。")).toBeTruthy();
  for (const label of [
    "没有 Trace",
    "Trace 无可用内容",
    "没有可用提案",
    "llm_unavailable",
  ]) {
    expect(details.queryByText(label)).toBeNull();
  }
});

test("project switch discards stale delayed fetch response from previous project", async () => {
  let resolveDefaultConfig!: (res: Response) => void;
  const defaultConfigPromise = new Promise<Response>((resolve) => {
    resolveDefaultConfig = resolve;
  });

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string) => {
      if (input === "/api/v1/projects") return Response.json(projects);
      if (input === "/api/v1/providers") return Response.json([]);
      if (input === "/api/v1/trace-source-plugins") {
        return Response.json(traceSourcePlugins);
      }
      if (input === "/api/v1/projects/default/evolution/config") {
        return defaultConfigPromise;
      }
      if (input === "/api/v1/projects/default/evolution/runs") {
        return Response.json([]);
      }
      if (input === "/api/v1/projects/alpha/evolution/config") {
        return Response.json({
          project_id: "alpha",
          enabled: true,
          trace_source_plugin: "langfuse",
          trace_source_parameters: {},
          trace_source_secrets: {},
          configured_secrets: [],
          secret_configured: false,
          schedule_cron: "04:00",
          timezone: "UTC",
          evolution_provider_id: null,
          evolution_model: null,
          max_traces_per_run: 42,
          last_trace_timestamp: null,
          last_triggered_at: null,
          next_run_at: null,
          global_langfuse_configured: false,
        });
      }
      if (input === "/api/v1/projects/alpha/evolution/runs") {
        return Response.json([
          {
            id: "alpha-run",
            project_id: "alpha",
            trigger_type: "scheduler",
            status: "succeeded",
            trace_source_plugin: "langfuse",
            traces_fetched: 5,
            proposals_created: 1,
            duplicates_skipped: 0,
            l1_rejected: 0,
            proposal_ids: [],
            proposal_id: null,
            window_since: null,
            window_until: null,
            summary: "Alpha 专属演化摘要",
            error: null,
            created_by: "scheduler",
            started_at: "2026-01-02T00:00:00Z",
            finished_at: "2026-01-02T00:01:00Z",
            created_at: "2026-01-02T00:00:00Z",
          },
        ]);
      }
      return Response.json({});
    }),
  );

  render(<EvolutionPage token="token" messages={getMessages("zh")} />);

  const projectSelect = await screen.findByLabelText("项目");
  fireEvent.mouseDown(projectSelect);
  fireEvent.click(await screen.findByTitle("项目 Alpha"));

  expect(await screen.findByText("Alpha 专属演化摘要")).toBeTruthy();
  const maxInput = screen.getByLabelText(
    "单次最大拉取 Trace 数",
  ) as HTMLInputElement;
  expect(maxInput.value).toBe("42");

  resolveDefaultConfig(
    Response.json({
      project_id: "default",
      enabled: false,
      trace_source_plugin: null,
      trace_source_parameters: {},
      trace_source_secrets: {},
      configured_secrets: [],
      secret_configured: false,
      schedule_cron: null,
      timezone: "Asia/Shanghai",
      evolution_provider_id: null,
      evolution_model: null,
      max_traces_per_run: 99,
      last_trace_timestamp: null,
      last_triggered_at: null,
      next_run_at: null,
      global_langfuse_configured: false,
    }),
  );

  await waitFor(() => {
    expect(
      (screen.getByLabelText("单次最大拉取 Trace 数") as HTMLInputElement)
        .value,
    ).toBe("42");
  });
});
