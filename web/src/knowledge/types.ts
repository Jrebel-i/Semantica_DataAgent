import type { paths } from "../api";

export type Category =
  paths["/api/v1/categories"]["get"]["responses"][200]["content"]["application/json"][number];
export type Document =
  paths["/api/v1/document"]["get"]["responses"][200]["content"]["application/json"] & {
    content_sha256?: string;
  };
export type Proposal =
  paths["/api/v1/corrections"]["get"]["responses"][200]["content"]["application/json"][number];

export type LayerId =
  | "raw"
  | "detail"
  | "summary"
  | "mart"
  | "application"
  | "dimension"
  | "temporary"
  | "other";

export type ProjectBound<T> = { project: string; value: T };
