import type { ReactNode } from "react";

export type PrimaryGroupId =
  | "chat"
  | "knowledge"
  | "data"
  | "projects"
  | "settings";

export type ThemeMode = "system" | "light" | "dark";

export interface SubNavItem {
  path: string;
  label: string;
  matchPaths?: string[];
}

export interface SubNavGroup {
  title?: string;
  items: SubNavItem[];
}

export interface RailItem {
  id: PrimaryGroupId;
  path: string;
  label: string;
  icon: ReactNode;
}
