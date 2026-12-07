/// <reference types="node" />
// @vitest-environment jsdom
import { expect, test, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ChatPage } from "../ChatPage";
import { getMessages } from "../i18n";
import { PROJECT_CHANGE_EVENT } from "../ProjectSelector";
import { notifyAssistantCatalogChanged } from "./useProviders";
import {
  composerSelectText,
  conversationFetcher,
  conversationRow,
  cssDeclarations,
  json,
  openHistory,
  provider,
  setupChatTestEnv,
  sse,
  table,
  toolStream,
  toolTurnEvents,
} from "./testUtils";

setupChatTestEnv();

function gatedSse(beforeGate: string, afterGate: string) {
  const encoder = new TextEncoder();
  let release: () => void = () => {};
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  return {
    release: () => release(),
    response: new Response(
      new ReadableStream<Uint8Array>({
        async start(controller) {
          controller.enqueue(encoder.encode(beforeGate));
          await gate;
          controller.enqueue(encoder.encode(afterGate));
          controller.close();
        },
      }),
      { headers: { "Content-Type": "text/event-stream" } },
    ),
  };
}

test("新对话的消息区不显示占位查询计划", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => json([])),
  );
  const { container } = render(
    <ChatPage token="token" role="user" messages={getMessages("zh")} />,
  );
  await screen.findByText(getMessages("zh").exampleQuestions);
  expect(container.querySelector(".chat-scroll .plan-placeholder")).toBeNull();
});

test("首次加载有历史会话时显示空状态且不请求会话详情", async () => {
  const messages = getMessages("zh");
  const rows = [conversationRow("conv-1", "订单分析")];
  const fetcher = conversationFetcher(
    rows,
    () => new Response(null, { status: 204 }),
  );
  vi.stubGlobal("fetch", fetcher);
  const { container } = render(
    <ChatPage token="token" role="user" messages={messages} />,
  );

  expect(await screen.findByRole("button", { name: "订单分析" })).toBeTruthy();
  expect(container.querySelector(".chat-header strong")?.textContent).toBe(
    messages.newConversation,
  );
  expect(container.querySelector(".session-item.active")).toBeNull();
  expect(screen.getByText(messages.chatGreeting)).toBeTruthy();
  expect(
    fetcher.mock.calls.some(
      ([input]) => String(input) === "/api/v1/conversations/conv-1",
    ),
  ).toBe(false);
});

test("点击侧栏历史会话才请求详情并打开", async () => {
  const messages = getMessages("zh");
  const rows = [conversationRow("conv-1", "订单分析")];
  const fetcher = conversationFetcher(
    rows,
    () => new Response(null, { status: 204 }),
  );
  vi.stubGlobal("fetch", fetcher);
  const { container } = render(
    <ChatPage token="token" role="user" messages={messages} />,
  );

  fireEvent.click(await screen.findByRole("button", { name: "订单分析" }));
  await waitFor(() =>
    expect(container.querySelector(".chat-header strong")?.textContent).toBe(
      "订单分析",
    ),
  );
  expect(container.querySelector(".session-item.active")).toBeTruthy();
  expect(fetcher).toHaveBeenCalledWith(
    "/api/v1/conversations/conv-1",
    expect.objectContaining({
      headers: { Authorization: "Bearer token" },
      signal: expect.any(AbortSignal),
    }),
  );
});

test("新会话创建时左侧列表立即出现，回答结束后不重复", async () => {
  const messages = getMessages("zh");
  const previous = conversationRow("conv-old", "旧会话");
  const created = {
    ...conversationRow("conv-new", "新问题"),
    turn_count: 1,
  };
  const stream = gatedSse(
    'event: conversation\ndata: {"conversation_id":"conv-new","turn_id":1}\n\n',
    'event: done\ndata: {"text":"新回答","sql":[],"citations":[]}\n\n',
  );
  let asked = false;
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations")
        return json(asked ? [created, previous] : [previous]);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === "/api/v1/conversations/ask" && init?.method === "POST") {
        asked = true;
        return stream.response;
      }
      if (url === "/api/v1/conversations/conv-new")
        return json({
          ...created,
          turns: [
            {
              id: 1,
              sequence: 1,
              question: "新问题",
              status: "completed",
              answer: "新回答",
              sql: [],
              citations: [],
              error: null,
              started_at: created.created_at,
              finished_at: created.updated_at,
              events: [],
            },
          ],
        });
      return new Response("", { status: 404 });
    },
  );
  vi.stubGlobal("fetch", fetcher);
  const { container } = render(
    <ChatPage token="token" role="user" messages={messages} />,
  );

  await waitFor(() =>
    expect(composerSelectText("模型")).toBe(provider.models[0]),
  );
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "新问题" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));

  try {
    await screen.findByRole("button", { name: "新问题" });
    expect(container.querySelector(".chat-header strong")?.textContent).toBe(
      "新问题",
    );
    expect(screen.queryByText("新回答")).toBeNull();
    expect(screen.getAllByRole("button", { name: "新问题" })).toHaveLength(1);
    expect(screen.getByRole("button", { name: "旧会话" })).toBeTruthy();
  } finally {
    stream.release();
  }
  expect(await screen.findByText("新回答")).toBeTruthy();
  expect(screen.getAllByRole("button", { name: "新问题" })).toHaveLength(1);
  expect(container.querySelector(".chat-header strong")?.textContent).toBe(
    "新问题",
  );
  expect(screen.getByRole("button", { name: "旧会话" })).toBeTruthy();
});

test("restores conversation history and renders its SQL and citations", async () => {
  const conversation = {
    id: "conv-1",
    title: "支付销售额怎么统计？",
    agent: "pi",
    provider_id: provider.id,
    model: provider.models[0],
    created_at: "2026-11-05T00:00:00Z",
    updated_at: "2026-11-05T00:00:00Z",
    turn_count: 1,
  };
  const detail = {
    ...conversation,
    turns: [
      {
        id: 1,
        sequence: 1,
        question: "支付销售额怎么统计？",
        status: "completed",
        answer: "使用 shop.payments 按 dt 聚合。",
        sql: [
          {
            sql: "SELECT dt, COUNT(*) AS n FROM shop.payments GROUP BY dt",
            dialect: "hive",
          },
        ],
        citations: [{ ref: "table:shop.payments", type: "table" }],
        error: null,
        started_at: "2026-11-05T00:00:00Z",
        finished_at: "2026-11-05T00:00:01Z",
        events: [
          {
            seq: 0,
            type: "tool_start",
            data: {
              id: "call-history",
              name: "mcp__dataagent__search_knowledge",
              summary: "query=支付销售额",
            },
          },
          {
            seq: 1,
            type: "tool_end",
            data: {
              id: "call-history",
              name: "mcp__dataagent__search_knowledge",
              is_error: false,
              summary: "found payment metric",
            },
          },
          {
            seq: 2,
            type: "clarification",
            data: {
              questions: [{ question: "按支付日还是下单日？", options: [] }],
            },
          },
        ],
      },
    ],
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([conversation]);
      if (url === "/api/v1/conversations/conv-1") return json(detail);
      return new Response("", { status: 404 });
    }),
  );
  const { container } = render(
    <ChatPage
      token="personal-token"
      role="user"
      messages={getMessages("en")}
    />,
  );

  fireEvent.click(
    await screen.findByRole("button", { name: "支付销售额怎么统计？" }),
  );
  expect(
    await screen.findByText("使用 shop.payments 按 dt 聚合。"),
  ).toBeTruthy();
  expect(
    screen.getByText("SELECT dt, COUNT(*) AS n FROM shop.payments GROUP BY dt"),
  ).toBeTruthy();
  expect(
    screen.getByRole("button", { name: "table:shop.payments" }),
  ).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /已使用 1 个工具/ }));
  expect(screen.getByText("mcp__dataagent__search_knowledge")).toBeTruthy();
  expect(screen.getByText("按支付日还是下单日？")).toBeTruthy();
  const citationList = container.querySelector(".citation-list");
  const clarificationCard = container.querySelector(".clarification-card");
  expect(clarificationCard).toBeTruthy();
  expect(citationList).toBeTruthy();
  expect(citationList!.compareDocumentPosition(clarificationCard!)).toBe(
    Node.DOCUMENT_POSITION_FOLLOWING,
  );
  expect(
    clarificationCard!.querySelector(".context-section-title")?.textContent,
  ).toBe("Clarification needed");
});

test("追问已有会话时保留上一轮回答，且流中不跳到新会话", async () => {
  const asks: string[] = [];
  const stream = gatedSse(
    [
      'event: conversation\ndata: {"conversation_id":"conv-1","turn_id":2}\n\n',
      'event: text_delta\ndata: {"text":"第二问处理中"}\n\n',
    ].join(""),
    'event: done\ndata: {"text":"第二轮回答","sql":[],"citations":[]}\n\n',
  );
  const historyTurn = (sequence: number, question: string, answer: string) => ({
    id: sequence,
    sequence,
    question,
    status: "completed",
    answer,
    sql: [],
    citations: [],
    error: null,
    started_at: "2026-11-05T00:00:00Z",
    finished_at: "2026-11-05T00:00:01Z",
    events: [],
  });
  const answer = (text: string) =>
    [
      'event: conversation\ndata: {"conversation_id":"conv-1","turn_id":1}',
      `event: done\ndata: {"text":"${text}","sql":[],"citations":[]}`,
    ].join("\n\n");
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") {
        return json([
          {
            id: "conv-1",
            title: "第一问",
            agent: "pi",
            provider_id: provider.id,
            model: provider.models[0],
            created_at: "2026-11-05T00:00:00Z",
            updated_at: "2026-11-05T00:00:00Z",
            turn_count: asks.length,
          },
        ]);
      }
      if (url === "/api/v1/conversations/conv-1") {
        return json({
          id: "conv-1",
          resumable: true,
          agent: "pi",
          provider_id: provider.id,
          model: provider.models[0],
          turns:
            asks.length === 1
              ? [historyTurn(1, "第一问", "第一轮回答")]
              : [
                  historyTurn(1, "第一问", "第一轮回答"),
                  historyTurn(2, "第二问", "第二轮回答"),
                ],
        });
      }
      if (url === "/api/v1/conversations/ask") {
        asks.push(String(init?.body));
        if (asks.length > 1) {
          return stream.response;
        }
        return new Response(
          answer(asks.length === 1 ? "第一轮回答" : "第二轮回答"),
          { status: 200, headers: { "Content-Type": "text/event-stream" } },
        );
      }
      return new Response("", { status: 404 });
    },
  );
  vi.stubGlobal("fetch", fetcher);
  const onNavigateChat = vi.fn();
  const { container } = render(
    <ChatPage
      token="token"
      role="user"
      messages={getMessages("zh")}
      onNavigateChat={onNavigateChat}
    />,
  );
  await waitFor(() =>
    expect(composerSelectText("模型")).toBe(provider.models[0]),
  );
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "第一问" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));
  expect(await screen.findByText("第一轮回答")).toBeTruthy();
  await waitFor(() =>
    expect(fetcher).toHaveBeenCalledWith(
      "/api/v1/conversations/conv-1",
      expect.anything(),
    ),
  );
  onNavigateChat.mockClear();
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "第二问" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));
  try {
    expect(await screen.findByText("第二问处理中")).toBeTruthy();
    expect(container.querySelector(".chat-header strong")?.textContent).toBe(
      "第一问",
    );
    expect(onNavigateChat).not.toHaveBeenCalled();
  } finally {
    stream.release();
  }
  expect(await screen.findByText("第二轮回答")).toBeTruthy();
  expect(screen.getByText("第一轮回答")).toBeTruthy();
  expect(onNavigateChat).not.toHaveBeenCalled();
});

test("新对话空白态显示项目类型引导、知识库入口，并随项目类型切换示例问题", async () => {
  localStorage.clear();
  const messages = getMessages("zh");
  const onNavigateKnowledge = vi.fn();
  const projects = [
    {
      id: "default",
      name: "业务数据",
      type: "warehouse",
      status: "active",
      created_at: "2026-11-05T00:00:00Z",
      my_role: "member",
    },
    {
      id: "docs-proj",
      name: "文档规范库",
      type: "document",
      status: "active",
      created_at: "2026-11-05T00:00:00Z",
      my_role: "member",
    },
  ];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/projects") return json(projects);
      if (url === "/api/v1/conversations") return json([]);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/assistant-defaults")
        return json({
          assistant_agent: "pi",
          assistant_provider_id: provider.id,
          assistant_model: provider.models[0],
        });
      return new Response("", { status: 404 });
    }),
  );

  const ChatPageWithNav = ChatPage as unknown as (props: {
    token: string;
    role: string;
    messages: typeof messages;
    onNavigateKnowledge?: () => void;
  }) => ReturnType<typeof ChatPage>;

  const { container } = render(
    <ChatPageWithNav
      token="token"
      role="user"
      messages={messages}
      onNavigateKnowledge={onNavigateKnowledge}
    />,
  );

  await waitFor(() =>
    expect(container.querySelector(".chat-project-guide")).toBeTruthy(),
  );
  expect(container.querySelector(".chat-header strong")?.textContent).toBe(
    messages.newConversation,
  );
  expect(container.querySelector(".chat-header-project")?.textContent).toBe(
    "业务数据",
  );
  expect(container.querySelector(".chat-project-guide")?.textContent).toContain(
    "数仓型项目",
  );
  expect(
    screen.getByRole("button", { name: messages.examples[0] }),
  ).toBeTruthy();

  fireEvent.click(screen.getByRole("link", { name: "浏览该项目知识库 →" }));
  expect(onNavigateKnowledge).toHaveBeenCalledTimes(1);

  fireEvent.change(screen.getByLabelText("项目"), {
    target: { value: "docs-proj" },
  });

  await waitFor(() =>
    expect(
      container.querySelector(".chat-project-guide")?.textContent,
    ).toContain("文档型项目"),
  );
  expect(container.querySelector(".chat-header-project")?.textContent).toBe(
    "文档规范库",
  );
  expect(
    screen.getByRole("button", { name: "核心业务口径是如何定义的？" }),
  ).toBeTruthy();
  expect(
    screen.queryByRole("button", { name: messages.examples[0] }),
  ).toBeNull();
});

test("轮次底部 👍 准确 仅对通过 SQL 校验的回答开放并写入评测题集", async () => {
  const feedbackCalls: { url: string; body: unknown }[] = [];
  const conv = {
    id: "conv-fb",
    project_id: "default",
    project_name: "业务数据",
    title: "订单统计核对",
    agent: "pi",
    provider_id: provider.id,
    model: provider.models[0],
    created_at: "2026-11-05T00:00:00Z",
    updated_at: "2026-11-05T00:00:00Z",
    turn_count: 2,
  };
  const detail = {
    ...conv,
    turns: [
      {
        id: 101,
        sequence: 1,
        question: "介绍订单系统",
        status: "done",
        answer: "订单系统记录客户交易。",
        sql: [],
        citations: [],
        error: null,
        started_at: "2026-11-05T00:00:00Z",
        finished_at: "2026-11-05T00:00:01Z",
        events: [],
        has_validated_sql: false,
        feedback_accurate: false,
      },
      {
        id: 102,
        sequence: 2,
        question: "昨日已支付订单数是多少",
        status: "done",
        answer: "共 42 单。",
        sql: [
          {
            sql: "SELECT COUNT(*) FROM shop.orders WHERE status = 'paid'",
            dialect: "hive",
          },
        ],
        citations: [{ ref: "table:shop.orders", type: "table" }],
        error: null,
        started_at: "2026-11-05T00:01:00Z",
        finished_at: "2026-11-05T00:01:01Z",
        events: [],
        has_validated_sql: true,
        feedback_accurate: false,
      },
    ],
  };

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/projects")
        return json([
          {
            id: "default",
            name: "业务数据",
            type: "warehouse",
            status: "active",
            created_at: "2026-11-05T00:00:00Z",
            my_role: "member",
          },
        ]);
      if (url === "/api/v1/conversations") return json([conv]);
      if (url === "/api/v1/conversations/conv-fb") return json(detail);
      if (
        url === "/api/v1/conversations/conv-fb/turns/102/feedback" &&
        init?.method === "POST"
      ) {
        const body = JSON.parse(String(init.body));
        feedbackCalls.push({ url, body });
        return Response.json(
          {
            rating: "accurate",
            proposal_id: "prop-fb-102",
            proposal_status: "pending",
            target: "document:knowledge/historical-tickets/paid-orders.md",
            destination_kind: "historical_ticket",
            synthesis_mode: "llm",
          },
          { status: 201 },
        );
      }
      if (
        url === "/api/v1/conversations/conv-fb/turns/102/feedback" &&
        init?.method === "DELETE"
      ) {
        feedbackCalls.push({ url, body: { method: "DELETE" } });
        return new Response(null, { status: 204 });
      }
      return new Response("", { status: 404 });
    }),
  );

  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);
  fireEvent.click(await screen.findByRole("button", { name: "订单统计核对" }));
  expect(await screen.findByText("共 42 单。")).toBeTruthy();

  const accurateBtns = screen.getAllByRole("button", { name: /沉淀工单/ });
  expect(accurateBtns).toHaveLength(2);
  expect((accurateBtns[0] as HTMLButtonElement).disabled).toBe(true);
  expect((accurateBtns[1] as HTMLButtonElement).disabled).toBe(false);

  fireEvent.click(accurateBtns[1]);
  await waitFor(() =>
    expect(feedbackCalls).toEqual([
      {
        url: "/api/v1/conversations/conv-fb/turns/102/feedback",
        body: { rating: "accurate" },
      },
    ]),
  );
  const doneBtn = (await screen.findByRole("button", {
    name: /已提报工单/,
  })) as HTMLButtonElement;
  expect(doneBtn.disabled).toBe(false);
  expect(doneBtn.title).toBe("点击撤销待审批的历史工单提案");

  fireEvent.click(doneBtn);
  await waitFor(() =>
    expect(feedbackCalls).toEqual([
      {
        url: "/api/v1/conversations/conv-fb/turns/102/feedback",
        body: { rating: "accurate" },
      },
      {
        url: "/api/v1/conversations/conv-fb/turns/102/feedback",
        body: { method: "DELETE" },
      },
    ]),
  );
  expect(await screen.findByText("已撤销待审批的历史工单提案")).toBeTruthy();
  const revertedBtns = screen.getAllByRole("button", { name: /沉淀工单/ });
  expect((revertedBtns[1] as HTMLButtonElement).textContent).toContain(
    "沉淀工单",
  );
  expect((revertedBtns[1] as HTMLButtonElement).textContent).not.toContain(
    "已提报工单",
  );
});

test("轮次底部 🛠️ 纠错抽屉支持生成草稿预览、门禁拦截与提交提案", async () => {
  const requests: { url: string; method?: string; body?: unknown }[] = [];
  let gatePassed = false;
  const conv = {
    id: "conv-draft",
    project_id: "default",
    project_name: "业务数据",
    title: "GMV 纠错会话",
    agent: "pi",
    provider_id: provider.id,
    model: provider.models[0],
    created_at: "2026-11-05T00:00:00Z",
    updated_at: "2026-11-05T00:00:00Z",
    turn_count: 1,
  };
  const detail = {
    ...conv,
    turns: [
      {
        id: 201,
        sequence: 1,
        question: "GMV 是否包含退款？",
        status: "done",
        answer: "统计 orders 表 amount 字段。",
        sql: [{ sql: "SELECT SUM(amount) FROM shop.orders", dialect: "hive" }],
        citations: [{ ref: "table:shop.orders", type: "table" }],
        error: null,
        started_at: "2026-11-05T00:00:00Z",
        finished_at: "2026-11-05T00:00:01Z",
        events: [],
        has_validated_sql: true,
        feedback_accurate: false,
      },
    ],
  };

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      requests.push({ url, method: init?.method, body });
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/projects")
        return json([
          {
            id: "default",
            name: "业务数据",
            type: "warehouse",
            status: "active",
            created_at: "2026-11-05T00:00:00Z",
            my_role: "admin",
          },
        ]);
      if (url === "/api/v1/conversations") return json([conv]);
      if (url === "/api/v1/conversations/conv-draft") return json(detail);
      if (url === "/api/v1/corrections/draft" && init?.method === "POST") {
        return json({
          target: "table:shop.orders",
          target_kind: "override",
          patch:
            "version: 1\ntables:\n  shop.orders:\n    instructions: 排除退款",
          structured_patch: {
            version: 1,
            tables: {
              "shop.orders": {
                database: "shop",
                name: "orders",
                instructions: "排除退款",
              },
            },
          },
          diff: "--- overrides/semantic_overrides.yaml\n+++ overrides/semantic_overrides.yaml\n+instructions: 排除退款",
          gate_report: gatePassed
            ? { passed: true, checks: [], errors: [] }
            : {
                passed: false,
                checks: [],
                errors: ["检测到非法 SQL 语句"],
              },
          resolved_path: "overrides/semantic_overrides.yaml",
          reason: "补充订单退款过滤规则",
          source_generated: true,
          used_llm: false,
        });
      }
      if (
        url === "/api/v1/corrections?project=default" &&
        init?.method === "POST"
      ) {
        return Response.json(
          { id: "prop-201", status: "pending" },
          { status: 201 },
        );
      }
      return new Response("", { status: 404 });
    }),
  );

  render(<ChatPage token="token" role="admin" messages={getMessages("zh")} />);
  fireEvent.click(await screen.findByRole("button", { name: "GMV 纠错会话" }));
  expect(await screen.findByText("统计 orders 表 amount 字段。")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "🛠️ 纠错" }));
  const drawer = await screen.findByRole("dialog");
  fireEvent.change(within(drawer).getByLabelText("纠错问题描述"), {
    target: { value: "统计 GMV 时需要排除退款订单" },
  });
  fireEvent.click(within(drawer).getByRole("button", { name: "生成草稿预览" }));

  expect(await within(drawer).findByText("L1 预检未通过")).toBeTruthy();
  expect(within(drawer).getByText("检测到非法 SQL 语句")).toBeTruthy();
  const submitDisabled = within(drawer).getByRole("button", {
    name: "提出纠错",
  }) as HTMLButtonElement;
  expect(submitDisabled.disabled).toBe(true);

  gatePassed = true;
  fireEvent.click(
    await within(drawer).findByRole("button", { name: "生成草稿预览" }),
  );
  expect(await within(drawer).findByText("L1 预检通过")).toBeTruthy();
  expect(
    within(drawer).getByText(/目标文件:\s*overrides\/semantic_overrides\.yaml/),
  ).toBeTruthy();

  const submitBtn = within(drawer).getByRole("button", {
    name: "提出纠错",
  }) as HTMLButtonElement;
  expect(submitBtn.disabled).toBe(false);
  fireEvent.click(submitBtn);

  await waitFor(() =>
    expect(
      requests.some(
        (req) =>
          req.url === "/api/v1/corrections?project=default" &&
          req.method === "POST",
      ),
    ).toBe(true),
  );
});

test("切换会话或新建对话时中止前一个未完成的加载请求", async () => {
  const messages = getMessages("zh");
  const rows = [
    conversationRow("conv-slow", "慢会话"),
    conversationRow("conv-fast", "快会话"),
  ];
  const signals: AbortSignal[] = [];
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/projects")
        return json([
          {
            id: "default",
            name: "业务数据",
            status: "active",
            my_role: "admin",
          },
        ]);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json(rows);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === "/api/v1/conversations/conv-slow") {
        if (init?.signal) signals.push(init.signal);
        return new Promise<Response>(() => {});
      }
      if (url === "/api/v1/conversations/conv-fast") {
        if (init?.signal) signals.push(init.signal);
        return json({ ...rows[1], turns: [] });
      }
      return new Response("", { status: 404 });
    },
  );
  vi.stubGlobal("fetch", fetcher);

  const { container } = render(
    <ChatPage token="token" role="admin" messages={messages} />,
  );

  const slowButton = await screen.findByRole("button", { name: "慢会话" });
  fireEvent.click(slowButton);
  expect(await screen.findByText(messages.loadingConversation)).toBeTruthy();
  expect(signals).toHaveLength(1);
  expect(signals[0].aborted).toBe(false);

  fireEvent.click(screen.getByRole("button", { name: "快会话" }));
  await waitFor(() =>
    expect(container.querySelector(".chat-header strong")?.textContent).toBe(
      "快会话",
    ),
  );
  expect(signals[0].aborted).toBe(true);
  expect(screen.queryByText(messages.loadingConversation)).toBeNull();

  // Re-open slow conversation then reset to new conversation via sidebar button.
  fireEvent.click(screen.getByRole("button", { name: "慢会话" }));
  expect(await screen.findByText(messages.loadingConversation)).toBeTruthy();
  expect(signals).toHaveLength(3);
  expect(signals[2].aborted).toBe(false);

  fireEvent.click(
    screen.getByRole("button", { name: messages.newConversation }),
  );
  expect(signals[2].aborted).toBe(true);
  expect(screen.queryByText(messages.loadingConversation)).toBeNull();
});

test("加载对话超过超时时间时自动中止并提示重试", async () => {
  const messages = getMessages("zh");
  const rows = [conversationRow("conv-timeout", "超时会话")];
  let requestSignal: AbortSignal | null | undefined;
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/projects")
        return json([
          {
            id: "default",
            name: "业务数据",
            status: "active",
            my_role: "admin",
          },
        ]);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json(rows);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === "/api/v1/conversations/conv-timeout") {
        requestSignal = init?.signal;
        return new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener(
            "abort",
            () => reject(new DOMException("Aborted", "AbortError")),
            { once: true },
          );
        });
      }
      return new Response("", { status: 404 });
    },
  );
  vi.stubGlobal("fetch", fetcher);

  render(<ChatPage token="token" role="admin" messages={messages} />);
  const convButton = await screen.findByRole("button", { name: "超时会话" });

  vi.useFakeTimers();
  try {
    fireEvent.click(convButton);
    expect(screen.getByText(messages.loadingConversation)).toBeTruthy();
    expect(requestSignal?.aborted).toBe(false);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });

    expect(requestSignal?.aborted).toBe(true);
    expect(screen.queryByText(messages.loadingConversation)).toBeNull();
    expect(screen.getByText(messages.conversationLoadTimeout)).toBeTruthy();
  } finally {
    vi.useRealTimers();
  }
});

test("历史对话模型下线时保留用户输入草稿与历史记录并提示重新选择", async () => {
  const messages = getMessages("zh");
  const catalog = {
    system_default_profile_id: "claude-daily",
    agents: [
      {
        id: "claude-daily",
        name: "Claude · 日常助手",
        runner_id: "claude",
        is_system_default: true,
        default_provider_id: "prov-1",
        default_model: "valid-model#claude",
        effort_levels: [],
        supports_skills: false,
        providers: [
          {
            id: "prov-1",
            name: "公司网关",
            type: "anthropic-messages",
            models: ["valid-model#claude"],
            model_capabilities: {},
          },
        ],
      },
    ],
    personal_defaults: {},
  };
  const conv = {
    id: "conv-retired-model",
    project_id: "default",
    project_name: "业务数据",
    title: "旧模型会话",
    agent: "claude",
    agent_profile_id: "claude-daily",
    provider_id: "prov-1",
    model: "retired-model#claude",
    created_at: "2026-11-05T00:00:00Z",
    updated_at: "2026-11-05T00:00:00Z",
    turn_count: 1,
    resumable: true,
    pinned: false,
    archived: false,
  };
  const detail = {
    ...conv,
    turns: [
      {
        id: 1,
        sequence: 1,
        question: "历史问题",
        status: "completed",
        answer: "历史回答内容",
        sql: [],
        citations: [],
        error: null,
        started_at: "2026-11-05T00:00:00Z",
        finished_at: "2026-11-05T00:00:01Z",
        events: [],
      },
    ],
  };

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/assistant-catalog") return json(catalog);
      if (url === "/api/v1/conversations") return json([conv]);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === "/api/v1/conversations/conv-retired-model")
        return json(detail);
      if (url === "/api/v1/projects") return json([]);
      return new Response("", { status: 404 });
    }),
  );

  render(<ChatPage token="token" role="user" messages={messages} />);

  // User types a draft before opening the historical conversation
  const textarea = (await screen.findByLabelText(
    "问题",
  )) as HTMLTextAreaElement;
  fireEvent.change(textarea, { target: { value: "保留我的草稿" } });

  fireEvent.click(await screen.findByRole("button", { name: "旧模型会话" }));
  expect(await screen.findByText("历史回答内容")).toBeTruthy();
  expect(
    await screen.findByText(/原对话使用的模型「retired-model#claude」已下线/),
  ).toBeTruthy();
  expect(textarea.value).toBe("保留我的草稿");
  expect(
    (screen.getByRole("button", { name: /提\s*问/ }) as HTMLButtonElement)
      .disabled,
  ).toBe(true);
});

test("历史对话绑定的 Agent 已停用时只读展示历史记录并引导新开对话", async () => {
  const messages = getMessages("zh");
  const catalog = {
    system_default_profile_id: "claude-daily",
    agents: [
      {
        id: "claude-daily",
        name: "Claude · 日常助手",
        runner_id: "claude",
        is_system_default: true,
        default_provider_id: "prov-1",
        default_model: "valid-model#claude",
        effort_levels: [],
        supports_skills: false,
        providers: [
          {
            id: "prov-1",
            name: "公司网关",
            type: "anthropic-messages",
            models: ["valid-model#claude"],
            model_capabilities: {},
          },
        ],
      },
    ],
    personal_defaults: {},
  };
  const conv = {
    id: "conv-disabled-agent",
    project_id: "default",
    project_name: "业务数据",
    title: "停用 Agent 会话",
    agent: "codex",
    agent_profile_id: "codex-disabled",
    provider_id: "prov-1",
    model: "gpt-6.2-sol#codex",
    created_at: "2026-11-05T00:00:00Z",
    updated_at: "2026-11-05T00:00:00Z",
    turn_count: 1,
    resumable: true,
    pinned: false,
    archived: false,
  };
  const detail = {
    ...conv,
    turns: [
      {
        id: 1,
        sequence: 1,
        question: "旧问",
        status: "completed",
        answer: "旧答仍然可读",
        sql: [],
        citations: [],
        error: null,
        started_at: "2026-11-05T00:00:00Z",
        finished_at: "2026-11-05T00:00:01Z",
        events: [],
      },
    ],
  };

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/assistant-catalog") return json(catalog);
      if (url === "/api/v1/conversations") return json([conv]);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === "/api/v1/conversations/conv-disabled-agent")
        return json(detail);
      if (url === "/api/v1/projects") return json([]);
      return new Response("", { status: 404 });
    }),
  );

  render(<ChatPage token="token" role="user" messages={messages} />);
  fireEvent.click(
    await screen.findByRole("button", { name: "停用 Agent 会话" }),
  );
  expect(await screen.findByText("旧答仍然可读")).toBeTruthy();
  expect(
    await screen.findByText(/原对话绑定的 Agent 已停用或暂无可用模型/),
  ).toBeTruthy();
  expect(
    (screen.getByRole("button", { name: /提\s*问/ }) as HTMLButtonElement)
      .disabled,
  ).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "新开对话" }));
  expect(screen.queryByText(/原对话绑定的 Agent 已停用/)).toBeNull();
});

test("openConversation 早于 assistant-catalog 返回时在目录就绪后对齐 agentProfileId 与模型列表", async () => {
  const messages = getMessages("zh");
  const catalog = {
    system_default_profile_id: "claude-daily",
    agents: [
      {
        id: "claude-daily",
        name: "Claude · 日常助手",
        runner_id: "claude",
        is_system_default: true,
        default_provider_id: "prov-1",
        default_model: "valid-model#claude",
        effort_levels: [],
        supports_skills: false,
        providers: [
          {
            id: "prov-1",
            name: "公司网关",
            type: "anthropic-messages",
            models: ["valid-model#claude"],
            model_capabilities: {},
          },
        ],
      },
    ],
    personal_defaults: {},
  };
  const conv = {
    id: "conv-race",
    project_id: "default",
    project_name: "业务数据",
    title: "竞态会话",
    agent: "claude",
    agent_profile_id: "claude-daily",
    provider_id: "prov-1",
    model: "valid-model#claude",
    created_at: "2026-11-05T00:00:00Z",
    updated_at: "2026-11-05T00:00:00Z",
    turn_count: 1,
    resumable: true,
    pinned: false,
    archived: false,
  };
  const detail = {
    ...conv,
    turns: [
      {
        id: 1,
        sequence: 1,
        question: "历史问",
        status: "completed",
        answer: "历史答",
        sql: [],
        citations: [],
        error: null,
        started_at: "2026-11-05T00:00:00Z",
        finished_at: "2026-11-05T00:00:01Z",
        events: [],
      },
    ],
  };

  let resolveCatalog!: (resp: Response) => void;
  const catalogPromise = new Promise<Response>((resolve) => {
    resolveCatalog = resolve;
  });
  let askBody: Record<string, unknown> | null = null;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/assistant-catalog") return catalogPromise;
      if (url === "/api/v1/conversations") return json([conv]);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === "/api/v1/conversations/conv-race") return json(detail);
      if (url === "/api/v1/projects") return json([]);
      if (url === "/api/v1/conversations/ask" && init?.method === "POST") {
        askBody = JSON.parse(String(init.body)) as Record<string, unknown>;
        return new Response(
          'event: done\ndata: {"text":"新答","sql":[],"citations":[]}\n\n',
          { status: 200, headers: { "Content-Type": "text/event-stream" } },
        );
      }
      return new Response("", { status: 404 });
    }),
  );

  render(
    <ChatPage
      token="token"
      role="user"
      messages={messages}
      initialConversationId="conv-race"
    />,
  );

  // Conversation detail loads before assistant-catalog resolves
  expect(await screen.findByText("历史答")).toBeTruthy();

  // Now resolve assistant-catalog
  await act(async () => {
    resolveCatalog(json(catalog));
  });

  const textarea = (await screen.findByLabelText(
    "问题",
  )) as HTMLTextAreaElement;
  fireEvent.change(textarea, { target: { value: "追问一次" } });
  const submitBtn = screen.getByRole("button", {
    name: /提\s*问/,
  }) as HTMLButtonElement;
  await waitFor(() => expect(submitBtn.disabled).toBe(false));
  fireEvent.click(submitBtn);

  await waitFor(() => expect(askBody).not.toBeNull());
  expect(askBody).toMatchObject({
    agent: "claude",
    agent_profile_id: "claude-daily",
    provider_id: "prov-1",
    model: "valid-model#claude",
  });
});

test("响应顶栏 PROJECT_CHANGE_EVENT 同步项目，已有对话时不覆盖绑定项目", async () => {
  const messages = getMessages("zh");
  const projects = [
    {
      id: "default",
      name: "业务数据",
      type: "warehouse",
      status: "active",
      my_role: "admin",
    },
    {
      id: "proj-2",
      name: "财务分析",
      type: "warehouse",
      status: "active",
      my_role: "admin",
    },
  ];
  const conv = {
    ...conversationRow("conv-bound", "已绑定对话"),
    project_id: "default",
    project_name: "业务数据",
  };
  const askProjects: unknown[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/projects") return json(projects);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([conv]);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === "/api/v1/conversations/conv-bound")
        return json({ ...conv, turns: [] });
      if (url.startsWith("/api/v1/skills/available")) return json([]);
      if (url === "/api/v1/conversations/ask" && init?.method === "POST") {
        const parsed = JSON.parse(String(init.body)) as Record<string, unknown>;
        askProjects.push(parsed.project);
        return new Response(
          'event: done\ndata: {"text":"ok","sql":[],"citations":[]}\n\n',
          { status: 200, headers: { "Content-Type": "text/event-stream" } },
        );
      }
      return new Response("", { status: 404 });
    }),
  );

  render(<ChatPage token="token" role="admin" messages={messages} />);
  await screen.findByText(/业务数据 · /);

  // New conversation syncs with top-bar PROJECT_CHANGE_EVENT
  await act(async () => {
    window.dispatchEvent(
      new CustomEvent(PROJECT_CHANGE_EVENT, { detail: "proj-2" }),
    );
  });
  expect(await screen.findByText(/财务分析 · /)).toBeTruthy();

  const textarea = screen.getByLabelText("问题") as HTMLTextAreaElement;
  fireEvent.change(textarea, { target: { value: "查财务" } });
  const submitBtn = screen.getByRole("button", {
    name: /提\s*问/,
  }) as HTMLButtonElement;
  await waitFor(() => expect(submitBtn.disabled).toBe(false));
  fireEvent.click(submitBtn);
  await waitFor(() => expect(askProjects).toEqual(["proj-2"]));

  // Open existing conversation bound to default -> PROJECT_CHANGE_EVENT must not override
  fireEvent.click(await screen.findByRole("button", { name: "已绑定对话" }));
  await waitFor(() =>
    expect(screen.getAllByText("业务数据").length).toBeGreaterThanOrEqual(1),
  );
  await act(async () => {
    window.dispatchEvent(
      new CustomEvent(PROJECT_CHANGE_EVENT, { detail: "proj-2" }),
    );
  });
  expect(screen.queryByText(/财务分析 · /)).toBeNull();
});

test("提问请求返回 422 时保留并恢复用户输入草稿", async () => {
  const messages = getMessages("zh");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/projects") return json([]);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([]);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === "/api/v1/conversations/ask" && init?.method === "POST") {
        return Response.json(
          { detail: "Selected model is not published" },
          { status: 422 },
        );
      }
      return new Response("", { status: 404 });
    }),
  );

  render(<ChatPage token="token" role="user" messages={messages} />);
  const textarea = (await screen.findByLabelText(
    "问题",
  )) as HTMLTextAreaElement;
  fireEvent.change(textarea, { target: { value: "请帮我统计月活" } });
  const submitBtn = screen.getByRole("button", {
    name: /提\s*问/,
  }) as HTMLButtonElement;
  await waitFor(() => expect(submitBtn.disabled).toBe(false));
  fireEvent.click(submitBtn);

  expect(
    (await screen.findAllByText("Selected model is not published")).length,
  ).toBeGreaterThanOrEqual(1);
  await waitFor(() => expect(textarea.value).toBe("请帮我统计月活"));
});

test("目录初始为空后通过设置变更事件与切回对话页自动刷新并选中默认 Agent", async () => {
  const messages = getMessages("zh");
  const populatedCatalog = {
    system_default_profile_id: "pi",
    agents: [
      {
        id: "pi",
        name: "pi",
        runner_id: "pi",
        is_system_default: true,
        default_provider_id: "prov-1",
        default_model: "m1#claude",
        effort_levels: [],
        supports_skills: true,
        providers: [
          {
            id: "prov-1",
            name: "公司网关",
            type: "anthropic-messages",
            models: ["m1#claude"],
            model_capabilities: {},
          },
        ],
      },
    ],
    personal_defaults: {},
  };
  let currentCatalog: {
    system_default_profile_id: string | null;
    agents: typeof populatedCatalog.agents;
    personal_defaults: Record<string, never>;
  } = {
    system_default_profile_id: null,
    agents: [],
    personal_defaults: {},
  };

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/assistant-catalog") return json(currentCatalog);
      if (url === "/api/v1/conversations") return json([]);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === "/api/v1/projects") return json([]);
      return new Response("", { status: 404 });
    }),
  );

  const { rerender } = render(
    <ChatPage token="token" role="admin" messages={messages} active={true} />,
  );

  expect(await screen.findByText(/暂无已发布的可用 Agent 或模型/)).toBeTruthy();

  currentCatalog = populatedCatalog;
  await act(async () => {
    notifyAssistantCatalogChanged();
  });

  await waitFor(() =>
    expect(screen.queryByText(/暂无已发布的可用 Agent 或模型/)).toBeNull(),
  );
  expect(screen.getByText(/pi · 公司网关 · m1#claude/)).toBeTruthy();

  // Also verify active false -> true triggers refresh
  rerender(
    <ChatPage token="token" role="admin" messages={messages} active={false} />,
  );
  rerender(
    <ChatPage token="token" role="admin" messages={messages} active={true} />,
  );
  await waitFor(() =>
    expect(screen.getByText(/pi · 公司网关 · m1#claude/)).toBeTruthy(),
  );
});

test("对话回答进行中时仍可点击其他历史会话或新对话并中止旧请求", async () => {
  const messages = getMessages("zh");
  const convA = {
    id: "conv-a",
    project_id: "default",
    project_name: "业务数据",
    title: "会话 A",
    agent: "pi",
    provider_id: "provider-1",
    model: "model-1",
    created_at: "2026-11-05T00:00:00Z",
    updated_at: "2026-11-05T00:00:00Z",
    turn_count: 1,
    resumable: true,
    pinned: false,
    archived: false,
  };
  const convB = {
    ...convA,
    id: "conv-b",
    title: "会话 B",
  };
  let askSignal: AbortSignal | undefined;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/projects") return json([]);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([convA, convB]);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === "/api/v1/conversations/conv-b") {
        return json({
          ...convB,
          turns: [
            {
              id: 1,
              sequence: 1,
              question: "B的问题",
              status: "completed",
              answer: "B的回答",
              sql: [],
              citations: [],
              error: null,
              started_at: "2026-11-05T00:00:00Z",
              finished_at: "2026-11-05T00:00:01Z",
              events: [],
            },
          ],
        });
      }
      if (url === "/api/v1/conversations/ask" && init?.method === "POST") {
        askSignal = init.signal ?? undefined;
        return new Promise<Response>((_resolve, reject) => {
          init.signal?.addEventListener("abort", () => {
            reject(new DOMException("Aborted", "AbortError"));
          });
        });
      }
      return new Response("", { status: 404 });
    }),
  );

  render(<ChatPage token="token" role="user" messages={messages} />);
  const textarea = (await screen.findByLabelText(
    "问题",
  )) as HTMLTextAreaElement;
  fireEvent.change(textarea, { target: { value: "慢查询" } });
  const submitBtn = screen.getByRole("button", {
    name: /提\s*问/,
  }) as HTMLButtonElement;
  await waitFor(() => expect(submitBtn.disabled).toBe(false));
  fireEvent.click(submitBtn);

  // While sending, sidebar conversation B and new conversation remain enabled
  const convBButton = (await screen.findByRole("button", {
    name: "会话 B",
  })) as HTMLButtonElement;
  const newConvButton = screen.getByRole("button", {
    name: "新对话",
  }) as HTMLButtonElement;
  expect(convBButton.disabled).toBe(false);
  expect(newConvButton.disabled).toBe(false);

  // Switching to 会话 B aborts the in-flight ask and loads B cleanly
  fireEvent.click(convBButton);
  await waitFor(() => expect(askSignal?.aborted).toBe(true));
  expect(await screen.findByText("B的回答")).toBeTruthy();

  // Clicking 新对话 also stays enabled and resets to empty state
  fireEvent.click(newConvButton);
  expect(screen.queryByText("B的回答")).toBeNull();
});

test("对话标题栏展示可复制的会话 ID 与分享按钮，并同步路由回调", async () => {
  const messages = getMessages("zh");
  const fullId = "conv-1234567890abcdef";
  let shared = false;
  const onNavigateChat = vi.fn();
  const makeRow = () => ({
    ...conversationRow(fullId, "ID 与分享测试"),
    shared,
  });

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/projects") return json([]);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([makeRow()]);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === `/api/v1/conversations/${fullId}`) {
        return json({ ...makeRow(), turns: [] });
      }
      if (url === `/api/v1/conversations/${fullId}/share`) {
        if (init?.method === "POST") {
          shared = true;
          return json({
            shared: true,
            share_id: "share-token-abcdef123456",
            share_path: "/share/share-token-abcdef123456",
            created_at: "2026-11-30T01:00:00Z",
          });
        }
        return json({
          shared,
          share_id: shared ? "share-token-abcdef123456" : null,
          share_path: shared ? "/share/share-token-abcdef123456" : null,
          created_at: shared ? "2026-11-30T01:00:00Z" : null,
        });
      }
      return new Response("", { status: 404 });
    }),
  );

  const { container } = render(
    <ChatPage
      token="token"
      role="user"
      messages={messages}
      onNavigateChat={onNavigateChat}
    />,
  );

  fireEvent.click(await screen.findByRole("button", { name: "ID 与分享测试" }));
  expect(onNavigateChat).toHaveBeenCalledWith(fullId);

  const idBadge = await screen.findByRole("button", {
    name: new RegExp(fullId),
  });
  expect(idBadge.getAttribute("title")).toBe(fullId);
  expect(idBadge.textContent).toContain("ID: conv-123");

  fireEvent.click(idBadge);
  await waitFor(() =>
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith(fullId),
  );
  expect(await screen.findByText(messages.conversationIdCopied)).toBeTruthy();

  const shareBtn = screen.getByRole("button", {
    name: messages.shareConversation,
  });
  expect(shareBtn.className).not.toContain("is-shared");
  fireEvent.click(shareBtn);

  expect(await screen.findByText(messages.shareDialogTitle)).toBeTruthy();
  fireEvent.click(
    await screen.findByRole("button", { name: messages.createShareLink }),
  );
  expect(
    await screen.findByDisplayValue(/\/share\/share-token-abcdef123456/),
  ).toBeTruthy();

  await waitFor(() =>
    expect(container.querySelector(".chat-header-share")?.className).toContain(
      "is-shared",
    ),
  );
  expect(
    container.querySelector(".chat-header-shared-badge")?.textContent,
  ).toBe(messages.sharedBadge);

  fireEvent.click(
    screen.getByRole("button", { name: messages.newConversation }),
  );
  expect(onNavigateChat).toHaveBeenLastCalledWith();
});

test("主聊天页 HTTP 降级复制成功与失败时提示一致", async () => {
  const messages = getMessages("zh");
  const fullId = "conv-http-copy-1234567890";
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/projects") return json([]);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations")
        return json([conversationRow(fullId, "HTTP 复制测试")]);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === `/api/v1/conversations/${fullId}`)
        return json({ ...conversationRow(fullId, "HTTP 复制测试"), turns: [] });
      return new Response("", { status: 404 });
    }),
  );

  const originalExecCommand = Object.getOwnPropertyDescriptor(
    document,
    "execCommand",
  );
  let execCommandResult = true;
  const execCommand = vi.fn(() => {
    const event = new Event("copy", { bubbles: true, cancelable: true });
    Object.defineProperty(event, "clipboardData", {
      value: {
        setData: () => undefined,
        getData: () => "",
      },
    });
    document.dispatchEvent(event);
    return execCommandResult;
  });
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    value: execCommand,
  });

  try {
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: undefined,
    });
    render(<ChatPage token="token" role="user" messages={messages} />);
    fireEvent.click(
      await screen.findByRole("button", { name: "HTTP 复制测试" }),
    );
    const idBadge = await screen.findByRole("button", {
      name: new RegExp(fullId),
    });

    fireEvent.click(idBadge);
    await waitFor(() => expect(execCommand).toHaveBeenCalledWith("copy"));
    expect(await screen.findByText(messages.conversationIdCopied)).toBeTruthy();
    expect(screen.queryByText(messages.copyError)).toBeNull();

    execCommandResult = false;
    fireEvent.click(idBadge);
    await waitFor(() => expect(execCommand).toHaveBeenCalledTimes(2));
    expect(await screen.findByText(messages.copyError)).toBeTruthy();
    expect(screen.queryByText(messages.conversationIdCopied)).toBeNull();
  } finally {
    if (originalExecCommand) {
      Object.defineProperty(document, "execCommand", originalExecCommand);
    } else {
      delete (document as unknown as Record<string, unknown>).execCommand;
    }
  }
});

test("重新打开处理中会话时从快照续传，并能停止该回合", async () => {
  const messages = getMessages("zh");
  const row = conversationRow("conv-1", "待完成的分析");
  const other = conversationRow("conv-2", "另一段会话");
  const path = "/api/v1/conversations/conv-1";
  const fallback = conversationFetcher(
    [row, other],
    () => new Response(null, { status: 204 }),
  );
  let cancelled = false;
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === path)
        return json({
          ...row,
          turns: [
            {
              id: 7,
              question: "统计渠道订单",
              status: cancelled ? "cancelled" : "running",
              error: cancelled ? "user_cancelled" : null,
              answer: "",
              events: [
                { seq: 3, type: "text_delta", data: { text: "部分结果" } },
              ],
            },
          ],
        });
      if (url === `${path}/turns/7/events?after_seq=3`) {
        return new Response(
          new ReadableStream({
            start(controller) {
              init?.signal?.addEventListener(
                "abort",
                () => controller.close(),
                { once: true },
              );
            },
          }),
        );
      }
      if (url === `${path}/turns/7/cancel` && init?.method === "POST") {
        cancelled = true;
        return json({ status: "cancelled" });
      }
      return fallback(input, init);
    },
  );
  vi.stubGlobal("fetch", fetcher);
  render(<ChatPage token="token" role="user" messages={messages} />);

  await openHistory(row.title);
  expect(await screen.findByText("部分结果")).toBeTruthy();
  await waitFor(() =>
    expect(fetcher).toHaveBeenCalledWith(
      `${path}/turns/7/events?after_seq=3`,
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    ),
  );
  await openHistory(other.title);
  await screen.findByTitle(other.id);
  await openHistory(row.title);
  await waitFor(() =>
    expect(
      fetcher.mock.calls.filter(([url]) => String(url) === path),
    ).toHaveLength(2),
  );
  expect(await screen.findByText("部分结果")).toBeTruthy();
  fireEvent.click(
    await screen.findByRole("button", { name: messages.stopTurn }),
  );
  expect(await screen.findByText(messages.turnCancelled)).toBeTruthy();
  expect(screen.queryByText("user_cancelled")).toBeNull();
  expect(
    fetcher.mock.calls.filter(
      ([url]) => String(url) === "/api/v1/conversations/ask",
    ),
  ).toHaveLength(0);
});
