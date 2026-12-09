// @vitest-environment jsdom
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DetailDrawer } from "./DetailDrawer";

afterEach(() => {
  document.body.innerHTML = "";
});

describe("DetailDrawer", () => {
  it("shows content and closes with its button", () => {
    const close = vi.fn();
    render(
      <DetailDrawer open project="one" zone="model" onClose={close}>
        详情
      </DetailDrawer>,
    );
    expect(screen.getByText("详情")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "关闭详情" }));
    expect(close).toHaveBeenCalledOnce();
  });
  it("closes on Escape", () => {
    const close = vi.fn();
    render(
      <DetailDrawer open project="one" zone="model" onClose={close}>
        详情
      </DetailDrawer>,
    );
    fireEvent.keyDown(window, { key: "Escape" });
    expect(close).toHaveBeenCalledOnce();
  });
  it("closes when project or zone changes", () => {
    const close = vi.fn();
    const { rerender } = render(
      <DetailDrawer open project="one" zone="model" onClose={close}>
        详情
      </DetailDrawer>,
    );
    rerender(
      <DetailDrawer open project="two" zone="model" onClose={close}>
        详情
      </DetailDrawer>,
    );
    expect(close).toHaveBeenCalledOnce();
    rerender(
      <DetailDrawer open project="two" zone="datasource" onClose={close}>
        详情
      </DetailDrawer>,
    );
    expect(close).toHaveBeenCalledTimes(2);
  });
});
