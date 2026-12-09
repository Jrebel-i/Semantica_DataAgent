// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { getMessages } from "../i18n";

const captured = vi.hoisted(() => ({ props: [] as Record<string, unknown>[] }));

vi.mock("../KnowledgePage", () => ({
  KnowledgePage: (props: Record<string, unknown>) => {
    captured.props.push(props);
    return null;
  },
}));

import { EffectivePage } from "./EffectivePage";

const messages = getMessages("zh");

afterEach(() => {
  cleanup();
  captured.props.length = 0;
});

test("effective page is a read-only three-layer overlay with an explicit banner", () => {
  const view = render(
    <EffectivePage
      token="token"
      messages={messages}
      project="retail"
      generation="gen-701"
      onNavigate={() => {}}
    />,
  );
  expect(screen.getByText(messages.effectiveBanner)).toBeTruthy();
  expect(screen.getByText(messages.effectiveWriteRemoved)).toBeTruthy();
  expect(screen.getByText(/gen-701/)).toBeTruthy();
  expect(view.container.querySelectorAll(".effective-rule span")).toHaveLength(
    3,
  );
  expect(captured.props[0]).toMatchObject({
    token: "token",
    initialProject: "retail",
    readOnly: true,
    showTables: false,
    generation: "gen-701",
  });
});
