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
  const execCommand = vi.fn(() => {
    const event = new Event("copy", { bubbles: true, cancelable: true });
    Object.defineProperty(event, "clipboardData", { value: clipboardData });
    document.dispatchEvent(event);
    return execCommandResult;
  });
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    value: execCommand,
  });
  return { clipboardData, execCommand };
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
  test("uses the async clipboard API in a secure context", async () => {
    const writeText = vi.fn(async () => undefined);
    setClipboard({ writeText });
    await copyText("secure value");
    expect(writeText).toHaveBeenCalledWith("secure value");
  });

  test("uses a verified textarea fallback when the clipboard API is unavailable", async () => {
    const { clipboardData, execCommand } = installFallbackCopy();
    await copyText("fallback value");
    expect(execCommand).toHaveBeenCalledWith("copy");
    expect(clipboardData.getData("text/plain")).toBe("fallback value");
  });

  test("rejects when the copy command reports failure", async () => {
    const { execCommand } = installFallbackCopy(false);
    await expect(copyText("value")).rejects.toThrow("Copy failed");
    expect(execCommand).toHaveBeenCalledWith("copy");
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

  test("accepts a successful copy even when reading the clipboard is denied", async () => {
    const writeText = vi.fn(async () => {
      throw new Error("denied");
    });
    const readText = vi.fn(async () => {
      throw new Error("read denied");
    });
    setClipboard({ writeText, readText });
    installFallbackCopy();
    await expect(copyText("expected value")).resolves.toBeUndefined();
  });
});
