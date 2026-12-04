/// <reference types="node" />
// @vitest-environment jsdom
import { expect, test, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { getMessages } from "../i18n";
import { conversationRow, json, setupChatTestEnv } from "./testUtils";
import { useConversations } from "./useConversations";

setupChatTestEnv();

function deferred<T>() {
  let resolve: (value: T) => void = () => {};
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

test("迟到的旧列表响应不会覆盖较新的刷新", async () => {
  const messages = getMessages("zh");
  const oldRow = conversationRow("conv-old", "旧会话");
  const newRow = conversationRow("conv-new", "新问题");
  const staleList = deferred<Response>();
  let listCalls = 0;
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/api/v1/conversations") {
      listCalls += 1;
      return listCalls === 1 ? staleList.promise : json([newRow, oldRow]);
    }
    if (url === "/api/v1/conversations?archived=true") return json([]);
    return new Response("", { status: 404 });
  });
  vi.stubGlobal("fetch", fetcher);
  const onError = vi.fn();
  const { result } = renderHook(() =>
    useConversations({
      token: "token",
      messages,
      settingsOnly: false,
      refreshKey: 0,
      currentConversationId: "",
      onNewConversation: vi.fn(),
      onError,
    }),
  );

  await waitFor(() => expect(listCalls).toBe(1));
  await act(async () => {
    await result.current.refreshConversations();
  });
  expect(result.current.conversations).toEqual([newRow, oldRow]);

  await act(async () => {
    staleList.resolve(json([oldRow]));
    await staleList.promise;
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(result.current.conversations).toEqual([newRow, oldRow]);
  expect(onError).not.toHaveBeenCalled();
});
