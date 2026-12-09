import type { ReactNode } from "react";

export type PrimaryGroupId =
  | "chat"
  | "effective"
  | "model"
  | "documents"
  | "datasource"
  | "inbox"
  | "projects"
  | "settings";

export type ThemeMode = "system" | "light" | "dark";

export interface SubNavItem {
  path: string;
  label: string;
  matchPaths?: string[];
  exactPaths?: string[];
}

export interface SubNavGroup {
  title?: string;
  collapsible?: boolean;
  items: SubNavItem[];
}

export interface RailItem {
  id: PrimaryGroupId;
  path: string;
  label: string;
  icon: ReactNode;
  disabledReason?: string;
  tone?: "layer" | "merged" | "utility";
}
