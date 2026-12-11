import { parseRef, zoneOf } from "../refs";

export type AppZone = "model" | "documents" | "datasource";

export type ModelSection =
  | "effective"
  | "graph"
  | "tables"
  | "concepts"
  | "metrics"
  | "overrides"
  | "knowledge"
  | "schema";

export type RouteId =
  | "chat"
  | "effective"
  | "model"
  | "documents"
  | "datasource"
  | "inbox"
  | "migration"
  | "builds"
  | "evaluations"
  | "historical-tickets"
  | "evolution"
  | "discovery"
  | "projects"
  | "users"
  | "platform"
  | "plugins"
  | "skills"
  | "agents"
  | "providers"
  | "agent-runners"
  | "personal-settings"
  | "mcp-access"
  | "search"
  | "status";

export interface AppRoute {
  id: RouteId;
  zone: AppZone | "governance" | null;
  fill: boolean;
}

const ROUTES: Array<AppRoute & { matches: (path: string) => boolean }> = [
  { id: "documents", zone: "documents", fill: true, matches: (p) => p === "/" },
  {
    id: "chat",
    zone: null,
    fill: false,
    matches: (p) => p === "/chat" || p.startsWith("/chat/"),
  },
  {
    id: "model",
    zone: "model",
    fill: true,
    matches: (p) => p === "/effective",
  },
  {
    id: "model",
    zone: "model",
    fill: true,
    matches: (p) => p === "/model" || p.startsWith("/model/"),
  },
  {
    id: "documents",
    zone: "documents",
    fill: true,
    matches: (p) => p === "/migration-records",
  },
  {
    id: "documents",
    zone: "documents",
    fill: true,
    matches: (p) =>
      p === "/knowledge" || p === "/documents" || p.startsWith("/documents/"),
  },
  {
    id: "datasource",
    zone: "datasource",
    fill: true,
    matches: (p) => p === "/datasource" || p.startsWith("/datasource/"),
  },
  {
    id: "datasource",
    zone: "datasource",
    fill: true,
    matches: (p) => p === "/source",
  },
  {
    id: "inbox",
    zone: "governance",
    fill: false,
    matches: (p) =>
      p === "/inbox" || p === "/corrections" || p === "/knowledge-gaps",
  },
  {
    id: "migration",
    zone: "governance",
    fill: false,
    matches: (p) => p === "/migration",
  },
  {
    id: "builds",
    zone: "governance",
    fill: false,
    matches: (p) => p === "/builds",
  },
  {
    id: "evaluations",
    zone: "governance",
    fill: false,
    matches: (p) => p === "/evaluations",
  },
  {
    id: "historical-tickets",
    zone: "governance",
    fill: false,
    matches: (p) => p === "/historical-tickets",
  },
  {
    id: "evolution",
    zone: "governance",
    fill: false,
    matches: (p) => p === "/evolution",
  },
  {
    id: "discovery",
    zone: "governance",
    fill: false,
    matches: (p) => p === "/discovery",
  },
  {
    id: "projects",
    zone: null,
    fill: false,
    matches: (p) => p === "/projects",
  },
  { id: "users", zone: null, fill: false, matches: (p) => p === "/users" },
  {
    id: "platform",
    zone: null,
    fill: false,
    matches: (p) => p === "/platform",
  },
  { id: "plugins", zone: null, fill: false, matches: (p) => p === "/plugins" },
  { id: "skills", zone: null, fill: false, matches: (p) => p === "/skills" },
  {
    id: "agents",
    zone: null,
    fill: false,
    matches: (p) =>
      p === "/agents" || p === "/config" || p === "/agent-settings",
  },
  {
    id: "providers",
    zone: null,
    fill: false,
    matches: (p) => p === "/providers",
  },
  {
    id: "agent-runners",
    zone: null,
    fill: false,
    matches: (p) => p === "/agent-runners",
  },
  {
    id: "personal-settings",
    zone: null,
    fill: false,
    matches: (p) => p === "/personal-settings",
  },
  {
    id: "mcp-access",
    zone: null,
    fill: false,
    matches: (p) => p === "/mcp-access",
  },
  {
    id: "search",
    zone: "governance",
    fill: false,
    matches: (p) => p === "/search",
  },
  { id: "status", zone: null, fill: false, matches: (p) => p === "/status" },
];

const STATUS_ROUTE: AppRoute = { id: "status", zone: null, fill: false };

export function routeForPath(path: string): AppRoute {
  const match = ROUTES.find((route) => route.matches(path));
  if (!match) return STATUS_ROUTE;
  const { id, zone, fill } = match;
  return { id, zone, fill };
}

export function zoneForPath(path: string): AppZone | "governance" | null {
  return routeForPath(path).zone;
}

export function isFillRoute(route: AppRoute): boolean {
  return route.fill;
}

export function modelSectionForPath(path: string): ModelSection {
  if (path === "/effective" || path === "/model/effective") return "effective";
  if (path === "/model/tables" || path.startsWith("/model/tables/"))
    return "tables";
  if (path.startsWith("/model/metric")) return "metrics";
  if (path.startsWith("/model/override")) return "overrides";
  if (path === "/model/knowledge" || path.startsWith("/model/knowledge/"))
    return "knowledge";
  if (path === "/model/schema") return "schema";
  if (path === "/model") return "graph";
  return "concepts";
}

function decode(value: string): string | null {
  try {
    return decodeURIComponent(value);
  } catch {
    return null;
  }
}

export function refFromRoute(
  path: string,
  query: string,
): { kind: string; id: string; project?: string; field?: string } | null {
  const params = new URLSearchParams(query);
  const project = params.get("project") ?? undefined;
  const rev = params.get("rev") ?? undefined;
  const withRev = (ref: string) => (rev ? `${ref}@${rev}` : ref);
  const parsedHref = (ref: string, field?: string) => {
    const parsed = parseRef(ref);
    if (!parsed || zoneOf(parsed.kind) === null) return null;
    return {
      kind: parsed.kind.toLowerCase(),
      id: ref,
      ...(project ? { project } : {}),
      ...(field ? { field } : {}),
    };
  };

  if (
    path === "/effective" ||
    path === "/model/effective" ||
    path === "/knowledge"
  ) {
    const ref = params.get("ref");
    return ref ? parsedHref(parseRef(ref)?.rev ? ref : withRev(ref)) : null;
  }

  if (path.startsWith("/model/")) {
    if (path.startsWith("/model/tables/")) {
      const parts = path.slice("/model/tables/".length).split("/");
      if (parts.length < 2) return null;
      const database = decode(parts[0]);
      const name = decode(parts.slice(1).join("/"));
      if (!database || !name) return null;
      const field = params.get("field") ?? undefined;
      const catalog = params.get("catalog");
      const nameParts = (
        catalog ? [catalog, database, name] : [database, name]
      ).map((part) => encodeURIComponent(part).replaceAll(".", "%2E"));
      return parsedHref(withRev(`table:${nameParts.join(".")}`), field);
    }
    const parts = path.slice("/model/".length).split("/");
    if (parts.length < 2) return null;
    const kind = decode(parts[0]);
    const id = decode(parts.slice(1).join("/"));
    if (!kind || !id) return null;
    const aliases: Record<string, string> = {
      concepts: "concept",
      datasets: "dataset",
      metrics: "metric",
      relationships: "relationship",
      overrides: "override",
    };
    return parsedHref(withRev(`${aliases[kind] ?? kind}:${id}`));
  }

  if (path.startsWith("/documents/")) {
    const parts = path.slice("/documents/".length).split("/");
    const decoded = parts.map(decode);
    if (decoded.length < 2 || decoded.some((part) => part === null))
      return null;
    return parsedHref(
      withRev(
        `document:${decoded.map((part) => encodeURIComponent(part!)).join("/")}`,
      ),
    );
  }

  const table = path.match(/^\/datasource\/tables\/([^/]+)\/([^/]+)$/);
  if (table) {
    const database = decode(table[1]);
    const name = decode(table[2]);
    if (!database || !name) return null;
    const field = params.get("field") ?? undefined;
    const catalog = params.get("catalog");
    const nameParts = (
      catalog ? [catalog, database, name] : [database, name]
    ).map((part) => encodeURIComponent(part).replaceAll(".", "%2E"));
    return parsedHref(withRev(`table:${nameParts.join(".")}`), field);
  }

  return null;
}

export function focusFromRoute(
  path: string,
  query: string,
): string | undefined {
  if (path !== "/model" && path !== "/model/") return undefined;
  const focus = new URLSearchParams(query).get("focus");
  if (!focus) return undefined;
  const parsed = parseRef(focus);
  if (!parsed) return undefined;
  const kind = parsed.kind.toLowerCase();
  if (!["concept", "metric", "table", "field"].includes(kind)) return undefined;
  return focus;
}
