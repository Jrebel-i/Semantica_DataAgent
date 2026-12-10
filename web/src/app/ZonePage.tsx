import { DocumentTaskSnapshot } from "./DocumentTaskSnapshot";
import { UploadDialog } from "../source/UploadDialog";
import { EffectivePage } from "./EffectivePage";
import { ModelObjectDetail } from "./ModelObjectDetail";
import {
  Fragment,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Alert, Button, Input, Modal, Tag } from "antd";
import { CorrectionDraftDrawer } from "../chat/CorrectionDraftDrawer";
import {
  KnowledgeConceptDetail,
  useKnowledgeConcepts,
} from "../KnowledgeConcepts";
import { Markdown } from "../Markdown";
import { PullsPanel } from "../PullsPanel";
import { ProjectSelector, useProjects } from "../ProjectSelector";
import { datasourceHrefFor, hrefFor, parseRef } from "../refs";
import {
  loadTableDetail,
  summaryFromDetail,
  tablePartsFromRef,
  type TableDetail,
  type TableSummary,
} from "../tableDetail";
import type { Messages } from "../i18n";
import { markdownWriteLockMessage } from "../httpErrors";
import type { components } from "../api";
import type { Category, Document } from "../knowledge/types";
import { ListState, type ListStateKind } from "./ListState";
import type { InspectorSelection } from "./InspectorPanel";
import { OntologyGraph } from "./OntologyGraph";
import {
  PhysicalHierarchyGraph,
  type Database,
} from "./PhysicalHierarchyGraph";
import { DatabaseTableList } from "./DatabaseTableList";
import { DetailDrawer } from "./DetailDrawer";
import { DatasourceSummary } from "./DatasourceSummary";
import type { OntologyGraphNode } from "./ontologyGraphModel";
import type { ModelSection } from "./routes";
import { useTablePage } from "./useTablePage";
import { documentMigrationState } from "./documentMigrationState";

export type ZoneId = "model" | "documents" | "datasource";

type FreezeView = components["schemas"]["CategoryFreezeView"];
type FreezeMatrix = components["schemas"]["CategoryFreezeMatrix"];

type ZoneSelection = InspectorSelection &
  (
    | { kind: "table"; table?: TableSummary }
    | { kind: "concept" }
    | { kind: "field" }
    | { kind: "metric" }
    | { kind: "category"; category: Category }
    | { kind: "document"; document: Document }
    | { kind: "sourceDocument" }
  );

interface CorrectionTarget {
  target: string;
  label?: string;
  category?: string;
  sourceGenerated?: boolean;
}

function focusAdjacentOption(event: React.KeyboardEvent<HTMLElement>) {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    event.currentTarget.click();
    return;
  }
  if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
  event.preventDefault();
  const list = event.currentTarget.closest('[role="listbox"]');
  if (!list) return;
  const options = Array.from(
    list.querySelectorAll<HTMLElement>('[role="option"]'),
  );
  const current = options.indexOf(event.currentTarget);
  const next = Math.min(
    options.length - 1,
    Math.max(0, current + (event.key === "ArrowDown" ? 1 : -1)),
  );
  options[next]?.focus();
}

type CategoryDocument = Category["documents"][number];
type DocumentTreeFile = {
  kind: "file";
  name: string;
  document: CategoryDocument;
};
type DocumentTreeDirectory = {
  kind: "directory";
  name: string;
  count: number;
  children: DocumentTreeNode[];
};
type DocumentTreeNode = DocumentTreeDirectory | DocumentTreeFile;

function compareDocumentName(left: string, right: string) {
  return left < right ? -1 : left > right ? 1 : 0;
}

function buildDocumentTree(documents: CategoryDocument[]): DocumentTreeNode[] {
  interface Directory {
    directories: Map<string, Directory>;
    files: DocumentTreeFile[];
  }
  const root: Directory = { directories: new Map(), files: [] };
  for (const document of documents) {
    const segments = document.path.split("/").filter(Boolean);
    const name = segments.pop() ?? document.path;
    let directory = root;
    for (const segment of segments) {
      let child = directory.directories.get(segment);
      if (!child) {
        child = { directories: new Map(), files: [] };
        directory.directories.set(segment, child);
      }
      directory = child;
    }
    directory.files.push({ kind: "file", name, document });
  }
  const toNodes = (directory: Directory): DocumentTreeNode[] => {
    const directories = Array.from(directory.directories.entries())
      .sort(([left], [right]) => compareDocumentName(left, right))
      .map(([name, child]) => {
        const children = toNodes(child);
        const count = children.reduce(
          (total, node) => total + (node.kind === "directory" ? node.count : 1),
          0,
        );
        return { kind: "directory" as const, name, count, children };
      });
    const files = directory.files
      .slice()
      .sort((left, right) => compareDocumentName(left.name, right.name));
    return [...directories, ...files];
  };
  return toNodes(root);
}

function documentTreeIndent(depth: number) {
  return 6 + depth * 14;
}

function categoryKey(category: Category) {
  return category.ref.startsWith("category:")
    ? category.ref.slice("category:".length)
    : category.name;
}

function freezesForCategory(
  freezes: FreezeView[],
  category: Category,
): FreezeView | undefined {
  const key = categoryKey(category).toLowerCase();
  return freezes.find((row) => {
    const frozenKey = row.category.toLowerCase();
    return frozenKey === key || frozenKey === category.name.toLowerCase();
  });
}

function DocumentMigrationTag({
  document,
  messages,
}: {
  document: Parameters<typeof documentMigrationState>[0];
  messages: Messages;
}) {
  const state = documentMigrationState(document);
  const labels = {
    migrated: messages.documentMigrationMigrated,
    pending: messages.documentMigrationPending,
    retired: messages.documentMigrationRetired,
  };
  return (
    <Tag
      color={
        state === "retired"
          ? "warning"
          : state === "migrated"
            ? "success"
            : undefined
      }
    >
      {labels[state]}
    </Tag>
  );
}

function ZoneHeader({
  title,
  hint,
  total,
  children,
}: {
  children?: React.ReactNode;
  title: string;
  hint: string;
  total?: number;
}) {
  return (
    <header className="zone-header">
      <div>
        <h1>{title}</h1>
        <p className="muted">{hint}</p>
      </div>
      {total !== undefined && <span className="zone-total">{total}</span>}
      {children}
    </header>
  );
}

function datasourceTableHref(row: TableSummary, project: string) {
  const params = new URLSearchParams({ project });
  if (row.catalog) params.set("catalog", row.catalog);
  return `/datasource/tables/${encodeURIComponent(row.database)}/${encodeURIComponent(row.name)}?${params}`;
}

function tablePullHistoryHref(row: TableSummary | null, project: string) {
  const params = new URLSearchParams({ project });
  if (row) params.set("ref", row.ref);
  return `/datasource?${params}`;
}

export function ZonePage({
  zone,
  token,
  messages: t,
  project,
  onProjectChange,
  initialRef,
  initialField,
  initialFrom,
  instanceId,
  initialCategory,
  canTriggerPull,
  generation,
  modelSection = "concepts",
  originHref,
  onReturnToOrigin,
  navigate,
}: {
  zone: ZoneId;
  token: string;
  messages: Messages;
  project: string;
  onProjectChange: (project: string) => void;
  initialRef?: string;
  initialField?: string;
  initialFrom?: string;
  instanceId?: string;
  initialCategory?: string;
  canTriggerPull?: boolean;
  generation?: string;
  modelSection?: ModelSection;
  originHref?: string;
  onReturnToOrigin?: () => void;
  navigate: (path: string) => void;
}) {
  const { projects, loaded } = useProjects(token);
  const projectRow = projects.find((row) => row.id === project);
  const documentProject = projectRow?.type === "document";
  const [identity, setIdentity] = useState<{
    permissions?: string[];
    role?: string;
  } | null>(null);
  const [uploadMode, setUploadMode] = useState<"upload" | "category" | null>(
    null,
  );
  const [migrationRefs, setMigrationRefs] = useState<string[]>([]);
  const [migrationConfirm, setMigrationConfirm] = useState(false);
  const [migrationBusy, setMigrationBusy] = useState(false);
  const [migrationTask, setMigrationTask] = useState<
    components["schemas"]["DocumentMigrationTask"] | null
  >(null);
  const [migrationError, setMigrationError] = useState("");
  const [migrationSkipped, setMigrationSkipped] = useState<string[]>([]);
  const migrationScope = useRef({ project, zone, token });
  migrationScope.current = { project, zone, token };
  const migrationGeneration = useRef(0);
  const migrationTimer = useRef<number | undefined>(undefined);
  const migrationDeadline = useRef<number | undefined>(undefined);
  useEffect(() => {
    const generation = ++migrationGeneration.current;
    setMigrationRefs([]);
    setMigrationConfirm(false);
    setMigrationBusy(false);
    setMigrationTask(null);
    setMigrationError("");
    setMigrationSkipped([]);
    return () => {
      window.clearTimeout(migrationTimer.current);
      window.clearTimeout(migrationDeadline.current);
      if (migrationGeneration.current === generation)
        migrationGeneration.current++;
    };
  }, [project, zone, token]);
  const startMigration = async () => {
    const generation = migrationGeneration.current;
    const scope = { project, zone, token };
    const valid = () =>
      generation === migrationGeneration.current &&
      migrationScope.current.project === scope.project &&
      migrationScope.current.zone === scope.zone &&
      migrationScope.current.token === scope.token;
    const base = `/api/v1/projects/${encodeURIComponent(project)}/migrate-documents`;
    setMigrationConfirm(false);
    setMigrationBusy(true);
    setMigrationError("");
    setMigrationSkipped([]);
    setMigrationTask(null);
    try {
      const response = await fetch(base, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ document_refs: migrationRefs }),
      });
      if (!valid()) return;
      if (!response.ok) {
        const error: Partial<
          components["schemas"]["DocumentMigrationError"]
        > | null = await response.json().catch(() => null);
        const { roots, closure, limit } = error?.counts ?? {};
        const detail = typeof error?.detail === "string" ? error.detail : "";
        switch (error?.code) {
          case "selection_too_many":
            if (typeof roots === "number" && typeof limit === "number")
              throw new Error(`已选 ${roots} 篇，超过上限 ${limit} 篇`);
            break;
          case "closure_too_many":
            if (
              typeof roots === "number" &&
              typeof closure === "number" &&
              typeof limit === "number"
            )
              throw new Error(
                `选择 ${roots} 篇，引用闭包带入 ${closure} 篇，合计超过上限 ${limit}`,
              );
            break;
          case "document_too_large":
            if (detail)
              throw new Error(`文档 ${detail} 超过单篇上限，请拆分后再迁移`);
            break;
          case "no_readable_generation":
            throw new Error("当前没有可读的知识代，请先完成构建");
          case "storage_unavailable":
            throw new Error("存储不可用，请稍后重试");
          case "permission_denied":
            throw new Error("无迁移权限");
        }
        throw new Error(
          detail
            ? `迁移提交失败：${detail}`
            : `迁移提交失败 (${response.status})`,
        );
      }
      const result: components["schemas"]["DocumentMigrationResponse"] =
        await response.json();
      if (!valid()) return;
      setMigrationSkipped(result.skipped);
      setMigrationRefs([]);
      let expired = false;
      migrationDeadline.current = window.setTimeout(() => {
        if (!valid()) return;
        expired = true;
        window.clearTimeout(migrationTimer.current);
        setMigrationError("迁移任务轮询超时，请稍后查看结果");
        setMigrationBusy(false);
        setCategoriesRetry((value) => value + 1);
      }, 600000);
      const poll = async () => {
        if (!valid() || expired) return;
        try {
          const status = await fetch(
            `${base}/${encodeURIComponent(result.task_id)}`,
            { headers: { Authorization: `Bearer ${token}` } },
          );
          if (!status.ok)
            throw new Error(`任务状态查询失败 (${status.status})`);
          const task: components["schemas"]["DocumentMigrationTask"] =
            await status.json();
          if (!valid() || expired) return;
          setMigrationTask(task);
          if (task.status !== "running") {
            window.clearTimeout(migrationDeadline.current);
            setMigrationBusy(false);
            if (task.status !== "completed")
              setMigrationError(task.error || "迁移未完成");
            setCategoriesRetry((value) => value + 1);
            return;
          }
          migrationTimer.current = window.setTimeout(poll, 3000);
        } catch (error) {
          if (!valid() || expired) return;
          window.clearTimeout(migrationDeadline.current);
          setMigrationError(
            error instanceof Error ? error.message : "任务状态查询失败",
          );
          setMigrationBusy(false);
          setCategoriesRetry((value) => value + 1);
        }
      };
      void poll();
    } catch (error) {
      if (!valid()) return;
      setMigrationError(
        error instanceof Error ? error.message : "迁移提交失败",
      );
      setMigrationBusy(false);
    }
  };

  useEffect(() => {
    if (zone !== "documents") return;
    let active = true;
    setIdentity(null);
    void fetch("/api/v1/me", { headers: { Authorization: `Bearer ${token}` } })
      .then((response) => (response.ok ? response.json() : null))
      .then((value) => {
        if (active) setIdentity(value);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [token, zone]);
  const canEditKnowledge = Array.isArray(projectRow?.permissions)
    ? projectRow.permissions.includes("knowledge.edit")
    : identity?.permissions
      ? identity.permissions.includes("knowledge.edit")
      : identity?.role === "admin" || projectRow?.my_role === "admin";
  const section = zone === "model" ? modelSection : null;
  const showsTables =
    zone === "datasource"
      ? true
      : zone === "model" && (section === "tables" || section === "graph");
  const [search, setSearch] = useState("");
  const [graphSearch, setGraphSearch] = useState("");
  const [databaseDrawer, setDatabaseDrawer] = useState<{
    database: Database;
    search: string;
    key: number;
  } | null>(null);
  const [expandAll, setExpandAll] = useState(0);
  const [pullsOpen, setPullsOpen] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [selection, setSelection] = useState<ZoneSelection | null>(null);
  const metricRef = selection?.kind === "metric" ? selection.ref : undefined;
  const [metricConcept, setMetricConcept] = useState<string>();
  useEffect(() => {
    setMetricConcept(undefined);
    if (!metricRef || !drawerOpen || zone !== "model") return;
    const controller = new AbortController();
    const query = new URLSearchParams({
      project,
      focus: metricRef,
      depth: "1",
    });
    void fetch(`/api/v1/ontology-graph?${query}`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then((response) => {
        if (!response.ok) throw new Error();
        return response.json();
      })
      .then((graph) => {
        if (
          !controller.signal.aborted &&
          Array.isArray(graph.nodes) &&
          Array.isArray(graph.edges)
        ) {
          const concepts = new Set(
            graph.nodes
              .filter((node: OntologyGraphNode) => node.kind === "concept")
              .map((node: OntologyGraphNode) => node.ref),
          );
          const edge = graph.edges.find(
            (item: { kind: string; source: string; target: string }) =>
              item.kind === "depends_on" &&
              item.target === metricRef &&
              concepts.has(item.source),
          );
          if (edge) setMetricConcept(edge.source);
        }
      })
      .catch(() => {});
    return () => controller.abort();
  }, [metricRef, drawerOpen, zone, token, project, generation]);
  const setKnowledgeRef = useCallback(
    (modelRef: string, knowledgeRef: string) => {
      setSelection((previous) =>
        previous?.kind === "concept" && previous.ref === modelRef
          ? { ...previous, knowledgeRef }
          : previous,
      );
    },
    [],
  );
  const selectedTable =
    selection?.kind === "table" ? (selection.table ?? null) : null;
  const conceptRef = selection?.kind === "concept" ? selection.ref : null;
  const [categories, setCategories] = useState<Category[]>([]);
  const [documentStates, setDocumentStates] = useState<
    Record<string, NonNullable<Document["state"]>>
  >({});
  const selectedCategory =
    selection?.kind === "category"
      ? (categories.find((item) => item.ref === selection.ref) ??
        selection.category ??
        null)
      : null;
  const document =
    selection?.kind === "document" ? (selection.document ?? null) : null;
  const [graphCounts, setGraphCounts] = useState<{
    concepts: number;
    tables: number;
    truncated: boolean;
  } | null>(null);
  useEffect(() => {
    if (zone !== "model" || (section !== "graph" && section !== "tables"))
      return;
    const controller = new AbortController();
    setGraphCounts(null);
    const query = new URLSearchParams({
      project,
      mapped: "only",
      limit: "500",
    });
    void fetch(`/api/v1/ontology-graph?${query}`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then((response) => {
        if (!response.ok) throw new Error();
        return response.json();
      })
      .then((graph) => {
        if (!controller.signal.aborted && Array.isArray(graph.nodes))
          setGraphCounts({
            concepts: graph.nodes.filter(
              (node: OntologyGraphNode) => node.kind === "concept",
            ).length,
            tables: graph.nodes.filter(
              (node: OntologyGraphNode) => node.kind === "table",
            ).length,
            truncated: graph.truncated,
          });
      })
      .catch(() => {});
    return () => controller.abort();
  }, [zone, section, project, token, generation]);
  const [onlyMapped, setOnlyMapped] = useState(true);
  const [showSourceDocuments, setShowSourceDocuments] = useState(false);
  const [tableView, setTableView] = useState<"list" | "graph">("graph");
  const documentTarget = useRef<{ path: string; rev?: string } | null>(null);
  const [correctionTarget, setCorrectionTarget] =
    useState<CorrectionTarget | null>(null);
  const [proposalStatus, setProposalStatus] = useState("");
  const [tableDetail, setTableDetail] = useState<TableDetail | null>(null);
  const [tableDetailLoading, setTableDetailLoading] = useState(false);
  const [tableDetailError, setTableDetailError] = useState(false);
  const [categoriesLoading, setCategoriesLoading] = useState(true);
  const [categoriesFailed, setCategoriesFailed] = useState(false);
  const [categoriesForbidden, setCategoriesForbidden] = useState(false);
  const [categoriesRetry, setCategoriesRetry] = useState(0);
  const [documentLoading, setDocumentLoading] = useState(false);
  const [documentError, setDocumentError] = useState(false);
  const [freezes, setFreezes] = useState<FreezeView[] | null>(null);
  const projectGeneration = useRef(0);
  const categoriesRequest = useRef(0);
  const documentRequest = useRef(0);
  const tableRequest = useRef(0);
  const deepLinkedField = useRef<HTMLTableRowElement>(null);
  const tableTarget = useRef<Parameters<typeof openTable> | null>(null);

  const tablePage = useTablePage({
    token,
    project,
    generation,
    enabled: showsTables && loaded && !documentProject,
  });
  const concepts = useKnowledgeConcepts(
    token,
    project,
    "",
    zone === "model" && section === "concepts" && loaded && !documentProject,
  );

  useEffect(() => {
    projectGeneration.current += 1;
    categoriesRequest.current += 1;
    documentRequest.current += 1;
    tableRequest.current += 1;
    setSearch("");
    setGraphSearch("");
    setDatabaseDrawer(null);
    setPullsOpen(false);
    setDrawerOpen(false);
    setUploadMode(null);
    setSelection(null);
    setTableView("graph");
    setTableDetail(null);
    setTableDetailLoading(false);
    setTableDetailError(false);
    setCorrectionTarget(null);
    documentTarget.current = null;
    tableTarget.current = null;
    setCategories([]);
    setDocumentStates({});
    setCategoriesFailed(false);
    setCategoriesForbidden(false);
    setFreezes(null);
  }, [generation, project, token, zone]);

  useEffect(() => {
    if (zone !== "documents" || !loaded) return;
    const controller = new AbortController();
    const scope = projectGeneration.current;
    const request = ++categoriesRequest.current;
    setCategoriesLoading(true);
    setCategoriesFailed(false);
    setCategoriesForbidden(false);
    void fetch(`/api/v1/categories?${new URLSearchParams({ project })}`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then(async (response) => {
        if (response.status === 403) {
          const body = (await response.json().catch(() => null)) as {
            code?: string;
          } | null;
          if (body?.code === "retrieval_mode_forbidden") return [];
          if (
            request === categoriesRequest.current &&
            scope === projectGeneration.current
          )
            setCategoriesForbidden(true);
          return [];
        }
        if (!response.ok) throw new Error(`categories: ${response.status}`);
        return (await response.json()) as Category[];
      })
      .then((rows) => {
        if (
          controller.signal.aborted ||
          request !== categoriesRequest.current ||
          scope !== projectGeneration.current
        )
          return;
        setCategories(Array.isArray(rows) ? rows : []);
        setCategoriesLoading(false);
      })
      .catch(() => {
        if (
          controller.signal.aborted ||
          request !== categoriesRequest.current ||
          scope !== projectGeneration.current
        )
          return;
        setCategoriesFailed(true);
        setCategoriesLoading(false);
      });
    void fetch(
      `/api/v1/projects/${encodeURIComponent(project)}/category-freezes`,
      {
        headers: { Authorization: `Bearer ${token}` },
        signal: controller.signal,
      },
    )
      .then((response) => {
        if (!response.ok) return null;
        return response.json() as Promise<FreezeMatrix>;
      })
      .then((matrix) => {
        if (
          controller.signal.aborted ||
          request !== categoriesRequest.current ||
          scope !== projectGeneration.current
        )
          return;
        setFreezes(matrix ? (matrix.categories ?? []) : null);
      })
      .catch(() => {
        // Freeze data is supplemental; the category list remains readable.
      });
    return () => controller.abort();
  }, [
    categoriesRetry,
    documentProject,
    generation,
    loaded,
    project,
    token,
    zone,
  ]);

  useEffect(() => {
    if (!initialRef || !loaded || (documentProject && zone !== "documents"))
      return;
    const parsed = parseRef(initialRef);
    if (!parsed) return;
    const kind = parsed.kind.toLowerCase();
    if (zone === "model") {
      if (section === "tables" || section === "graph") {
        const parts = tablePartsFromRef(initialRef);
        if (parts) void openTable(parts.database, parts.name, parts.catalog);
        return;
      }
      setSelection({
        kind: "concept",
        ref: initialRef,
        contextRef: initialFrom,
        label: parsed.id,
        rev: parsed.rev,
        generation,
      });
    }
    if (zone === "documents" && kind === "document") {
      void openDocument(parsed.id, parsed.rev);
    }
    if (zone === "datasource") {
      const parts = tablePartsFromRef(initialRef);
      if (!parts) return;
      void openTable(parts.database, parts.name, parts.catalog);
    }
    // The initial ref is consumed once per project/route.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    documentProject,
    initialFrom,
    initialRef,
    loaded,
    project,
    section,
    zone,
  ]);

  useEffect(() => {
    if (deepLinkedField.current) {
      deepLinkedField.current.scrollIntoView?.({ block: "nearest" });
      deepLinkedField.current.focus({ preventScroll: true });
    }
  }, [initialField, tableDetail]);

  async function openDocument(path: string, rev?: string) {
    const scope = projectGeneration.current;
    const request = ++documentRequest.current;
    documentTarget.current = { path, rev };
    setSelection(null);
    setDocumentLoading(true);
    setDocumentError(false);
    try {
      const params = new URLSearchParams({
        doc_id: `document:${path}`,
        project,
      });
      if (rev) params.set("rev", rev);
      const response = await fetch(`/api/v1/document?${params}`, {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!response.ok) throw new Error(`document: ${response.status}`);
      const row = (await response.json()) as Document;
      if (
        request !== documentRequest.current ||
        scope !== projectGeneration.current
      )
        return;
      // List eligibility stays on the summary contract. A regular read can
      // supply a lifecycle label without fetching every document in the tree.
      if (!rev && row.state) {
        const state = row.state;
        setDocumentStates((previous) => ({
          ...previous,
          [`document:${path}`]: state,
        }));
      }
      setSelection({
        ref: row.ref || `document:${row.path}`,
        label: row.path,
        kind: "document",
        document: row,
        knowledgeRef: row.knowledge_ref ?? undefined,
        rev,
        generation,
        status: row.generated ? "inferred" : "verified",
      });
    } catch {
      if (
        request === documentRequest.current &&
        scope === projectGeneration.current
      )
        setDocumentError(true);
    } finally {
      if (
        request === documentRequest.current &&
        scope === projectGeneration.current
      )
        setDocumentLoading(false);
    }
  }

  async function openTable(
    database: string,
    name: string,
    catalog?: string,
    summary?: TableSummary,
  ) {
    const scope = projectGeneration.current;
    const request = ++tableRequest.current;
    if (zone === "datasource") {
      setDatabaseDrawer(null);
      setDrawerOpen(true);
    }
    tableTarget.current = [database, name, catalog, summary];
    setTableDetail(null);
    setSelection(
      summary
        ? {
            ref: summary.ref,
            label: [catalog, database, name].filter(Boolean).join("."),
            kind: "table",
            table: summary,
            generation,
          }
        : null,
    );
    setTableDetailLoading(true);
    setTableDetailError(false);
    try {
      const row = await loadTableDetail(
        token,
        database,
        name,
        project,
        catalog,
        generation,
      );
      if (
        request !== tableRequest.current ||
        scope !== projectGeneration.current
      )
        return;
      const resolved = summary ?? summaryFromDetail(row);
      setTableDetail(row);
      setSelection({
        ref: resolved.ref,
        label: [catalog, database, name].filter(Boolean).join("."),
        kind: "table",
        table: resolved,
        generation,
      });
    } catch {
      if (
        request === tableRequest.current &&
        scope === projectGeneration.current
      )
        setTableDetailError(true);
    } finally {
      if (
        request === tableRequest.current &&
        scope === projectGeneration.current
      )
        setTableDetailLoading(false);
    }
  }

  useEffect(() => {
    if (selection || initialRef || search || documentTarget.current) return;
    if (zone === "model" && section === "concepts" && concepts.items?.[0]) {
      const first = concepts.items[0];
      setSelection({
        kind: "concept",
        ref: first.ref,
        label: first.name,
        generation,
      });
    }
    if (zone === "documents" && categories.length) {
      const category = initialCategory
        ? categories.find((row) => categoryKey(row) === initialCategory)
        : categories[0];
      if (category) selectCategory(category);
    }
    // Seed the first readable object; detail navigation owns subsequent selection.
  }, [
    categories,
    concepts.items,
    generation,
    initialCategory,
    initialRef,
    section,
    search,
    selection,
    zone,
  ]);

  function selectCategory(category: Category) {
    documentRequest.current += 1;
    setDocumentLoading(false);
    setDocumentError(false);
    setSelection({
      ref: category.ref,
      label: category.name,
      kind: "category",
      category,
      generation,
      sourceCommit: freezesForCategory(freezes ?? [], category)?.source_commit,
    });
  }

  const filteredCategories = useMemo(() => {
    const needle = search.trim().toLowerCase();
    if (!needle) return categories;
    return categories.filter(
      (category) =>
        category.name.toLowerCase().includes(needle) ||
        category.ref.toLowerCase().includes(needle) ||
        category.documents.some((row) =>
          row.path.toLowerCase().includes(needle),
        ),
    );
  }, [categories, search]);

  const projectSelector = (
    <ProjectSelector
      token={token}
      value={project}
      onChange={(next) => {
        setSearch("");
        setSelection(null);
        onProjectChange(next);
      }}
      messages={t}
      includeMemberProjects
    />
  );

  if (loaded && documentProject && zone !== "documents") {
    return (
      <div className="zone-page">
        <ZoneHeader
          title={zone === "model" ? t.zoneModel : t.zoneDatasource}
          hint={zone === "model" ? t.zoneModelHint : t.zoneDatasourceHint}
        >
          {projectSelector}
        </ZoneHeader>
        <Alert type="warning" title={t.zoneDocumentProjectUnavailable} />
      </div>
    );
  }

  if (zone === "model" && section === "effective") {
    return (
      <EffectivePage
        token={token}
        messages={t}
        project={project}
        initialRef={initialRef}
        generation={generation}
        originHref={originHref}
        onReturnToOrigin={onReturnToOrigin}
        onNavigate={navigate}
      />
    );
  }

  const modelTitle =
    section === "tables" || section === "graph"
      ? "概念映射图"
      : section === "concepts"
        ? t.modelConcepts
        : section === "metrics"
          ? t.modelMetrics
          : section === "overrides"
            ? t.modelOverrides
            : t.modelKnowledge;
  const modelHint = t.zoneModelHint;
  const initialKind = initialRef
    ? parseRef(initialRef)?.kind.toLowerCase()
    : undefined;
  const graphFocus =
    initialRef &&
    initialKind &&
    ["table", "field", "concept", "metric"].includes(initialKind)
      ? initialRef
      : undefined;
  const sourceDocumentHref =
    selection?.kind === "sourceDocument"
      ? hrefFor(selection.ref, { project })
      : null;
  const selectGraphNode = (node: OntologyGraphNode) => {
    const kind = node.kind;
    if (
      kind !== "table" &&
      kind !== "document" &&
      kind !== "field" &&
      kind !== "concept" &&
      kind !== "metric"
    )
      return;
    if (kind === "table") {
      setDrawerOpen(true);
      const parts = tablePartsFromRef(node.ref);
      if (parts) void openTable(parts.database, parts.name, parts.catalog);
      return;
    }
    setDrawerOpen(true);
    setSelection({
      ref: node.ref,
      label: node.name,
      kind: kind === "document" ? "sourceDocument" : kind,
      generation,
    });
  };

  const listState = (kind: ListStateKind) => (
    <ListState
      kind={kind}
      messages={t}
      onRetry={
        zone === "datasource"
          ? kind === "more-error"
            ? tablePage.loadMore
            : tablePage.retryFirstPage
          : zone === "model"
            ? section === "tables" || section === "graph"
              ? kind === "more-error"
                ? tablePage.loadMore
                : tablePage.retryFirstPage
              : kind === "more-error"
                ? concepts.showMore
                : concepts.retryFirstPage
            : () => setCategoriesRetry((value) => value + 1)
      }
      onClearSearch={search ? () => setSearch("") : undefined}
    />
  );

  const tableBrowser = (readOnly: boolean) => (
    <>
      {(tablePage.firstPageFailed || tablePage.moreFailed) &&
        listState(tablePage.firstPageFailed ? "first-error" : "more-error")}
      {tablePage.forbidden && listState("forbidden")}
      {!tablePage.firstPageFailed &&
        !tablePage.forbidden &&
        tablePage.loading &&
        tablePage.items.length === 0 &&
        listState("loading")}
      {!tablePage.firstPageFailed &&
        !tablePage.forbidden &&
        !tablePage.loading &&
        tablePage.items.length === 0 &&
        listState("empty")}
      <ul
        className="zone-option-list"
        role="listbox"
        aria-label={readOnly ? t.modelTables : t.navigationDatasource}
      >
        {tablePage.items.map((row) => (
          <li key={row.ref}>
            <button
              type="button"
              role="option"
              aria-selected={selectedTable?.ref === row.ref}
              className="zone-option"
              onKeyDown={(event) => focusAdjacentOption(event)}
              onClick={() =>
                void openTable(
                  row.database,
                  row.name,
                  row.catalog ?? undefined,
                  row,
                )
              }
            >
              <span>
                {row.catalog ? `${row.catalog}.` : ""}
                {row.database}.{row.name}
              </span>
              <span className="muted">{row.comment}</span>
            </button>
          </li>
        ))}
      </ul>
      {tablePage.nextCursor && (
        <Button
          className="zone-load-more"
          loading={tablePage.loadingMore}
          onClick={tablePage.loadMore}
        >
          {t.loadMore}
        </Button>
      )}
      {tableDetailLoading && (
        <p role="status" className="muted">
          {t.loadingTable}
        </p>
      )}
      {tableDetailError && (
        <Alert
          type="error"
          title={t.tableDetailError}
          action={
            <Button
              size="small"
              onClick={() => {
                if (tableTarget.current) void openTable(...tableTarget.current);
              }}
            >
              {t.retry}
            </Button>
          }
        />
      )}
      {selectedTable && (
        <section className="zone-detail" aria-label={t.fields}>
          {readOnly && (
            <>
              <Tag>{t.l0aReadonlyBadge}</Tag>{" "}
              <a
                href={datasourceTableHref(selectedTable, project)}
                onClick={(event) => {
                  event.preventDefault();
                  navigate(datasourceTableHref(selectedTable, project));
                }}
              >
                {t.goToDatasourceObjection}
              </a>{" "}
              <a
                href={tablePullHistoryHref(selectedTable, project)}
                onClick={(event) => {
                  event.preventDefault();
                  navigate(tablePullHistoryHref(selectedTable, project));
                }}
              >
                {t.viewPullHistory}
              </a>
            </>
          )}
          <h2>
            {selectedTable.catalog ? `${selectedTable.catalog}.` : ""}
            {selectedTable.database}.{selectedTable.name}
          </h2>
          {!!tableDetail?.relationships?.length && (
            <ul aria-label={t.foreignKeys}>
              {tableDetail.relationships.map((relation) => (
                <li key={relation.ref}>
                  <a
                    href={
                      hrefFor(relation.ref, {
                        project,
                        from: tableDetail.ref,
                      }) ?? undefined
                    }
                  >
                    {relation.name || relation.ref}
                  </a>
                </li>
              ))}
            </ul>
          )}
          {(tableDetail?.fields ?? []).length > 0 && (
            <div className="zone-table-scroll">
              <table className="zone-field-table">
                <thead>
                  <tr>
                    <th>{t.field}</th>
                    <th>{t.dataType}</th>
                    <th>{t.comment}</th>
                  </tr>
                </thead>
                <tbody>
                  {(tableDetail?.fields ?? []).map((field) => (
                    <tr
                      key={field.name}
                      ref={
                        field.name === initialField &&
                        selectedTable.ref.split("@")[0] ===
                          initialRef?.split("@")[0]
                          ? deepLinkedField
                          : undefined
                      }
                      tabIndex={field.name === initialField ? -1 : undefined}
                    >
                      <td>{field.name}</td>
                      <td>{field.type}</td>
                      <td>
                        {field.comment}
                        {field.partition ? ` · ${t.partition}` : ""}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}
    </>
  );

  return (
    <div className="zone-page">
      <ZoneHeader
        title={
          zone === "model"
            ? modelTitle
            : zone === "documents"
              ? t.zoneDocuments
              : t.zoneDatasource
        }
        hint={
          zone === "model"
            ? modelHint
            : zone === "documents"
              ? t.zoneDocumentsHint
              : t.zoneDatasourceHint
        }
        total={
          zone === "datasource"
            ? instanceId
              ? undefined
              : tablePage.firstPageFailed ||
                  tablePage.forbidden ||
                  (tablePage.loading && tablePage.items.length === 0)
                ? undefined
                : tablePage.total
            : zone === "model"
              ? section === "tables" || section === "graph"
                ? tablePage.firstPageFailed ||
                  tablePage.forbidden ||
                  (tablePage.loading && tablePage.items.length === 0)
                  ? undefined
                  : tablePage.total
                : section === "concepts"
                  ? concepts.firstPageFailed ||
                    concepts.forbidden ||
                    (concepts.loading && !concepts.items?.length)
                    ? undefined
                    : concepts.total
                  : undefined
              : categoriesLoading || categoriesFailed || categoriesForbidden
                ? undefined
                : filteredCategories.reduce(
                    (sum, category) => sum + category.documents.length,
                    0,
                  )
        }
      >
        {projectSelector}
      </ZoneHeader>
      <div className="zone-workspace">
        <div
          className={`zone-main${zone === "documents" ? " zone-documents" : ""}`}
        >
          {zone === "model" &&
            (section === "tables" || section === "graph") && (
              <>
                <div className="zone-l0a-actions">
                  <div
                    className="zone-view-switch"
                    role="group"
                    aria-label={`${t.modelTables} · ${t.ontologyGraph}`}
                  >
                    <Button
                      size="small"
                      type={tableView === "list" ? "primary" : "default"}
                      aria-pressed={tableView === "list"}
                      onClick={() => setTableView("list")}
                    >
                      {t.ontologyGraphList}
                    </Button>
                    <Button
                      size="small"
                      type={tableView === "graph" ? "primary" : "default"}
                      aria-pressed={tableView === "graph"}
                      onClick={() => setTableView("graph")}
                    >
                      {t.ontologyGraphGraph}
                    </Button>
                  </div>
                  <label>
                    <input
                      type="checkbox"
                      checked={onlyMapped}
                      onChange={(event) => setOnlyMapped(event.target.checked)}
                    />
                    只显示已映射表
                  </label>
                  <label>
                    <input
                      type="checkbox"
                      checked={showSourceDocuments}
                      onChange={(event) => {
                        const checked = event.target.checked;
                        setShowSourceDocuments(checked);
                        if (!checked && selection?.kind === "sourceDocument") {
                          setDrawerOpen(false);
                          setSelection(null);
                        }
                      }}
                    />{" "}
                    {t.ontologyGraphShowDocuments}
                  </label>
                  {graphCounts && (
                    <span className="zone-graph-count">
                      {graphCounts.truncated ? "当前显示" : "共"}{" "}
                      {graphCounts.concepts} 概念 · {graphCounts.tables} 映射表
                    </span>
                  )}
                </div>
                <DetailDrawer
                  open={drawerOpen}
                  project={project}
                  zone={zone}
                  onClose={() => setDrawerOpen(false)}
                >
                  {drawerOpen && (
                    <>
                      {selection?.kind === "sourceDocument" && (
                        <section className="zone-detail">
                          <p className="muted">
                            {t.ontologyGraphSourceDocument}
                          </p>
                          <h2>{selection.label}</h2>
                          <p>
                            <code>{selection.ref}</code>
                          </p>
                          {sourceDocumentHref && (
                            <a
                              href={sourceDocumentHref}
                              onClick={(event) => {
                                if (
                                  event.ctrlKey ||
                                  event.metaKey ||
                                  event.shiftKey ||
                                  event.altKey
                                )
                                  return;
                                event.preventDefault();
                                navigate(sourceDocumentHref);
                              }}
                            >
                              {t.ontologyGraphOpenDocument}
                            </a>
                          )}
                        </section>
                      )}
                      {selection?.kind === "concept" && (
                        <KnowledgeConceptDetail
                          conceptRef={selection.ref}
                          token={token}
                          project={project}
                          tables={[]}
                          messages={t}
                          onSelectTable={(table) => {
                            const href = hrefFor(table.ref, { project });
                            if (href) navigate(href);
                          }}
                          onOpenMetric={(ref) => {
                            const href = hrefFor(ref, { project });
                            if (href) navigate(href);
                          }}
                          onOpenDocument={(ref) => {
                            const href = hrefFor(ref, { project });
                            if (href) navigate(href);
                          }}
                          onProposeCorrection={(target, label) =>
                            setCorrectionTarget({
                              target,
                              label,
                              category: "caliber",
                            })
                          }
                        />
                      )}
                      {selection?.kind === "metric" && (
                        <>
                          <ModelObjectDetail
                            token={token}
                            project={project}
                            modelRef={selection.ref}
                            from={metricConcept}
                            messages={t}
                            onKnowledgeRef={setKnowledgeRef}
                          />
                          {metricConcept && (
                            <KnowledgeConceptDetail
                              conceptRef={metricConcept}
                              token={token}
                              project={project}
                              tables={[]}
                              messages={t}
                              onSelectTable={(table) => {
                                const href = hrefFor(table.ref, { project });
                                if (href) navigate(href);
                              }}
                              onOpenDocument={(ref) => {
                                const href = hrefFor(ref, { project });
                                if (href) navigate(href);
                              }}
                              onProposeCorrection={(target, label) =>
                                setCorrectionTarget({
                                  target,
                                  label,
                                  category: "caliber",
                                })
                              }
                            />
                          )}
                          <Button
                            onClick={() =>
                              setCorrectionTarget({
                                target: selection.ref,
                                label: selection.label,
                                category: "caliber",
                              })
                            }
                          >
                            {t.proposeCorrection}
                          </Button>
                        </>
                      )}
                      {tableDetailLoading && (
                        <p role="status" className="muted">
                          {t.loadingTable}
                        </p>
                      )}
                      {tableDetailError && (
                        <Alert
                          type="error"
                          title={t.tableDetailError}
                          action={
                            <Button
                              size="small"
                              onClick={() => {
                                if (tableTarget.current)
                                  void openTable(...tableTarget.current);
                              }}
                            >
                              {t.retry}
                            </Button>
                          }
                        />
                      )}
                      {selectedTable && (
                        <section className="zone-detail" aria-label={t.fields}>
                          <h2>
                            {selectedTable.catalog
                              ? `${selectedTable.catalog}.`
                              : ""}
                            {selectedTable.database}.{selectedTable.name}
                          </h2>
                          <Button
                            onClick={() =>
                              setCorrectionTarget({
                                target: selectedTable.ref,
                                label: `${selectedTable.database}.${selectedTable.name}`,
                                category: "metadata",
                              })
                            }
                          >
                            {t.proposeCorrection}
                          </Button>
                          {proposalStatus && (
                            <Alert type="success" title={proposalStatus} />
                          )}
                          {!!tableDetail?.relationships?.length && (
                            <ul aria-label={t.foreignKeys}>
                              {tableDetail.relationships.map((relation) => (
                                <li key={relation.ref}>
                                  <a
                                    href={
                                      datasourceHrefFor(relation.ref, {
                                        project,
                                        from: tableDetail.ref,
                                      }) ?? undefined
                                    }
                                  >
                                    {relation.name || relation.ref}
                                  </a>
                                </li>
                              ))}
                            </ul>
                          )}
                          {(tableDetail?.fields ?? []).length > 0 && (
                            <div className="zone-table-scroll">
                              <table className="zone-field-table">
                                <thead>
                                  <tr>
                                    <th>{t.field}</th>
                                    <th>{t.dataType}</th>
                                    <th>{t.comment}</th>
                                    <th>{t.proposeCorrection}</th>
                                  </tr>
                                </thead>
                                <tbody>
                                  {(tableDetail?.fields ?? []).map((field) => (
                                    <tr
                                      key={field.name}
                                      ref={
                                        field.name === initialField &&
                                        selectedTable.ref.split("@")[0] ===
                                          initialRef?.split("@")[0]
                                          ? deepLinkedField
                                          : undefined
                                      }
                                      tabIndex={
                                        field.name === initialField
                                          ? -1
                                          : undefined
                                      }
                                    >
                                      <td>{field.name}</td>
                                      <td>{field.type}</td>
                                      <td>
                                        {field.comment}
                                        {field.partition
                                          ? ` · ${t.partition}`
                                          : ""}
                                      </td>
                                      <td>
                                        <Button
                                          size="small"
                                          aria-label={`${t.proposeCorrection} ${field.name}`}
                                          onClick={() =>
                                            setCorrectionTarget({
                                              target: `field:${selectedTable.catalog ? `${selectedTable.catalog}.` : ""}${selectedTable.database}.${selectedTable.name}.${field.name}`,
                                              label: field.name,
                                              category: "metadata",
                                            })
                                          }
                                        >
                                          {t.proposeCorrectionShort}
                                        </Button>
                                      </td>
                                    </tr>
                                  ))}
                                </tbody>
                              </table>
                            </div>
                          )}
                        </section>
                      )}
                      {selectedTable && (
                        <a
                          href={`/datasource?${new URLSearchParams({ project })}`}
                          onClick={(event) => {
                            event.preventDefault();
                            navigate(
                              `/datasource?${new URLSearchParams({ project })}`,
                            );
                          }}
                        >
                          {t.viewInDtbData}
                        </a>
                      )}
                    </>
                  )}
                </DetailDrawer>
                {tableView === "list" ? (
                  tableBrowser(true)
                ) : (
                  <OntologyGraph
                    token={token}
                    project={project}
                    messages={t}
                    generation={generation}
                    focus={graphFocus}
                    onlyMapped={onlyMapped}
                    includeDocuments={showSourceDocuments}
                    onSelect={selectGraphNode}
                  />
                )}
              </>
            )}

          {zone === "model" && section === "concepts" && (
            <>
              {concepts.forbidden && listState("forbidden")}
              {concepts.firstPageFailed && listState("first-error")}
              {concepts.moreFailed && listState("more-error")}
              {!concepts.firstPageFailed &&
                concepts.loading &&
                !concepts.items?.length &&
                listState("loading")}
              {!concepts.firstPageFailed &&
                !concepts.loading &&
                concepts.items?.length === 0 &&
                listState("empty")}
              <ul
                className="zone-option-list"
                role="listbox"
                aria-label={t.navigationModel}
              >
                {(concepts.items ?? []).map((item) => (
                  <li key={item.ref}>
                    <button
                      type="button"
                      role="option"
                      aria-selected={conceptRef === item.ref}
                      className="zone-option"
                      onKeyDown={(event) => focusAdjacentOption(event)}
                      onClick={() => {
                        setSelection({
                          ref: item.ref,
                          label: item.name,
                          kind: "concept",
                          generation,
                        });
                      }}
                    >
                      <span>{item.name}</span>
                      <code>{item.ref}</code>
                    </button>
                  </li>
                ))}
              </ul>
              {concepts.remaining > 0 && (
                <Button
                  className="zone-load-more"
                  loading={concepts.loading}
                  onClick={concepts.showMore}
                >
                  {t.loadMore} ({concepts.remaining})
                </Button>
              )}
              {conceptRef &&
                parseRef(conceptRef)?.kind.toLowerCase() !== "concept" && (
                  <ModelObjectDetail
                    key={JSON.stringify([conceptRef, initialFrom])}
                    from={initialFrom}
                    token={token}
                    project={project}
                    modelRef={conceptRef}
                    messages={t}
                    onKnowledgeRef={setKnowledgeRef}
                  />
                )}
              {conceptRef &&
                parseRef(conceptRef)?.kind.toLowerCase() === "concept" && (
                  <section
                    className="zone-detail"
                    aria-label={t.navigationModel}
                  >
                    <KnowledgeConceptDetail
                      key={JSON.stringify([project, conceptRef])}
                      conceptRef={conceptRef}
                      token={token}
                      project={project}
                      tables={[]}
                      onSelectTable={(table) => {
                        const href = hrefFor(table.ref, { project });
                        if (href) navigate(href);
                      }}
                      onOpenMetric={(ref) => {
                        const href = hrefFor(ref, {
                          project,
                          from: conceptRef,
                        });
                        if (href) navigate(href);
                      }}
                      onOpenDocument={(ref) => {
                        const href = hrefFor(ref, { project });
                        if (href) navigate(href);
                      }}
                      onProposeCorrection={(target, label) =>
                        setCorrectionTarget({
                          target,
                          label,
                          category: "caliber",
                        })
                      }
                      messages={t}
                    />
                    {proposalStatus && (
                      <Alert type="success" title={proposalStatus} />
                    )}
                  </section>
                )}
            </>
          )}

          {zone === "model" &&
            (section === "metrics" ||
              section === "overrides" ||
              section === "knowledge") && (
              <>
                {conceptRef ? (
                  <ModelObjectDetail
                    key={JSON.stringify([conceptRef, initialFrom])}
                    from={initialFrom}
                    token={token}
                    project={project}
                    modelRef={conceptRef}
                    messages={t}
                    onKnowledgeRef={setKnowledgeRef}
                  />
                ) : (
                  <Alert type="info" title={t.modelSectionNotWired} />
                )}
              </>
            )}

          {zone === "datasource" && loaded && (
            <>
              <DatasourceSummary
                token={token}
                project={project}
                total={
                  tablePage.firstPageFailed ||
                  tablePage.forbidden ||
                  tablePage.loading
                    ? undefined
                    : tablePage.total
                }
                canTriggerPull={canTriggerPull}
                onShowPulls={() => setPullsOpen(true)}
              />
              {pullsOpen && (
                <PullsPanel
                  token={token}
                  project={project}
                  messages={t}
                  instanceId={instanceId}
                  canTriggerPull={canTriggerPull}
                  onOpenInstance={(id) =>
                    navigate(
                      `/datasource/${encodeURIComponent(id)}?${new URLSearchParams({ project })}`,
                    )
                  }
                />
              )}
              <section className="zone-instance-graph">
                <div className="zone-instance-graph-head">
                  <h2>{t.physicalHierarchy}</h2>
                  <span>{t.physicalHierarchyScope}</span>
                  <Input
                    placeholder={t.locateTable}
                    value={graphSearch}
                    onChange={(event) => setGraphSearch(event.target.value)}
                  />
                  <Button onClick={() => setExpandAll((value) => value + 1)}>
                    {t.expandAll}
                  </Button>
                </div>
                <PhysicalHierarchyGraph
                  token={token}
                  project={project}
                  generation={generation}
                  instanceId={instanceId}
                  search={graphSearch}
                  expandAll={expandAll}
                  onDatabaseClick={(database, search = "") => {
                    tableRequest.current += 1;
                    setDatabaseDrawer((previous) => ({
                      database,
                      search,
                      key: (previous?.key ?? 0) + 1,
                    }));
                    setDrawerOpen(true);
                  }}
                />
              </section>
              <p className="datasource-note">{t.datasourceNote}</p>
              <DetailDrawer
                open={drawerOpen}
                project={project}
                zone={zone}
                onClose={() => setDrawerOpen(false)}
              >
                {databaseDrawer && (
                  <DatabaseTableList
                    key={databaseDrawer.key}
                    database={databaseDrawer.database}
                    initialSearch={databaseDrawer.search}
                    token={token}
                    project={project}
                    generation={generation}
                    onTableClick={(table) => {
                      setDatabaseDrawer(null);
                      void openTable(
                        table.database,
                        table.name,
                        table.catalog ?? undefined,
                      );
                    }}
                  />
                )}
                {!databaseDrawer && (
                  <>
                    {tableDetailLoading && (
                      <p role="status" className="muted">
                        {t.loadingTable}
                      </p>
                    )}
                    {tableDetailError && (
                      <Alert
                        type="error"
                        title={t.tableDetailError}
                        action={
                          <Button
                            size="small"
                            onClick={() => {
                              if (tableTarget.current)
                                void openTable(...tableTarget.current);
                            }}
                          >
                            {t.retry}
                          </Button>
                        }
                      />
                    )}
                    {selectedTable && (
                      <section className="zone-detail" aria-label={t.fields}>
                        <h2>
                          {selectedTable.catalog
                            ? `${selectedTable.catalog}.`
                            : ""}
                          {selectedTable.database}.{selectedTable.name}
                        </h2>
                        <Button
                          onClick={() =>
                            setCorrectionTarget({
                              target: selectedTable.ref,
                              label: `${selectedTable.database}.${selectedTable.name}`,
                              category: "metadata",
                            })
                          }
                        >
                          {t.proposeCorrection}
                        </Button>
                        {proposalStatus && (
                          <Alert type="success" title={proposalStatus} />
                        )}
                        {!!tableDetail?.relationships?.length && (
                          <ul aria-label={t.foreignKeys}>
                            {tableDetail.relationships.map((relation) => (
                              <li key={relation.ref}>
                                <a
                                  href={
                                    datasourceHrefFor(relation.ref, {
                                      project,
                                      from: tableDetail.ref,
                                    }) ?? undefined
                                  }
                                >
                                  {relation.name || relation.ref}
                                </a>
                              </li>
                            ))}
                          </ul>
                        )}
                        {(tableDetail?.fields ?? []).length > 0 && (
                          <div className="zone-table-scroll">
                            <table className="zone-field-table">
                              <thead>
                                <tr>
                                  <th>{t.field}</th>
                                  <th>{t.dataType}</th>
                                  <th>{t.comment}</th>
                                  <th>{t.proposeCorrection}</th>
                                </tr>
                              </thead>
                              <tbody>
                                {(tableDetail?.fields ?? []).map((field) => (
                                  <tr
                                    key={field.name}
                                    ref={
                                      field.name === initialField &&
                                      selectedTable.ref.split("@")[0] ===
                                        initialRef?.split("@")[0]
                                        ? deepLinkedField
                                        : undefined
                                    }
                                    tabIndex={
                                      field.name === initialField
                                        ? -1
                                        : undefined
                                    }
                                  >
                                    <td>{field.name}</td>
                                    <td>{field.type}</td>
                                    <td>
                                      {field.comment}
                                      {field.partition
                                        ? ` · ${t.partition}`
                                        : ""}
                                    </td>
                                    <td>
                                      <Button
                                        size="small"
                                        aria-label={`${t.proposeCorrection} ${field.name}`}
                                        onClick={() =>
                                          setCorrectionTarget({
                                            target: `field:${selectedTable.catalog ? `${selectedTable.catalog}.` : ""}${selectedTable.database}.${selectedTable.name}.${field.name}`,
                                            label: field.name,
                                            category: "metadata",
                                          })
                                        }
                                      >
                                        {t.proposeCorrectionShort}
                                      </Button>
                                    </td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>
                        )}
                      </section>
                    )}
                    {selectedTable && (
                      <a
                        href={`/model?${new URLSearchParams({ project, focus: selectedTable.ref })}`}
                        onClick={(event) => {
                          event.preventDefault();
                          navigate(
                            `/model?${new URLSearchParams({ project, focus: selectedTable.ref })}`,
                          );
                        }}
                      >
                        {t.viewSemanticMapping}
                      </a>
                    )}
                  </>
                )}
              </DetailDrawer>
            </>
          )}

          {zone === "documents" && (
            <>
              <div className="documents-uploader">
                <span className="documents-upload-hint">
                  {t.documentsUploadHint}
                </span>
                {canEditKnowledge && (
                  <Button
                    disabled={documentProject}
                    onClick={() => setUploadMode("category")}
                  >
                    {t.documentsAddCategory}
                  </Button>
                )}
                {canEditKnowledge && (
                  <span
                    title={
                      documentProject
                        ? t.zoneDocumentProjectUnavailable
                        : undefined
                    }
                  >
                    <Button
                      type="primary"
                      disabled={documentProject}
                      onClick={() => setUploadMode("upload")}
                    >
                      {t.documentsUpload}
                    </Button>
                  </span>
                )}
              </div>
              {uploadMode && (
                <UploadDialog
                  projectId={project}
                  token={token}
                  messages={t}
                  useCategoryRefs
                  focusNewCategory={uploadMode === "category"}
                  defaultCategory={
                    selectedCategory
                      ? categoryKey(selectedCategory)
                      : (document?.category ?? "")
                  }
                  onCancel={() => setUploadMode(null)}
                  onSuccess={() => {
                    setUploadMode(null);
                    setCategoriesRetry((value) => value + 1);
                  }}
                />
              )}
              <div className="documents-grid">
                <div className="documents-tree">
                  <Input
                    allowClear
                    aria-label={t.searchDocuments}
                    data-zone-search="true"
                    placeholder={t.searchDocuments}
                    value={search}
                    onChange={(event) => setSearch(event.target.value)}
                  />
                  {categoriesFailed && listState("first-error")}
                  {categoriesForbidden && listState("forbidden")}
                  {categoriesLoading && listState("loading")}
                  {!categoriesLoading &&
                    !categoriesFailed &&
                    !categoriesForbidden &&
                    filteredCategories.length === 0 &&
                    listState("empty")}
                  <ul
                    className="zone-category-list"
                    role="listbox"
                    aria-label={t.navigationDocuments}
                  >
                    {filteredCategories.map((category) => {
                      const refs = category.documents
                        .filter(
                          (row) => documentMigrationState(row) === "pending",
                        )
                        .map((row) => row.ref);
                      const needle = search.trim().toLowerCase();
                      const categoryMatches =
                        category.name.toLowerCase().includes(needle) ||
                        category.ref.toLowerCase().includes(needle);
                      const visibleDocuments = category.documents.filter(
                        (row) =>
                          !needle ||
                          categoryMatches ||
                          row.path.toLowerCase().includes(needle),
                      );
                      const renderDocumentNodes = (
                        nodes: DocumentTreeNode[],
                        depth: number,
                        parentKey: string,
                      ): React.ReactNode =>
                        nodes.map((node) => {
                          if (node.kind === "directory") {
                            const key = `${parentKey}/${node.name}`;
                            return (
                              <Fragment key={key}>
                                <div
                                  className="documents-directory"
                                  data-depth={depth}
                                  style={{
                                    paddingLeft: documentTreeIndent(depth),
                                  }}
                                >
                                  <span className="documents-directory-name">
                                    {node.name}
                                  </span>
                                  <span className="muted documents-directory-count">
                                    {t.documentCount.replace(
                                      "{count}",
                                      String(node.count),
                                    )}
                                  </span>
                                </div>
                                {renderDocumentNodes(
                                  node.children,
                                  depth + 1,
                                  key,
                                )}
                              </Fragment>
                            );
                          }
                          const row = node.document;
                          return (
                            <div
                              className={`documents-row${
                                migrationRefs.includes(row.ref)
                                  ? " is-selected"
                                  : ""
                              }`}
                              key={row.ref}
                              data-depth={depth}
                              data-document-path={row.path}
                              style={{ paddingLeft: documentTreeIndent(depth) }}
                            >
                              <input
                                type="checkbox"
                                aria-label={t.documentSelect.replace(
                                  "{path}",
                                  row.path,
                                )}
                                checked={migrationRefs.includes(row.ref)}
                                disabled={
                                  documentProject ||
                                  migrationBusy ||
                                  documentMigrationState(row) !== "pending"
                                }
                                onChange={(event) =>
                                  setMigrationRefs((previous) =>
                                    event.target.checked
                                      ? [...previous, row.ref]
                                      : previous.filter(
                                          (ref) => ref !== row.ref,
                                        ),
                                  )
                                }
                              />
                              <button
                                type="button"
                                className="zone-document-link"
                                onClick={() => {
                                  const parsed = parseRef(row.ref);
                                  void openDocument(
                                    parsed?.id ?? row.path,
                                    parsed?.rev,
                                  );
                                }}
                              >
                                <span
                                  className="zone-document-name"
                                  title={row.path}
                                >
                                  {row.path.split("/").pop()}
                                </span>
                                {row.coexistence?.divergent === true && (
                                  <Tag color="orange">
                                    {t.documentDivergence}
                                  </Tag>
                                )}
                              </button>
                              <DocumentMigrationTag
                                document={{
                                  ...row,
                                  state: documentStates[row.ref],
                                }}
                                messages={t}
                              />
                            </div>
                          );
                        });
                      return (
                        <li key={category.ref}>
                          <div className="documents-category">
                            <input
                              type="checkbox"
                              aria-label={t.documentSelectAll.replace(
                                "{category}",
                                category.name,
                              )}
                              disabled={
                                documentProject ||
                                migrationBusy ||
                                refs.length === 0
                              }
                              checked={
                                refs.length > 0 &&
                                refs.every((ref) => migrationRefs.includes(ref))
                              }
                              onChange={(event) =>
                                setMigrationRefs((previous) =>
                                  event.target.checked
                                    ? Array.from(
                                        new Set([...previous, ...refs]),
                                      )
                                    : previous.filter(
                                        (ref) => !refs.includes(ref),
                                      ),
                                )
                              }
                            />
                            <button
                              type="button"
                              role="option"
                              aria-selected={
                                selectedCategory?.ref === category.ref
                              }
                              onKeyDown={focusAdjacentOption}
                              onClick={() => selectCategory(category)}
                            >
                              {category.name}{" "}
                              <span className="muted">
                                {t.documentCount.replace(
                                  "{count}",
                                  String(category.documents.length),
                                )}
                              </span>
                            </button>
                          </div>
                          <div
                            className="documents-branch"
                            aria-label={t.documentDirectory.replace(
                              "{category}",
                              category.name,
                            )}
                          >
                            {renderDocumentNodes(
                              buildDocumentTree(visibleDocuments),
                              0,
                              category.ref,
                            )}
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                  <div className="documents-migrate">
                    <span>
                      {t.documentsSelected.replace(
                        "{count}",
                        String(migrationRefs.length),
                      )}
                    </span>
                    <Button
                      type="primary"
                      disabled={migrationBusy || migrationRefs.length === 0}
                      onClick={() => setMigrationConfirm(true)}
                    >
                      {t.documentsMigrate}
                    </Button>
                    {migrationRefs.length > 0 && (
                      <Button
                        disabled={migrationBusy}
                        onClick={() => setMigrationRefs([])}
                      >
                        {t.documentsClearSelection}
                      </Button>
                    )}
                    <small>{t.documentsMigrateHint}</small>
                  </div>
                </div>
                <div className="documents-reading">
                  {selectedCategory && (
                    <>
                      <h2>{selectedCategory.name}</h2>
                      {selectedCategory.description && (
                        <p>{selectedCategory.description}</p>
                      )}
                      {(() => {
                        const freeze = freezesForCategory(
                          freezes ?? [],
                          selectedCategory,
                        );
                        return freeze?.write_locked ? (
                          <p className="zone-frozen-reason">
                            {markdownWriteLockMessage(
                              {
                                code: `category_${freeze.state}`,
                                source_commit: freeze.source_commit,
                              },
                              t,
                            )}
                          </p>
                        ) : null;
                      })()}
                    </>
                  )}
                  <Modal
                    title={t.documentsMigrateTitle}
                    open={migrationConfirm}
                    onOk={() => void startMigration()}
                    onCancel={() => setMigrationConfirm(false)}
                    okText={t.documentsMigrateConfirm}
                    cancelText={t.cancel}
                  >
                    <p>{t.documentsMigrateDescription}</p>
                  </Modal>
                  {migrationError && (
                    <Alert type="error" title={migrationError} />
                  )}
                  {migrationSkipped.length > 0 && (
                    <Alert
                      type="warning"
                      title={t.documentsSkipped}
                      description={
                        <ul>
                          {migrationSkipped.map((item, index) => (
                            <li key={index}>
                              {typeof item === "string"
                                ? t.documentsSkippedReason.replace(
                                    "{document}",
                                    item,
                                  )
                                : JSON.stringify(item)}
                            </li>
                          ))}
                        </ul>
                      }
                    />
                  )}
                  {migrationTask && (
                    <p role="status">
                      {t.documentsMigrationStatus.replace(
                        "{status}",
                        migrationTask.status,
                      )}{" "}
                      · {migrationTask.progress.processed}/
                      {migrationTask.progress.total}
                      {migrationTask.truncated
                        ? ` · ${t.documentsMigrationTruncated}`
                        : ""}
                      {migrationTask.snapshot_id
                        ? ` · ${t.documentsMigrationSnapshot.replace("{snapshot}", migrationTask.snapshot_id)}`
                        : ""}
                    </p>
                  )}
                  {migrationTask?.snapshot_id && !migrationBusy && (
                    <DocumentTaskSnapshot
                      snapshotId={migrationTask.snapshot_id}
                      token={token}
                    />
                  )}
                  {migrationBusy && !migrationTask && (
                    <p role="status">{t.documentsMigrationSubmitting}</p>
                  )}
                  {documentLoading && <p className="muted">{t.listLoading}</p>}
                  {documentError && (
                    <Alert
                      type="error"
                      title={t.listFirstPageFailed}
                      action={
                        <Button
                          size="small"
                          onClick={() => {
                            const target = documentTarget.current;
                            if (target)
                              void openDocument(target.path, target.rev);
                          }}
                        >
                          {t.listRetry}
                        </Button>
                      }
                    />
                  )}
                  {document && (
                    <article className="zone-detail zone-document">
                      <header className="zone-document-head">
                        <h2>{document.path}</h2>
                        {selection?.rev && <code>{selection.rev}</code>}
                        <DocumentMigrationTag
                          document={document}
                          messages={t}
                        />
                        {documentMigrationState(document) === "migrated" && (
                          <a
                            href="/model"
                            onClick={(event) => {
                              event.preventDefault();
                              navigate("/model");
                            }}
                          >
                            {t.documentViewOntology}
                          </a>
                        )}
                        {document.generated && <Tag>{t.generatedReadOnly}</Tag>}
                        {document.state?.lifecycle === "retired" && (
                          <Tag>{t.documentRetired}</Tag>
                        )}
                      </header>
                      {document.coexistence && (
                        <>
                          {document.coexistence.divergent !== false && (
                            <Alert
                              type="warning"
                              title={
                                document.coexistence.divergent
                                  ? t.documentDivergence
                                  : t.documentComparisonUnavailable
                              }
                            />
                          )}
                          <ul>
                            {document.coexistence.entries.map((ref) => {
                              const href = hrefFor(ref, { project });
                              return (
                                href && (
                                  <li key={ref}>
                                    <a href={href}>{ref}</a>
                                  </li>
                                )
                              );
                            })}
                          </ul>
                        </>
                      )}
                      {!selection?.rev &&
                        document.state?.lifecycle !== "retired" &&
                        (() => {
                          const category = categories.find(
                            (row) =>
                              row.name === document.category ||
                              categoryKey(row) === document.category,
                          );
                          const categoryId = parseRef(document.ref)?.id.split(
                            "/",
                          )[0];
                          const freeze = category
                            ? freezesForCategory(freezes ?? [], category)
                            : freezes?.find(
                                (row) =>
                                  row.category === document.category ||
                                  row.category === categoryId,
                              );
                          return freeze?.write_locked ? (
                            <>
                              <p className="zone-frozen-reason">
                                {markdownWriteLockMessage(
                                  {
                                    code: `category_${freeze.state}`,
                                    source_commit: freeze.source_commit,
                                  },
                                  t,
                                )}
                              </p>
                              <Button disabled title={t.frozenEntryDisabled}>
                                {t.proposeCorrection}
                              </Button>
                            </>
                          ) : document.coexistence ? (
                            <>
                              {document.coexistence.entries.length > 0 && (
                                <p>{t.structuredDocumentReadOnly}</p>
                              )}
                              <Button
                                disabled
                                title={
                                  document.coexistence.entries.length > 0
                                    ? t.structuredDocumentReadOnly
                                    : t.documentComparisonUnavailable
                                }
                              >
                                {t.proposeCorrection}
                              </Button>
                            </>
                          ) : (
                            <>
                              {freezes === null && (
                                <p className="muted">
                                  {t.freezeStatusUnavailable}
                                </p>
                              )}
                              <Button
                                disabled={freezes === null}
                                onClick={() =>
                                  setCorrectionTarget({
                                    target:
                                      document.ref ||
                                      `document:${document.path}`,
                                    label: document.path,
                                    sourceGenerated: document.generated,
                                    category: "caliber",
                                  })
                                }
                              >
                                {t.proposeCorrection}
                              </Button>
                            </>
                          );
                        })()}
                      {selection?.rev && (
                        <Button
                          onClick={() => {
                            const target = documentTarget.current;
                            if (target) {
                              const current = hrefFor(
                                `document:${target.path}`,
                                {
                                  project,
                                },
                              );
                              if (current) navigate(current);
                            }
                          }}
                        >
                          {t.documentCurrentRevision}
                        </Button>
                      )}
                      {!selection?.rev &&
                        parseRef(document.knowledge_ref ?? "")?.rev && (
                          <Button
                            onClick={() => {
                              const revision = parseRef(
                                document.knowledge_ref ?? "",
                              )?.rev;
                              const target = documentTarget.current;
                              if (target && revision) {
                                const href = hrefFor(
                                  `document:${target.path}`,
                                  {
                                    project,
                                    rev: revision,
                                  },
                                );
                                if (href) navigate(href);
                              }
                            }}
                          >
                            {t.documentRestoreRevision}
                          </Button>
                        )}
                      {document.content_sha256 && (
                        <p className="muted">
                          <code>{document.content_sha256}</code>
                        </p>
                      )}
                      <div className="doc-content">
                        <Markdown text={document.content} messages={t} />
                      </div>
                    </article>
                  )}
                </div>
              </div>
            </>
          )}
        </div>
      </div>
      <CorrectionDraftDrawer
        open={correctionTarget !== null}
        token={token}
        project={project}
        messages={t}
        target={correctionTarget?.target}
        targetLabel={correctionTarget?.label}
        sourceGenerated={Boolean(correctionTarget?.sourceGenerated)}
        defaultCategory={correctionTarget?.category || "caliber"}
        allowDirectEdit={!correctionTarget?.target.startsWith("concept:")}
        onClose={() => setCorrectionTarget(null)}
        onSubmitted={() => {
          setProposalStatus(t.correctionSubmitted);
          setCorrectionTarget(null);
        }}
      />
    </div>
  );
}
