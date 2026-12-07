// @vitest-environment jsdom
import { afterEach, describe, expect, test } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { Stamp, type StampStatus } from "./Stamp";

afterEach(cleanup);

const stampCases: Array<{
  name: string;
  status: StampStatus;
  label?: string;
  expectedLabel: string;
  expectedMark: string;
}> = [
  {
    name: "verified",
    status: "verified",
    expectedLabel: "可信",
    expectedMark: "■",
  },
  {
    name: "inferred",
    status: "inferred",
    expectedLabel: "推导",
    expectedMark: "◇",
  },
  {
    name: "stale",
    status: "stale",
    expectedLabel: "过期",
    expectedMark: "▤",
  },
  {
    name: "conflicted",
    status: "conflicted",
    expectedLabel: "冲突",
    expectedMark: "✕",
  },
  {
    name: "verified custom label",
    status: "verified",
    label: "已核验",
    expectedLabel: "已核验",
    expectedMark: "■",
  },
];

describe("Stamp", () => {
  test.each(stampCases)(
    "$name encodes status with a literal mark and label",
    ({ status, label, expectedLabel, expectedMark }) => {
      const { container } = render(<Stamp status={status}>{label}</Stamp>);
      const stamp = screen.getByRole("status", {
        name: `状态：${expectedLabel}`,
      });

      expect(stamp.getAttribute("data-status")).toBe(status);
      expect(stamp.getAttribute("data-revision")).toBe("0");
      expect(stamp.getAttribute("data-reimpress")).toBe("false");
      expect(container.querySelector(".sda-stamp__label")?.textContent).toBe(
        expectedLabel,
      );
      expect(container.querySelector(".sda-stamp__mark")?.textContent).toBe(
        expectedMark,
      );
      expect(
        container
          .querySelector(".sda-stamp__mark")
          ?.getAttribute("aria-hidden"),
      ).toBe("true");
    },
  );

  test("the four statuses carry four distinct literal glyphs", () => {
    const marks = stampCases
      .filter(
        (item, index, list) =>
          list.findIndex((candidate) => candidate.status === item.status) ===
          index,
      )
      .map(({ status }) => {
        const { container, unmount } = render(<Stamp status={status} />);
        const mark = container.querySelector(".sda-stamp__mark")?.textContent;
        unmount();
        return mark;
      });

    expect(marks).toEqual(["■", "◇", "▤", "✕"]);
    expect(new Set(marks).size).toBe(4);
  });

  test("unchanged status keeps reimpress unset until the status changes", () => {
    const { rerender } = render(<Stamp status="verified" />);
    expect(screen.getByRole("status").getAttribute("data-reimpress")).toBe(
      "false",
    );

    rerender(<Stamp status="verified" />);
    expect(screen.getByRole("status").getAttribute("data-reimpress")).toBe(
      "false",
    );
    expect(screen.getByRole("status").getAttribute("data-revision")).toBe("0");
  });

  test("status changes remount the face node and re-impress exactly once", () => {
    const { container, rerender } = render(<Stamp status="verified" />);
    const firstFace = container.querySelector(".sda-stamp__face");
    expect(firstFace).not.toBeNull();

    rerender(<Stamp status="inferred" />);
    const secondFace = container.querySelector(".sda-stamp__face");
    expect(secondFace).not.toBeNull();
    expect(secondFace).not.toBe(firstFace);
    expect(screen.getByRole("status").getAttribute("data-revision")).toBe("1");
    expect(screen.getByRole("status").getAttribute("data-reimpress")).toBe(
      "true",
    );
    expect(screen.getByRole("status").getAttribute("data-status")).toBe(
      "inferred",
    );

    const thirdFace = container.querySelector(".sda-stamp__face");
    rerender(<Stamp status="inferred" />);
    expect(container.querySelector(".sda-stamp__face")).toBe(thirdFace);
    expect(screen.getByRole("status").getAttribute("data-revision")).toBe("1");

    rerender(<Stamp status="conflicted" />);
    const fourthFace = container.querySelector(".sda-stamp__face");
    expect(fourthFace).not.toBe(thirdFace);
    expect(screen.getByRole("status").getAttribute("data-revision")).toBe("2");
    expect(screen.getByRole("status").getAttribute("data-status")).toBe(
      "conflicted",
    );
  });
});
