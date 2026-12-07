import { ConfigProvider } from "antd";
import type { ReactNode } from "react";
import { antThemeConfig } from "./tokens";
import "./theme.css";

export interface ThemeProviderProps {
  children: ReactNode;
}

export function ThemeProvider({ children }: ThemeProviderProps) {
  return <ConfigProvider theme={antThemeConfig}>{children}</ConfigProvider>;
}

