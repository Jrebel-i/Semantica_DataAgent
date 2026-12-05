/// <reference types="node" />
// @vitest-environment jsdom
import { expect, test, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { ChatPage } from "../ChatPage";
import { getMessages } from "../i18n";
import { TurnBlock } from "./TurnBlock";
import {
  conversationFetcher,
  conversationRow,
  cssDeclarations,
  document,
  json,
  openHistory,
  provider,
  setupChatTestEnv,
  table,
  toolStream,
  toolTurnEvents,
} from "./testUtils";

setupChatTestEnv();

test("执行失败后重载会话仍能重试，成功后重载显示已执行", async () => {
  const conversation = {
    ...conversationRow("conv-retry", "销售额"),
    turn_count: 1,
  };
  const plan = {
    id: "query-retry",
    sql: "SELECT sales FROM shop.orders",
    data_source: "doris_ai",
    tables: ["shop.orders"],
    estimated_partitions: null,
    estimated_rows: null,
    row_limit: 100,
  };
  const result = {
    id: plan.id,
    columns: ["sales"],
    rows: [[42]],
    row_count: 1,
  };
  const detailPath = `/api/v1/conversations/${conversation.id}`;
  let executionStatus = "planned";
  let releaseFailedDetail = () => {};
  const failedDetail = new Promise<void>((resolve) => {
    releaseFailedDetail = resolve;
  });
  const fallback = conversationFetcher([conversation], () => new Response());
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === `${detailPath}/turns/1/queries/${plan.id}/execute`) {
        if (executionStatus === "planned") {
          executionStatus = "failed";
          return new Response(JSON.stringify({ detail: "查询执行失败" }), {
            status: 502,
          });
        }
        if (executionStatus === "failed") {
          executionStatus = "succeeded";
          return new Response(
            `event: query_result\ndata: ${JSON.stringify(result)}\n\n` +
              'event: done\ndata: {"text":"查询结论"}\n\n',
            { headers: { "Content-Type": "text/event-stream" } },
          );
        }
        return new Response("", { status: 409 });
      }
      if (url === detailPath) {
        if (executionStatus === "failed") await failedDetail;
        const succeeded = executionStatus === "succeeded";
        return json({
          ...conversation,
          turns: [
            {
              id: 1,
              sequence: 1,
              question: "查销售额",
              status: succeeded
                ? "completed"
                : executionStatus === "failed"
                  ? "failed"
                  : "awaiting_confirmation",
              answer: succeeded ? "查询结论" : "",
              sql: [],
              citations: [],
              error: null,
              started_at: conversation.created_at,
              finished_at: null,
              events: [
                {
                  seq: 0,
                  type: "query_plan",
                  data: { ...plan, execution_status: executionStatus },
                },
                ...(succeeded
                  ? [{ seq: 1, type: "query_result", data: result }]
                  : []),
              ],
            },
          ],
        });
      }
      return fallback(input, init);
    }),
  );
  const page = () => (
    <ChatPage token="token" role="user" messages={getMessages("zh")} />
  );
  const initial = render(page());
  await openHistory(conversation.title);
  fireEvent.click(
    await screen.findByRole("button", { name: /确\s*认\s*执\s*行/ }),
  );
  try {
    await screen.findAllByText("查询执行失败");
  } finally {
    releaseFailedDetail();
  }
  expect(
    await screen.findByRole<HTMLButtonElement>("button", {
      name: /重\s*新\s*执\s*行/,
    }),
  ).toHaveProperty("disabled", false);

  initial.unmount();
  const reloaded = render(page());
  await openHistory(conversation.title);
  const retry = await screen.findByRole<HTMLButtonElement>("button", {
    name: /重\s*新\s*执\s*行/,
  });
  expect(retry.disabled).toBe(false);
  fireEvent.click(retry);
  expect(await screen.findByText("42")).toBeTruthy();
  expect(await screen.findByText("查询结论")).toBeTruthy();

  reloaded.unmount();
  render(page());
  await openHistory(conversation.title);
  const executed = await screen.findByRole<HTMLButtonElement>("button", {
    name: /已\s*执\s*行/,
  });
  expect(executed.disabled).toBe(true);
  expect(screen.getByText("42")).toBeTruthy();
});

test.each([
  ["有 SQL", "SELECT sales FROM shop.orders"],
  ["缺少 SQL", undefined],
])("已被认领的计划（%s）显示执行中且不可点击", (_label, sql) => {
  const onExecute = vi.fn();
  render(
    <TurnBlock
      turn={{
        id: 1,
        sequence: 1,
        question: "查销售额",
        status: "running",
        answer: "",
        sql: [],
        citations: [],
        error: null,
        events: [
          {
            seq: 0,
            type: "query_plan",
            data: {
              id: "query-running",
              sql,
              execution_status: "running",
            },
          },
        ],
      }}
      messages={getMessages("zh")}
      copied=""
      onCopy={vi.fn()}
      onExecute={onExecute}
    />,
  );
  const running = screen.getByRole<HTMLButtonElement>("button", {
    name: "执行中…",
  });
  expect(running.disabled).toBe(true);
  fireEvent.click(running);
  expect(onExecute).not.toHaveBeenCalled();
});

test.each([
  [undefined, /确\s*认\s*执\s*行/],
  ["failed", /重\s*新\s*执\s*行/],
])("计划状态为 %s 时执行返回 410 并显示已过期", async (status, label) => {
  const plan = {
    id: "query-expired",
    sql: "SELECT sales FROM shop.orders",
    data_source: "doris_ai",
    tables: ["shop.orders"],
    estimated_partitions: null,
    estimated_rows: null,
    row_limit: 100,
  };
  const conversation = {
    id: "conv-expired",
    title: "过期",
    agent: "pi",
    provider_id: provider.id,
    model: provider.models[0],
    created_at: "2026-11-05T00:00:00Z",
    updated_at: "2026-11-05T00:00:00Z",
    turn_count: 1,
    resumable: true,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([conversation]);
      if (url === "/api/v1/conversations/conv-expired")
        return json({
          ...conversation,
          turns: [
            {
              id: 1,
              sequence: 1,
              question: "过期",
              status: status === "failed" ? "failed" : "awaiting_confirmation",
              answer: "",
              sql: [],
              citations: [],
              error: null,
              started_at: conversation.created_at,
              finished_at: null,
              events: [
                {
                  seq: 0,
                  type: "query_plan",
                  data: { ...plan, execution_status: status },
                },
              ],
            },
          ],
        });
      if (
        url ===
        "/api/v1/conversations/conv-expired/turns/1/queries/query-expired/execute"
      )
        return new Response(JSON.stringify({ detail: "查询确认已过期" }), {
          status: 410,
          headers: { "Content-Type": "application/json" },
        });
      return new Response("", { status: 404 });
    }),
  );
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);
  await openHistory("过期");
  expect(await screen.findByText("确认执行这条 SQL？")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: label }));
  expect((await screen.findAllByText("查询确认已过期")).length).toBeGreaterThan(
    0,
  );
  const expired = screen.getByRole("button", {
    name: "已过期，请重新提问",
  }) as HTMLButtonElement;
  expect(expired.disabled).toBe(true);
});

test.each([
  [1, "1 row", "Download the full result above (valid for 30 minutes)."],
  [
    21,
    "Showing the first 20 of 21 rows",
    "Download the full data from the links above (valid for 30 minutes).",
  ],
])(
  "英文界面显示 %i 行结果预览文案",
  async (rowCount, summary, hint) => {
    const conversation = {
      id: `conv-preview-en-${rowCount}`,
      title: "Preview",
      agent: "pi",
      provider_id: provider.id,
      model: provider.models[0],
      created_at: "2026-11-05T00:00:00Z",
      updated_at: "2026-11-05T00:00:00Z",
      turn_count: 1,
      resumable: true,
    };
    const plan = {
      id: `query-preview-en-${rowCount}`,
      sql: "SELECT value FROM shop.orders",
      data_source: "doris_ai",
      tables: ["shop.orders"],
      estimated_partitions: null,
      estimated_rows: rowCount,
      row_limit: 1000,
    };
    const result = {
      id: plan.id,
      columns: ["value"],
      rows: Array.from({ length: rowCount }, (_, index) => [index + 1]),
      row_count: rowCount,
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === "/api/v1/agents")
          return json([{ id: "pi", available: true }]);
        if (url === "/api/v1/providers") return json([provider]);
        if (url === "/api/v1/conversations") return json([conversation]);
        if (url === `/api/v1/conversations/${conversation.id}`)
          return json({
            ...conversation,
            turns: [
              {
                id: 1,
                sequence: 1,
                question: "Preview",
                status: "completed",
                answer: "Done",
                sql: [],
                citations: [],
                error: null,
                started_at: conversation.created_at,
                finished_at: conversation.updated_at,
                events: [
                  { seq: 0, type: "query_plan", data: plan },
                  { seq: 1, type: "query_result", data: result },
                ],
              },
            ],
          });
        return new Response("", { status: 404 });
      }),
    );
    render(<ChatPage token="token" role="user" messages={getMessages("en")} />);
    await openHistory("Preview");
    expect(await screen.findByText(summary)).toBeTruthy();
    expect(screen.getByText(hint)).toBeTruthy();
  },
  15_000,
);

test("英文界面 410 后显示过期文案", async () => {
  const plan = {
    id: "query-expired-en",
    sql: "SELECT sales FROM shop.orders",
    data_source: "doris_ai",
    tables: ["shop.orders"],
    estimated_partitions: null,
    estimated_rows: null,
    row_limit: 100,
  };
  const conversation = {
    id: "conv-expired-en",
    title: "Expired",
    agent: "pi",
    provider_id: provider.id,
    model: provider.models[0],
    created_at: "2026-11-05T00:00:00Z",
    updated_at: "2026-11-05T00:00:00Z",
    turn_count: 1,
    resumable: true,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([conversation]);
      if (url === "/api/v1/conversations/conv-expired-en")
        return json({
          ...conversation,
          turns: [
            {
              id: 1,
              sequence: 1,
              question: "Expired",
              status: "awaiting_confirmation",
              answer: "",
              sql: [],
              citations: [],
              error: null,
              started_at: conversation.created_at,
              finished_at: null,
              events: [{ seq: 0, type: "query_plan", data: plan }],
            },
          ],
        });
      if (
        url ===
        "/api/v1/conversations/conv-expired-en/turns/1/queries/query-expired-en/execute"
      )
        return new Response(JSON.stringify({ detail: "查询确认已过期" }), {
          status: 410,
          headers: { "Content-Type": "application/json" },
        });
      return new Response("", { status: 404 });
    }),
  );
  render(<ChatPage token="token" role="user" messages={getMessages("en")} />);
  await openHistory("Expired");
  expect(await screen.findByText("Confirm running this SQL?")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Confirm and run" }));
  const expired = (await screen.findByRole("button", {
    name: "Expired; please ask again.",
  })) as HTMLButtonElement;
  expect(expired.disabled).toBe(true);
});

test("执行失败后显示错误并可重试", async () => {
  const plan = {
    id: "query-retry",
    sql: "SELECT 1",
    data_source: "doris_ai",
    tables: [],
    estimated_partitions: null,
    estimated_rows: null,
    row_limit: 100,
  };
  const result = {
    id: plan.id,
    columns: ["value"],
    rows: [[1]],
    row_count: 1,
  };
  let attempts = 0;
  let executed = false;
  const conversation = {
    id: "conv-retry",
    title: "重试",
    agent: "pi",
    provider_id: provider.id,
    model: provider.models[0],
    created_at: "2026-11-05T00:00:00Z",
    updated_at: "2026-11-05T00:00:00Z",
    turn_count: 1,
    resumable: true,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([conversation]);
      if (url === "/api/v1/conversations/conv-retry")
        return json({
          ...conversation,
          turns: [
            {
              id: 1,
              sequence: 1,
              question: "重试",
              status: executed ? "completed" : "awaiting_confirmation",
              answer: executed ? "执行完成" : "",
              sql: [],
              citations: [],
              error: null,
              started_at: conversation.created_at,
              finished_at: executed ? conversation.updated_at : null,
              events: [
                { seq: 0, type: "query_plan", data: plan },
                ...(executed
                  ? [{ seq: 1, type: "query_result", data: result }]
                  : []),
              ],
            },
          ],
        });
      if (
        url ===
        "/api/v1/conversations/conv-retry/turns/1/queries/query-retry/execute"
      ) {
        attempts += 1;
        if (attempts === 1) {
          return new Response(JSON.stringify({ detail: "执行失败" }), {
            status: 500,
            headers: { "Content-Type": "application/json" },
          });
        }
        executed = true;
        return new Response(
          `event: query_result\ndata: ${JSON.stringify(result)}\n\nevent: done\ndata: {"text":"执行完成"}\n\n`,
          { headers: { "Content-Type": "text/event-stream" } },
        );
      }
      return new Response("", { status: 404 });
    }),
  );
  const { container } = render(
    <ChatPage token="token" role="user" messages={getMessages("zh")} />,
  );
  await openHistory("重试");
  expect(await screen.findByText("确认执行这条 SQL？")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /确\s*认\s*执\s*行/ }));
  expect((await screen.findAllByText("执行失败")).length).toBeGreaterThan(0);
  expect(
    screen.getByRole("button", { name: /确\s*认\s*执\s*行/ }),
  ).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /确\s*认\s*执\s*行/ }));
  expect(await screen.findByText("执行完成")).toBeTruthy();
  expect(container.querySelector(".query-result-preview")).toBeTruthy();
  expect(
    screen.queryByRole("button", { name: /确\s*认\s*执\s*行/ }),
  ).toBeNull();
  expect(attempts).toBe(2);
});

test("断连失败且 turn.sql 为空时仍保留展示 query_plan 的 SQL", async () => {
  const plan = {
    id: "query-disconnect",
    sql: "SELECT product_type, supplier_code\nFROM dm.dm_ancillary_orders\nWHERE dt = '2026-11-17'",
    data_source: "doris_ai",
    tables: ["dm.dm_ancillary_orders"],
    estimated_partitions: 1,
    estimated_rows: 61,
    row_limit: 1000,
  };
  const result = {
    id: plan.id,
    columns: ["product_type", "supplier_code"],
    rows: [["BAGGAGE", "KUL-AAB"]],
    row_count: 1,
  };
  const conversation = {
    id: "conv-disconnect",
    title: "辅营订单统计",
    agent: "pi",
    provider_id: provider.id,
    model: provider.models[0],
    created_at: "2026-11-23T00:00:00Z",
    updated_at: "2026-11-23T00:00:01Z",
    turn_count: 1,
    resumable: true,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([conversation]);
      if (url === "/api/v1/conversations/conv-disconnect")
        return json({
          ...conversation,
          turns: [
            {
              id: 1,
              sequence: 1,
              question: "统计辅营订单",
              status: "failed",
              answer: "",
              sql: [],
              citations: [],
              error: "Client disconnected",
              started_at: conversation.created_at,
              finished_at: conversation.updated_at,
              events: [
                {
                  seq: 0,
                  type: "tool_start",
                  data: { id: "t1", name: "mcp__semantica__propose_query" },
                },
                {
                  seq: 1,
                  type: "tool_end",
                  data: {
                    id: "t1",
                    name: "mcp__semantica__propose_query",
                    is_error: false,
                    summary: "ok",
                  },
                },
                { seq: 2, type: "query_plan", data: plan },
                { seq: 3, type: "query_result", data: result },
              ],
            },
          ],
        });
      return new Response("", { status: 404 });
    }),
  );

  const { container } = render(
    <ChatPage token="token" role="user" messages={getMessages("zh")} />,
  );
  await openHistory("辅营订单统计");
  expect(await screen.findByText("Client disconnected")).toBeTruthy();
  expect(container.querySelector(".query-result-preview")).toBeTruthy();
  expect(container.querySelectorAll(".sql-block")).toHaveLength(1);
  expect(container.querySelector(".sql-block")?.textContent).toContain(
    "SELECT product_type, supplier_code",
  );
  expect(container.querySelector(".sql-block")?.textContent).toContain(
    "FROM dm.dm_ancillary_orders",
  );
});

test.each([
  ["doris", false, true, "completed"],
  ["hive", true, true, "completed"],
  ["hive", true, false, "completed"],
  ["hive", false, true, "running"],
] as const)(
  "只显示实际执行的 %s SQL（只读 %s，结果可用 %s，状态 %s）",
  (dialect, readOnly, hasResult, status) => {
    const plannedSql = "SELECT SUM(total) FROM shop.orders";
    const executed = {
      sql: `SELECT * FROM (${plannedSql}) AS _dataagent_query LIMIT 100`,
      dialect,
      executed: true,
    };
    render(
      <TurnBlock
        turn={{
          id: 1,
          sequence: 1,
          question: "查销售额",
          status,
          answer:
            status === "running"
              ? "草稿 SQL"
              : dialect === "hive"
                ? "该表不在 Doris，已改查 Hive。"
                : "结论",
          sql: hasResult ? [] : [executed],
          citations: [],
          error: null,
          events: [
            {
              seq: 0,
              type: "query_plan",
              data: {
                id: "query",
                sql: plannedSql,
                execution_status: "succeeded",
              },
            },
            ...(hasResult
              ? [
                  {
                    seq: 1,
                    type: "query_result",
                    data: {
                      id: "query",
                      columns: ["sales"],
                      rows: [[42]],
                      row_count: 1,
                      executed_sql: executed,
                    },
                  },
                ]
              : []),
          ],
        }}
        messages={getMessages("zh")}
        copied=""
        onCopy={vi.fn()}
        readOnly={readOnly}
      />,
    );
    expect(screen.getByText(dialect)).toBeTruthy();
    expect(screen.getAllByRole("button", { name: /复制 SQL/ })).toHaveLength(1);
    expect(screen.queryByText(plannedSql, { selector: ".sr-only" })).toBeNull();
    expect(screen.queryByText("草稿 SQL")).toBeNull();
  },
);
