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
import { Composer } from "./Composer";
import { getMessages } from "../i18n";
import {
  conversationFetcher,
  conversationRow,
  chooseComposerOption,
  composerSelectDisabled,
  composerSelectText,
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

const longDescription =
  "面向超长上下文与复杂取数的推理模型，支持多轮澄清、SQL 校验、结果解释和表格归纳；" +
  "在高峰期可能比普通模型更慢，建议只在复杂问题上选择这个模型，普通问数继续使用默认模型即可。";

const effortProvider = {
  ...provider,
  models: ["model-full", "model-partial", "model-none"],
  model_capabilities: {
    "model-full": {
      description: longDescription,
      vision: false,
      effort_levels: ["low", "medium", "high", "extra", "max"],
    },
    "model-partial": {
      description: "只支持部分强度",
      vision: false,
      effort_levels: ["low", "high"],
    },
    "model-none": {
      description: "",
      vision: false,
      effort_levels: [],
    },
  },
};

const effortAgents = [
  {
    id: "pi",
    name: "pi",
    available: true,
    effort_levels: ["low", "medium", "high", "extra", "max"],
  },
  {
    id: "claude",
    name: "Claude",
    available: true,
    effort_levels: ["low", "medium", "high", "extra", "max"],
  },
  {
    id: "codex",
    name: "Codex",
    available: true,
    effort_levels: ["low", "medium", "high", "extra", "max"],
  },
  {
    id: "limited",
    name: "Limited",
    available: true,
    effort_levels: ["low", "high"],
  },
];

function effortFetcher(onAsk?: (body: Record<string, unknown>) => void) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url === "/api/v1/agents") return json(effortAgents);
    if (url === "/api/v1/providers") return json([effortProvider]);
    if (url === "/api/v1/conversations") return json([]);
    if (url === "/api/v1/assistant-defaults")
      return json({
        assistant_agent: "pi",
        assistant_provider_id: effortProvider.id,
        assistant_model: "model-full",
      });
    if (url === "/api/v1/conversations/ask" && init?.method === "POST") {
      onAsk?.(JSON.parse(String(init.body)) as Record<string, unknown>);
      return new Response(sse, {
        headers: { "Content-Type": "text/event-stream" },
      });
    }
    return new Response("", { status: 404 });
  });
}

async function openComposerSelect(label: string) {
  fireEvent.mouseDown(screen.getByLabelText(label));
  await waitFor(() => {
    const dropdown = Array.from(
      document.querySelectorAll(".ant-select-dropdown"),
    ).find(
      (element) =>
        !element.classList.contains("ant-select-dropdown-hidden") &&
        !element.className.includes("-leave"),
    );
    expect(dropdown?.querySelector('[role="option"]')).toBeTruthy();
  });
}

function visibleComposerDropdown() {
  return Array.from(document.querySelectorAll(".ant-select-dropdown")).find(
    (element) =>
      !element.classList.contains("ant-select-dropdown-hidden") &&
      !element.className.includes("-leave"),
  );
}

function optionDisabled(text: string) {
  const dropdown = Array.from(
    document.querySelectorAll(".ant-select-dropdown"),
  ).find(
    (element) =>
      !element.classList.contains("ant-select-dropdown-hidden") &&
      !element.className.includes("-leave"),
  );
  const option = Array.from(
    dropdown?.querySelectorAll('[role="option"]') ?? [],
  ).find((element) => new RegExp(text).test(element.textContent ?? ""));
  expect(option).toBeTruthy();
  return (
    option?.getAttribute("aria-disabled") === "true" ||
    option?.classList.contains("ant-select-item-option-disabled") === true
  );
}

test("思考强度默认中并在提问请求里携带", async () => {
  let askBody: Record<string, unknown> = {};
  vi.stubGlobal(
    "fetch",
    effortFetcher((body) => (askBody = body)),
  );
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

  await screen.findByLabelText("思考强度");
  expect(composerSelectText("思考强度")).toBe("中（推荐）");

  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "订单在哪里？" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));
  await waitFor(() => expect(askBody.question).toBe("订单在哪里？"));
  expect(askBody.effort).toBe("medium");
});

test("模型没有档位时不显示思考强度，有档位时置灰不支持的档位", async () => {
  vi.stubGlobal("fetch", effortFetcher());
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

  await screen.findByLabelText("思考强度");
  await chooseComposerOption("模型", /^model-none/);
  await waitFor(() => expect(screen.queryByLabelText("思考强度")).toBeNull());

  await chooseComposerOption("模型", /^model-partial/);
  await screen.findByLabelText("思考强度");
  expect(composerSelectText("思考强度")).toBe("默认");
  await openComposerSelect("思考强度");
  expect(optionDisabled("中（推荐）")).toBe(true);
  expect(optionDisabled("超高")).toBe(true);
  expect(optionDisabled("低")).toBe(false);
  expect(optionDisabled("高")).toBe(false);
});

test.each(["claude", "codex"])(
  "切换到 %s 后使用该 agent 支持的档位",
  async (agent) => {
    vi.stubGlobal("fetch", effortFetcher());
    render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

    await screen.findByLabelText("思考强度");
    fireEvent.change(screen.getByLabelText("Agent"), {
      target: { value: agent },
    });
    await openComposerSelect("思考强度");
    for (const label of ["低", "中（推荐）", "高", "超高", "最高"]) {
      expect(optionDisabled(label)).toBe(false);
    }
  },
);

test("切换 agent 后不支持的档位一起置灰", async () => {
  vi.stubGlobal("fetch", effortFetcher());
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

  await screen.findByLabelText("思考强度");
  fireEvent.change(screen.getByLabelText("Agent"), {
    target: { value: "limited" },
  });
  await openComposerSelect("思考强度");
  expect(optionDisabled("低")).toBe(false);
  expect(optionDisabled("高")).toBe(false);
  for (const label of ["中（推荐）", "超高", "最高"]) {
    expect(optionDisabled(label)).toBe(true);
  }
});

test("最高档在下拉里提示用量更大，长模型说明可悬停看全文", async () => {
  vi.stubGlobal("fetch", effortFetcher());
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

  await screen.findByLabelText("思考强度");
  await openComposerSelect("思考强度");
  expect(screen.getByText("用量更大")).toBeTruthy();

  await openComposerSelect("模型");
  const descriptions = screen.getAllByText(longDescription);
  expect(descriptions[0].getAttribute("title")).toBe(longDescription);
  expect(descriptions[0].className).toContain("model-option-description");
});

test("切换模型和强度后提问使用新的强度", async () => {
  let askBody: Record<string, unknown> = {};
  vi.stubGlobal(
    "fetch",
    effortFetcher((body) => (askBody = body)),
  );
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

  await screen.findByLabelText("思考强度");
  await chooseComposerOption("思考强度", /^高/);
  expect(composerSelectText("思考强度")).toBe("高");
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "继续追问" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));
  await waitFor(() => expect(askBody.question).toBe("继续追问"));
  expect(askBody.effort).toBe("high");
});

test("模型与思考强度弹层高于示例区且背景不透明", async () => {
  vi.stubGlobal("fetch", effortFetcher());
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

  await screen.findByLabelText("思考强度");
  const popupCss = cssDeclarations(
    ".ant-select-dropdown.composer-select-dropdown",
  );
  const popupZIndex = Number(/z-index:\s*(\d+)/.exec(popupCss)?.[1]);
  expect(popupZIndex).toBeGreaterThan(0);
  expect(cssDeclarations(".chat-examples")).not.toContain("z-index");
  expect(popupCss).toContain("background: var(--panel)");
  expect(
    cssDeclarations(
      ".ant-select-dropdown.composer-select-dropdown:not(.ant-slide-up-leave):not(.ant-slide-down-leave)",
    ),
  ).toContain("opacity: 1 !important");

  for (const label of ["模型", "思考强度"]) {
    await openComposerSelect(label);
    const dropdown = visibleComposerDropdown();
    expect(dropdown?.classList.contains("composer-select-dropdown")).toBe(true);
    expect(document.querySelector(".chat-examples")).toBeTruthy();
    fireEvent.mouseDown(document.body);
    await waitFor(() => expect(visibleComposerDropdown()).toBeUndefined());
  }
});

test("新会话发送所选 agent 与模型且仅锁定 agent", async () => {
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([
          { id: "pi", name: "pi", available: true },
          { id: "claude", name: "Claude", available: true },
        ]);
      if (url === "/api/v1/providers")
        return json([{ ...provider, models: ["model-a", "model-b"] }]);
      if (url === "/api/v1/conversations") return json([]);
      if (url === "/api/v1/assistant-defaults")
        return json({
          assistant_agent: "pi",
          assistant_provider_id: provider.id,
          assistant_model: "model-a",
        });
      if (url === "/api/v1/conversations/ask" && init?.method === "POST")
        return new Response(sse, {
          headers: { "Content-Type": "text/event-stream" },
        });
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
  await screen.findByRole("option", { name: "Claude" });
  fireEvent.change(screen.getByLabelText("Agent"), {
    target: { value: "claude" },
  });
  await chooseComposerOption("模型", /^model-b/);
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "订单在哪里？" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));
  await waitFor(() =>
    expect(
      fetcher.mock.calls.some(
        ([url]) => String(url) === "/api/v1/conversations/ask",
      ),
    ).toBe(true),
  );
  const call = fetcher.mock.calls.find(
    ([url]) => String(url) === "/api/v1/conversations/ask",
  );
  expect(JSON.parse(String(call?.[1]?.body))).toMatchObject({
    agent: "claude",
    provider_id: provider.id,
    model: "model-b",
  });
  await waitFor(() =>
    expect((screen.getByLabelText("Agent") as HTMLSelectElement).disabled).toBe(
      true,
    ),
  );
  expect(composerSelectDisabled("模型")).toBe(false);
  expect(
    (screen.getByLabelText("Provider") as HTMLSelectElement).disabled,
  ).toBe(false);
});

test("对话中可切换 provider 与模型并在下一条消息使用", async () => {
  const messages = getMessages("zh");
  const second = {
    ...provider,
    id: "provider-2",
    name: "Second gateway",
    models: ["model-b", "model-c"],
  };
  const row = conversationRow("conv-1", "订单分析");
  let askBody = "";
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider, second]);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === "/api/v1/conversations") return json([row]);
      if (url === "/api/v1/assistant-defaults") return json({});
      if (url === "/api/v1/conversations/conv-1")
        return json({ ...row, turns: [] });
      if (url === "/api/v1/conversations/ask" && init?.method === "POST") {
        askBody = String(init.body);
        return new Response(sse, {
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      return new Response("", { status: 404 });
    },
  );
  vi.stubGlobal("fetch", fetcher);
  render(<ChatPage token="token" role="user" messages={messages} />);
  await screen.findByRole("button", { name: "订单分析" });
  fireEvent.click(screen.getByRole("button", { name: "订单分析" }));
  await waitFor(() =>
    expect(
      (screen.getByLabelText(messages.askProvider) as HTMLSelectElement).value,
    ).toBe(provider.id),
  );
  const agent = screen.getByLabelText(messages.askAgent) as HTMLSelectElement;
  expect(agent.disabled).toBe(true);
  expect(agent.title).toBe(messages.agentLockedHint);
  expect(screen.queryByText(messages.agentLockedHint)).toBeNull();
  fireEvent.change(screen.getByLabelText(messages.askProvider), {
    target: { value: second.id },
  });
  expect(composerSelectText(messages.askModel)).toBe("model-b");
  await chooseComposerOption(messages.askModel, /^model-c/);
  expect(
    await screen.findByText(
      messages.nextMessageModel.replace("{model}", "model-c"),
    ),
  ).toBeTruthy();
  fireEvent.change(screen.getByLabelText(messages.askQuestion), {
    target: { value: "继续追问" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));
  await waitFor(() => expect(askBody).not.toBe(""));
  expect(JSON.parse(askBody)).toMatchObject({
    question: "继续追问",
    conversation_id: "conv-1",
    agent: "pi",
    provider_id: second.id,
    model: "model-c",
  });
  expect(
    (screen.getByLabelText(messages.askProvider) as HTMLSelectElement).disabled,
  ).toBe(false);
  expect(composerSelectDisabled(messages.askModel)).toBe(false);
});

test("新会话切换 agent 时使用该 agent 的 provider 和默认模型", async () => {
  const second = {
    ...provider,
    id: "provider-2",
    name: "Second",
    models: ["model-b"],
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([
          { id: "pi", name: "pi", available: true },
          { id: "claude", name: "Claude", available: true },
        ]);
      if (url === "/api/v1/providers") return json([provider, second]);
      if (url === "/api/v1/conversations") return json([]);
      if (url === "/api/v1/assistant-defaults")
        return json({
          assistant_agent: "pi",
          assistant_agent_profiles: JSON.stringify({
            claude: {
              providers: [second.id],
              default_provider: second.id,
              default_model: "model-b",
            },
          }),
        });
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
  await screen.findByRole("option", { name: "Claude" });
  await waitFor(() =>
    expect(screen.getByRole("option", { name: "Second" })).toBeTruthy(),
  );
  fireEvent.change(screen.getByLabelText("Agent"), {
    target: { value: "claude" },
  });
  expect((screen.getByLabelText("Provider") as HTMLSelectElement).value).toBe(
    "provider-2",
  );
  expect(composerSelectText("模型")).toBe("model-b");
  expect(screen.queryByRole("option", { name: "Local gateway" })).toBeNull();
});

test("新建会话不会恢复不允许使用的默认 provider", async () => {
  const second = {
    ...provider,
    id: "provider-2",
    name: "Second",
    models: ["model-b"],
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider, second]);
      if (url === "/api/v1/conversations") return json([]);
      if (url === "/api/v1/assistant-defaults")
        return json({
          assistant_agent: "pi",
          assistant_provider_id: provider.id,
          assistant_model: provider.models[0],
          assistant_agent_profiles: JSON.stringify({
            pi: {
              providers: [second.id],
              default_provider: "",
              default_model: "",
            },
          }),
        });
      return new Response("", { status: 404 });
    }),
  );
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);
  await waitFor(() =>
    expect((screen.getByLabelText("Provider") as HTMLSelectElement).value).toBe(
      "provider-2",
    ),
  );
  fireEvent.click(screen.getByRole("button", { name: "新对话" }));
  expect((screen.getByLabelText("Provider") as HTMLSelectElement).value).toBe(
    "provider-2",
  );
  expect(composerSelectText("模型")).toBe("model-b");
});

test("示例问题只填入输入框而不发送请求", async () => {
  const fetcher = vi.fn(async (_url: RequestInfo | URL) => json([]));
  vi.stubGlobal("fetch", fetcher);
  const messages = getMessages("zh");
  render(<ChatPage token="token" role="user" messages={messages} />);
  fireEvent.click(
    await screen.findByRole("button", { name: messages.examples[0] }),
  );
  expect(
    (screen.getByLabelText(messages.askQuestion) as HTMLTextAreaElement).value,
  ).toBe(messages.examples[0]);
  expect(
    fetcher.mock.calls.some(
      ([url]) => String(url) === "/api/v1/conversations/ask",
    ),
  ).toBe(false);
});

const attachmentProvider = {
  ...provider,
  models: ["model-vision", "model-text"],
  model_capabilities: {
    "model-vision": {
      description: "",
      vision: true,
      effort_levels: [],
    },
    "model-text": {
      description: "",
      vision: false,
      effort_levels: [],
    },
  },
};

function attachmentFetcher(
  model: string,
  onAsk?: (form: FormData | Record<string, unknown>) => void,
) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url === "/api/v1/agents")
      return json([{ id: "pi", name: "pi", available: true }]);
    if (url === "/api/v1/providers") return json([attachmentProvider]);
    if (url === "/api/v1/conversations") return json([]);
    if (url === "/api/v1/assistant-defaults")
      return json({
        assistant_agent: "pi",
        assistant_provider_id: attachmentProvider.id,
        assistant_model: model,
      });
    if (
      (url === "/api/v1/conversations/ask" ||
        url === "/api/v1/conversations/ask-with-attachments") &&
      init?.method === "POST"
    ) {
      onAsk?.(
        init.body instanceof FormData
          ? init.body
          : (JSON.parse(String(init.body)) as Record<string, unknown>),
      );
      return new Response(sse, {
        headers: { "Content-Type": "text/event-stream" },
      });
    }
    return new Response("", { status: 404 });
  });
}

function attachFile(label: string, file: File) {
  fireEvent.change(screen.getByLabelText(label), {
    target: { files: [file] },
  });
}

function attachFiles(label: string, files: File[]) {
  fireEvent.change(screen.getByLabelText(label), {
    target: { files },
  });
}

function sizedFile(name: string, size: number, type = "text/plain") {
  const file = new File(["x"], name, { type });
  Object.defineProperty(file, "size", { value: size });
  return file;
}

test("添加附件后显示文件名和大小，可删除并以 multipart 发送", async () => {
  let askBody: FormData | Record<string, unknown> | undefined;
  vi.stubGlobal(
    "fetch",
    attachmentFetcher("model-vision", (form) => (askBody = form)),
  );
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

  await screen.findByLabelText("添加文件");
  attachFile(
    "添加文件",
    new File(["hello world"], "report.txt", { type: "text/plain" }),
  );
  const name = await screen.findByText("report.txt");
  const chip = name.closest(".composer-attachment");
  expect(chip?.textContent).toContain("11 B");
  expect(screen.getByLabelText("移除附件 report.txt")).toBeTruthy();

  fireEvent.click(screen.getByLabelText("移除附件 report.txt"));
  expect(screen.queryByText("report.txt")).toBeNull();

  attachFile(
    "添加文件",
    new File(["hello world"], "report.txt", { type: "text/plain" }),
  );
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "看看附件" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));
  await waitFor(() => expect(askBody).toBeTruthy());
  expect(askBody).toBeInstanceOf(FormData);
  const form = askBody as FormData;
  expect(form.get("question")).toBe("看看附件");
  const attachment = form.get("attachments") as File;
  expect(attachment.name).toBe("report.txt");
  expect(await attachment.text()).toBe("hello world");
});

test("模型不支持图片时图片入口置灰并说明原因，其它文件仍可添加", async () => {
  vi.stubGlobal("fetch", attachmentFetcher("model-text"));
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

  const imageButton = await screen.findByLabelText("添加图片");
  expect((imageButton as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(
    screen.getByRole("button", { name: getMessages("zh").composerMore }),
  );
  expect(screen.getByText("当前模型不支持图片")).toBeTruthy();
  expect((screen.getByLabelText("添加文件") as HTMLInputElement).disabled).toBe(
    false,
  );
});

test("超过单个附件 20MB 时在发送前提示并拒绝", async () => {
  vi.stubGlobal("fetch", attachmentFetcher("model-vision"));
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

  await screen.findByLabelText("添加文件");
  const huge = new File(["x"], "huge.bin", {
    type: "application/octet-stream",
  });
  Object.defineProperty(huge, "size", { value: 20 * 1024 * 1024 + 1 });
  attachFile("添加文件", huge);

  expect(await screen.findByText(/超过单个附件 20MB/)).toBeTruthy();
  expect(screen.queryByText("huge.bin")).toBeNull();
});

test("图片附件显示缩略图", async () => {
  vi.stubGlobal("fetch", attachmentFetcher("model-vision"));
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

  await screen.findByLabelText("添加文件");
  attachFile(
    "添加文件",
    new File([new Uint8Array([137, 80, 78, 71])], "chart.png", {
      type: "image/png",
    }),
  );
  const thumbnail = await screen.findByRole("img", { name: "chart.png" });
  expect(thumbnail.getAttribute("src")).toBeTruthy();
});

test("附件数量刚好 10 个通过，第 11 个在发送前被拒", async () => {
  vi.stubGlobal("fetch", attachmentFetcher("model-vision"));
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

  await screen.findByLabelText("添加文件");
  attachFiles(
    "添加文件",
    Array.from({ length: 10 }, (_, index) => sizedFile(`file-${index}.txt`, 1)),
  );
  await waitFor(() =>
    expect(document.querySelectorAll(".composer-attachment")).toHaveLength(10),
  );

  attachFiles("添加文件", [sizedFile("file-10.txt", 1)]);
  expect(await screen.findByText("一次最多添加 10 个附件")).toBeTruthy();
  expect(document.querySelectorAll(".composer-attachment")).toHaveLength(10);
});

test("单个与总量刚好到上限通过，超 1 字节在发送前被拒", async () => {
  vi.stubGlobal("fetch", attachmentFetcher("model-vision"));
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

  await screen.findByLabelText("添加文件");
  attachFile("添加文件", sizedFile("twenty.bin", 20 * 1024 * 1024));
  await screen.findByText("twenty.bin");
  attachFiles("添加文件", [
    sizedFile("twenty-more.bin", 20 * 1024 * 1024),
    sizedFile("ten.bin", 10 * 1024 * 1024),
  ]);
  await waitFor(() =>
    expect(document.querySelectorAll(".composer-attachment")).toHaveLength(3),
  );

  attachFile("添加文件", sizedFile("one-byte.bin", 1));
  expect(
    await screen.findByText("一条消息的附件总大小不能超过 50MB"),
  ).toBeTruthy();
  expect(document.querySelectorAll(".composer-attachment")).toHaveLength(3);
});

test("模型不支持图片时通过添加文件入口选图片也会提示", async () => {
  vi.stubGlobal("fetch", attachmentFetcher("model-text"));
  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

  await screen.findByLabelText("添加文件");
  attachFile(
    "添加文件",
    new File([new Uint8Array([137, 80, 78, 71])], "chart.png", {
      type: "image/png",
    }),
  );
  expect(await screen.findByText(/请更换支持图片的模型/)).toBeTruthy();
  expect(screen.queryByText("chart.png")).toBeNull();
});

test("点击输入区 + 菜单可添加附件或切换项目，点击外部自动收起", async () => {
  const messages = getMessages("zh");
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
      id: "docs",
      name: "规范文档",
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
      if (url === "/api/v1/agents")
        return json([{ id: "pi", name: "pi", available: true }]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([]);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === "/api/v1/assistant-defaults")
        return json({
          assistant_agent: "pi",
          assistant_provider_id: provider.id,
          assistant_model: provider.models[0],
        });
      return new Response("", { status: 404 });
    }),
  );

  const { container } = render(
    <ChatPage token="token" role="user" messages={messages} />,
  );

  const plusBtn = await screen.findByRole("button", {
    name: messages.composerMore,
  });
  fireEvent.click(plusBtn);
  expect(container.querySelector(".composer-plus-menu")).toBeTruthy();

  fireEvent.click(screen.getByRole("menuitem", { name: "规范文档" }));
  expect(container.querySelector(".composer-plus-menu")).toBeNull();
  expect(container.querySelector(".composer-project-chip")?.textContent).toBe(
    "规范文档",
  );

  fireEvent.click(plusBtn);
  expect(container.querySelector(".composer-plus-menu")).toBeTruthy();
  fireEvent.mouseDown(document.body);
  expect(container.querySelector(".composer-plus-menu")).toBeNull();
});

test("输入 / 候选、键盘与点击选择 Skill、结构化提交及普通斜杠文本保持不变", async () => {
  const messages = getMessages("zh");
  const askCalls: Record<string, unknown>[] = [];
  const skills = [
    {
      name: "dataagent-retrieval",
      description: "内置数仓检索能力",
      project_types: ["warehouse"],
      projects: [],
      secrets: [],
      dependencies: [],
      trust_warning: null,
      source: "builtin",
      protected: true,
      enabled: true,
      configured_secrets: [],
      missing_secrets: [],
      ready: true,
    },
    {
      name: "jira-helper",
      description: "查询 Jira 工单状态",
      project_types: ["warehouse"],
      projects: ["default"],
      secrets: ["JIRA_TOKEN"],
      dependencies: [],
      trust_warning: "untrusted",
      source: "upload",
      protected: false,
      enabled: true,
      configured_secrets: ["JIRA_TOKEN"],
      missing_secrets: [],
      ready: true,
    },
  ];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([
          { id: "pi", name: "pi", available: true, supports_skills: true },
          {
            id: "legacy-agent",
            name: "legacy-agent",
            available: true,
            supports_skills: false,
          },
        ]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([]);
      if (url === "/api/v1/assistant-defaults")
        return json({
          assistant_agent: "pi",
          assistant_provider_id: provider.id,
          assistant_model: provider.models[0],
        });
      if (url.startsWith("/api/v1/skills/available")) return json(skills);
      if (url === "/api/v1/conversations/ask" && init?.method === "POST") {
        askCalls.push(JSON.parse(String(init.body)) as Record<string, unknown>);
        return new Response(sse, {
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      return new Response("", { status: 404 });
    }),
  );

  render(<ChatPage token="token" role="user" messages={messages} />);

  const textarea = (await screen.findByLabelText(
    "问题",
  )) as HTMLTextAreaElement;

  // 1. Ordinary slash text must NOT open the Skill popover
  fireEvent.change(textarea, {
    target: { value: "请按 a/b 口径核对 https://a/b" },
  });
  expect(screen.queryByRole("listbox")).toBeNull();

  // 2. Leading "/" opens candidate popover and filters by typing
  fireEvent.change(textarea, { target: { value: "/jira" } });
  const listbox = await screen.findByRole("listbox");
  expect(listbox.textContent).toContain("/jira-helper");
  expect(listbox.textContent).not.toContain("/dataagent-retrieval");

  // 3. Keyboard Enter selects candidate without submitting
  fireEvent.keyDown(textarea, { key: "Enter" });
  expect(screen.queryByRole("listbox")).toBeNull();
  expect(textarea.value).toBe("");
  expect(
    document.querySelector(".composer-selected-skill")?.textContent,
  ).toContain("/jira-helper");
  expect(askCalls).toHaveLength(0);

  // 4. Unsupported runner shows notice and disables send
  fireEvent.change(screen.getByLabelText("Agent"), {
    target: { value: "legacy-agent" },
  });
  expect(await screen.findByText(/不支持调用 Skill/)).toBeTruthy();
  fireEvent.change(textarea, { target: { value: "帮我查工单" } });
  expect(
    (screen.getByRole("button", { name: /提\s*问/ }) as HTMLButtonElement)
      .disabled,
  ).toBe(true);

  // Switch back to pi -> sends structured skill_name
  fireEvent.change(screen.getByLabelText("Agent"), { target: { value: "pi" } });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));
  await waitFor(() => expect(askCalls).toHaveLength(1));
  expect(askCalls[0].skill_name).toBe("jira-helper");
  expect(askCalls[0].question).toBe("帮我查工单");
});

test("缺少个人密钥时提示并阻止发送，融合式输入框去除内层边框", async () => {
  const messages = getMessages("zh");
  const goSettings = vi.fn();
  const skills = [
    {
      name: "needs-key",
      description: "需要个人密钥",
      project_types: ["warehouse"],
      projects: ["default"],
      secrets: ["API_KEY"],
      dependencies: [],
      trust_warning: "untrusted",
      source: "upload",
      protected: false,
      enabled: true,
      configured_secrets: [],
      missing_secrets: ["API_KEY"],
      ready: false,
    },
  ];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/v1/agents")
        return json([
          { id: "pi", name: "pi", available: true, supports_skills: true },
        ]);
      if (url === "/api/v1/providers") return json([provider]);
      if (url === "/api/v1/conversations") return json([]);
      if (url === "/api/v1/assistant-defaults")
        return json({
          assistant_agent: "pi",
          assistant_provider_id: provider.id,
          assistant_model: provider.models[0],
        });
      if (url.startsWith("/api/v1/skills/available")) return json(skills);
      return new Response("", { status: 404 });
    }),
  );

  render(
    <ChatPage
      token="token"
      role="user"
      messages={messages}
      onNavigatePersonalSettings={goSettings}
    />,
  );

  const textarea = await screen.findByLabelText("问题");
  fireEvent.change(textarea, { target: { value: "/" } });
  const listbox = await screen.findByRole("listbox");
  const option = within(listbox).getByRole("option");
  fireEvent.click(option);

  expect(await screen.findByText(/缺少必需的个人密钥（API_KEY）/)).toBeTruthy();
  fireEvent.click(
    screen.getByRole("button", { name: messages.skillsGoPersonalSettings }),
  );
  expect(goSettings).toHaveBeenCalledTimes(1);

  fireEvent.change(textarea, { target: { value: "执行查询" } });
  expect(
    (screen.getByRole("button", { name: /提\s*问/ }) as HTMLButtonElement)
      .disabled,
  ).toBe(true);
  expect(
    document
      .querySelector(".composer-box")
      ?.classList.contains("composer-box--error"),
  ).toBe(true);

  const composerBoxCss = cssDeclarations(".composer-box");
  expect(composerBoxCss).toContain("border-radius: 22px;");
  expect(composerBoxCss).toContain("background: var(--composer-bg);");
});

test("从 assistant-catalog 加载已发布命名 Agent 并按个人默认→公司默认→空缺提示预选，且不显示个人/公司默认操作栏", async () => {
  const catalog = {
    system_default_profile_id: "claude-daily",
    agents: [
      {
        id: "claude-daily",
        name: "Claude · 日常助手",
        runner_id: "claude",
        is_system_default: true,
        default_provider_id: "prov-1",
        default_model: "glm-5.3-flash#claude",
        effort_levels: ["low", "medium", "high"],
        supports_skills: true,
        providers: [
          {
            id: "prov-1",
            name: "公司网关",
            type: "anthropic-messages",
            models: ["glm-5.3-flash#claude", "qwen3.8-flash#claude"],
            model_capabilities: {
              "glm-5.3-flash#claude": {
                description: "",
                vision: false,
                effort_levels: ["low", "medium", "high"],
              },
              "qwen3.8-flash#claude": {
                description: "",
                vision: false,
                effort_levels: ["low", "medium"],
              },
            },
          },
        ],
      },
      {
        id: "claude-longdoc",
        name: "Claude · 长文档",
        runner_id: "claude",
        is_system_default: false,
        default_provider_id: "prov-1",
        default_model: "qwen3.8-flash#claude",
        effort_levels: ["medium", "high"],
        supports_skills: true,
        providers: [
          {
            id: "prov-1",
            name: "公司网关",
            type: "anthropic-messages",
            models: ["qwen3.8-flash#claude"],
            model_capabilities: {},
          },
        ],
      },
      {
        id: "codex-no-default",
        name: "Codex · 无默认",
        runner_id: "codex",
        is_system_default: false,
        default_provider_id: null,
        default_model: null,
        effort_levels: [],
        supports_skills: false,
        providers: [
          {
            id: "prov-2",
            name: "代码网关",
            type: "openai-responses",
            models: ["gpt-6.2-sol#codex"],
            model_capabilities: {},
          },
        ],
      },
    ],
    personal_defaults: {
      "claude-daily": {
        provider_id: "prov-1",
        model: "qwen3.8-flash#claude",
      },
    },
  };

  const calls: { url: string; method?: string; body?: unknown }[] = [];
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      calls.push({
        url,
        method: init?.method,
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
      });
      if (url === "/api/v1/assistant-catalog") return json(catalog);
      if (url === "/api/v1/conversations") return json([]);
      if (url === "/api/v1/conversations?archived=true") return json([]);
      if (url === "/api/v1/projects") return json([]);
      if (
        url === "/api/v1/me/agent-defaults/claude-longdoc" &&
        init?.method === "PUT"
      ) {
        return json({
          agent_profile_id: "claude-longdoc",
          provider_id: "prov-1",
          model: "qwen3.8-flash#claude",
          updated_at: "2026-11-25T00:00:00Z",
        });
      }
      if (
        url === "/api/v1/me/agent-defaults/claude-daily" &&
        init?.method === "DELETE"
      ) {
        return new Response(null, { status: 204 });
      }
      if (url === "/api/v1/conversations/ask" && init?.method === "POST") {
        return new Response(sse, {
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      return new Response("", { status: 404 });
    },
  );
  vi.stubGlobal("fetch", fetcher);

  render(<ChatPage token="token" role="user" messages={getMessages("zh")} />);

  // System default profile is preselected, and personal default overrides company default
  await screen.findByRole("option", { name: "Claude · 日常助手" });
  expect(screen.getByRole("option", { name: "Claude · 长文档" })).toBeTruthy();
  expect((screen.getByLabelText("Agent") as HTMLSelectElement).value).toBe(
    "claude-daily",
  );
  expect(composerSelectText("模型")).toBe("qwen3.8-flash#claude");
  expect(screen.queryByText("个人默认")).toBeNull();
  expect(screen.queryByRole("button", { name: "恢复公司默认" })).toBeNull();
  expect(screen.queryByRole("button", { name: "设为个人默认" })).toBeNull();

  // Switch to another profile sharing the same runner -> preselects company default
  fireEvent.change(screen.getByLabelText("Agent"), {
    target: { value: "claude-longdoc" },
  });
  expect(composerSelectText("模型")).toBe("qwen3.8-flash#claude");

  // Switch to profile with no personal or company default -> prompts explicitly instead of silently picking
  fireEvent.change(screen.getByLabelText("Agent"), {
    target: { value: "codex-no-default" },
  });
  expect(await screen.findByText(/当前 Agent 暂无有效默认模型/)).toBeTruthy();

  // Sending with a manually chosen model includes agent_profile_id + runner_id
  await chooseComposerOption("模型", /^gpt-6\.2-sol#codex/);
  fireEvent.change(screen.getByLabelText("问题"), {
    target: { value: "查订单" },
  });
  fireEvent.click(screen.getByRole("button", { name: /提\s*问/ }));
  await waitFor(() =>
    expect(
      calls.some(
        (c) => c.url === "/api/v1/conversations/ask" && c.method === "POST",
      ),
    ).toBe(true),
  );
  const askCall = calls.find((c) => c.url === "/api/v1/conversations/ask");
  expect(askCall?.body).toMatchObject({
    agent_profile_id: "codex-no-default",
    agent: "codex",
    provider_id: "prov-2",
    model: "gpt-6.2-sol#codex",
  });
});

test("输入框按 Enter 发送消息，按 Alt+Enter 换行不发送", async () => {
  const onAsk = vi.fn((event: { preventDefault: () => void }) => {
    event.preventDefault();
  });
  let value = "第一行";
  const setQuestion = vi.fn((next: string) => {
    value = next;
  });
  const typedProvider = { ...provider, model_capabilities: {} };
  const baseProps = {
    messages: getMessages("zh"),
    setQuestion,
    onAsk,
    resumable: true,
    currentConversationId: "",
    projectArchived: false,
    emptyConversation: true,
    projects: [
      {
        id: "default",
        name: "业务数据",
        status: "active" as const,
        type: "warehouse" as const,
        my_role: "admin" as const,
        created_at: "2026-11-05T00:00:00Z",
      },
    ],
    projectId: "default",
    selectProject: vi.fn(),
    projectLocked: false,
    agents: [
      {
        id: "pi",
        name: "pi",
        available: true,
        effort_levels: [],
        supports_skills: false,
      },
    ],
    agentId: "pi",
    selectAgent: vi.fn(),
    profiles: {},
    providers: [typedProvider],
    providerId: "provider-1",
    selectProvider: vi.fn(),
    model: "model-1",
    activeProvider: typedProvider,
    onModelChange: vi.fn(),
    effort: "" as const,
    effortLevels: [],
    allowedEfforts: [],
    onEffortChange: vi.fn(),
    canAsk: true,
    conversationSelectionChanged: false,
    attachments: [],
    attachmentError: "",
    addAttachments: vi.fn(),
    removeAttachment: vi.fn(),
    visionEnabled: false,
  };

  const { rerender } = render(<Composer {...baseProps} question={value} />);

  const textarea = screen.getByLabelText("问题") as HTMLTextAreaElement;
  textarea.setSelectionRange(value.length, value.length);
  fireEvent.keyDown(textarea, { key: "Enter", altKey: true });
  expect(onAsk).not.toHaveBeenCalled();
  expect(setQuestion).toHaveBeenCalledWith("第一行\n");

  rerender(<Composer {...baseProps} question={"第一行\n第二行"} />);

  fireEvent.keyDown(screen.getByLabelText("问题"), { key: "Enter" });
  expect(onAsk).toHaveBeenCalledTimes(1);
});

test("输入区不显示快捷键提示与 4000 字数上限提示", async () => {
  vi.stubGlobal("fetch", effortFetcher());
  const { container } = render(
    <ChatPage token="token" role="user" messages={getMessages("zh")} />,
  );

  const textarea = await screen.findByLabelText("问题");
  expect(container.querySelector(".composer-hint")).toBeNull();
  expect(screen.queryByText(/Enter 发送 · Shift\+Enter 换行/)).toBeNull();
  expect(screen.queryByText(/\/\s*4000/)).toBeNull();

  fireEvent.change(textarea, { target: { value: "测试问题长度显示" } });
  expect(container.querySelector(".composer-hint")).toBeNull();
  expect(screen.queryByText(/Enter 发送 · Shift\+Enter 换行/)).toBeNull();
  expect(screen.queryByText(/\/\s*4000/)).toBeNull();
});
