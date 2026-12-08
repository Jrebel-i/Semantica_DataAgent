import { ConfigProvider } from "antd";
import type { ReactNode } from "react";
import { antThemeConfig, darkAntThemeConfig } from "./tokens";
import "./theme.css";

export interface ThemeProviderProps {
  children: ReactNode;
  dark?: boolean;
}

export function ThemeProvider({ children, dark = false }: ThemeProviderProps) {
  return (
    <ConfigProvider theme={dark ? darkAntThemeConfig : antThemeConfig}>
      {children}
    </ConfigProvider>
  );
}
