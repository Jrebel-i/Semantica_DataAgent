// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { antThemeConfig, darkAntThemeConfig, palette } from "./tokens";

const { themeProps } = vi.hoisted(() => ({
  themeProps: [] as unknown[],
}));

vi.mock("antd", async (importOriginal) => {
  const actual = await importOriginal<typeof import("antd")>();
  const React = await import("react");
  return {
    ...actual,
    ConfigProvider: (props: { children?: ReactNode; theme?: unknown }) => {
      themeProps.push(props.theme);
      return React.createElement(React.Fragment, null, props.children);
    },
  };
});

import { ThemeProvider } from "./ThemeProvider";

beforeEach(() => {
  themeProps.length = 0;
});

afterEach(cleanup);

describe("ThemeProvider", () => {
  test("hands the token ThemeConfig to ConfigProvider", () => {
    render(
      <ThemeProvider>
        <span>主题内容</span>
      </ThemeProvider>,
    );

    expect(screen.getByText("主题内容")).toBeTruthy();
    expect(themeProps).toHaveLength(1);
    expect(themeProps[0]).toBe(antThemeConfig);
    expect(themeProps[0]).toMatchObject({
      token: { colorPrimary: palette.primary, fontFamily: expect.any(String) },
    });
  });

  test("uses the dark token ThemeConfig without changing the light default", () => {
    render(
      <ThemeProvider dark>
        <span>暗色内容</span>
      </ThemeProvider>,
    );

    expect(screen.getByText("暗色内容")).toBeTruthy();
    expect(themeProps).toEqual([darkAntThemeConfig]);
    expect(darkAntThemeConfig.token?.colorBgLayout).toBe("#151B24");
    expect(darkAntThemeConfig.token?.colorText).toBe("#EDF1F8");
  });
});
