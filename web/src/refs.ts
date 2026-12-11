export type ParsedRef = {
  kind: string;
  id: string;
  rev?: string;
  fragment?: string;
};

export type RefZone = "datasource" | "documents" | "model";

export type TableRefParts = {
  catalog?: string;
  database: string;
  name: string;
};

export const REF_KINDS = [
  "document",
  "dataset",
  "table",
  "field",
  "metric",
  "concept",
  "knowledge",
  "relationship",
  "override",
  "entry",
  "lineage",
  "task",
  "column_lineage",
  "dimension_value",
] as const;

const DATASOURCE_KINDS = new Set(["dataset", "table", "field"]);
const MODEL_KINDS = new Set([
  "metric",
  "concept",
  "knowledge",
  "relationship",
  "override",
  "entry",
]);

function decodeSegment(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

function hasInvalidEncoding(value: string): boolean {
  return value.split("/").some((segment) => {
    try {
      decodeURIComponent(segment);
      return false;
    } catch {
      return true;
    }
  });
}

export function parseRef(ref: string): ParsedRef | null {
  if (typeof ref !== "string") return null;
  const value = ref.trim();
  const separator = value.indexOf(":");
  if (separator <= 0) return null;
  const kind = value.slice(0, separator);
  if (!/^[A-Za-z][A-Za-z0-9_-]*$/.test(kind)) return null;

  let body = value.slice(separator + 1);
  if (!body) return null;
  let fragment: string | undefined;
  const hash = body.indexOf("#");
  if (hash >= 0) {
    fragment = body.slice(hash + 1);
    body = body.slice(0, hash);
  }

  let id = body;
  let rev: string | undefined;
  const at = body.lastIndexOf("@");
  if (at >= 0) {
    id = body.slice(0, at);
    rev = body.slice(at + 1);
    if (!id || !rev) return null;
  }
  if (!id) return null;
  if (hasInvalidEncoding(id)) return null;
  if (fragment !== undefined && hasInvalidEncoding(fragment)) return null;
  if (rev !== undefined && hasInvalidEncoding(rev)) return null;

  return {
    kind,
    id,
    ...(rev === undefined ? {} : { rev }),
    ...(fragment === undefined ? {} : { fragment }),
  };
}

export function isKnownRefKind(kind: string): boolean {
  return (REF_KINDS as readonly string[]).includes(kind.toLowerCase());
}

export function zoneOf(kind: string): RefZone | null {
  const normalized = kind.toLowerCase();
  if (DATASOURCE_KINDS.has(normalized)) return "datasource";
  if (MODEL_KINDS.has(normalized)) return "model";
  if (normalized === "document") return "documents";
  return null;
}

export function tablePartsFromRef(ref: string): TableRefParts | null {
  const parsed = parseRef(ref);
  if (
    !parsed ||
    (parsed.kind.toLowerCase() !== "table" &&
      parsed.kind.toLowerCase() !== "field")
  )
    return null;
  const parts = parsed.id.split(".");
  if (parts.length < 2) return null;
  const field = parsed.kind.toLowerCase() === "field";
  const qualified = parts.length === (field ? 4 : 3);
  const offset = qualified ? 1 : 0;
  return {
    ...(qualified ? { catalog: decodeSegment(parts[0]) } : {}),
    database: decodeSegment(parts[offset]),
    name: decodeSegment(
      field ? parts[offset + 1] : parts.slice(offset + 1).join("."),
    ),
  };
}

function refWithRev(parsed: ParsedRef, rev?: string): string {
  const value = `${parsed.kind}:${parsed.id}`;
  return rev ? `${value}@${rev}` : value;
}

function queryString(values: Array<[string, string | undefined]>): string {
  const params = new URLSearchParams();
  for (const [key, value] of values) {
    if (value) params.set(key, value);
  }
  return params.toString();
}

function tableHref(
  ref: string,
  parsed: ParsedRef,
  options: { project: string; rev?: string; from?: string },
  base: "/datasource/tables" | "/model/tables",
): string | null {
  const project = options.project.trim();
  const rev = options.rev ?? parsed.rev;
  const parts = tablePartsFromRef(ref);
  if (!parts) return null;
  const kind = parsed.kind.toLowerCase();
  const field =
    kind === "field"
      ? decodeSegment(
          parsed.id
            .split(".")
            .slice(parts.catalog ? 3 : 2)
            .join("."),
        )
      : undefined;
  const params = queryString([
    ["project", project],
    ["rev", rev],
    ["from", options.from],
    ["field", field],
    ["catalog", parts.catalog],
  ]);
  return `${base}/${encodeURIComponent(parts.database)}/${encodeURIComponent(parts.name)}?${params}`;
}

export function hrefFor(
  ref: string,
  options: { project: string; rev?: string; from?: string; anchor?: string },
): string | null {
  const project = options.project?.trim();
  if (!project) return null;
  const parsed = parseRef(ref);
  if (!parsed) return null;
  const kind = parsed.kind.toLowerCase();
  const zone = zoneOf(kind);
  if (!zone) return null;
  const rev = options.rev ?? parsed.rev;
  if (kind === "knowledge" && rev && !/^[0-9a-f]{32}$/.test(rev)) return null;
  const common: Array<[string, string | undefined]> = [
    ["project", project],
    ["rev", rev],
    ["from", options.from],
  ];

  if (zone === "model") {
    return `/model/${encodeURIComponent(kind)}/${encodeURIComponent(decodeSegment(parsed.id))}?${queryString(common)}`;
  }

  if (zone === "documents") {
    const path = parsed.id
      .split("/")
      .map((segment) => encodeURIComponent(decodeSegment(segment)))
      .join("/");
    const hash = parsed.fragment ? `#${parsed.fragment}` : "";
    const params = queryString([...common, ["anchor", options.anchor]]);
    return `/documents/${path}?${params}${hash}`;
  }

  if (kind === "dataset") {
    const params = queryString([
      ["ref", refWithRev(parsed, rev)],
      ["project", project],
      ["rev", rev],
      ["from", options.from],
    ]);
    return `/datasource?${params}`;
  }
  // F1 后物理对象归 B 区：答案引用的表/字段跳转指向数据源区表详情。
  return tableHref(ref, parsed, { ...options, project }, "/datasource/tables");
}

export function datasourceHrefFor(
  ref: string,
  options: { project: string; rev?: string; from?: string },
): string | null {
  const project = options.project?.trim();
  if (!project) return null;
  const parsed = parseRef(ref);
  if (!parsed) return null;
  const kind = parsed.kind.toLowerCase();
  if (kind === "dataset") {
    const rev = options.rev ?? parsed.rev;
    const params = queryString([
      ["ref", refWithRev(parsed, rev)],
      ["project", project],
      ["rev", rev],
      ["from", options.from],
    ]);
    return `/datasource?${params}`;
  }
  if (kind !== "table" && kind !== "field") return null;
  return tableHref(ref, parsed, { ...options, project }, "/datasource/tables");
}
