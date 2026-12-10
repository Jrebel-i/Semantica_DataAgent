// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { EvolutionPage } from "./EvolutionPage";
import { DiscoveryPage } from "./DiscoveryPage";
import { DEFAULT_DISCOVERY_CONFIG } from "./DiscoveryPanel";
import { getMessages } from "./i18n";

const originalFetch = globalThis.fetch;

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

const presetsPayload = {
  doris_audit_log: {
    preset: "doris_audit_log",
    source_table: "__internal_schema.audit_log",
    sql_column: "stmt",
    status_column: "state",
    time_column: "time",
    database_column: "db",
    caller_column: "user",
    dialect_column: null,
    success_statuses: ["EOF", "OK"],
  },
  dtb_tracking_table: {
    preset: "dtb_tracking_table",
    source_table: "mysql.data_tool_box_emr.query_history",
    sql_column: "query_sql",
    status_column: "status",
    time_column: "create_time",
    database_column: "database_name",
    caller_column: "user_name",
    dialect_column: "engine_type",
    success_statuses: ["SUCCESS", "SUCCEEDED", "FINISHED"],
  },
};

const baseConfig = {
  ...presetsPayload.doris_audit_log,
  lookback_days: 7,
  max_queries: 5000,
  min_frequency: 3,
  max_fk_candidates: 20,
  sample_limit: 1000,
  min_inclusion_ratio: 0.8,
  fetch_timeout_seconds: 90,
  probe_timeout_seconds: 30,
  probe_concurrency: 2,
  provider_id: null as string | null,
  model: null as string | null,
  schedule_cron: null,
  schedule_enabled: false,
  timezone: "Asia/Shanghai",
  presets: presetsPayload,
};

test("the default discovery configuration has scheduling disabled in Asia/Shanghai", () => {
  expect(DEFAULT_DISCOVERY_CONFIG).toMatchObject({
    schedule_enabled: false,
    timezone: "Asia/Shanghai",
  });
});

test("saving the lookback period leaves the project's enabled discovery schedule untouched", async () => {
  const path = "/api/v1/projects/default/discovery-config";
  const config = {
    ...baseConfig,
    extra_filters: [],
    exclude_sources: [],
    schedule_cron: "0 3 * * *",
    schedule_enabled: true,
    timezone: "America/New_York",
  };
  const save = vi.fn();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url === "/api/v1/projects") return Response.json(projects);
      if (url === "/api/v1/providers") return Response.json([]);
      if (url === "/api/v1/me/dtb-token") {
        return Response.json({ configured: true });
      }
      if (url === path && init?.method === "PUT") {
        const payload = JSON.parse(String(init.body));
        save(payload);
        return Response.json({ ...config, ...payload });
      }
      if (url === path) return Response.json(config);
      if (url === "/api/v1/projects/default/discovery/runs") {
        return Response.json([]);
      }
      throw new Error(`Unexpected request: ${url}`);
    }),
  );

  render(<DiscoveryPage token="token" messages={getMessages("zh")} />);
  const saveButton = (await screen.findByRole("button", {
    name: "保存发现配置",
  })) as HTMLButtonElement;
  await waitFor(() => expect(saveButton.disabled).toBe(false));
  fireEvent.change(screen.getByLabelText("回溯天数"), {
    target: { value: "14" },
  });
  fireEvent.click(saveButton);
  await screen.findByText("冷启动发现配置已保存");

  expect(save).toHaveBeenCalledTimes(1);
  const [payload] = save.mock.calls[0];
  expect(payload).toMatchObject({ lookback_days: 14 });
  expect(payload).not.toHaveProperty("schedule_cron");
  expect(payload).not.toHaveProperty("schedule_enabled");
  expect(payload).not.toHaveProperty("timezone");
});

test("restores the original global fetch after a stubbed test", () => {
  expect(globalThis.fetch).toBe(originalFetch);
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
  {
    id: "docs",
    name: "平台文档",
    type: "document",
    status: "active",
    created_at: "2026-01-01T00:00:00Z",
    my_role: "admin",
  },
  {
    id: "oldwh",
    name: "归档数仓",
    type: "warehouse",
    status: "archived",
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

test("switches presets, saves config, keeps enable_fk_probing & generate_eval_drafts off by default, and renders synthesis stats + proposal link", async () => {
  let savedConfig = { ...baseConfig };
  const runs = [
    {
      id: "drun-1",
      project_id: "default",
      status: "partial",
      mine_query_history: true,
      probe_relationships: true,
      enable_fk_probing: true,
      seed_eval_drafts: false,
      generate_eval_drafts: false,
      top_templates: 20,
      config_snapshot: {},
      queries_fetched: 120,
      templates_clustered: 14,
      templates_synthesized: 10,
      candidates_recalled: 5,
      candidates_probed: 3,
      fk_candidates_probed: 3,
      candidates_passed: 1,
      fk_candidates_verified: 1,
      candidates_skipped: 1,
      candidates_failed: 1,
      proposals_created: 1,
      duplicates_skipped: 2,
      l1_rejected: 1,
      eval_drafts_created: 0,
      llm_used: true,
      llm_error: "部分模板归纳降级" as string | null,
      summary:
        "已聚类 14 个高频 SQL 模板（归纳前 10 个），生成 1 条待审批纠错提案。",
      error: "探活超时：1 个候选跳过" as string | null,
      created_by: "admin",
      started_at: "2026-05-01T01:00:00Z",
      finished_at: "2026-05-01T01:02:00Z",
      created_at: "2026-05-01T01:00:00Z",
    },
  ];
  const runDetails: Record<string, unknown> = {
    "drun-1": {
      ...runs[0],
      candidates: [
        {
          id: "cand-1",
          run_id: "drun-1",
          project_id: "default",
          candidate_kind: "relationship",
          target: "relationship:shop.orders:shop.users:fk_orders_users",
          evidence: {
            query_history_frequency: 18,
            distinct_callers: 5,
            sample_distinct_count: 500,
            matched_count: 470,
            overlap_ratio: 0.94,
            join_matched: true,
            probing_status: "passed",
            probe_partitions: {
              "shop.orders": { dt: "2026-05-01" },
            },
          },
          decision: "proposed",
          reason: null,
          proposal_id: "prop-disc-99",
          eval_question_id: null,
          created_at: "2026-05-01T01:01:00Z",
        },
        {
          id: "cand-2",
          run_id: "drun-1",
          project_id: "default",
          candidate_kind: "relationship",
          target: "relationship:shop.orders:shop.ghost:fk_ghost",
          evidence: {
            probing_status: "skipped_missing_partition",
          },
          decision: "skipped",
          reason: "partition_missing_fail_closed",
          proposal_id: null,
          eval_question_id: null,
          created_at: "2026-05-01T01:01:20Z",
        },
        {
          id: "cand-3",
          run_id: "drun-1",
          project_id: "default",
          candidate_kind: "concept",
          target: "concept:order_gmv",
          evidence: {
            sql_clusters: [{ tables: ["shop.dwd_orders"] }],
          },
          decision: "proposed",
          reason: null,
          proposal_id: "prop-disc-concept",
          eval_question_id: null,
          created_at: "2026-05-01T01:01:40Z",
        },
      ],
    },
  };

  const requests: { url: string; method: string; body?: unknown }[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string, options?: RequestInit) => {
      const method = options?.method ?? "GET";
      const body = options?.body ? JSON.parse(String(options.body)) : undefined;
      requests.push({ url: input, method, body });

      if (input === "/api/v1/projects") return Response.json(projects);
      if (input === "/api/v1/providers") return Response.json(providers);
      if (input === "/api/v1/me/dtb-token") {
        return Response.json({ configured: true });
      }
      if (
        input === "/api/v1/projects/default/discovery-config" &&
        method === "GET"
      ) {
        return Response.json(savedConfig);
      }
      if (
        input === "/api/v1/projects/default/discovery-config" &&
        method === "PUT"
      ) {
        savedConfig = {
          ...savedConfig,
          ...(body as Partial<typeof savedConfig>),
        };
        return Response.json(savedConfig);
      }
      if (
        input === "/api/v1/projects/default/discovery/runs" &&
        method === "GET"
      ) {
        return Response.json(runs);
      }
      if (
        input === "/api/v1/projects/default/discovery/runs/drun-1" &&
        method === "GET"
      ) {
        return Response.json(runDetails["drun-1"]);
      }
      if (
        input === "/api/v1/projects/default/discovery/runs" &&
        method === "POST"
      ) {
        const created = {
          ...runs[0],
          id: "drun-2",
          status: "completed",
          enable_fk_probing: false,
          probe_relationships: false,
          error: null,
          llm_error: null,
          proposals_created: 0,
        };
        runs.unshift(created);
        runDetails["drun-2"] = { ...created, candidates: [] };
        return Response.json(created, { status: 202 });
      }
      if (
        input === "/api/v1/projects/default/discovery/runs/drun-2" &&
        method === "GET"
      ) {
        return Response.json(runDetails["drun-2"]);
      }
      return Response.json({});
    }),
  );

  const onNavigateCorrections = vi.fn();
  render(
    <DiscoveryPage
      token="token"
      messages={getMessages("zh")}
      onNavigateCorrections={onNavigateCorrections}
    />,
  );

  // Run detail + new Phase 11 metrics + candidate probing evidence + deep link
  expect(
    await screen.findByText(
      "relationship:shop.orders:shop.users:fk_orders_users",
    ),
  ).toBeTruthy();
  expect(screen.getByText(/已归纳模板: 10/)).toBeTruthy();
  expect(screen.getByText(/跳过重复: 2/)).toBeTruthy();
  expect(screen.getByText("部分模板归纳降级")).toBeTruthy();
  expect(screen.getByText(/94\.0%/)).toBeTruthy();
  expect(screen.getByText(/shop\.orders\(dt=2026-05-01\)/)).toBeTruthy();
  expect(screen.getByText(/partition_missing_fail_closed/)).toBeTruthy();
  expect(screen.getByText("探活超时：1 个候选跳过")).toBeTruthy();

  const conceptCandidate = within(
    screen.getByText("concept:order_gmv").closest("article")!,
  );
  expect(conceptCandidate.getByText("业务概念")).toBeTruthy();
  const conceptLink = conceptCandidate.getByRole("link", {
    name: "前往纠错审批",
  });
  expect(conceptLink.getAttribute("href")).toBe(
    "/corrections?proposal_id=prop-disc-concept",
  );
  fireEvent.click(conceptLink);
  expect(onNavigateCorrections).toHaveBeenCalledWith("prop-disc-concept");

  const proposalLink = within(
    screen
      .getByText("relationship:shop.orders:shop.users:fk_orders_users")
      .closest("article")!,
  ).getByRole("link", { name: "前往纠错审批" });
  expect(proposalLink.getAttribute("href")).toBe(
    "/corrections?proposal_id=prop-disc-99",
  );
  fireEvent.click(proposalLink);
  expect(onNavigateCorrections).toHaveBeenCalledWith("prop-disc-99");

  // Preset switch auto-populates DTB tracking table defaults
  fireEvent.change(screen.getByLabelText("查询历史预设模板"), {
    target: { value: "dtb_tracking_table" },
  });
  expect((screen.getByLabelText("源表名") as HTMLInputElement).value).toBe(
    "mysql.data_tool_box_emr.query_history",
  );
  expect((screen.getByLabelText("SQL 列") as HTMLInputElement).value).toBe(
    "query_sql",
  );
  expect(
    (screen.getByLabelText("方言列（可选）") as HTMLInputElement).value,
  ).toBe("engine_type");
  expect(
    (screen.getByLabelText("成功状态值列表（逗号分隔）") as HTMLInputElement)
      .value,
  ).toBe("SUCCESS, SUCCEEDED, FINISHED");

  const fetchTimeout = screen.getByLabelText(
    "取数超时（秒）",
  ) as HTMLInputElement;
  expect(fetchTimeout.value).toBe("90");
  expect(fetchTimeout.min).toBe("5");
  expect(fetchTimeout.max).toBe("300");
  fireEvent.change(fetchTimeout, { target: { value: "135" } });

  // Custom edit + provider/model + save
  fireEvent.change(screen.getByLabelText("回溯天数"), {
    target: { value: "14" },
  });
  fireEvent.change(screen.getByLabelText("发现模型供应方（可选）"), {
    target: { value: "prov-1" },
  });
  fireEvent.change(screen.getByLabelText("发现模型（可选）"), {
    target: { value: "gpt-4.1-mini" },
  });
  fireEvent.click(screen.getByRole("button", { name: "保存发现配置" }));

  await waitFor(() =>
    expect(
      requests.some(
        (r) =>
          r.url === "/api/v1/projects/default/discovery-config" &&
          r.method === "PUT" &&
          (r.body as Record<string, unknown>)?.preset ===
            "dtb_tracking_table" &&
          (r.body as Record<string, unknown>)?.lookback_days === 14 &&
          (r.body as Record<string, unknown>)?.fetch_timeout_seconds === 135 &&
          (r.body as Record<string, unknown>)?.probe_timeout_seconds === 30 &&
          (r.body as Record<string, unknown>)?.provider_id === "prov-1" &&
          (r.body as Record<string, unknown>)?.model === "gpt-4.1-mini",
      ),
    ).toBe(true),
  );
  expect(await screen.findByText("冷启动发现配置已保存")).toBeTruthy();

  // enable_fk_probing and generate_eval_drafts MUST be unchecked by default
  const mineBox = screen.getByLabelText(/查询历史挖掘/) as HTMLInputElement;
  const probeBox = screen.getByLabelText(
    /启用外键关系数据探活/,
  ) as HTMLInputElement;
  const seedBox = screen.getByLabelText(
    /同步生成历史工单案例提案/,
  ) as HTMLInputElement;
  expect(mineBox.checked).toBe(true);
  expect(probeBox.checked).toBe(false);
  expect(seedBox.checked).toBe(false);

  // Opt-in enable_fk_probing + customize top_templates & trigger provider/model
  fireEvent.click(probeBox);
  expect(probeBox.checked).toBe(true);
  fireEvent.change(screen.getByLabelText("聚类模板归纳上限 (top_templates)"), {
    target: { value: "15" },
  });
  fireEvent.change(screen.getByLabelText("本次模型供应方（可选）"), {
    target: { value: "prov-1" },
  });
  fireEvent.change(screen.getByLabelText("本次模型（可选）"), {
    target: { value: "gpt-4.1" },
  });
  fireEvent.change(screen.getByLabelText("本次覆盖：单次探活候选上限"), {
    target: { value: "8" },
  });
  const fetchOverride = screen.getByLabelText(
    "本次覆盖：取数超时（秒）",
  ) as HTMLInputElement;
  expect(fetchOverride.placeholder).toBe("135");
  fireEvent.change(fetchOverride, { target: { value: "180" } });
  fireEvent.change(screen.getByLabelText("本次覆盖：单条探活超时（秒）"), {
    target: { value: "11" },
  });
  fireEvent.click(screen.getByRole("button", { name: "触发知识发现运行" }));

  await waitFor(() =>
    expect(
      requests.some(
        (r) =>
          r.url === "/api/v1/projects/default/discovery/runs" &&
          r.method === "POST" &&
          (r.body as Record<string, unknown>)?.mine_query_history === true &&
          (r.body as Record<string, unknown>)?.enable_fk_probing === true &&
          (r.body as Record<string, unknown>)?.generate_eval_drafts === false &&
          (r.body as Record<string, unknown>)?.top_templates === 15 &&
          (r.body as Record<string, unknown>)?.provider_id === "prov-1" &&
          (r.body as Record<string, unknown>)?.model === "gpt-4.1" &&
          (r.body as Record<string, unknown>)?.max_fk_candidates === 8 &&
          (r.body as Record<string, unknown>)?.fetch_timeout_seconds === 180 &&
          (r.body as Record<string, unknown>)?.probe_timeout_seconds === 11,
      ),
    ).toBe(true),
  );
  expect(await screen.findByText("drun-2")).toBeTruthy();
}, 15_000);

test.each([
  [
    "sample only",
    { query_history_sample: { matches: 18, size: 120 } },
    ["抽样 18/120 条"],
  ],
  ["legacy count only", { query_history_frequency: 18 }, ["历史查询频次: 18"]],
  [
    "both keys",
    {
      query_history_sample: { matches: 18, size: 120 },
      query_history_frequency: 42,
    },
    ["抽样 18/120 条"],
  ],
  ["neither key", {}, []],
  [
    "matches above size",
    { query_history_sample: { matches: 121, size: 120 } },
    [],
  ],
  ["zero size", { query_history_sample: { matches: 0, size: 0 } }, []],
  [
    "negative matches",
    { query_history_sample: { matches: -1, size: 120 } },
    [],
  ],
  ["non-object sample", { query_history_sample: 18 }, []],
  ["string size", { query_history_sample: { matches: 18, size: "120" } }, []],
])(
  "renders query history frequency on a candidate with %s",
  async (_, evidence, expected) => {
    const run = {
      id: "drun-1",
      project_id: "default",
      status: "completed",
      created_at: "2026-05-01T01:00:00Z",
    };
    const target = "table:shop.orders";
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (url === "/api/v1/projects") return Response.json(projects);
        if (url === "/api/v1/providers") return Response.json([]);
        if (url === "/api/v1/me/dtb-token") {
          return Response.json({ configured: true });
        }
        if (url === "/api/v1/projects/default/discovery-config") {
          return Response.json(baseConfig);
        }
        if (url === "/api/v1/projects/default/discovery/runs") {
          return Response.json([run]);
        }
        if (url === "/api/v1/projects/default/discovery/runs/drun-1") {
          return Response.json({
            ...run,
            candidates: [
              {
                id: "cand-1",
                run_id: run.id,
                project_id: run.project_id,
                candidate_kind: "table",
                target,
                decision: "proposed",
                evidence,
                created_at: run.created_at,
              },
            ],
          });
        }
        return new Response(null, { status: 404 });
      }),
    );

    render(<DiscoveryPage token="token" messages={getMessages("zh")} />);

    await screen.findByText(target);
    expect(
      screen
        .queryAllByText(/^(抽样 |历史查询频次:)/)
        .map((element) => element.textContent),
    ).toEqual(expected);
  },
);

test("missing personal AI Gov Dev Key allows history runs and blocks only optional FK probing", async () => {
  const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
    if (input === "/api/v1/projects") return Response.json(projects);
    if (input === "/api/v1/providers") return Response.json([]);
    if (input === "/api/v1/me/dtb-token") {
      return Response.json({ configured: false });
    }
    if (input === "/api/v1/projects/default/discovery-config") {
      return Response.json(baseConfig);
    }
    if (input === "/api/v1/projects/default/discovery/runs") {
      if (init?.method === "POST") {
        return Response.json({ detail: "fixture response" }, { status: 503 });
      }
      return Response.json([]);
    }
    return Response.json({});
  });
  vi.stubGlobal("fetch", fetchMock);

  const onNavigatePersonalSettings = vi.fn();
  render(
    <DiscoveryPage
      token="token"
      messages={getMessages("zh")}
      onNavigatePersonalSettings={onNavigatePersonalSettings}
    />,
  );

  expect(await screen.findByText("尚未配置个人 AI Gov Dev Key")).toBeTruthy();
  const settingsLink = screen.getByRole("link", {
    name: "前往个人设置配置 AI Gov Dev Key",
  });
  expect(settingsLink.getAttribute("href")).toBe("/personal-settings");
  fireEvent.click(settingsLink);
  expect(onNavigatePersonalSettings).toHaveBeenCalledTimes(1);

  const triggerBtn = screen.getByRole("button", {
    name: "触发知识发现运行",
  }) as HTMLButtonElement;
  expect(triggerBtn.disabled).toBe(false);
  const fk = screen.getByRole("checkbox", { name: /启用外键关系数据探活/ });
  fireEvent.click(fk);
  expect(triggerBtn.disabled).toBe(true);
  expect(
    screen.getByText("启用外键探活需先配置个人 AI Gov Dev Key"),
  ).toBeTruthy();
  fireEvent.click(fk);
  expect(triggerBtn.disabled).toBe(false);
  fireEvent.click(triggerBtn);
  await waitFor(() => {
    const post = fetchMock.mock.calls.find(
      ([, init]) => init?.method === "POST",
    );
    expect(post?.[0]).toBe("/api/v1/projects/default/discovery/runs");
    expect(JSON.parse(String(post?.[1]?.body))).toMatchObject({
      mine_query_history: true,
      enable_fk_probing: false,
    });
  });
});

test("document projects show unsupported notice and archived warehouse projects are read-only", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string) => {
      if (input === "/api/v1/projects") return Response.json(projects);
      if (input === "/api/v1/providers") return Response.json([]);
      if (input === "/api/v1/me/dtb-token") {
        return Response.json({ configured: true });
      }
      if (input.endsWith("/discovery-config")) {
        return Response.json(baseConfig);
      }
      if (input.includes("/discovery/runs")) {
        return Response.json([]);
      }
      return Response.json({});
    }),
  );

  render(<DiscoveryPage token="token" messages={getMessages("zh")} />);

  // Switch to document project
  const projectSelect = await screen.findByLabelText("项目");
  fireEvent.mouseDown(projectSelect);
  fireEvent.click(await screen.findByTitle("平台文档"));

  expect(
    await screen.findByText(/当前为文档型项目，不支持查询历史挖掘与数据探活/),
  ).toBeTruthy();
  expect(screen.queryByRole("button", { name: "保存发现配置" })).toBeNull();

  // Switch to archived warehouse project
  fireEvent.mouseDown(screen.getByLabelText("项目"));
  fireEvent.click(await screen.findByTitle("归档数仓"));

  expect(
    await screen.findByText(/当前为归档项目，已暂停配置修改与知识发现运行触发/),
  ).toBeTruthy();
  expect((screen.getByLabelText("源表名") as HTMLInputElement).disabled).toBe(
    true,
  );
  expect(
    (screen.getByRole("button", { name: "保存发现配置" }) as HTMLButtonElement)
      .disabled,
  ).toBe(true);
  expect(
    (
      screen.getByRole("button", {
        name: "触发知识发现运行",
      }) as HTMLButtonElement
    ).disabled,
  ).toBe(true);
});

test("project switch discards stale delayed discovery config and run responses from previous project", async () => {
  let resolveDefaultConfig!: (res: Response) => void;
  const defaultConfigPromise = new Promise<Response>((resolve) => {
    resolveDefaultConfig = resolve;
  });

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string) => {
      if (input === "/api/v1/projects") return Response.json(projects);
      if (input === "/api/v1/providers") return Response.json([]);
      if (input === "/api/v1/me/dtb-token") {
        return Response.json({ configured: true });
      }
      if (input === "/api/v1/projects/default/discovery-config") {
        return defaultConfigPromise;
      }
      if (input === "/api/v1/projects/default/discovery/runs") {
        return Response.json([]);
      }
      if (input === "/api/v1/projects/alpha/discovery-config") {
        return Response.json({
          ...baseConfig,
          source_table: "alpha_db.alpha_audit_log",
          lookback_days: 21,
        });
      }
      if (input === "/api/v1/projects/alpha/discovery/runs") {
        return Response.json([]);
      }
      return Response.json({});
    }),
  );

  render(<DiscoveryPage token="token" messages={getMessages("zh")} />);

  // Switch to alpha before default config resolves
  const projectSelect = await screen.findByLabelText("项目");
  fireEvent.mouseDown(projectSelect);
  fireEvent.click(await screen.findByTitle("项目 Alpha"));

  await waitFor(() =>
    expect((screen.getByLabelText("源表名") as HTMLInputElement).value).toBe(
      "alpha_db.alpha_audit_log",
    ),
  );
  expect((screen.getByLabelText("回溯天数") as HTMLInputElement).value).toBe(
    "21",
  );

  // Resolve stale default response AFTER alpha is loaded and flush async microtasks
  await act(async () => {
    resolveDefaultConfig(
      Response.json({
        ...baseConfig,
        source_table: "stale_default.audit_log",
        lookback_days: 88,
      }),
    );
    await new Promise((resolve) => setTimeout(resolve, 20));
  });

  expect((screen.getByLabelText("源表名") as HTMLInputElement).value).toBe(
    "alpha_db.alpha_audit_log",
  );
  expect((screen.getByLabelText("回溯天数") as HTMLInputElement).value).toBe(
    "21",
  );
});

test("switching from Self-Evolution tab to Cold-Start Discovery tab loads discovery workspace", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string) => {
      if (input === "/api/v1/projects") return Response.json(projects);
      if (input === "/api/v1/providers") return Response.json([]);
      if (input === "/api/v1/trace-source-plugins") return Response.json([]);
      if (input === "/api/v1/projects/default/evolution/config") {
        return Response.json({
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
          max_traces_per_run: 200,
          last_trace_timestamp: null,
          last_triggered_at: null,
          next_run_at: null,
          global_langfuse_configured: false,
        });
      }
      if (input === "/api/v1/projects/default/evolution/runs") {
        return Response.json([]);
      }
      if (input === "/api/v1/me/dtb-token") {
        return Response.json({ configured: true });
      }
      if (input === "/api/v1/projects/default/discovery-config") {
        return Response.json(baseConfig);
      }
      if (input === "/api/v1/projects/default/discovery/runs") {
        return Response.json([]);
      }
      return Response.json({});
    }),
  );

  render(<EvolutionPage token="token" messages={getMessages("zh")} />);

  // EvolutionPage is standalone without nested 冷启动发现 tab
  expect(
    await screen.findByRole("button", { name: "保存演化配置" }),
  ).toBeTruthy();
  expect(screen.queryByRole("tab", { name: "冷启动发现" })).toBeNull();
  cleanup();

  // Standalone DiscoveryPage
  render(<DiscoveryPage token="token" messages={getMessages("zh")} />);
  expect(
    await screen.findByRole("button", { name: "保存发现配置" }),
  ).toBeTruthy();
  expect(screen.getByText("个人 AI Gov Dev Key 已就绪")).toBeTruthy();
  expect(screen.getByText("查询记录")).toBeTruthy();
});

test("DTB audit filters round trip and checking the saved source reports denial", async () => {
  const path = "/api/v1/projects/default/discovery-config";
  const checked = vi.fn();
  const saved = vi.fn();
  let config = {
    ...baseConfig,
    extra_filters: [],
    exclude_sources: [],
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url === "/api/v1/projects") return Response.json(projects);
      if (url === "/api/v1/me/dtb-token")
        return Response.json({ configured: true });
      if (url === path && init?.method === "PUT") {
        const payload = JSON.parse(String(init.body));
        saved(payload);
        config = { ...config, ...payload };
        return Response.json(config);
      }
      if (url === path) return Response.json(config);
      if (url === path + "/check" && init?.method === "POST") {
        checked();
        return Response.json({
          status: "permission_denied",
          detail: "当前身份无权限。管理员可改选 Doris 审计日志预设。",
        });
      }
      return Response.json([]);
    }),
  );

  render(<DiscoveryPage token="token" messages={getMessages("zh")} />);
  await screen.findByText("个人 AI Gov Dev Key 已就绪");
  const preset = screen.getByLabelText("查询历史预设模板");
  expect(screen.queryByRole("option", { name: "DTB 查询审计表" })).toBeTruthy();
  fireEvent.change(preset, { target: { value: "dtb_execute_query_audit" } });
  const filters = screen.getByLabelText("额外过滤") as HTMLTextAreaElement;
  expect(JSON.parse(filters.value)).toEqual([
    ["query_entry", "=", "dtb-data-query"],
  ]);
  fireEvent.change(screen.getByLabelText("排除来源"), {
    target: { value: '["codex","custom"]' },
  });
  fireEvent.click(screen.getByRole("button", { name: "保存发现配置" }));
  await screen.findByText("冷启动发现配置已保存");
  expect(saved).toHaveBeenCalledWith(
    expect.objectContaining({
      preset: "dtb_execute_query_audit",
      extra_filters: [["query_entry", "=", "dtb-data-query"]],
      exclude_sources: ["codex", "custom"],
    }),
  );
  fireEvent.click(
    screen.getByRole("button", { name: "检查已保存配置的可读性" }),
  );
  await screen.findByText("当前身份无权限。管理员可改选 Doris 审计日志预设。");
  expect(checked).toHaveBeenCalledTimes(1);
  expect((preset as HTMLSelectElement).value).toBe("dtb_execute_query_audit");
});

test("a corrupt discovery configuration can be explicitly overwritten from a preset", async () => {
  const path = "/api/v1/projects/default/discovery-config";
  const save = vi.fn();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url === "/api/v1/projects") return Response.json(projects);
      if (url === "/api/v1/me/dtb-token")
        return Response.json({ configured: true });
      if (url === path && init?.method === "PUT") {
        const payload = JSON.parse(String(init.body));
        save(payload);
        return Response.json({ ...baseConfig, ...payload });
      }
      if (url === path) {
        return Response.json(
          { detail: "extra_filters 配置无效，请重新保存发现配置" },
          { status: 422 },
        );
      }
      return Response.json([]);
    }),
  );

  render(<DiscoveryPage token="token" messages={getMessages("zh")} />);
  await screen.findByText("extra_filters 配置无效，请重新保存发现配置");
  const preset = screen.getByLabelText("查询历史预设模板") as HTMLSelectElement;
  const button = screen.getByRole("button", {
    name: "保存发现配置",
  }) as HTMLButtonElement;
  expect(button.disabled).toBe(true);
  expect(preset.value).toBe("");
  expect(screen.queryByRole("option", { name: "DTB 查询审计表" })).toBeTruthy();
  fireEvent.change(preset, { target: { value: "dtb_execute_query_audit" } });
  expect(button.disabled).toBe(false);
  fireEvent.click(button);
  await screen.findByText("冷启动发现配置已保存");
  expect(save).toHaveBeenCalledWith(
    expect.objectContaining({
      preset: "dtb_execute_query_audit",
      source_table: "hive.ods.ods_bd_dtb_execute_query",
      extra_filters: [["query_entry", "=", "dtb-data-query"]],
      exclude_sources: [
        "ai-gov",
        "codex",
        "codex-skill",
        "probe",
        "fx-alert-checker",
      ],
    }),
  );
});
