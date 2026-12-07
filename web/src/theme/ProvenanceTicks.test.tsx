// @vitest-environment jsdom
import { afterEach, describe, expect, test, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import {
  PROVENANCE_STATUS_META,
  ProvenanceTicks,
  describeProvenanceTicks,
  provenanceTickPattern,
  type ProvenanceStatus,
  type ProvenanceTuple,
} from "./ProvenanceTicks";

afterEach(cleanup);

const patternCases: Array<{ ticks: ProvenanceTuple; expected: string }> = [
  { ticks: [false, false, false], expected: "▫▫▫" },
  { ticks: [true, false, false], expected: "▪▫▫" },
  { ticks: [false, true, false], expected: "▫▪▫" },
  { ticks: [false, false, true], expected: "▫▫▪" },
  { ticks: [true, true, false], expected: "▪▪▫" },
  { ticks: [true, false, true], expected: "▪▫▪" },
  { ticks: [false, true, true], expected: "▫▪▪" },
  { ticks: [true, true, true], expected: "▪▪▪" },
];

test.each(patternCases)(
  "tick pattern $expected is rendered from booleans",
  ({ ticks, expected }) => {
    expect(provenanceTickPattern(ticks)).toBe(expected);
  },
);

const statusCases: Array<ProvenanceStatus> = [
  "verified",
  "inferred",
  "stale",
  "conflicted",
];

test.each(statusCases)(
  "%s status is part of the accessible label",
  (status) => {
    expect(describeProvenanceTicks([true, true, false], status)).toBe(
      `来源刻度：L0a 有，L1 有，L2 无；${PROVENANCE_STATUS_META[status].label}`,
    );
  },
);

const componentCases: Array<{
  name: string;
  ticks: ProvenanceTuple;
  status: ProvenanceStatus;
  expectedLabel: string;
  statusLabel?: string;
}> = [
  {
    name: "verified full stack",
    ticks: [true, true, false],
    status: "verified",
    expectedLabel: "可信",
  },
  {
    name: "inferred first layer",
    ticks: [true, false, false],
    status: "inferred",
    expectedLabel: "推导",
  },
  {
    name: "stale last layer",
    ticks: [false, false, true],
    status: "stale",
    expectedLabel: "过期",
  },
  {
    name: "conflicted middle layer",
    ticks: [false, true, false],
    status: "conflicted",
    expectedLabel: "冲突",
  },
  {
    name: "custom status label",
    ticks: [true, true, true],
    status: "verified",
    expectedLabel: "已核验",
    statusLabel: "已核验",
  },
];

describe("ProvenanceTicks", () => {
  test.each(componentCases)(
    "$name exposes ticks, status and collapsed evidence",
    ({ ticks, status, statusLabel, expectedLabel }) => {
      const { container } = render(
        <ProvenanceTicks
          status={status}
          statusLabel={statusLabel}
          ticks={ticks}
        />,
      );
      const button = screen.getByRole("button", {
        name: describeProvenanceTicks(ticks, status),
      });
      const renderedTicks = Array.from(
        container.querySelectorAll(".sda-provenance__tick"),
      ).map((tick) => ({
        filled: tick.getAttribute("data-filled"),
        text: tick.textContent,
      }));

      expect(button.getAttribute("aria-expanded")).toBe("false");
      expect(screen.queryByRole("region", { name: "证据链" })).toBeNull();
      expect(
        container.querySelector(".sda-provenance__label")?.textContent,
      ).toBe(expectedLabel);
      expect(renderedTicks).toEqual(
        ticks.map((filled) => ({
          filled: filled ? "true" : "false",
          text: filled ? "▪" : "▫",
        })),
      );
    },
  );

  test("clicking the ticks reveals and hides the evidence chain", () => {
    render(
      <ProvenanceTicks
        evidence={<span>列级血缘与 L1 基线指纹</span>}
        status="conflicted"
        ticks={[false, true, false]}
      />,
    );
    const button = screen.getByRole("button", {
      name: describeProvenanceTicks([false, true, false], "conflicted"),
    });

    expect(screen.queryByRole("region", { name: "证据链" })).toBeNull();
    fireEvent.click(button);
    expect(button.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByRole("region", { name: "证据链" }).textContent).toBe(
      "列级血缘与 L1 基线指纹",
    );

    fireEvent.click(button);
    expect(button.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByRole("region", { name: "证据链" })).toBeNull();
  });

  test("missing evidence still opens a quiet empty state", () => {
    render(<ProvenanceTicks status="inferred" ticks={[true, false, false]} />);
    const button = screen.getByRole("button", {
      name: describeProvenanceTicks([true, false, false], "inferred"),
    });
    fireEvent.click(button);
    expect(screen.getByRole("region", { name: "证据链" }).textContent).toBe(
      "暂无证据链",
    );
  });

  test("two instances bind distinct evidence panel ids", () => {
    const { container } = render(
      <div>
        <ProvenanceTicks
          evidence={<span>证据甲</span>}
          status="verified"
          ticks={[true, true, false]}
        />
        <ProvenanceTicks
          evidence={<span>证据乙</span>}
          status="conflicted"
          ticks={[false, true, true]}
        />
      </div>,
    );

    const buttons = screen.getAllByRole("button");
    expect(buttons).toHaveLength(2);
    const controls = buttons.map((button) =>
      button.getAttribute("aria-controls"),
    );
    expect(controls.every((id): id is string => Boolean(id))).toBe(true);
    expect(new Set(controls).size).toBe(2);

    for (const id of controls) {
      expect(container.querySelectorAll(`[id="${id}"]`)).toHaveLength(1);
      expect(document.getElementById(id as string)).not.toBeNull();
    }

    const roots = Array.from(container.querySelectorAll(".sda-provenance"));
    expect(roots).toHaveLength(2);
    expect(roots[0]?.getAttribute("data-status")).toBe("verified");
    expect(roots[1]?.getAttribute("data-status")).toBe("conflicted");
  });

  test("root data-status is present and follows status changes", () => {
    const { container, rerender } = render(
      <ProvenanceTicks status="verified" ticks={[true, false, false]} />,
    );
    const root = container.querySelector(".sda-provenance");
    expect(root?.getAttribute("data-status")).toBe("verified");

    rerender(<ProvenanceTicks status="stale" ticks={[true, false, false]} />);
    expect(
      container.querySelector(".sda-provenance")?.getAttribute("data-status"),
    ).toBe("stale");
  });

  test("controlled expansion reports the next state without hiding it", () => {
    const onExpandedChange = vi.fn();
    render(
      <ProvenanceTicks
        expanded
        evidence="证据"
        onExpandedChange={onExpandedChange}
        status="stale"
        ticks={[false, false, true]}
      />,
    );
    const button = screen.getByRole("button", {
      name: describeProvenanceTicks([false, false, true], "stale"),
    });

    expect(button.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByRole("region", { name: "证据链" }).textContent).toBe(
      "证据",
    );
    fireEvent.click(button);
    expect(onExpandedChange).toHaveBeenCalledWith(false);
    expect(button.getAttribute("aria-expanded")).toBe("true");
  });
});
