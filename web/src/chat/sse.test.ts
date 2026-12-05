// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { copyText } from "./sse";

const originalExecCommand = Object.getOwnPropertyDescriptor(
  document,
  "execCommand",
);

function installFallbackCopy(execCommandResult = true) {
  const data = new Map<string, string>();
  const clipboardData = {
    setData: (type: string, value: string) => {
      data.set(type, value);
    },
    getData: (type: string) => data.get(type) ?? "",
  };
  let textareaReadOnly: boolean | undefined;
  const execCommand = vi.fn(() => {
    textareaReadOnly = (document.activeElement as HTMLTextAreaElement).readOnly;
    const event = new Event("copy", { bubbles: true, cancelable: true });
    Object.defineProperty(event, "clipboardData", { value: clipboardData });
    document.dispatchEvent(event);
    return execCommandResult;
  });
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    value: execCommand,
  });
  return { clipboardData, execCommand, wasReadOnly: () => textareaReadOnly };
}

function setClipboard(value: unknown) {
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value,
  });
}

beforeEach(() => {
  setClipboard(undefined);
});

afterEach(() => {
  vi.restoreAllMocks();
  setClipboard(undefined);
  if (originalExecCommand) {
    Object.defineProperty(document, "execCommand", originalExecCommand);
  } else {
    delete (document as unknown as Record<string, unknown>).execCommand;
  }
});

describe("copyText", () => {
  test("verifies an async clipboard write by reading back matching text", async () => {
    let clipboardValue = "";
    setClipboard({
      writeText: async (value: string) => {
        clipboardValue = value;
      },
      readText: async () => clipboardValue,
    });
    await expect(copyText("secure value")).resolves.toEqual({ verified: true });
  });

  test("returns an unverified result when async write has no read API", async () => {
    setClipboard({ writeText: async () => undefined });
    await expect(copyText("value")).resolves.toEqual({ verified: false });
  });

  test("rejects when an async clipboard write reads back different text", async () => {
    setClipboard({
      writeText: async () => undefined,
      readText: async () => "different value",
    });
    await expect(copyText("expected value")).rejects.toThrow(
      "Copy verification failed",
    );
  });

  test("reports the textarea fallback as success when the clipboard API is unavailable", async () => {
    const { clipboardData, execCommand, wasReadOnly } = installFallbackCopy();
    await expect(copyText("fallback value")).resolves.toEqual({
      verified: true,
    });
    expect(execCommand).toHaveBeenCalledWith("copy");
    expect(clipboardData.getData("text/plain")).toBe("fallback value");
    expect(wasReadOnly()).toBe(false);
  });

  test("rejects when the copy command reports failure", async () => {
    const { execCommand } = installFallbackCopy(false);
    await expect(copyText("value")).rejects.toThrow("Copy failed");
    expect(execCommand).toHaveBeenCalledWith("copy");
  });

  test("rejects without executing the fallback when the document lacks focus", async () => {
    const { execCommand } = installFallbackCopy();
    vi.spyOn(document, "hasFocus").mockReturnValue(false);
    await expect(copyText("value")).rejects.toThrow("Copy failed");
    expect(execCommand).not.toHaveBeenCalled();
  });

  test("reports a matching readback after the textarea fallback as verified", async () => {
    const { clipboardData } = installFallbackCopy();
    setClipboard({ readText: async () => clipboardData.getData("text/plain") });
    await expect(copyText("fallback value")).resolves.toEqual({
      verified: true,
    });
  });

  test("rejects when the copy command does not produce a copy event", async () => {
    const execCommand = vi.fn(() => true);
    Object.defineProperty(document, "execCommand", {
      configurable: true,
      value: execCommand,
    });
    await expect(copyText("value")).rejects.toThrow("Copy failed");
  });

  test("rejects when reading the clipboard back returns different text", async () => {
    const writeText = vi.fn(async () => {
      throw new Error("denied");
    });
    const readText = vi.fn(async () => "different value");
    setClipboard({ writeText, readText });
    installFallbackCopy();
    await expect(copyText("expected value")).rejects.toThrow(
      "Copy verification failed",
    );
    expect(readText).toHaveBeenCalled();
  });

  test("reports an unverified result when an async write succeeds but reading the clipboard is denied", async () => {
    const writeText = vi.fn(async () => {
      return undefined;
    });
    const readText = vi.fn(async () => {
      throw new Error("read denied");
    });
    setClipboard({ writeText, readText });
    await expect(copyText("expected value")).resolves.toEqual({
      verified: false,
    });
    expect(writeText).toHaveBeenCalledWith("expected value");
  });

  test("reports a fallback copy as success when reading the clipboard is denied", async () => {
    const writeText = vi.fn(async () => {
      throw new Error("denied");
    });
    const readText = vi.fn(async () => {
      throw new Error("read denied");
    });
    setClipboard({ writeText, readText });
    const { execCommand } = installFallbackCopy();
    await expect(copyText("expected value")).resolves.toEqual({
      verified: true,
    });
    expect(execCommand).toHaveBeenCalledWith("copy");
  });

  test("rejects when the copy command throws", async () => {
    Object.defineProperty(document, "execCommand", {
      configurable: true,
      value: vi.fn(() => {
        throw new Error("exec denied");
      }),
    });
    await expect(copyText("value")).rejects.toThrow("exec denied");
  });
});
