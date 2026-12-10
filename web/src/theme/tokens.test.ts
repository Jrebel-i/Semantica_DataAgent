import { readFileSync } from "node:fs";
import { describe, expect, test } from "vitest";
import {
  antThemeConfig,
  FONT_MONO_STACK,
  FONT_READING_STACK,
  FONT_SANS_STACK,
  palette,
  typography,
} from "./tokens";

const css = readFileSync(new URL("./theme.css", import.meta.url), "utf8");

const paletteCases = [
  ["纸", palette.paper, "#EEF1F5"],
  ["面", palette.surface, "#FFFFFF"],
  ["墨", palette.ink, "#202733"],
  ["静墨", palette.inkMuted, "#627083"],
  ["线", palette.line, "#DCE2EA"],
  ["主操作", palette.primary, "#315AC7"],
  ["可信", palette.verified, "#1E7B56"],
  ["推导", palette.inferred, "#9D5E10"],
  ["过期", palette.stale, "#627083"],
  ["冲突", palette.conflicted, "#A73742"],
] as const;

test.each(paletteCases)("%s 色值为 %s", (_name, actual, expected) => {
  expect(actual).toBe(expected);
});

const typeCases = [
  ["界面字号", typography.interfaceSize, 13],
  ["界面行高", typography.interfaceLineHeight, 1.5],
  ["阅读字号", typography.readingSize, 16],
  ["阅读行高", typography.readingLineHeight, 1.75],
  ["阅读行宽", typography.readingMeasureCharacters, 68],
] as const;

test.each(typeCases)("%s 为 %s", (_name, actual, expected) => {
  expect(actual).toBe(expected);
});

const fontCases = [
  ["界面字体", FONT_SANS_STACK, ["IBM Plex Sans SC", "Noto Sans SC"]],
  ["等宽字体", FONT_MONO_STACK, ["IBM Plex Mono"]],
  [
    "阅读字体",
    FONT_READING_STACK,
    ["LXGW WenKai", "Newsreader Variable", "Noto Serif SC"],
  ],
] as const;

test.each(fontCases)("%s 含指定字体与降级栈", (_name, stack, expected) => {
  for (const family of expected) expect(stack).toContain(family);
  expect(stack).not.toMatch(/https?:|fonts\.googleapis|fonts\.gstatic/);
});

const antTokenCases = [
  ["colorPrimary", antThemeConfig.token?.colorPrimary, palette.primary],
  ["colorText", antThemeConfig.token?.colorText, palette.ink],
  ["colorBorder", antThemeConfig.token?.colorBorder, palette.line],
  ["colorBgBase", antThemeConfig.token?.colorBgBase, palette.paper],
  ["colorBgLayout", antThemeConfig.token?.colorBgLayout, palette.paper],
  ["colorBgContainer", antThemeConfig.token?.colorBgContainer, palette.surface],
  ["fontFamily", antThemeConfig.token?.fontFamily, FONT_SANS_STACK],
  ["fontFamilyCode", antThemeConfig.token?.fontFamilyCode, FONT_MONO_STACK],
  ["fontSize", antThemeConfig.token?.fontSize, 13],
  ["lineHeight", antThemeConfig.token?.lineHeight, 1.5],
] as const;

test.each(antTokenCases)(
  "antd token %s 映射到视觉规范",
  (_name, actual, expected) => {
    expect(actual).toBe(expected);
  },
);

test("component tokens keep the registry surface quiet", () => {
  expect(antThemeConfig.components?.Table?.headerBg).toBe(palette.paper);
  expect(antThemeConfig.components?.Table?.borderColor).toBe(palette.line);
  expect(antThemeConfig.components?.Button?.primaryShadow).toBe("none");
  expect(antThemeConfig.components?.Tabs?.itemSelectedColor).toBe(
    palette.primary,
  );
});

test("theme CSS mirrors palette, reading typography, focus and reduced motion", () => {
  expect(css).toContain("--sda-color-paper: #eef1f5;");
  expect(css).toContain("--sda-color-conflicted: #a73742;");
  expect(css).toContain("--sda-interface-font-size: 13px;");
  expect(css).toContain("--sda-reading-line-height: 1.75;");
  expect(css).toContain(".sda-reading");
  expect(css).toContain("@media (prefers-reduced-motion: reduce)");
  expect(css).not.toMatch(/url\(["']?https?:/i);
});
