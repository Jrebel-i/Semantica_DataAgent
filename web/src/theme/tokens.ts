import { theme as antdTheme, type ThemeConfig } from "antd";

export const palette = {
  paper: "#F7F8F7",
  surface: "#FFFFFF",
  ink: "#1A1F1C",
  inkMuted: "#5C6660",
  line: "#D8DED9",
  primary: "#2F5D50",
  verified: "#2F6B4F",
  inferred: "#8A6A1F",
  stale: "#7A5A4A",
  conflicted: "#A63B2E",
} as const;

export const FONT_SANS_STACK =
  '"IBM Plex Sans SC", "IBM Plex Sans", "Noto Sans SC", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif';
export const FONT_MONO_STACK =
  '"IBM Plex Mono", "SFMono-Regular", Consolas, "Liberation Mono", monospace';
export const FONT_READING_STACK =
  '"LXGW WenKai", "LXGW WenKai Screen", "Newsreader Variable", "Noto Serif SC", "Source Han Serif SC", "Songti SC", STSong, SimSun, serif';

export const typography = {
  interfaceSize: 13,
  interfaceLineHeight: 1.5,
  readingSize: 16,
  readingLineHeight: 1.75,
  readingMeasureCharacters: 68,
} as const;

export const antThemeConfig: ThemeConfig = {
  algorithm: antdTheme.defaultAlgorithm,
  token: {
    colorPrimary: palette.primary,
    colorInfo: palette.primary,
    colorLink: palette.primary,
    colorText: palette.ink,
    colorTextSecondary: palette.inkMuted,
    colorTextTertiary: palette.inkMuted,
    colorBorder: palette.line,
    colorBorderSecondary: palette.line,
    colorBgBase: palette.paper,
    colorBgLayout: palette.paper,
    colorBgContainer: palette.surface,
    colorBgElevated: palette.surface,
    borderRadius: 2,
    controlHeight: 32,
    fontFamily: FONT_SANS_STACK,
    fontFamilyCode: FONT_MONO_STACK,
    fontSize: typography.interfaceSize,
    lineHeight: typography.interfaceLineHeight,
  },
  components: {
    Button: { primaryShadow: "none", defaultShadow: "none" },
    Table: {
      cellPaddingBlock: 8,
      headerBg: palette.paper,
      headerColor: palette.inkMuted,
      borderColor: palette.line,
    },
    Tabs: { itemSelectedColor: palette.primary, inkBarColor: palette.primary },
  },
};

export const darkAntThemeConfig: ThemeConfig = {
  algorithm: antdTheme.darkAlgorithm,
  token: {
    colorPrimary: "#A9BCFF",
    colorInfo: "#A9BCFF",
    colorLink: "#A9BCFF",
    colorText: "#EDF1F8",
    colorTextSecondary: "#A9B5C6",
    colorTextTertiary: "#A9B5C6",
    colorBorder: "#394557",
    colorBorderSecondary: "#394557",
    colorBgBase: "#151B24",
    colorBgLayout: "#151B24",
    colorBgContainer: "#202733",
    colorBgElevated: "#202733",
    borderRadius: 10,
    controlHeight: 38,
    fontFamily: FONT_SANS_STACK,
    fontFamilyCode: FONT_MONO_STACK,
    fontSize: 14,
  },
  components: {
    Button: { primaryShadow: "none" },
    Table: {
      cellPaddingBlock: 8,
      headerBg: "#262F3C",
      headerColor: "#A9B5C6",
      borderColor: "#394557",
    },
    Tabs: { itemSelectedColor: "#A9BCFF", inkBarColor: "#A9BCFF" },
  },
};
