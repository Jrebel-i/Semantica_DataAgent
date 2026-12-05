/// <reference types="node" />
// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { afterEach, expect, test, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { getMessages } from "../i18n";
import { ShareModal } from "./ShareModal";
import { SharedConversationPage } from "./SharedConversationPage";
import { json, setupChatTestEnv } from "./testUtils";

setupChatTestEnv();

const originalExecCommand = Object.getOwnPropertyDescriptor(
  document,
  "execCommand",
);

function installCopyEventFallback(result = true) {
  const execCommand = vi.fn(() => {
    const data = new Map<string, string>();
    const event = new Event("copy", { bubbles: true, cancelable: true });
    Object.defineProperty(event, "clipboardData", {
      value: {
        setData: (type: string, value: string) => data.set(type, value),
        getData: (type: string) => data.get(type) ?? "",
      },
    });
    document.dispatchEvent(event);
    return result;
  });
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    value: execCommand,
  });
  return execCommand;
}

afterEach(() => {
  if (originalExecCommand) {
    Object.defineProperty(document, "execCommand", originalExecCommand);
  } else {
    delete (document as unknown as Record<string, unknown>).execCommand;
  }
});

async function renderSharedCopyPage(messages: ReturnType<typeof getMessages>) {
  const conversationId = "conv-public-copy-987654321";
  const detail = {
    share_id: "pub-copy-token-1234567890",
    conversation_id: conversationId,
    title: "HTTP 复制体验",
    project_name: "核心数仓",
    model: "claude-sonnet-4",
    created_at: "2026-11-30T00:00:00Z",
    updated_at: "2026-11-30T00:05:00Z",
    shared_at: "2026-11-30T02:00:00Z",
    turns: [
      {
        id: 1,
        sequence: 1,
        question: "查看昨日订单总额",
        skill_name: null,
        attachments: [],
        status: "completed",
        answer: "昨日订单总额为 100 万元。",
        sql: [
          {
            sql: "SELECT SUM(amount) FROM shop.orders",
            dialect: "hive",
          },
        ],
        citations: [],
        error: null,
        started_at: "2026-11-30T00:00:00Z",
        finished_at: "2026-11-30T00:01:00Z",
        events: [],
      },
    ],
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => json(detail)),
  );
  render(
    <SharedConversationPage
      shareId={detail.share_id}
      messages={messages}
      language="zh"
      isDark={false}
      loggedIn={false}
      onChangeLanguage={vi.fn()}
      onToggleTheme={vi.fn()}
      onBackToWorkbench={vi.fn()}
    />,
  );
  expect(await screen.findByText(detail.title)).toBeTruthy();
  return detail;
}

test("ShareModal 支持复制会话 ID、生成链接、复制链接、打开预览和取消分享", async () => {
  const messages = getMessages("zh");
  const onClose = vi.fn();
  const onShareChanged = vi.fn();
  let shared = false;
  const requests: { url: string; method: string; auth: string | null }[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const auth = new Headers(init?.headers).get("Authorization");
      requests.push({ url, method, auth });
      if (url === "/api/v1/conversations/conv-share-1/share") {
        if (method === "GET") {
          return json({
            shared,
            share_id: shared ? "tok-1234567890abcdef" : null,
            share_path: shared ? "/share/tok-1234567890abcdef" : null,
            created_at: shared ? "2026-11-30T01:00:00Z" : null,
          });
        }
        if (method === "POST") {
          shared = true;
          return json({
            shared: true,
            share_id: "tok-1234567890abcdef",
            share_path: "/share/tok-1234567890abcdef",
            created_at: "2026-11-30T01:00:00Z",
          });
        }
        if (method === "DELETE") {
          shared = false;
          return new Response(null, { status: 204 });
        }
      }
      return new Response("", { status: 404 });
    }),
  );

  render(
    <ShareModal
      open={true}
      conversationId="conv-share-1"
      conversationTitle="GMV 口径分析"
      token="secret-token"
      messages={messages}
      onClose={onClose}
      onShareChanged={onShareChanged}
    />,
  );

  expect(await screen.findByText(messages.sharePublicNotice)).toBeTruthy();
  expect(
    screen.getByRole("textbox", { name: messages.conversationId }),
  ).toBeTruthy();

  fireEvent.click(
    screen.getByRole("button", { name: messages.copyConversationId }),
  );
  await waitFor(() =>
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith("conv-share-1"),
  );
  expect(await screen.findByText(messages.conversationIdCopied)).toBeTruthy();

  fireEvent.click(
    screen.getByRole("button", { name: messages.createShareLink }),
  );
  const expectedUrl = `${window.location.origin}/share/tok-1234567890abcdef`;
  expect(await screen.findByDisplayValue(expectedUrl)).toBeTruthy();
  expect(onShareChanged).toHaveBeenCalledTimes(1);

  const previewLink = screen.getByRole("link", {
    name: messages.openShareLink,
  }) as HTMLAnchorElement;
  expect(previewLink.getAttribute("href")).toBe(expectedUrl);
  expect(previewLink.getAttribute("target")).toBe("_blank");
  expect(previewLink.getAttribute("rel")).toContain("noopener");
  expect(previewLink.getAttribute("rel")).toContain("noreferrer");

  fireEvent.click(screen.getByRole("button", { name: messages.copyShareLink }));
  await waitFor(() =>
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith(expectedUrl),
  );
  expect(await screen.findByText(messages.shareLinkCopied)).toBeTruthy();

  fireEvent.click(
    screen.getByRole("button", { name: messages.revokeShareLink }),
  );
  expect(await screen.findByText(messages.shareRevoked)).toBeTruthy();
  expect(onShareChanged).toHaveBeenCalledTimes(2);
  expect(
    screen.getByRole("button", { name: messages.createShareLink }),
  ).toBeTruthy();
  expect(requests.every((req) => req.auth === "Bearer secret-token")).toBe(
    true,
  );
});

test("ShareModal 对未验证的复制显示手动复制提示，并选中相应字段", async () => {
  const messages = getMessages("zh");
  vi.spyOn(navigator.clipboard, "readText").mockRejectedValue(
    new DOMException("Read denied", "NotAllowedError"),
  );
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      json({
        shared: true,
        share_id: "tok-1234567890abcdef",
        share_path: "/share/tok-1234567890abcdef",
      }),
    ),
  );

  render(
    <ShareModal
      open
      conversationId="conv-share-1"
      token="test-token"
      messages={messages}
      onClose={vi.fn()}
    />,
  );

  const linkInput = (await screen.findByDisplayValue(
    `${window.location.origin}/share/tok-1234567890abcdef`,
  )) as HTMLInputElement;
  fireEvent.click(screen.getByRole("button", { name: messages.copyShareLink }));
  expect(await screen.findByText("未能确认复制，请手动复制")).toBeTruthy();
  expect(screen.queryByText(messages.shareLinkCopied)).toBeNull();
  expect(document.activeElement).toBe(linkInput);
  expect(linkInput.selectionStart).toBe(0);
  expect(linkInput.selectionEnd).toBe(linkInput.value.length);

  fireEvent.click(
    screen.getByRole("button", { name: messages.copyConversationId }),
  );
  const idInput = screen.getByRole("textbox", {
    name: messages.conversationId,
  }) as HTMLInputElement;
  await waitFor(() => expect(document.activeElement).toBe(idInput));
  expect(idInput.selectionStart).toBe(0);
  expect(idInput.selectionEnd).toBe(idInput.value.length);
  expect(screen.getByText("未能确认复制，请手动复制")).toBeTruthy();
  expect(screen.queryByText(messages.conversationIdCopied)).toBeNull();
});

test("ShareModal 打开时全选会话 ID，分享链接加载后全选链接", async () => {
  const messages = getMessages("zh");
  let resolveShareStatus!: (response: Response) => void;
  vi.stubGlobal(
    "fetch",
    vi.fn(
      () =>
        new Promise<Response>((resolve) => {
          resolveShareStatus = resolve;
        }),
    ),
  );

  render(
    <ShareModal
      open
      conversationId="conv-share-1"
      token="test-token"
      messages={messages}
      onClose={vi.fn()}
    />,
  );

  const idInput = (await screen.findByRole("textbox", {
    name: messages.conversationId,
  })) as HTMLInputElement;
  await waitFor(() => expect(document.activeElement).toBe(idInput));
  expect(idInput.selectionStart).toBe(0);
  expect(idInput.selectionEnd).toBe(idInput.value.length);
  expect(idInput.value).toBe("conv-share-1");

  resolveShareStatus(
    json({
      shared: true,
      share_id: "tok-1234567890abcdef",
      share_path: "/share/tok-1234567890abcdef",
    }),
  );
  const linkInput = (await screen.findByDisplayValue(
    `${window.location.origin}/share/tok-1234567890abcdef`,
  )) as HTMLInputElement;
  expect(document.activeElement).toBe(linkInput);
  expect(linkInput.selectionStart).toBe(0);
  expect(linkInput.selectionEnd).toBe(linkInput.value.length);
});

test("ShareModal 处理 409 归档项目错误", async () => {
  const messages = getMessages("zh");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      if ((init?.method ?? "GET") === "GET") {
        return json({ shared: false, share_id: null, share_path: null });
      }
      return new Response(JSON.stringify({ detail: "项目已归档" }), {
        status: 409,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );

  render(
    <ShareModal
      open={true}
      conversationId="conv-archived"
      conversationTitle="归档对话"
      token="secret-token"
      messages={messages}
      onClose={vi.fn()}
      onShareChanged={vi.fn()}
    />,
  );

  fireEvent.click(
    await screen.findByRole("button", { name: messages.createShareLink }),
  );
  expect(await screen.findByText("项目已归档")).toBeTruthy();
});

test("SharedConversationPage 无鉴权头渲染附件、SQL、结果表与只读澄清，且不触发受保护请求", async () => {
  const messages = getMessages("zh");
  const requests: { url: string; auth: string | null }[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const auth = new Headers(init?.headers).get("Authorization");
      requests.push({ url, auth });
      if (url === "/api/v1/shared/pub-token-1234567890") {
        return json({
          share_id: "pub-token-1234567890",
          conversation_id: "conv-public-123456789",
          title: "公开只读分析",
          project_name: "核心数仓",
          model: "claude-sonnet-4",
          created_at: "2026-11-30T00:00:00Z",
          updated_at: "2026-11-30T00:05:00Z",
          shared_at: "2026-11-30T02:00:00Z",
          turns: [
            {
              id: 10,
              sequence: 1,
              question: [
                "澄清选择：请只针对当前问题按所选口径继续回答，不要把它作为全局规则。",
                "问题：查看昨日订单总额",
                "选项 id：opt1",
                "选项：支付时间",
                "证据：document:business-scenarios/air/operating-analysis/profitability/%E8%BE%85%E8%90%A5%E6%80%BB%E5%88%A9%E6%B6%A6.md#chunk-8",
              ].join("\n"),
              skill_name: null,
              attachments: [
                {
                  name: "orders-spec.xlsx",
                  size: 4096,
                  mime_type:
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                  is_image: false,
                },
                {
                  name: "chart.png",
                  size: 1024,
                  mime_type: "image/png",
                  is_image: true,
                },
              ],
              status: "completed",
              answer: "昨日订单总额为 100 万元。",
              sql: [
                {
                  sql: "SELECT SUM(amount) FROM shop.orders",
                  dialect: "hive",
                },
              ],
              citations: [{ ref: "table:shop.orders", type: "table" }],
              error: null,
              started_at: "2026-11-30T00:00:00Z",
              finished_at: "2026-11-30T00:01:00Z",
              events: [
                {
                  seq: 0,
                  type: "query_result",
                  data: {
                    id: "res-1",
                    columns: ["total_amount"],
                    rows: [[1000000]],
                    row_count: 1,
                  },
                },
                {
                  seq: 1,
                  type: "clarification",
                  data: {
                    questions: [
                      {
                        id: "q1",
                        question: "按哪天口径？",
                        options: [
                          {
                            id: "opt1",
                            label: "支付时间",
                            ref: "table:shop.orders",
                          },
                        ],
                      },
                    ],
                  },
                },
              ],
            },
          ],
        });
      }
      return new Response("", { status: 404 });
    }),
  );

  render(
    <SharedConversationPage
      shareId="pub-token-1234567890"
      messages={messages}
      language="zh"
      isDark={false}
      loggedIn={false}
      onChangeLanguage={vi.fn()}
      onToggleTheme={vi.fn()}
      onBackToWorkbench={vi.fn()}
    />,
  );

  expect(await screen.findByText("昨日订单总额为 100 万元。")).toBeTruthy();
  expect(
    screen.getByText(
      /证据：document:business-scenarios\/air\/operating-analysis\/profitability\/辅营总利润\.md#chunk-8/,
    ),
  ).toBeTruthy();
  expect(screen.getByText("公开只读分析")).toBeTruthy();
  expect(screen.getByText("核心数仓")).toBeTruthy();
  expect(screen.getByText("claude-sonnet-4")).toBeTruthy();
  expect(screen.getByText("orders-spec.xlsx")).toBeTruthy();
  expect(screen.getByText("chart.png")).toBeTruthy();
  expect(screen.getByText("SELECT SUM(amount) FROM shop.orders")).toBeTruthy();
  expect(screen.getByText("total_amount")).toBeTruthy();
  expect(screen.getByText("1000000")).toBeTruthy();

  expect(screen.queryByRole("button", { name: /下载/ })).toBeNull();
  expect(screen.queryByRole("button", { name: "复制链接" })).toBeNull();
  expect(screen.queryByRole("button", { name: /沉淀工单/ })).toBeNull();
  expect(screen.queryByRole("button", { name: /纠错/ })).toBeNull();

  const optionBtn = screen.getByRole("radio", { name: /支付时间/ });
  expect((optionBtn as HTMLButtonElement).disabled).toBe(true);

  fireEvent.click(screen.getByRole("button", { name: "table:shop.orders" }));
  fireEvent.click(
    screen.getByRole("button", { name: /conv-public-123456789/ }),
  );
  await waitFor(() =>
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith(
      "conv-public-123456789",
    ),
  );
  expect(await screen.findByText(messages.conversationIdCopied)).toBeTruthy();

  expect(requests).toEqual([
    { url: "/api/v1/shared/pub-token-1234567890", auth: null },
  ]);
});

test("SharedConversationPage 对历史多 SQL turn 只显示最后一条", async () => {
  const messages = getMessages("zh");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === "/api/v1/shared/pub-token-multi-sql") {
        return json({
          share_id: "pub-token-multi-sql",
          conversation_id: "conv-public-multi-sql",
          title: "多 SQL 历史",
          project_name: "核心数仓",
          model: "claude-sonnet-4",
          created_at: "2026-11-30T00:00:00Z",
          updated_at: "2026-11-30T00:05:00Z",
          shared_at: "2026-11-30T02:00:00Z",
          turns: [
            {
              id: 11,
              sequence: 1,
              question: "统计订单量",
              skill_name: null,
              attachments: [],
              status: "completed",
              answer: "请确认口径。",
              sql: [
                { sql: "SELECT 1 FROM shop.orders", dialect: "doris" },
                { sql: "SELECT 2 FROM shop.orders", dialect: "doris" },
                { sql: "SELECT 3 FROM shop.orders", dialect: "doris" },
              ],
              citations: [],
              error: null,
              started_at: "2026-11-30T00:00:00Z",
              finished_at: "2026-11-30T00:01:00Z",
              events: [],
            },
          ],
        });
      }
      return new Response("", { status: 404 });
    }),
  );

  const { container } = render(
    <SharedConversationPage
      shareId="pub-token-multi-sql"
      messages={messages}
      language="zh"
      isDark={false}
      loggedIn={false}
      onChangeLanguage={vi.fn()}
      onToggleTheme={vi.fn()}
      onBackToWorkbench={vi.fn()}
    />,
  );

  expect(await screen.findByText("请确认口径。")).toBeTruthy();
  const blocks = container.querySelectorAll(".sql-block");
  expect(blocks).toHaveLength(1);
  expect(blocks[0].textContent).toContain("SELECT 3 FROM shop.orders");
  expect(container.textContent).not.toContain("SELECT 1 FROM shop.orders");
  expect(container.textContent).not.toContain("SELECT 2 FROM shop.orders");
});

test("SharedConversationPage 在 404 时显示失效页面并支持已登录返回工作台", async () => {
  const messages = getMessages("zh");
  const onBackToWorkbench = vi.fn();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("", { status: 404 })),
  );

  render(
    <SharedConversationPage
      shareId="missing-share-token-01"
      messages={messages}
      language="zh"
      isDark={true}
      loggedIn={true}
      onChangeLanguage={vi.fn()}
      onToggleTheme={vi.fn()}
      onBackToWorkbench={onBackToWorkbench}
    />,
  );

  expect(await screen.findByText(messages.sharedNotFoundTitle)).toBeTruthy();
  expect(screen.getByText(messages.sharedNotFoundDesc)).toBeTruthy();
  fireEvent.click(
    screen.getAllByRole("button", { name: messages.backToWorkbench })[0],
  );
  expect(onBackToWorkbench).toHaveBeenCalledTimes(1);
});

test("SharedConversationPage 在 HTTP 降级复制成功时提示已复制", async () => {
  const messages = getMessages("zh");
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: undefined,
  });
  const execCommand = installCopyEventFallback();
  await renderSharedCopyPage(messages);

  fireEvent.click(screen.getByRole("button", { name: messages.copySql }));

  expect(
    await screen.findByRole("button", { name: messages.sqlCopied }),
  ).toBeTruthy();
  expect(screen.queryByText(messages.copyUnverified)).toBeNull();
  expect(execCommand).toHaveBeenCalledWith("copy");
});

test("SharedConversationPage 在 HTTP 降级复制失败时提示手动复制", async () => {
  const messages = getMessages("zh");
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: undefined,
  });
  installCopyEventFallback(false);
  await renderSharedCopyPage(messages);

  fireEvent.click(screen.getByRole("button", { name: messages.copySql }));

  expect(await screen.findByText(messages.copyError)).toBeTruthy();
  expect(screen.queryByText(messages.sqlCopied)).toBeNull();
});

test("SharedConversationPage 在 HTTPS 复制读回不一致时提示失败", async () => {
  const messages = getMessages("zh");
  vi.spyOn(navigator.clipboard, "readText").mockResolvedValue("different");
  await renderSharedCopyPage(messages);

  fireEvent.click(screen.getByRole("button", { name: messages.copySql }));

  expect(await screen.findByText(messages.copyError)).toBeTruthy();
  expect(screen.queryByText(messages.sqlCopied)).toBeNull();
});

test("新增桌面端 CSS 规则全部位于 @media (max-width: 768px) 之前", () => {
  const css = readFileSync(`${process.cwd()}/src/workbench.css`, "utf8");
  const mediaIndex = css.indexOf("@media (max-width: 768px)");
  expect(mediaIndex).toBeGreaterThan(0);
  const desktopCss = css.slice(0, mediaIndex);
  for (const selector of [
    ".turn-attachments",
    ".turn-attachment",
    ".clarification-actions",
    ".clarification-progress",
    ".chat-header-actions",
    "button.chat-header-id",
    ".share-modal-url",
    ".shared-page",
  ]) {
    expect(desktopCss).toContain(selector);
  }
});
