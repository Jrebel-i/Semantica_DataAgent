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

afterEach(cleanup);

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
    expect(screen.getAllByText(messages.inspectorUnwired)).toHaveLength(2);
    expect(screen.getAllByText(messages.inspectorUnwiredReason)).toHaveLength(
      2,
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
