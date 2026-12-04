/// <reference types="node" />
// @vitest-environment jsdom
import { expect, test, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ChatPage } from "../ChatPage";
import { getMessages } from "../i18n";
import { ClarificationList } from "./ClarificationList";
import { TurnBlock } from "./TurnBlock";
import { clarificationAnswersOf } from "./turnEvents";
import type { EventView } from "./types";
import {
  composerSelectText,
  conversationFetcher,
  conversationRow,
  cssDeclarations,
  document,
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

test("a clarification option continues the same conversation with its evidence", async () => {
  const firstSse = [
    'event: conversation\ndata: {"conversation_id":"conv-clarify","turn_id":1}',
    'event: clarification\ndata: {"questions":[{"id":"q1","question":"销售额按支付口径还是下单口径？","options":[{"id":"o1","label":"支付销售额（支付成功时间）","ref":"document:metrics/definitions/sales.md#chunk-1"},{"id":"o2","label":"下单销售额（订单创建时间）","ref":"document:metrics/sales_order.md#chunk-1"}]}]}',
    'event: done\ndata: {"text":"请选择口径。","sql":[],"citations":[]}',
  ].join("\n\n");
  const secondSse = [
    'event: conversation\ndata: {"conversation_id":"conv-clarify","turn_id":2}',
    'event: done\ndata: {"text":"按支付口径。","sql":[{"sql":"SELECT SUM(amount) FROM shop.payments","dialect":"hive"}],"citations":[{"ref":"document:metrics/definitions/sales.md#chunk-1","type":"document"}]}',
  ].join("\n\n");
  const askBodies: string[] = [];
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([]);
      if (url === "/api/v1/conversations/ask") {
        askBodies.push(String(init?.body));
        return new Response(askBodies.length === 1 ? firstSse : secondSse, {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      return new Response("", { status: 404 });
    },
  );
  vi.stubGlobal("fetch", fetcher);
  render(
    <ChatPage
      token="personal-token"
      role="user"
      messages={getMessages("zh")}
    />,
  );

  await waitFor(() =>
    expect(composerSelectText("模型")).toBe(provider.models[0]),
  );
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "上个月销售额是多少？" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));
  fireEvent.click(
    await screen.findByRole("radio", { name: /支付销售额（支付成功时间）/ }),
  );

  expect(
    await screen.findByText("SELECT SUM(amount) FROM shop.payments"),
  ).toBeTruthy();
  await waitFor(() => expect(askBodies).toHaveLength(2));
  const followUp = JSON.parse(askBodies[1]) as {
    question: string;
    conversation_id: string;
  };
  expect(followUp.conversation_id).toBe("conv-clarify");
  expect(followUp.question).toContain("支付销售额（支付成功时间）");
  expect(followUp.question).toContain(
    "document:metrics/definitions/sales.md#chunk-1",
  );
  expect(followUp.question).toContain("不要把它作为全局规则");
});

test("含中文编码 ref 的澄清选项和实时气泡显示可读路径并提交原 ref", async () => {
  const encodedRef =
    "document:%E6%8C%87%E6%A0%87/%E8%AE%A2%E5%8D%95/variant_001.md#chunk-1";
  const tableRef = "table:shop.orders";
  const firstSse = [
    'event: conversation\ndata: {"conversation_id":"conv-encoded","turn_id":1}',
    `event: clarification\ndata: ${JSON.stringify({
      questions: [
        {
          id: "q1",
          question: "销售额按哪个口径统计？",
          options: [
            { id: "o1", label: "支付销售额（支付成功时间）", ref: encodedRef },
            { id: "o2", label: "订单明细", ref: tableRef },
          ],
        },
      ],
    })}`,
    'event: done\ndata: {"text":"请选择口径。","sql":[],"citations":[]}',
  ].join("\n\n");
  const secondSse = [
    'event: conversation\ndata: {"conversation_id":"conv-encoded","turn_id":2}',
    'event: done\ndata: {"text":"按支付口径。","sql":[],"citations":[]}',
  ].join("\n\n");
  const askBodies: string[] = [];
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([]);
      if (url === "/api/v1/conversations/ask") {
        askBodies.push(String(init?.body));
        return new Response(askBodies.length === 1 ? firstSse : secondSse, {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      return new Response("", { status: 404 });
    },
  );
  vi.stubGlobal("fetch", fetcher);
  render(
    <ChatPage
      token="personal-token"
      role="user"
      messages={getMessages("zh")}
    />,
  );

  await waitFor(() =>
    expect(composerSelectText("模型")).toBe(provider.models[0]),
  );
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "上个月销售额是多少？" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));
  const option = await screen.findByRole("radio", {
    name: /支付销售额（支付成功时间）/,
  });
  expect(screen.getByText("指标 · 订单 · 口径 1")).toBeTruthy();
  expect(screen.getByText("shop.orders")).toBeTruthy();
  expect(screen.getByTitle("指标/订单/variant_001.md")).toBeTruthy();
  fireEvent.click(option);

  await waitFor(() => expect(askBodies).toHaveLength(2));
  const followUp = JSON.parse(askBodies[1]) as { question: string };
  expect(followUp.question.split("\n")).toContain(`证据：${encodedRef}`);
  expect(
    await screen.findByText(
      /证据：document:指标\/订单\/variant_001\.md#chunk-1/,
    ),
  ).toBeTruthy();
});

test("长澄清选项换行、来源另起一行，超过三行可展开且提交原 id", async () => {
  const longLabel =
    "销售额（GMV 口径）：SUM(gmv_cny)，来源 dm.dm_air_order_item_metrics_d，按 finished_time 过滤，覆盖订单项 GMV（含辅营等）";
  const longRef = "document:dm/dm_air_order_item_metrics_d.md#chunk-1";
  const questions = [
    {
      id: "q-long",
      question: "销售额按哪个 GMV 口径统计？",
      options: [
        { id: "o-long", label: longLabel, ref: longRef },
        {
          id: "o-short",
          label: "订单数",
          ref: "document:dm/dm_air_order_item_metrics_d.md#chunk-2",
        },
      ],
    },
  ];
  const firstSse = [
    'event: conversation\ndata: {"conversation_id":"conv-long","turn_id":1}',
    `event: clarification\ndata: ${JSON.stringify({ questions })}`,
    'event: done\ndata: {"text":"请选择口径。","sql":[],"citations":[]}',
  ].join("\n\n");
  const secondSse = [
    'event: conversation\ndata: {"conversation_id":"conv-long","turn_id":2}',
    'event: done\ndata: {"text":"按 GMV 口径。","sql":[],"citations":[]}',
  ].join("\n\n");
  const askBodies: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([]);
      if (url === "/api/v1/conversations/ask") {
        askBodies.push(String(init?.body));
        return new Response(askBodies.length === 1 ? firstSse : secondSse, {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      return new Response("", { status: 404 });
    }),
  );
  vi.spyOn(Element.prototype, "scrollHeight", "get").mockImplementation(
    function (this: Element) {
      return (this.textContent?.length ?? 0) > 80 ? 160 : 0;
    },
  );
  vi.spyOn(Element.prototype, "clientHeight", "get").mockImplementation(
    function (this: Element) {
      return (this.textContent?.length ?? 0) > 80 ? 40 : 0;
    },
  );
  const { container } = render(
    <ChatPage
      token="personal-token"
      role="user"
      messages={getMessages("zh")}
    />,
  );

  await waitFor(() =>
    expect(composerSelectText("模型")).toBe(provider.models[0]),
  );
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "上个月销售额是多少？" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));
  const option = await screen.findByRole("radio", { name: /GMV 口径/ });

  const card = container.querySelector(".clarification-card") as HTMLElement;
  const stack = card.querySelector(".clarification-options") as HTMLElement;
  expect(stack).toBeTruthy();
  expect(stack.querySelectorAll(".clarification-option")).toHaveLength(2);
  const label = option.querySelector(
    ".clarification-option-label",
  ) as HTMLElement;
  expect(label.textContent).toBe(longLabel);
  const content = option.querySelector(
    ".clarification-option-content",
  ) as HTMLElement;
  const source = option.querySelector(".clarification-source") as HTMLElement;
  expect(Array.from(content.children)).toEqual([label, source]);
  expect(source.textContent).toBe("dm · dm_air_order_item_metrics_d");
  expect(source.title).toBe("dm/dm_air_order_item_metrics_d.md");

  expect(cssDeclarations(".clarification-options")).toContain(
    "flex-direction: column",
  );
  const optionCss = cssDeclarations(
    ".clarification-card .clarification-option",
  );
  expect(optionCss).toContain("white-space: normal");
  expect(optionCss).toContain("overflow-wrap: anywhere");
  expect(optionCss).toContain("max-width: 100%");
  expect(optionCss).toContain("text-align: left");
  const contentCss = cssDeclarations(
    ".clarification-card .clarification-option-content",
  );
  expect(contentCss).toContain("flex-direction: column");
  expect(contentCss).toContain("align-items: flex-start");
  const sourceCss = cssDeclarations(".clarification-source");
  expect(sourceCss).toContain("white-space: normal");
  expect(sourceCss).not.toContain("white-space: nowrap");
  expect(cssDeclarations(".clarification-card p")).toContain(
    "overflow-wrap: anywhere",
  );

  expect(
    option.querySelector(".clarification-option-label.is-expanded"),
  ).toBeNull();
  expect(screen.getAllByRole("button", { name: "展开" })).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "展开" }));
  expect(label.classList.contains("is-expanded")).toBe(true);
  expect(screen.getByRole("button", { name: "收起" })).toBeTruthy();

  fireEvent.click(option);
  await waitFor(() => expect(askBodies).toHaveLength(2));
  const followUp = JSON.parse(askBodies[1]) as { question: string };
  expect(followUp.question).toContain("选项 id：o-long");
  expect(followUp.question).toContain(longLabel);
  expect(followUp.question).toContain(longRef);
});

test("直播澄清完成后重载历史仍显示选项并提交原 id", async () => {
  const questions = [
    {
      id: "q-live",
      question: "销售额按支付口径还是下单口径？",
      options: [
        {
          id: "o-live-payment",
          label: "支付销售额（支付成功时间）",
          ref: "document:metrics/definitions/sales.md#chunk-1",
        },
        {
          id: "o-live-order",
          label: "下单销售额（订单创建时间）",
          ref: "document:metrics/sales_order.md#chunk-1",
        },
      ],
    },
  ];
  const row = conversationRow("conv-reloaded", "重载后的澄清");
  const firstSse = [
    'event: conversation\ndata: {"conversation_id":"conv-reloaded","turn_id":1}',
    `event: clarification\ndata: ${JSON.stringify({ questions })}`,
    'event: done\ndata: {"text":"请选择口径。","sql":[],"citations":[]}',
  ].join("\n\n");
  const secondSse = [
    'event: conversation\ndata: {"conversation_id":"conv-reloaded","turn_id":2}',
    'event: done\ndata: {"text":"按支付口径。","sql":[],"citations":[]}',
  ].join("\n\n");
  const askBodies: string[] = [];
  let detailFetches = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([row]);
      if (url === "/api/v1/conversations/ask") {
        askBodies.push(String(init?.body));
        return new Response(askBodies.length === 1 ? firstSse : secondSse, {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      if (url === "/api/v1/conversations/conv-reloaded") {
        detailFetches += 1;
        return json({
          ...row,
          turns: [
            {
              id: 1,
              sequence: 1,
              question: "上个月销售额是多少？",
              status: "completed",
              answer: "请选择口径。",
              sql: [],
              citations: [],
              error: null,
              started_at: row.created_at,
              finished_at: row.updated_at,
              events: [{ seq: 0, type: "clarification", data: { questions } }],
            },
          ],
        });
      }
      return new Response("", { status: 404 });
    }),
  );
  render(
    <ChatPage
      token="personal-token"
      role="user"
      messages={getMessages("zh")}
    />,
  );

  await waitFor(() =>
    expect(composerSelectText("模型")).toBe(provider.models[0]),
  );
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "上个月销售额是多少？" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));
  await waitFor(() => expect(detailFetches).toBeGreaterThan(0));
  const option = await screen.findByRole("radio", {
    name: /支付销售额（支付成功时间）/,
  });
  expect(
    screen.getAllByRole("radio", { name: /销售额（.*时间）/ }),
  ).toHaveLength(2);
  fireEvent.click(option);

  await waitFor(() => expect(askBodies).toHaveLength(2));
  const followUp = JSON.parse(askBodies[1]) as {
    question: string;
    conversation_id: string;
  };
  expect(followUp.conversation_id).toBe("conv-reloaded");
  expect(followUp.question).toContain("选项 id：o-live-payment");
  expect(followUp.question).not.toContain("选项 id：o-live-order");
  expect(followUp.question).toContain("支付销售额（支付成功时间）");
  expect(followUp.question).toContain(
    "document:metrics/definitions/sales.md#chunk-1",
  );
});

test.each([
  ["zh", "旧澄清", "该澄清的选项内容已丢失，请重新提问"],
  [
    "en",
    "Old clarification",
    "The options for this clarification were lost. Please ask again.",
  ],
] as const)(
  "%s 历史澄清的选项损坏时显示提示且不渲染按钮",
  async (lang, title, hint) => {
    const row = conversationRow("conv-corrupt", title);
    const messages = getMessages(lang);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === "/api/v1/agents")
          return json([{ id: "pi", name: "pi", available: true }]);
        if (url === "/api/v1/providers") return json([provider]);
        if (url === "/api/v1/conversations") return json([row]);
        if (url === "/api/v1/conversations/conv-corrupt")
          return json({
            ...row,
            turns: [
              {
                id: 1,
                sequence: 1,
                question: "销售额按哪个口径？",
                status: "completed",
                answer: "请选择口径。",
                sql: [],
                citations: [],
                error: null,
                started_at: row.created_at,
                finished_at: row.updated_at,
                events: [
                  {
                    seq: 0,
                    type: "clarification",
                    data: {
                      questions: [
                        {
                          id: "q1",
                          question: "销售额按支付口径还是下单口径？",
                          options: [
                            { id: "…", label: "…", ref: "…" },
                            { id: "…", label: "…", ref: "…" },
                          ],
                        },
                      ],
                    },
                  },
                ],
              },
            ],
          });
        return new Response("", { status: 404 });
      }),
    );
    const { container } = render(
      <ChatPage token="token" role="user" messages={messages} />,
    );
    await openHistory(title);
    expect(await screen.findByText(hint)).toBeTruthy();
    expect(screen.getByText("销售额按支付口径还是下单口径？")).toBeTruthy();
    const card = container.querySelector(".clarification-card") as HTMLElement;
    expect(card).toBeTruthy();
    expect(card.querySelectorAll("button")).toHaveLength(0);
  },
);

test("两道澄清问题先分别选择再统一提交，支持修改且发送时禁用控件", async () => {
  const messages = getMessages("zh");
  const questions = [
    {
      id: "q-metric",
      question: "销售额按支付口径还是下单口径？",
      options: [
        {
          id: "o-pay",
          label: "支付销售额（支付成功时间）",
          ref: "document:metrics/sales_pay.md#chunk-1",
        },
        {
          id: "o-order",
          label: "下单销售额（订单创建时间）",
          ref: "document:metrics/sales_order.md#chunk-1",
        },
      ],
    },
    {
      id: "q-channel",
      question: "渠道按主站还是全渠道？",
      options: [
        {
          id: "o-web",
          label: "仅主站渠道",
          ref: "field:shop.orders.channel_web",
        },
        {
          id: "o-all",
          label: "全渠道汇总",
          ref: "field:shop.orders.channel_all",
        },
      ],
    },
  ];
  const firstSse = [
    'event: conversation\ndata: {"conversation_id":"conv-multi-2","turn_id":1}',
    `event: clarification\ndata: ${JSON.stringify({ questions })}`,
    'event: done\ndata: {"text":"请确认以下两个口径。","sql":[],"citations":[]}',
  ].join("\n\n");
  const askBodies: string[] = [];
  let secondController: ReadableStreamDefaultController<Uint8Array> | undefined;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([]);
      if (url === "/api/v1/conversations/ask") {
        askBodies.push(String(init?.body));
        if (askBodies.length === 1) {
          return new Response(firstSse, {
            status: 200,
            headers: { "Content-Type": "text/event-stream" },
          });
        }
        return new Response(
          new ReadableStream<Uint8Array>({
            start(controller) {
              secondController = controller;
              controller.enqueue(
                new TextEncoder().encode(
                  'event: conversation\ndata: {"conversation_id":"conv-multi-2","turn_id":2}\n\n',
                ),
              );
            },
          }),
          {
            status: 200,
            headers: { "Content-Type": "text/event-stream" },
          },
        );
      }
      return new Response("", { status: 404 });
    }),
  );

  const { container } = render(
    <ChatPage token="personal-token" role="user" messages={messages} />,
  );
  await waitFor(() =>
    expect(composerSelectText("模型")).toBe(provider.models[0]),
  );
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "查一下上月销售额" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));

  const card = (
    await screen.findByText(messages.clarificationHintMulti)
  ).closest(".clarification-card") as HTMLElement;
  expect(card).toBeTruthy();
  expect(within(card).queryByText(messages.clarificationHint)).toBeNull();
  expect(within(card).getByText("已选 0 / 2 项")).toBeTruthy();
  const submitBtn = within(card).getByRole("button", {
    name: messages.clarificationSubmit,
  }) as HTMLButtonElement;
  expect(submitBtn.disabled).toBe(true);

  const optPay = within(card).getByRole("radio", {
    name: /支付销售额（支付成功时间）/,
  });
  const optOrder = within(card).getByRole("radio", {
    name: /下单销售额（订单创建时间）/,
  });
  fireEvent.click(optPay);
  expect(askBodies).toHaveLength(1);
  expect(optPay.getAttribute("aria-checked")).toBe("true");
  expect(within(card).getByText("已选 1 / 2 项")).toBeTruthy();
  expect(submitBtn.disabled).toBe(true);

  fireEvent.click(optOrder);
  expect(askBodies).toHaveLength(1);
  expect(optPay.getAttribute("aria-checked")).toBe("false");
  expect(optOrder.getAttribute("aria-checked")).toBe("true");
  expect(within(card).getByText("已选 1 / 2 项")).toBeTruthy();
  expect(submitBtn.disabled).toBe(true);

  const optAll = within(card).getByRole("radio", { name: /全渠道汇总/ });
  fireEvent.click(optAll);
  expect(askBodies).toHaveLength(1);
  expect(within(card).getByText("已选 2 / 2 项")).toBeTruthy();
  expect(submitBtn.disabled).toBe(false);
  expect(container.querySelectorAll(".clarification-actions")).toHaveLength(1);

  fireEvent.click(submitBtn);
  await waitFor(() => expect(askBodies).toHaveLength(2));

  secondController?.enqueue(
    new TextEncoder().encode(
      'event: done\ndata: {"text":"已按下单与全渠道汇总计算。","sql":[],"citations":[]}\n\n',
    ),
  );
  secondController?.close();
  expect(await screen.findByText("已按下单与全渠道汇总计算。")).toBeTruthy();

  const followUp = JSON.parse(askBodies[1]) as {
    question: string;
    conversation_id: string;
  };
  expect(followUp.conversation_id).toBe("conv-multi-2");
  expect(followUp.question).toContain("问题 1：销售额按支付口径还是下单口径？");
  expect(followUp.question).toContain("选项 id：o-order");
  expect(followUp.question).toContain("下单销售额（订单创建时间）");
  expect(followUp.question).toContain(
    "document:metrics/sales_order.md#chunk-1",
  );
  expect(followUp.question).not.toContain("选项 id：o-pay");
  expect(followUp.question).toContain("问题 2：渠道按主站还是全渠道？");
  expect(followUp.question).toContain("选项 id：o-all");
  expect(followUp.question).toContain("全渠道汇总");
  expect(followUp.question).toContain("field:shop.orders.channel_all");
});

test("历史回合的三道澄清问题可分步选择并在提交发送期间禁用", async () => {
  const messages = getMessages("zh");
  const row = conversationRow("conv-multi-3", "三题澄清历史");
  const questions = [
    {
      id: "q1",
      question: "指标口径？",
      options: [
        { id: "q1-a", label: "含税销售额", ref: "document:m/a.md#chunk-1" },
        { id: "q1-b", label: "净销售额", ref: "document:m/b.md#chunk-1" },
      ],
    },
    {
      id: "q2",
      question: "时间字段？",
      options: [
        { id: "q2-a", label: "支付时间", ref: "field:shop.orders.paid_at" },
        { id: "q2-b", label: "发货时间", ref: "field:shop.orders.shipped_at" },
      ],
    },
    {
      id: "q3",
      question: "币种？",
      options: [
        { id: "q3-a", label: "人民币 CNY", ref: "table:shop.fx_cny" },
        { id: "q3-b", label: "原币种", ref: "table:shop.fx_orig" },
      ],
    },
  ];
  const askBodies: string[] = [];
  const savedChoices: { question_id: string; option_id: string }[] = [];
  let streamController: ReadableStreamDefaultController<Uint8Array> | undefined;
  let followUpDone = false;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([row]);
      if (url === "/api/v1/conversations/conv-multi-3")
        return json({
          ...row,
          turns: [
            {
              id: 1,
              sequence: 1,
              question: "看下季度销售",
              status: "completed",
              answer: "请确认以下口径。",
              sql: [],
              citations: [],
              error: null,
              started_at: row.created_at,
              finished_at: row.updated_at,
              events: [
                { seq: 0, type: "clarification", data: { questions } },
                ...(savedChoices.length
                  ? [
                      {
                        seq: 1,
                        type: "clarification_answered",
                        data: {
                          clarification_id: "card-history",
                          choices: savedChoices,
                        },
                      },
                    ]
                  : []),
              ],
            },
            ...(followUpDone
              ? [
                  {
                    id: 2,
                    sequence: 2,
                    question: JSON.parse(askBodies[0]).question,
                    status: "completed",
                    answer: "已完成三题口径统计。",
                    sql: [],
                    citations: [],
                    error: null,
                    started_at: row.created_at,
                    finished_at: row.updated_at,
                    events: [],
                  },
                ]
              : []),
          ],
        });
      if (url.endsWith("/turns/1/clarifications/answer")) {
        savedChoices.push(...JSON.parse(String(init?.body)).choices);
        return new Response(null, { status: 204 });
      }
      if (url === "/api/v1/conversations/ask") {
        expect(savedChoices).toEqual([
          { question_id: "q1", option_id: "q1-b" },
          { question_id: "q2", option_id: "q2-b" },
          { question_id: "q3", option_id: "q3-a" },
        ]);
        askBodies.push(String(init?.body));
        return new Response(
          new ReadableStream<Uint8Array>({
            start(controller) {
              streamController = controller;
              controller.enqueue(
                new TextEncoder().encode(
                  'event: conversation\ndata: {"conversation_id":"conv-multi-3","turn_id":2}\n\n',
                ),
              );
            },
          }),
          {
            status: 200,
            headers: { "Content-Type": "text/event-stream" },
          },
        );
      }
      return new Response("", { status: 404 });
    }),
  );

  const page = (
    <ChatPage token="personal-token" role="user" messages={messages} />
  );
  const { unmount } = render(page);
  await openHistory("三题澄清历史");
  const card = (await screen.findByText("已选 0 / 3 项")).closest(
    ".clarification-card",
  ) as HTMLElement;
  const submitBtn = within(card).getByRole("button", {
    name: messages.clarificationSubmit,
  }) as HTMLButtonElement;
  expect(submitBtn.disabled).toBe(true);

  fireEvent.click(within(card).getByRole("radio", { name: /净销售额/ }));
  fireEvent.click(within(card).getByRole("radio", { name: /发货时间/ }));
  expect(within(card).getByText("已选 2 / 3 项")).toBeTruthy();
  expect(askBodies).toHaveLength(0);

  // Typing in composer must not reset partial selections in TurnBlock
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "草稿" },
  });
  expect(within(card).getByText("已选 2 / 3 项")).toBeTruthy();

  fireEvent.click(within(card).getByRole("radio", { name: /人民币 CNY/ }));
  expect(within(card).getByText("已选 3 / 3 项")).toBeTruthy();
  expect(submitBtn.disabled).toBe(false);
  expect(askBodies).toHaveLength(0);

  fireEvent.click(submitBtn);
  const expectAnswered = () => {
    const checked = screen.getAllByRole("radio", { checked: true });
    expect(checked.map((radio) => radio.textContent)).toEqual([
      expect.stringContaining("净销售额"),
      expect.stringContaining("发货时间"),
      expect.stringContaining("人民币 CNY"),
    ]);
    for (const radio of screen.getAllByRole<HTMLButtonElement>("radio")) {
      expect(radio.disabled).toBe(true);
    }
    expect(
      screen.queryByRole("button", { name: messages.clarificationSubmit }),
    ).toBeNull();
  };
  expectAnswered();
  await waitFor(() => expect(askBodies).toHaveLength(1));

  followUpDone = true;
  streamController?.enqueue(
    new TextEncoder().encode(
      'event: done\ndata: {"text":"已完成三题口径统计。","sql":[],"citations":[]}\n\n',
    ),
  );
  streamController?.close();
  expect(await screen.findByText("已完成三题口径统计。")).toBeTruthy();
  unmount();
  render(page);
  await openHistory("三题澄清历史");
  await screen.findByText("已完成三题口径统计。");
  expectAnswered();

  const followUp = JSON.parse(askBodies[0]) as { question: string };
  expect(followUp.question).toContain("问题 1：指标口径？");
  expect(followUp.question).toContain("选项 id：q1-b");
  expect(followUp.question).toContain("净销售额");
  expect(followUp.question).toContain("document:m/b.md#chunk-1");
  expect(followUp.question).toContain("问题 2：时间字段？");
  expect(followUp.question).toContain("选项 id：q2-b");
  expect(followUp.question).toContain("发货时间");
  expect(followUp.question).toContain("field:shop.orders.shipped_at");
  expect(followUp.question).toContain("问题 3：币种？");
  expect(followUp.question).toContain("选项 id：q3-a");
  expect(followUp.question).toContain("人民币 CNY");
  expect(followUp.question).toContain("table:shop.fx_cny");
});

test("ClarificationList 保留同一组问题的暂选，TurnBlock readOnly 禁用全部交互入口", () => {
  const messages = getMessages("zh");
  const groupsA = [
    [
      {
        id: "qa1",
        question: "问题 A1",
        options: [
          { id: "a1", label: "选项 A1-1", ref: "table:shop.a1" },
          { id: "a2", label: "选项 A1-2", ref: "table:shop.a2" },
        ],
      },
      {
        id: "qa2",
        question: "问题 A2",
        options: [
          { id: "b1", label: "选项 A2-1", ref: "table:shop.b1" },
          { id: "b2", label: "选项 A2-2", ref: "table:shop.b2" },
        ],
      },
    ],
  ];
  const groupsB = [
    [
      {
        id: "qb1",
        question: "问题 B1",
        options: [
          { id: "c1", label: "选项 B1-1", ref: "table:shop.c1" },
          { id: "c2", label: "选项 B1-2", ref: "table:shop.c2" },
        ],
      },
      {
        id: "qb2",
        question: "问题 B2",
        options: [
          { id: "d1", label: "选项 B2-1", ref: "table:shop.d1" },
          { id: "d2", label: "选项 B2-2", ref: "table:shop.d2" },
        ],
      },
    ],
  ];
  const onSelect = vi.fn();
  const { rerender } = render(
    <ClarificationList
      groups={groupsA}
      messages={messages}
      disabled={false}
      onSelect={onSelect}
    />,
  );
  fireEvent.click(screen.getByRole("radio", { name: /选项 A1-1/ }));
  expect(screen.getByText("已选 1 / 2 项")).toBeTruthy();
  rerender(
    <ClarificationList
      groups={structuredClone(groupsA)}
      messages={messages}
      disabled={false}
      onSelect={onSelect}
    />,
  );
  expect(
    screen
      .getByRole("radio", { name: /选项 A1-1/ })
      .getAttribute("aria-checked"),
  ).toBe("true");

  rerender(
    <ClarificationList
      groups={groupsB}
      messages={messages}
      disabled={false}
      onSelect={onSelect}
    />,
  );
  expect(screen.getByText("已选 0 / 2 项")).toBeTruthy();
  expect(onSelect).not.toHaveBeenCalled();

  const onOpen = vi.fn();
  const onClarify = vi.fn();
  const onExecute = vi.fn();
  const onDownload = vi.fn();
  const onCopyLink = vi.fn();
  const onMarkAccurate = vi.fn();
  const onOpenCorrection = vi.fn();

  render(
    <TurnBlock
      turn={{
        id: 10,
        sequence: 1,
        question: "只读分享回合",
        status: "awaiting_confirmation",
        answer: "请核对结果。",
        sql: [],
        citations: [{ ref: "table:shop.payments", type: "table" }],
        error: null,
        events: [
          {
            seq: 0,
            type: "query_plan",
            data: {
              id: "plan-ro",
              sql: "SELECT COUNT(*) FROM shop.payments",
              data_source: "doris_ai",
              tables: ["shop.payments"],
              estimated_partitions: 1,
              estimated_rows: 1,
              row_limit: 100,
            },
          },
          {
            seq: 1,
            type: "query_result",
            data: {
              id: "plan-ro",
              columns: ["total"],
              rows: [[42]],
              row_count: 1,
            },
          },
          {
            seq: 2,
            type: "clarification",
            data: { questions: groupsA[0] },
          },
        ],
      }}
      messages={messages}
      copied=""
      onCopy={vi.fn()}
      onOpen={onOpen}
      onClarify={onClarify}
      onExecute={onExecute}
      onDownload={onDownload}
      onCopyLink={onCopyLink}
      onMarkAccurate={onMarkAccurate}
      onOpenCorrection={onOpenCorrection}
      readOnly
    />,
  );

  expect(screen.getByText("SELECT COUNT(*) FROM shop.payments")).toBeTruthy();
  expect(screen.getByText("42")).toBeTruthy();
  expect(
    screen.queryByRole("button", { name: /确\s*认\s*执\s*行/ }),
  ).toBeNull();
  expect(screen.queryByRole("button", { name: "下载 CSV" })).toBeNull();
  expect(screen.queryByRole("button", { name: "复制链接" })).toBeNull();
  expect(
    screen.queryByRole("button", { name: messages.turnAccurateBtn }),
  ).toBeNull();
  expect(
    screen.queryByRole("button", { name: messages.turnCorrectBtn }),
  ).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "table:shop.payments" }));
  expect(onOpen).not.toHaveBeenCalled();

  expect(
    (screen.getByRole("radio", { name: /选项 A1-1/ }) as HTMLButtonElement)
      .disabled,
  ).toBe(true);
  fireEvent.click(screen.getByRole("radio", { name: /选项 A1-1/ }));
  expect(onClarify).not.toHaveBeenCalled();
});

const derivationQuestions = [
  {
    id: "q1",
    question: "时间口径？",
    options: [
      { id: "paid", label: "支付时间", ref: "field:shop.orders.paid_at" },
      { id: "shipped", label: "发货时间", ref: "field:shop.orders.shipped_at" },
    ],
  },
];

test.each([
  {
    name: "结构化选择覆盖文本回退与本地暂存",
    legacy: ["paid"],
    answer: "shipped",
    local: "paid",
    expected: [["q1", "shipped"]],
  },
  {
    name: "历史文本选项 ID 精确命中",
    legacy: ["paid"],
    expected: [["q1", "paid"]],
  },
  {
    name: "前缀和后缀都不构成匹配",
    legacy: ["pai", "shipped-extra"],
    expected: [],
  },
  {
    name: "结构化选择不跨问题借用",
    legacy: [],
    answer: "paid",
    questionId: "other",
    expected: [],
  },
  { name: "没有任何已答来源", legacy: [], expected: [] },
])("$name", ({ legacy, answer, questionId, local, expected }) => {
  const events: EventView[] = [
    {
      seq: 0,
      type: "clarification",
      data: { questions: derivationQuestions, follow_up_option_ids: legacy },
    },
    ...(answer
      ? [
          {
            seq: 1,
            type: "clarification_answered",
            data: {
              clarification_id: "card",
              choices: [{ question_id: questionId ?? "q1", option_id: answer }],
            },
          },
        ]
      : []),
  ];
  expect([
    ...clarificationAnswersOf(
      events,
      local ? new Map([["q1", local]]) : undefined,
    ),
  ]).toEqual(expected);
});

test("分享只读回合在重挂载后仍勾中已答选项", () => {
  const turn = {
    id: 11,
    sequence: 1,
    question: "查看订单",
    status: "completed",
    answer: "已完成",
    sql: [],
    citations: [],
    error: null,
    events: [
      {
        seq: 0,
        type: "clarification",
        data: { questions: derivationQuestions },
      },
      {
        seq: 1,
        type: "clarification_answered",
        data: {
          clarification_id: "card",
          choices: [{ question_id: "q1", option_id: "shipped" }],
        },
      },
    ],
  };
  const block = (
    <TurnBlock
      turn={turn}
      messages={getMessages("zh")}
      copied=""
      onCopy={vi.fn()}
      readOnly
    />
  );
  const { unmount } = render(block);
  expect(
    screen.getByRole<HTMLButtonElement>("radio", {
      name: /发货时间/,
      checked: true,
    }).disabled,
  ).toBe(true);
  unmount();
  render(block);
  expect(
    screen.getByRole<HTMLButtonElement>("radio", {
      name: /发货时间/,
      checked: true,
    }).disabled,
  ).toBe(true);
  expect(
    screen.getByRole<HTMLButtonElement>("radio", {
      name: /支付时间/,
      checked: false,
    }).disabled,
  ).toBe(true);
});
