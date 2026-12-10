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
import { McpAccessPage } from "./McpAccessPage";
import { getMessages } from "./i18n";

const originalCreateObjectURL = URL.createObjectURL;
const originalRevokeObjectURL = URL.revokeObjectURL;
const originalExecCommand = Object.getOwnPropertyDescriptor(
  document,
  "execCommand",
);

function copyEventExecCommand(result = true) {
  return vi.fn(() => {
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
}

beforeEach(() => {
  history.replaceState(null, "", "/mcp-access");
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: vi.fn((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  if (originalCreateObjectURL) URL.createObjectURL = originalCreateObjectURL;
  else delete (URL as Partial<typeof URL>).createObjectURL;
  if (originalRevokeObjectURL) URL.revokeObjectURL = originalRevokeObjectURL;
  else delete (URL as Partial<typeof URL>).revokeObjectURL;
  if (originalExecCommand) {
    Object.defineProperty(document, "execCommand", originalExecCommand);
  } else {
    delete (document as unknown as Record<string, unknown>).execCommand;
  }
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: undefined,
  });
});

test("renders masked token, copies secrets, and updates both client examples", async () => {
  let clipboardValue = "";
  const writeText = vi.fn(async (value: string) => {
    clipboardValue = value;
  });
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText, readText: async () => clipboardValue },
  });
  const token = "personal-token-value";
  render(<McpAccessPage token={token} messages={getMessages("zh")} />);

  const url = screen.getByLabelText("MCP 连接地址") as HTMLInputElement;
  expect(url.value).toBe(`${window.location.origin}/mcp/`);
  expect(
    within(screen.getByLabelText("当前用户令牌")).queryByText(token),
  ).toBeNull();
  expect(screen.getByLabelText("Claude Code 命令").textContent).not.toContain(
    token,
  );

  fireEvent.click(screen.getByRole("button", { name: "显示令牌" }));
  expect(
    within(screen.getByLabelText("当前用户令牌")).getByText(token),
  ).toBeTruthy();
  expect(screen.getByLabelText("Claude Code 命令").textContent).toContain(
    token,
  );

  fireEvent.click(screen.getByRole("button", { name: "复制令牌" }));
  await waitFor(() => expect(writeText).toHaveBeenCalledWith(token));
  expect(await screen.findByText("令牌已复制")).toBeTruthy();

  fireEvent.change(url, {
    target: { value: "https://data.example.test/mcp/" },
  });
  expect(screen.getByLabelText("Claude Code 命令").textContent).toContain(
    "claude mcp add --transport http semantica-dataagent https://data.example.test/mcp/",
  );
  expect(screen.getByLabelText("Codex config.toml").textContent).toContain(
    'url = "https://data.example.test/mcp/"',
  );
  fireEvent.click(
    screen.getByRole("button", { name: "复制 Claude Code 命令" }),
  );
  await waitFor(() =>
    expect(writeText).toHaveBeenCalledWith(
      'claude mcp add --transport http semantica-dataagent https://data.example.test/mcp/ --header "Authorization: Bearer personal-token-value"',
    ),
  );
  fireEvent.click(screen.getByRole("button", { name: "复制 Codex 配置" }));
  await waitFor(() =>
    expect(writeText).toHaveBeenCalledWith(
      '[mcp_servers.semantica-dataagent]\nurl = "https://data.example.test/mcp/"\nhttp_headers = { "Authorization" = "Bearer personal-token-value" }',
    ),
  );
}, 15_000);

test("reports a token copy as successful when the fallback copy command succeeds", async () => {
  const execCommand = copyEventExecCommand();
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    value: execCommand,
  });
  render(<McpAccessPage token="fallback-token" messages={getMessages("en")} />);
  fireEvent.click(screen.getByRole("button", { name: "Copy token" }));
  await waitFor(() => expect(execCommand).toHaveBeenCalledWith("copy"));
  expect(await screen.findByText("Token copied")).toBeTruthy();
  expect(
    screen.queryByText("Could not verify copying. Please copy manually."),
  ).toBeNull();
});

test("shows a copy failure in the textarea fallback", async () => {
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    value: vi.fn(() => false),
  });
  render(
    <McpAccessPage token="{{SECRET_f4nnwj1o}}" messages={getMessages("en")} />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Copy token" }));
  expect(
    await screen.findByText("Copy failed; select the text manually"),
  ).toBeTruthy();
});

test("downloads the authenticated skill using the attachment filename", async () => {
  const fetcher = vi.fn(
    async () =>
      new Response("# skill", {
        status: 200,
        headers: {
          "Content-Disposition":
            'attachment; filename="dataagent-retrieval-SKILL.md"',
        },
      }),
  );
  vi.stubGlobal("fetch", fetcher);
  Object.defineProperty(URL, "createObjectURL", {
    configurable: true,
    value: vi.fn(() => "blob:skill"),
  });
  Object.defineProperty(URL, "revokeObjectURL", {
    configurable: true,
    value: vi.fn(),
  });
  let downloaded = "";
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
    this: HTMLAnchorElement,
  ) {
    downloaded = this.download;
  });

  render(<McpAccessPage token="secret" messages={getMessages("en")} />);
  fireEvent.click(
    screen.getByRole("button", { name: "Download retrieval skill" }),
  );

  await waitFor(() =>
    expect(fetcher).toHaveBeenCalledWith("/api/v1/skill", {
      headers: { Authorization: "Bearer secret" },
    }),
  );
  await waitFor(() => expect(downloaded).toBe("dataagent-retrieval-SKILL.md"));
  expect(URL.createObjectURL).toHaveBeenCalledWith(expect.any(Blob));
  expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:skill");
});

test("generates, rotates, and revokes 1:1 personal SA in session mode and populates Cursor/Claude/Codex", async () => {
  let activeSa: {
    configured: boolean;
    id?: string;
    masked_preview?: string;
    created_at?: string;
    last_used_at?: string | null;
  } = { configured: false };
  const fetcher = vi.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/me/sa" && (!init?.method || init.method === "GET")) {
        return new Response(JSON.stringify(activeSa), { status: 200 });
      }
      if (url === "/api/v1/me/sa" && init?.method === "POST") {
        activeSa = {
          configured: true,
          id: "sa-1",
          masked_preview: "sda_sa_12345...cret",
          created_at: "2026-12-07T10:00:00Z",
          last_used_at: null,
        };
        return new Response(
          JSON.stringify({ ...activeSa, token: "sda_sa_1234567890secret" }),
          { status: 201 },
        );
      }
      if (url === "/api/v1/me/sa" && init?.method === "DELETE") {
        activeSa = { configured: false };
        return new Response(null, { status: 204 });
      }
      return new Response(null, { status: 404 });
    },
  );
  vi.stubGlobal("fetch", fetcher);

  render(
    <McpAccessPage
      token="sda_sess_web_only"
      authMethod="session"
      messages={getMessages("zh")}
    />,
  );

  // Web session token must never be exposed in MCP commands.
  expect(screen.getByLabelText("Claude Code 命令").textContent).toContain(
    "<YOUR_MCP_SA_TOKEN>",
  );
  expect(screen.getByLabelText("Cursor mcp.json").textContent).toContain(
    "<YOUR_MCP_SA_TOKEN>",
  );
  expect(screen.getByLabelText("Claude Code 命令").textContent).not.toContain(
    "sda_sess_web_only",
  );

  fireEvent.click(screen.getByRole("button", { name: "生成个人 SA" }));

  expect(
    await screen.findByText(/个人 SA 已生成，请立即复制保存/),
  ).toBeTruthy();
  expect(screen.getByLabelText("Claude Code 命令").textContent).toContain(
    "sda_sa_1234567890secret",
  );
  expect(screen.getByLabelText("Cursor mcp.json").textContent).toContain(
    "sda_sa_1234567890secret",
  );
  expect(await screen.findByText("sda_sa_12345...cret")).toBeTruthy();

  fireEvent.click(screen.getByRole("button", { name: "吊销 SA" }));
  expect(await screen.findByText("个人 SA 已吊销")).toBeTruthy();
});
