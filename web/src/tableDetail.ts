import type { components } from "./api";
import { safeDecodePath } from "./paths";

export type TableSummary = components["schemas"]["TableSummary"];
export type TableDetail = components["schemas"]["TableView"];
export type TableCandidate = {
  catalog: string;
  database: string;
  name: string;
};

const detailCache = new Map<string, Promise<TableDetail>>();

export class AmbiguousTableError extends Error {
  constructor(public candidates: TableCandidate[]) {
    super("Ambiguous table");
  }
}

export function clearTableDetailCache() {
  detailCache.clear();
}

export function tableDetailUrl(
  database: string,
  name: string,
  project?: string,
  catalog?: string,
): string {
  const url = `/api/v1/tables/${encodeURIComponent(database)}/${encodeURIComponent(name)}`;
  const params = new URLSearchParams();
  if (project) params.set("project", project);
  if (catalog !== undefined) params.set("catalog", catalog);
  return params.size ? `${url}?${params}` : url;
}

export function loadTableDetail(
  token: string,
  database: string,
  name: string,
  project?: string,
  catalog?: string,
): Promise<TableDetail> {
  const key = JSON.stringify([
    token,
    database,
    name,
    project ?? "",
    catalog ?? null,
  ]);
  const cached = detailCache.get(key);
  if (cached) return cached;
  const request = fetch(tableDetailUrl(database, name, project, catalog), {
    headers: { Authorization: `Bearer ${token}` },
  }).then(async (response) => {
    if (response.status === 422) {
      const body = await response.json().catch(() => null);
      if (
        Array.isArray(body?.candidates) &&
        body.candidates.every(
          (item: unknown) =>
            typeof item === "object" &&
            item !== null &&
            "catalog" in item &&
            typeof item.catalog === "string" &&
            "database" in item &&
            typeof item.database === "string" &&
            "name" in item &&
            typeof item.name === "string",
        )
      )
        throw new AmbiguousTableError(body.candidates as TableCandidate[]);
    }
    if (!response.ok) throw new Error(`table detail: ${response.status}`);
    return response.json() as Promise<TableDetail>;
  });
  detailCache.set(key, request);
  void request.catch(() => {
    if (detailCache.get(key) === request) detailCache.delete(key);
  });
  return request;
}

export function summaryFromDetail(row: TableDetail): TableSummary {
  return {
    ...(row.catalog ? { catalog: row.catalog } : {}),
    name: row.name,
    database: row.database,
    comment: row.comment,
    ref: row.ref,
    field_count: row.fields.length,
    document_count: row.documents.length,
    has_partition: row.fields.some((field) => field.partition),
  };
}

export function tablePartsFromRef(
  ref: string,
): { catalog?: string; database: string; name: string } | null {
  if (!ref.startsWith("table:") && !ref.startsWith("field:")) return null;
  const parts = ref.slice(ref.indexOf(":") + 1).split(".");
  if (parts.length < 2) return null;
  const qualified = parts.length === (ref.startsWith("field:") ? 4 : 3);
  const offset = qualified ? 1 : 0;
  return {
    ...(qualified ? { catalog: safeDecodePath(parts[0]) } : {}),
    database: safeDecodePath(parts[offset]),
    name: safeDecodePath(
      ref.startsWith("field:")
        ? parts[offset + 1]
        : parts.slice(offset + 1).join("."),
    ),
  };
}
