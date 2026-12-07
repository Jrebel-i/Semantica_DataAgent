// @vitest-environment jsdom
import { afterEach, describe, expect, test } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { STAMP_STATUS_META, Stamp, type StampStatus } from "./Stamp";

afterEach(cleanup);

const stampCases: Array<{
  name: string;
  status: StampStatus;
  label?: string;
  expectedLabel: string;
}> = [
  { name: "verified", status: "verified", expectedLabel: "可信" },
  { name: "inferred", status: "inferred", expectedLabel: "推导" },
  { name: "stale", status: "stale", expectedLabel: "过期" },
  { name: "conflicted", status: "conflicted", expectedLabel: "冲突" },
  {
    name: "verified custom label",
    status: "verified",
    label: "已核验",
    expectedLabel: "已核验",
  },
];

describe("Stamp", () => {
  test.each(stampCases)(
    "$name encodes status with text, shape and color",
    ({ status, label, expectedLabel }) => {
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
        STAMP_STATUS_META[status].mark,
      );
    },
  );

  test("status changes re-impress once and preserve the latest stamp", () => {
    const { rerender } = render(<Stamp status="verified" />);
    expect(screen.getByRole("status").getAttribute("data-revision")).toBe("0");

    rerender(<Stamp status="inferred" />);
    expect(screen.getByRole("status").getAttribute("data-revision")).toBe("1");
    expect(screen.getByRole("status").getAttribute("data-reimpress")).toBe(
      "true",
    );
    expect(screen.getByRole("status").getAttribute("data-status")).toBe(
      "inferred",
    );

    rerender(<Stamp status="inferred" />);
    expect(screen.getByRole("status").getAttribute("data-revision")).toBe("1");

    rerender(<Stamp status="conflicted" />);
    expect(screen.getByRole("status").getAttribute("data-revision")).toBe("2");
    expect(screen.getByRole("status").getAttribute("data-status")).toBe(
      "conflicted",
    );
  });
});
