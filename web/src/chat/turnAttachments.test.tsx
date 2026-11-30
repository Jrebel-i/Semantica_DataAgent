/// <reference types="node" />
// @vitest-environment jsdom
import { afterEach, expect, test, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ChatPage } from "../ChatPage";
import { getMessages } from "../i18n";
import { TurnAttachments } from "./TurnAttachments";
import { TurnBlock } from "./TurnBlock";
import {
  conversationRow,
  json,
  openHistory,
  provider,
  setupChatTestEnv,
} from "./testUtils";

setupChatTestEnv();

const originalCreateObjectURL = URL.createObjectURL;
const originalRevokeObjectURL = URL.revokeObjectURL;

afterEach(() => {
  if (originalCreateObjectURL) {
    URL.createObjectURL = originalCreateObjectURL;
  } else {
    delete (URL as Partial<typeof URL>).createObjectURL;
  }
  if (originalRevokeObjectURL) {
    URL.revokeObjectURL = originalRevokeObjectURL;
  } else {
    delete (URL as Partial<typeof URL>).revokeObjectURL;
  }
});

const visionProvider = {
  ...provider,
  models: ["model-vision"],
  model_capabilities: {
    "model-vision": {
      description: "",
      vision: true,
      effort_levels: [],
    },
  },
};

test("TurnAttachments 空列表不渲染，区分图片缩略图、重载图片图标、普通文件与长文件名", () => {
  const messages = getMessages("zh");
  const { container: emptyContainer } = render(
    <TurnAttachments attachments={[]} messages={messages} />,
  );
  expect(emptyContainer.innerHTML).toBe("");

  const longFileName =
    "annual_department_revenue_and_cost_reconciliation_report_2026_q4_final_v3.xlsx";
  const { container } = render(
    <TurnAttachments
      attachments={[
        {
          name: "live-chart.png",
          size: 2048,
          mime_type: "image/png",
          is_image: true,
          previewUrl: "blob:live-chart",
        },
        {
          name: "saved-chart.png",
          size: 1536,
          mime_type: "image/png",
          is_image: true,
        },
        {
          name: longFileName,
          size: 3 * 1024 * 1024,
          mime_type:
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
          is_image: false,
        },
      ]}
      messages={messages}
    />,
  );

  const cards = container.querySelectorAll(".turn-attachment");
  expect(cards).toHaveLength(3);

  const thumb = screen.getByRole("img", {
    name: "live-chart.png",
  }) as HTMLImageElement;
  expect(thumb.classList.contains("turn-attachment-thumb")).toBe(true);
  expect(thumb.getAttribute("src")).toBe("blob:live-chart");
  expect(cards[0].textContent).toContain("2.0 KB");

  expect(cards[1].querySelector("img")).toBeNull();
  expect(cards[1].querySelector(".turn-attachment-icon")).toBeTruthy();
  expect(cards[1].querySelector(".anticon-picture")).toBeTruthy();
  expect(cards[1].textContent).toContain("saved-chart.png");
  expect(cards[1].textContent).toContain("1.5 KB");

  expect(cards[2].querySelector("img")).toBeNull();
  expect(cards[2].querySelector(".turn-attachment-icon")).toBeTruthy();
  expect(cards[2].querySelector(".anticon-file")).toBeTruthy();
  const longNameEl = cards[2].querySelector(
    ".turn-attachment-name",
  ) as HTMLElement;
  expect(longNameEl.textContent).toBe(longFileName);
  expect(longNameEl.getAttribute("title")).toBe(longFileName);
  expect(cards[2].textContent).toContain("3.0 MB");
});

test("用户气泡在实时流式输出期间与重载会话后均展示附件文件名与大小", async () => {
  const messages = getMessages("zh");
  const createObjectURL = vi.fn(() => "blob:chart-preview");
  const revokeObjectURL = vi.fn();
  Object.defineProperty(URL, "createObjectURL", {
    configurable: true,
    writable: true,
    value: createObjectURL,
  });
  Object.defineProperty(URL, "revokeObjectURL", {
    configurable: true,
    writable: true,
    value: revokeObjectURL,
  });

  const longFileName =
    "quarterly_regional_gmvs_breakdown_2026_q4_final_export.csv";
  const serverAttachments = [
    {
      name: "chart.png",
      size: 4096,
      mime_type: "image/png",
      is_image: true,
    },
    {
      name: longFileName,
      size: 2560,
      mime_type: "text/csv",
      is_image: false,
    },
  ];
  const row = conversationRow("conv-attach", "带附件的问答");
  let streamController: ReadableStreamDefaultController<Uint8Array> | undefined;
  let detailFetched = false;

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([visionProvider]);
      if (url === "/api/v1/conversations") return json([row]);
      if (url === "/api/v1/assistant-defaults")
        return json({
          assistant_agent: "pi",
          assistant_provider_id: visionProvider.id,
          assistant_model: "model-vision",
        });
      if (
        url === "/api/v1/conversations/ask-with-attachments" &&
        init?.method === "POST"
      ) {
        return new Response(
          new ReadableStream<Uint8Array>({
            start(controller) {
              streamController = controller;
              controller.enqueue(
                new TextEncoder().encode(
                  `event: conversation\ndata: ${JSON.stringify({
                    conversation_id: "conv-attach",
                    turn_id: 1,
                    attachments: serverAttachments,
                  })}\n\n`,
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
      if (url === "/api/v1/conversations/conv-attach") {
        detailFetched = true;
        return json({
          ...row,
          turns: [
            {
              id: 1,
              sequence: 1,
              question: "请分析这两份材料",
              status: "completed",
              answer: "已完成附件分析。",
              sql: [],
              citations: [],
              error: null,
              started_at: row.created_at,
              finished_at: row.updated_at,
              attachments: serverAttachments,
              events: [],
            },
          ],
        });
      }
      return new Response("", { status: 404 });
    }),
  );

  const onNavigateChat = vi.fn();
  const { container, unmount } = render(
    <ChatPage
      token="personal-token"
      role="user"
      messages={messages}
      onNavigateChat={onNavigateChat}
    />,
  );

  const fileInput = await screen.findByLabelText("添加文件");
  const imageFile = new File([new Uint8Array([137, 80, 78, 71])], "chart.png", {
    type: "image/png",
  });
  Object.defineProperty(imageFile, "size", { value: 4096 });
  const csvFile = new File(["col1,col2\n1,2"], longFileName, {
    type: "text/csv",
  });
  Object.defineProperty(csvFile, "size", { value: 2560 });

  fireEvent.change(fileInput, { target: { files: [imageFile, csvFile] } });
  await screen.findByText(longFileName);

  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "请分析这两份材料" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));

  // During live streaming: composer clears, previewUrl is NOT revoked yet, user bubble shows attachments
  await waitFor(() =>
    expect(container.querySelectorAll(".composer-attachment")).toHaveLength(0),
  );
  expect(revokeObjectURL).not.toHaveBeenCalled();

  const liveUserBubble = (await screen.findByText("请分析这两份材料")).closest(
    '[data-role="user"] .message-body',
  ) as HTMLElement;
  expect(liveUserBubble).toBeTruthy();

  const liveAttachmentsEl = liveUserBubble.querySelector(
    ".turn-attachments",
  ) as HTMLElement;
  expect(liveAttachmentsEl).toBeTruthy();
  expect(within(liveAttachmentsEl).getByText("chart.png")).toBeTruthy();
  expect(within(liveAttachmentsEl).getByText("4.0 KB")).toBeTruthy();
  expect(within(liveAttachmentsEl).getByText(longFileName)).toBeTruthy();
  expect(within(liveAttachmentsEl).getByText("2.5 KB")).toBeTruthy();
  const liveThumb = within(liveAttachmentsEl).getByRole("img", {
    name: "chart.png",
  });
  expect(liveThumb.getAttribute("src")).toBe("blob:chart-preview");

  // Attachment block appears above the question text
  const questionEl = within(liveUserBubble).getByText("请分析这两份材料");
  expect(
    Boolean(
      liveAttachmentsEl.compareDocumentPosition(questionEl) &
      Node.DOCUMENT_POSITION_FOLLOWING,
    ),
  ).toBe(true);

  streamController?.enqueue(
    new TextEncoder().encode(
      'event: done\ndata: {"text":"已完成附件分析。","sql":[],"citations":[]}\n\n',
    ),
  );
  streamController?.close();

  await waitFor(() =>
    expect(onNavigateChat).toHaveBeenCalledWith("conv-attach", true),
  );
  await waitFor(() => expect(detailFetched).toBe(true));
  expect(await screen.findByText("已完成附件分析。")).toBeTruthy();

  // After reload into TurnBlock: image switches to PictureOutlined icon, file stays FileOutlined
  const reloadedBubble = screen
    .getByText("请分析这两份材料")
    .closest('[data-role="user"] .message-body') as HTMLElement;
  const reloadedAttachments = reloadedBubble.querySelector(
    ".turn-attachments",
  ) as HTMLElement;
  expect(reloadedAttachments).toBeTruthy();
  expect(within(reloadedAttachments).getByText("chart.png")).toBeTruthy();
  expect(within(reloadedAttachments).getByText("4.0 KB")).toBeTruthy();
  expect(within(reloadedAttachments).getByText(longFileName)).toBeTruthy();
  expect(within(reloadedAttachments).getByText("2.5 KB")).toBeTruthy();
  expect(
    within(reloadedAttachments).queryByRole("img", { name: "chart.png" }),
  ).toBeNull();
  expect(reloadedAttachments.querySelector(".anticon-picture")).toBeTruthy();
  expect(reloadedAttachments.querySelector(".anticon-file")).toBeTruthy();

  // Navigating to new conversation revokes the live preview URL
  fireEvent.click(screen.getByRole("button", { name: "新对话" }));
  expect(revokeObjectURL).toHaveBeenCalledWith("blob:chart-preview");

  // Re-open history conversation directly via sidebar also shows TurnBlock attachments
  await openHistory("带附件的问答");
  expect(await screen.findByText(longFileName)).toBeTruthy();

  unmount();
});

test("TurnBlock 在历史回合用户气泡中将附件渲染在问题正文上方", () => {
  const messages = getMessages("zh");
  const longName = "extremely_long_report_filename_for_user_bubble_display.pdf";
  const { container } = render(
    <TurnBlock
      turn={{
        id: 1,
        sequence: 1,
        question: "请总结这份 PDF",
        status: "completed",
        answer: "摘要如下。",
        sql: [],
        citations: [],
        error: null,
        attachments: [
          {
            name: "snapshot.png",
            size: 512,
            mime_type: "image/png",
            is_image: true,
          },
          {
            name: longName,
            size: 1024 * 1024,
            mime_type: "application/pdf",
            is_image: false,
          },
        ],
        events: [],
      }}
      messages={messages}
      copied=""
      onCopy={vi.fn()}
    />,
  );

  const userBody = container.querySelector(
    '[data-role="user"] .message-body',
  ) as HTMLElement;
  const attachBox = userBody.querySelector(".turn-attachments") as HTMLElement;
  const questionEl = within(userBody).getByText("请总结这份 PDF");
  expect(attachBox).toBeTruthy();
  expect(
    Boolean(
      attachBox.compareDocumentPosition(questionEl) &
      Node.DOCUMENT_POSITION_FOLLOWING,
    ),
  ).toBe(true);
  expect(within(attachBox).getByText("snapshot.png")).toBeTruthy();
  expect(within(attachBox).getByText("512 B")).toBeTruthy();
  expect(within(attachBox).getByText(longName).getAttribute("title")).toBe(
    longName,
  );
  expect(within(attachBox).getByText("1.0 MB")).toBeTruthy();
  expect(attachBox.querySelector(".anticon-picture")).toBeTruthy();
  expect(attachBox.querySelector(".anticon-file")).toBeTruthy();
});
