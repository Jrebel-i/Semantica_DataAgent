// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";
import { getMessages } from "../i18n";
import { InspectorPanel } from "./InspectorPanel";

const messages = getMessages("zh");

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("InspectorPanel", () => {
  test("shows an explicit empty state before a selection exists", () => {
    render(
      <InspectorPanel
        messages={messages}
        selection={null}
        project="p"
        onNavigate={() => {}}
      />,
    );
    expect(screen.getByText(messages.inspectorNoSelection)).toBeTruthy();
  });

  test("renders source ticks, version, generation and the unwired reason", () => {
    render(
      <InspectorPanel
        messages={messages}
        project="p"
        selection={{
          ref: "concept:retail-orders",
          label: "零售订单",
          kind: "concept",
          rev: "r1",
          generation: "gen-9",
        }}
        onNavigate={() => {}}
      />,
    );
    expect(screen.getByText("零售订单")).toBeTruthy();
    expect(screen.getByText("concept:retail-orders")).toBeTruthy();
    expect(screen.getByText("r1")).toBeTruthy();
    expect(screen.getByText("gen-9")).toBeTruthy();
    expect(screen.getAllByText(messages.inspectorUnwired)).toHaveLength(1);
    expect(screen.getAllByText(messages.inspectorUnwiredReason)).toHaveLength(
      1,
    );
  });

  test("opens the effective and model deep links for a concept", () => {
    const onNavigate = vi.fn();
    render(
      <InspectorPanel
        messages={messages}
        project="p"
        selection={{
          ref: "concept:retail-orders",
          label: "零售订单",
          kind: "concept",
          rev: "r1",
        }}
        onNavigate={onNavigate}
      />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: messages.inspectorOpenModel }),
    );
    expect(onNavigate).toHaveBeenCalledWith(
      "/model/concept/retail-orders?project=p&rev=r1",
    );
    fireEvent.click(
      screen.getByRole("button", { name: messages.inspectorOpenEffective }),
    );
    expect(onNavigate).toHaveBeenCalledWith(
      "/effective?ref=concept%3Aretail-orders&project=p&rev=r1",
    );
  });

  test("uses the datasource deep link for a table and copies its project-scoped link", async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    const onNavigate = vi.fn();
    render(
      <InspectorPanel
        messages={messages}
        project="p"
        selection={{
          ref: "table:dw.orders",
          label: "dw.orders",
          kind: "table",
        }}
        onNavigate={onNavigate}
      />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: messages.inspectorOpenDatasource }),
    );
    expect(onNavigate).toHaveBeenCalledWith(
      "/datasource/tables/dw/orders?project=p",
    );
    fireEvent.click(
      screen.getByRole("button", { name: messages.inspectorCopyLink }),
    );
    await waitFor(() =>
      expect(screen.getByText(messages.inspectorLinkCopied)).toBeTruthy(),
    );
    expect(writeText).toHaveBeenCalledWith(
      "/datasource/tables/dw/orders?project=p",
    );
  });
});

test("links an attributed answer using the canonical knowledge entry scope", async () => {
  const request = vi.fn(async () =>
    Response.json([
      {
        conversation_id: "conversation-1",
        turn_id: 7,
        sequence: 1,
        cited_at: "2026-12-01T00:00:00Z",
      },
    ]),
  );
  vi.stubGlobal("fetch", request);
  render(
    <InspectorPanel
      project="p"
      token="token"
      messages={messages}
      onNavigate={() => {}}
      selection={{
        ref: "document:policy/a.md",
        knowledgeRef: "knowledge:policy/a@rev7",
        label: "a",
        generation: "p_7",
      }}
    />,
  );
  const link = await screen.findByRole("link", {
    name: messages.citedAnswer.replace("{turn}", "7"),
  });
  expect(link.getAttribute("href")).toBe("/chat/conversation-1#turn-7");
  expect(request).toHaveBeenCalledWith(
    "/api/v1/knowledge-citations?project=p&entry_id=policy%2Fa&generation=p_7&rev=rev7",
    expect.anything(),
  );
});
