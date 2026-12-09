import { hrefFor, parseRef } from "./refs";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { TableLineage } from "./TaskLineage";
import type { Messages } from "./i18n";
import { useKnowledgeConcepts } from "./KnowledgeConcepts";
import { downloadOssieModel, exportErrorMessage } from "./ossieExport";
import { safeDecodePath } from "./paths";
import { storedProject, useProjects } from "./ProjectSelector";
import {
  loadTableDetail,
  AmbiguousTableError,
  summaryFromDetail,
  tablePartsFromRef,
  type TableDetail,
  type TableCandidate,
  type TableSummary,
} from "./tableDetail";
import { buildKnowledgeTree } from "./knowledge/buildTree";
import { KnowledgePageView } from "./knowledge/KnowledgePageView";
import type {
  Category,
  Document,
  LayerId,
  ProjectBound,
  Proposal,
} from "./knowledge/types";
import {
  TABLE_PAGE_SIZE,
  WAREHOUSE_LAYERS,
  warehouseLayer,
} from "./knowledge/warehouse";

export { WAREHOUSE_LAYERS, warehouseLayer };

const TABLE_FETCH_PAGE_SIZE = 200;

type KnowledgeSelection =
  | { kind: "table"; project: string; value: TableSummary }
  | { kind: "document"; project: string; value: Document }
  | { kind: "concept"; project: string; value: string };

export function KnowledgePage({
  token,
  messages,
  initialProject,
  initialRef,
  originHref,
  onReturnToOrigin,
  readOnly = false,
  showTables = true,
  generation: knowledgeGeneration,
  onNavigate,
}: {
  token: string;
  messages: Messages;
  initialProject?: string;
  initialRef?: string;
  originHref?: string;
  onReturnToOrigin?: () => void;
  readOnly?: boolean;
  showTables?: boolean;
  generation?: string;
  onNavigate?: (path: string) => void;
}) {
  const [project, setProject] = useState(
    () => initialProject ?? storedProject(),
  );
  const pendingRef = useRef(initialRef);
  const { projects, loaded: projectsLoaded } = useProjects(token);
  const projectType = projects.find((row) => row.id === project)?.type;
  const warehouse = projectType !== "document";
  const showTableTree = warehouse && showTables;
  const showConcepts = projectsLoaded && projectType === "warehouse";
  const [search, setSearch] = useState("");
  const changeProject = useCallback(
    (next: string) => {
      if (next === project) return;
      // Reset before the new project's request effects read the search.
      setSearch("");
      setProject(next);
    },
    [project],
  );
  const needle = search.trim().toLowerCase();
  const {
    items: conceptItems,
    total: conceptTotal,
    remaining: conceptRemaining,
    loading: conceptsLoading,
    firstPageFailed: conceptFirstPageFailed,
    moreFailed: conceptMoreFailed,
    retryFirstPage: retryConcepts,
    showMore: showMoreConcepts,
  } = useKnowledgeConcepts(token, project, needle, showConcepts);
  const [tables, setTables] = useState<TableSummary[]>([]);
  const [tableTotal, setTableTotal] = useState(0);
  const [tableNextCursor, setTableNextCursor] = useState<string | null>(null);
  const [tableFirstPageFailed, setTableFirstPageFailed] = useState(false);
  const [tableMoreFailed, setTableMoreFailed] = useState(false);
  const [tableLoadingMore, setTableLoadingMore] = useState(false);
  const [tableRetry, setTableRetry] = useState(0);
  const [hasAnyTables, setHasAnyTables] = useState(false);
  const [unfilteredTables, setUnfilteredTables] = useState<ProjectBound<
    TableSummary[]
  > | null>(null);
  const [categories, setCategories] = useState<Category[]>([]);
  const [selection, setSelection] = useState<KnowledgeSelection | null>(null);
  const selected =
    selection?.project === project && selection.kind === "table"
      ? selection.value
      : null;
  const readingDoc =
    selection?.project === project && selection.kind === "document"
      ? selection.value
      : null;
  const conceptRef =
    showConcepts &&
    selection?.project === project &&
    selection.kind === "concept"
      ? selection.value
      : null;
  const treeSelection = selected?.ref ?? readingDoc?.ref ?? conceptRef;
  const navigation = useRef(0);

  function setSelected(table: TableSummary | null, field?: string) {
    if (table) {
      navigation.current += 1;
      autoSelect.current = false;
      if (field) setExpandedColumn(`${table.database}.${table.name}.${field}`);
    }
    setSelection(table ? { kind: "table", project, value: table } : null);
  }

  function selectConcept(ref: string) {
    navigation.current += 1;
    autoSelect.current = false;
    setSelected(null);
    setSelection({ kind: "concept", project, value: ref });
    setTableCandidates(null);
    setProposalStatus("");
    setExpandedColumn("");
    setCorrectionTarget(null);
  }
  const setReadingDoc = (document: Document | null) =>
    setSelection(
      document ? { kind: "document", project, value: document } : null,
    );
  const [detail, setDetail] = useState<TableDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState(false);
  const [tableCandidates, setTableCandidates] = useState<{
    database: string;
    name: string;
    candidates: TableCandidate[];
    field?: string;
  } | null>(null);
  const [detailRetry, setDetailRetry] = useState(0);
  const [linkedDocument, setLinkedDocument] = useState<Document | null>(null);
  const [expandedColumn, setExpandedColumn] = useState("");
  const [lineage, setLineage] = useState<TableLineage | null>(null);
  const [database, setDatabase] = useState("");
  const [expandedKeys, setExpandedKeys] = useState<string[]>([]);
  const [tableLimits, setTableLimits] = useState<Record<string, number>>({});
  const [treeHeight, setTreeHeight] = useState(0);
  const [error, setError] = useState(false);
  const [correctionTarget, setCorrectionTarget] = useState<{
    target: string;
    label?: string;
    sourceGenerated?: boolean;
    category?: string;
  } | null>(null);
  const [proposalStatus, setProposalStatus] = useState("");
  const [pendingConcepts, setPendingConcepts] = useState<ProjectBound<{
    counts: Map<string, number>;
    total: number;
  }> | null>(null);
  const [proposalRefresh, setProposalRefresh] = useState(0);
  const [showRawDoc, setShowRawDoc] = useState(false);
  const [exportingOssie, setExportingOssie] = useState(false);
  const [exportError, setExportError] = useState("");
  const treeScrollRef = useRef<HTMLDivElement>(null);
  const treeLoaded = useRef(false);
  const previousSearch = useRef("");
  const previousProject = useRef(project);
  const projectGeneration = useRef(0);
  const autoSelect = useRef(true);

  useEffect(() => {
    if (previousProject.current === project) return;
    previousProject.current = project;
    projectGeneration.current += 1;
    previousSearch.current = "";
    autoSelect.current = false;
    setTables([]);
    setTableTotal(0);
    setTableNextCursor(null);
    setTableFirstPageFailed(false);
    setTableMoreFailed(false);
    setTableLoadingMore(false);
    setUnfilteredTables(null);
    setHasAnyTables(false);
    setCategories([]);
    setTableCandidates(null);
    setSelected(null);
    setReadingDoc(null);
    setDetail(null);
    setLinkedDocument(null);
    setLineage(null);
    setExpandedColumn("");
    setDatabase("");
    setExpandedKeys([]);
    setTableLimits({});
    setCorrectionTarget(null);
    setProposalStatus("");
    setPendingConcepts(null);
    setShowRawDoc(false);
    setExportError("");
    setError(false);
  }, [project]);

  useEffect(() => {
    setLinkedDocument(null);
    setLineage(null);
    setCorrectionTarget(null);
    setProposalStatus("");
  }, [selected]);

  useEffect(() => {
    if (!showConcepts) return;
    const controller = new AbortController();
    fetch(`/api/v1/corrections?${new URLSearchParams({ project })}`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then((response) => {
        if (!response.ok) throw new Error();
        return response.json() as Promise<Proposal[]>;
      })
      .then((proposals) => {
        if (controller.signal.aborted || !Array.isArray(proposals)) return;
        const counts = new Map<string, number>();
        let total = 0;
        for (const { target, status } of proposals) {
          if (status !== "pending" || !target.startsWith("concept:")) continue;
          counts.set(target, (counts.get(target) ?? 0) + 1);
          total += 1;
        }
        setPendingConcepts({ project, value: { counts, total } });
      })
      .catch(() => {
        // Keep the last successful count when a refresh fails.
      });
    return () => controller.abort();
  }, [project, token, showConcepts, proposalRefresh]);

  useEffect(() => {
    if (!projectsLoaded) return;
    if (!showTableTree) {
      setTables([]);
      setTableTotal(0);
      setTableNextCursor(null);
      setTableFirstPageFailed(false);
      setHasAnyTables(false);
      setError(false);
      return;
    }
    const controller = new AbortController();
    const generation = projectGeneration.current;
    const params = new URLSearchParams();
    if (database) params.set("database", database);
    if (search) params.set("search", search);
    params.set("view", "summary");
    params.set("project", project);
    params.set("page_size", String(TABLE_FETCH_PAGE_SIZE));
    setTableFirstPageFailed(false);
    setTableMoreFailed(false);
    setTableLoadingMore(false);
    setTableNextCursor(null);
    fetch(`/api/v1/tables?${params}`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then((response) => {
        if (!response.ok) throw new Error();
        return response.json() as Promise<
          | TableSummary[]
          | {
              items: TableSummary[];
              total: number;
              next_cursor?: string | null;
            }
        >;
      })
      .then((payload) => {
        if (
          controller.signal.aborted ||
          generation !== projectGeneration.current
        )
          return;
        const data = Array.isArray(payload) ? payload : payload.items;
        const total = Array.isArray(payload) ? payload.length : payload.total;
        const nextCursor = Array.isArray(payload)
          ? null
          : (payload.next_cursor ?? null);
        setTables(data);
        setTableTotal(total);
        setTableNextCursor(nextCursor);
        setTableFirstPageFailed(false);
        setTableMoreFailed(false);
        if (!search.trim() && !database) {
          setUnfilteredTables({ project, value: data });
          setHasAnyTables(total > 0);
        } else if (data.length > 0) {
          setHasAnyTables(true);
        }
        setError(false);
        if (autoSelect.current && !readingDoc && data.length > 0) {
          setSelected(data[0]);
        }
      })
      .catch(() => {
        if (
          !controller.signal.aborted &&
          generation === projectGeneration.current
        ) {
          setTableFirstPageFailed(true);
          setTableNextCursor(null);
          setError(true);
        }
      });
    return () => controller.abort();
    // The selection is intentionally read once when a result set arrives.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    token,
    project,
    database,
    search,
    projectsLoaded,
    showTableTree,
    tableRetry,
  ]);

  async function loadMoreTables() {
    if (!tableNextCursor || tableLoadingMore) return;
    const generation = projectGeneration.current;
    const cursor = tableNextCursor;
    const params = new URLSearchParams({
      project,
      view: "summary",
      page_size: String(TABLE_FETCH_PAGE_SIZE),
      cursor,
    });
    if (database) params.set("database", database);
    if (search) params.set("search", search);
    setTableLoadingMore(true);
    setTableMoreFailed(false);
    try {
      const response = await fetch(`/api/v1/tables?${params}`, {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!response.ok) throw new Error();
      const payload = (await response.json()) as
        | TableSummary[]
        | {
            items: TableSummary[];
            total: number;
            next_cursor?: string | null;
          };
      if (generation !== projectGeneration.current) return;
      const data = Array.isArray(payload) ? payload : payload.items;
      const total = Array.isArray(payload) ? payload.length : payload.total;
      const nextCursor = Array.isArray(payload)
        ? null
        : (payload.next_cursor ?? null);
      setTables((current) => {
        const known = new Set(current.map((row) => row.ref));
        const merged = [
          ...current,
          ...data.filter((row) => !known.has(row.ref)),
        ];
        if (!search.trim() && !database) {
          setUnfilteredTables({ project, value: merged });
        }
        return merged;
      });
      setTableTotal(total);
      setTableNextCursor(nextCursor);
      setTableMoreFailed(false);
    } catch {
      if (generation === projectGeneration.current) setTableMoreFailed(true);
    } finally {
      if (generation === projectGeneration.current) setTableLoadingMore(false);
    }
  }

  useEffect(() => {
    if (!selected) {
      setDetail(null);
      setDetailLoading(false);
      setDetailError(false);
      return;
    }
    let cancelled = false;
    setDetail(null);
    setTableCandidates(null);
    setDetailLoading(true);
    setDetailError(false);
    loadTableDetail(
      token,
      selected.database,
      selected.name,
      project,
      selected.catalog ?? undefined,
      knowledgeGeneration,
    )
      .then((row) => {
        if (!cancelled) setDetail(row);
      })
      .catch((error: unknown) => {
        if (!cancelled && error instanceof AmbiguousTableError)
          setTableCandidates({
            database: selected.database,
            name: selected.name,
            candidates: error.candidates,
          });
        else if (!cancelled) setDetailError(true);
      })
      .finally(() => {
        if (!cancelled) setDetailLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [
    token,
    project,
    selected?.database,
    selected?.name,
    selected?.catalog,
    knowledgeGeneration,
    detailRetry,
  ]);

  useEffect(() => {
    const controller = new AbortController();
    const generation = projectGeneration.current;
    fetch(`/api/v1/categories?${new URLSearchParams({ project })}`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then(async (response) => {
        if (response.status === 403) {
          const error = (await response.json()) as { code?: string };
          if (error.code === "retrieval_mode_forbidden") return [];
        }
        if (!response.ok) throw new Error();
        return response.json() as Promise<Category[]>;
      })
      .then((data) => {
        if (
          !controller.signal.aborted &&
          generation === projectGeneration.current
        )
          setCategories(data);
      })
      .catch(() => {
        if (
          !controller.signal.aborted &&
          generation === projectGeneration.current
        )
          setError(true);
      });
    return () => controller.abort();
  }, [project, token]);

  useEffect(() => {
    if (treeLoaded.current || !treeScrollRef.current) return;
    if (!tables.length && !categories.length) return;
    treeLoaded.current = true;
    treeScrollRef.current.scrollTop = 0;
  }, [tables.length, categories.length]);

  useEffect(() => {
    const container = treeScrollRef.current;
    if (!container || !treeSelection) return;
    const frame = requestAnimationFrame(() => {
      const row =
        container
          .querySelector<HTMLElement>(".ant-tree-node-selected")
          ?.closest<HTMLElement>(".ant-tree-treenode") ??
        container.querySelector<HTMLElement>(".ant-tree-treenode-selected");
      if (typeof row?.scrollIntoView === "function") {
        row.scrollIntoView({ block: "nearest" });
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [treeSelection, tables.length, categories.length]);

  async function openDocument(path: string) {
    const generation = projectGeneration.current;
    const selection = ++navigation.current;
    autoSelect.current = false;
    try {
      const response = await fetch(
        `/api/v1/document?${new URLSearchParams({ doc_id: path, project })}`,
        { headers: { Authorization: `Bearer ${token}` } },
      );
      if (!response.ok) throw new Error();
      const document = (await response.json()) as Document;
      if (
        generation !== projectGeneration.current ||
        selection !== navigation.current
      )
        return;
      setTableCandidates(null);
      setShowRawDoc(false);
      setProposalStatus("");
      setReadingDoc(document);
      setError(false);
    } catch {
      if (
        generation === projectGeneration.current &&
        selection === navigation.current
      )
        setError(true);
    }
  }

  async function openLinkedDocument(link: TableDetail["documents"][number]) {
    const params = new URLSearchParams({
      doc_id: "doc_ref" in link ? link.doc_ref : link.ref,
      project,
    });
    const headers: Record<string, string> = {
      Authorization: `Bearer ${token}`,
    };
    if ("section_ref" in link) {
      params.set("section_ref", link.section_ref);
      if (link.evidence_token)
        headers["X-Dataagent-Evidence"] = link.evidence_token;
    }
    const generation = projectGeneration.current;
    const selection = ++navigation.current;
    try {
      const response = await fetch(`/api/v1/document?${params}`, {
        headers,
      });
      if (!response.ok) throw new Error();
      const document = (await response.json()) as Document;
      if (
        generation !== projectGeneration.current ||
        selection !== navigation.current
      )
        return;
      setLinkedDocument(document);
      setError(false);
    } catch {
      if (
        generation === projectGeneration.current &&
        selection === navigation.current
      )
        setError(true);
    }
  }

  async function selectTableByName(name: string) {
    const matching = tables.filter(
      (row) =>
        `${row.database}.${row.name}` === name ||
        (row.catalog && `${row.catalog}.${row.database}.${row.name}` === name),
    );
    if (matching.length === 1) {
      setSelected(matching[0]);
      return;
    }
    const defaults = matching.filter((row) => !row.catalog);
    if (matching.length > 1 && defaults.length === 1) {
      setSelected(defaults[0]);
      return;
    }
    const parts = name.split(".");
    if (parts.length < 2) return;
    const databaseName = parts.length >= 3 ? parts[1] : parts[0];
    const tableName = parts.length >= 3 ? parts.slice(2).join(".") : parts[1];
    if (matching.length > 1) {
      setTableCandidates({
        database: databaseName,
        name: tableName,
        candidates: matching.map((row) => ({
          catalog: row.catalog ?? "",
          database: row.database,
          name: row.name,
        })),
      });
      return;
    }
    await openTable(
      databaseName,
      tableName,
      parts.length >= 3 ? parts[0] : undefined,
    );
  }

  async function openTable(
    databaseName: string,
    tableName: string,
    catalog?: string,
    field?: string,
  ) {
    const generation = projectGeneration.current;
    const selection = ++navigation.current;
    autoSelect.current = false;
    try {
      const row = await loadTableDetail(
        token,
        databaseName,
        tableName,
        project,
        catalog,
        knowledgeGeneration,
      );
      if (
        generation !== projectGeneration.current ||
        selection !== navigation.current
      )
        return;
      setSelected(summaryFromDetail(row), field);
      setError(false);
    } catch (error) {
      if (
        generation !== projectGeneration.current ||
        selection !== navigation.current
      )
        return;
      if (error instanceof AmbiguousTableError)
        setTableCandidates({
          database: databaseName,
          name: tableName,
          candidates: error.candidates,
          field,
        });
      else setError(true);
    }
  }

  async function chooseTableCandidate(candidate: TableCandidate) {
    if (!tableCandidates) return;
    const { database, name } = candidate;
    const generation = projectGeneration.current;
    const selection = ++navigation.current;
    const catalog = candidate.catalog;
    try {
      const row = await loadTableDetail(
        token,
        database,
        name,
        project,
        catalog,
        knowledgeGeneration,
      );
      if (
        generation !== projectGeneration.current ||
        selection !== navigation.current
      )
        return;
      setTableCandidates(null);
      setSelected(
        { ...summaryFromDetail(row), catalog: row.catalog ?? "" },
        tableCandidates.field,
      );
    } catch {
      if (
        generation === projectGeneration.current &&
        selection === navigation.current
      ) {
        if (selected) setDetailError(true);
        else setError(true);
      }
    }
  }

  useEffect(() => {
    const ref = pendingRef.current;
    if (!ref || !projectsLoaded || !projectType) return;
    pendingRef.current = undefined;
    if (initialProject && project !== initialProject) return;
    if (showConcepts && ref.startsWith("concept:")) {
      selectConcept(ref);
      setExpandedKeys((keys) => [...new Set([...keys, "group:concepts"])]);
    } else if (ref.startsWith("document:")) {
      const parsed = parseRef(ref);
      if (parsed) void openDocument(`document:${parsed.id}`);
    } else if (!showTables && warehouse && tablePartsFromRef(ref)) {
      const href = hrefFor(ref, { project });
      if (href) onNavigate?.(href);
    } else if (warehouse) {
      const parts = tablePartsFromRef(ref);
      if (!parts) return;
      const field = ref.startsWith("field:")
        ? safeDecodePath(
            ref
              .slice("field:".length)
              .split(".")
              .slice(parts.catalog ? 3 : 2)
              .join("."),
          )
        : undefined;
      void openTable(parts.database, parts.name, parts.catalog, field);
    }
    // Consume the link once, after the project type is available.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    initialProject,
    project,
    projectsLoaded,
    projectType,
    showConcepts,
    onNavigate,
    showTables,
    warehouse,
  ]);

  const visibleTables = useMemo(
    () =>
      tables.filter(
        (row) =>
          !needle ||
          row.name.toLowerCase().includes(needle) ||
          (row.comment || "").toLowerCase().includes(needle) ||
          row.database.toLowerCase().includes(needle),
      ),
    [needle, tables],
  );
  const visibleCategories = useMemo(
    () =>
      categories
        .filter(
          (category) =>
            !needle ||
            category.name.toLowerCase().includes(needle) ||
            (category.description || "").toLowerCase().includes(needle) ||
            category.documents.some((document) =>
              document.path.toLowerCase().includes(needle),
            ),
        )
        .map((category) => ({
          ...category,
          documents: category.documents.filter(
            (document) =>
              !needle || document.path.toLowerCase().includes(needle),
          ),
        })),
    [categories, needle],
  );
  const tableLayers = useMemo(() => {
    const grouped = new Map<LayerId, Map<string, TableSummary[]>>();
    for (const row of visibleTables) {
      const layer = warehouseLayer(row.database);
      const databases = grouped.get(layer) ?? new Map<string, TableSummary[]>();
      grouped.set(layer, databases);
      const rows = databases.get(row.database) ?? [];
      rows.push(row);
      databases.set(row.database, rows);
    }
    return WAREHOUSE_LAYERS.map((layer) => {
      const databases = [...(grouped.get(layer.id)?.entries() ?? [])];
      return {
        id: layer.id,
        label: messages[layer.label] as string,
        count: databases.reduce((sum, [, rows]) => sum + rows.length, 0),
        databases,
      };
    }).filter((layer) => layer.count > 0);
  }, [messages, visibleTables]);
  const selectedRef = selected?.ref ?? "";
  const selectedDatabase = selected?.database ?? "";
  const selectedLayer = selectedDatabase
    ? warehouseLayer(selectedDatabase)
    : "";
  const selectedIndex = useMemo(() => {
    if (!selectedRef) return -1;
    let index = 0;
    for (const row of visibleTables) {
      if (row.database !== selectedDatabase) continue;
      if (row.ref === selectedRef) return index;
      index += 1;
    }
    return -1;
  }, [selectedDatabase, selectedRef, visibleTables]);
  const defaultExpandedKeys = useMemo(
    () => [
      ...(selectedRef
        ? [
            "group:tables",
            `layer:${selectedLayer}`,
            `database:${selectedDatabase}`,
          ]
        : []),
    ],
    [selectedDatabase, selectedLayer, selectedRef],
  );

  useEffect(() => {
    if (!selectedRef || !warehouse) return;
    setExpandedKeys((keys) =>
      Array.from(
        new Set([
          ...keys,
          "group:tables",
          `layer:${selectedLayer}`,
          `database:${selectedDatabase}`,
        ]),
      ),
    );
  }, [selectedDatabase, selectedLayer, selectedRef, warehouse]);

  useEffect(() => {
    if (!selectedDatabase || selectedIndex < 0) return;
    setTableLimits((current) => {
      const limit = current[selectedDatabase] ?? TABLE_PAGE_SIZE;
      if (selectedIndex < limit) return current;
      return {
        ...current,
        [selectedDatabase]:
          Math.ceil((selectedIndex + 1) / TABLE_PAGE_SIZE) * TABLE_PAGE_SIZE,
      };
    });
  }, [selectedDatabase, selectedIndex]);

  useEffect(() => {
    if (needle) return;
    setExpandedKeys((keys) =>
      Array.from(
        new Set([
          ...keys,
          ...(warehouse
            ? [
                "group:tables",
                ...tableLayers.map((layer) => `layer:${layer.id}`),
              ]
            : ["group:docs"]),
        ]),
      ),
    );
  }, [needle, tableLayers, warehouse]);

  useEffect(() => {
    if (needle) {
      const keys = warehouse ? ["group:tables", "group:docs"] : ["group:docs"];
      if (showConcepts) keys.push("group:concepts");
      if (warehouse) {
        for (const layer of tableLayers) {
          keys.push(`layer:${layer.id}`);
          for (const [databaseName] of layer.databases)
            keys.push(`database:${databaseName}`);
        }
      }
      for (const category of visibleCategories) keys.push(category.ref);
      setExpandedKeys(keys);
    } else if (previousSearch.current) {
      setExpandedKeys(defaultExpandedKeys);
    }
    previousSearch.current = needle;
  }, [
    defaultExpandedKeys,
    needle,
    showConcepts,
    tableLayers,
    visibleCategories,
    warehouse,
  ]);

  useEffect(() => {
    const node = treeScrollRef.current;
    if (!node || typeof ResizeObserver === "undefined") return;
    const update = () => setTreeHeight(node.clientHeight);
    update();
    const observer = new ResizeObserver(update);
    observer.observe(node);
    return () => observer.disconnect();
  }, []);

  const treeData = useMemo(
    () =>
      buildKnowledgeTree({
        messages,
        visibleTables,
        visibleCategories,
        tableLayers,
        tableLimits,
        setTableLimits,
        setSelected,
        openDocument: (ref) => void openDocument(ref),
        showConcepts,
        conceptItems,
        conceptTotal,
        conceptRemaining,
        conceptsLoading,
        conceptFirstPageFailed,
        conceptMoreFailed,
        showMoreConcepts,
        tableRemaining: Math.max(0, tableTotal - tables.length),
        tableMoreLoading: tableLoadingMore,
        tableMoreFailed,
        loadMoreTables: () => void loadMoreTables(),
        pendingConcepts,
        project,
        selectConcept,
        warehouse,
        showTables: showTableTree,
      }),
    [
      conceptItems,
      conceptTotal,
      conceptRemaining,
      conceptsLoading,
      conceptFirstPageFailed,
      conceptMoreFailed,
      showMoreConcepts,
      tableTotal,
      tables.length,
      tableLoadingMore,
      tableMoreFailed,
      loadMoreTables,
      pendingConcepts,
      project,
      messages,
      showConcepts,
      tableLayers,
      tableLimits,
      visibleCategories,
      visibleTables,
      warehouse,
      showTableTree,
    ],
  );

  const exportOssie = () => {
    setExportError("");
    setExportingOssie(true);
    void downloadOssieModel(token, project, "yaml")
      .catch((err: unknown) => {
        setExportError(exportErrorMessage(err, messages.exportOssieFailed));
      })
      .finally(() => setExportingOssie(false));
  };

  return (
    <KnowledgePageView
      token={token}
      messages={messages}
      initialProject={initialProject}
      originHref={originHref}
      onReturnToOrigin={onReturnToOrigin}
      readOnly={readOnly}
      generation={knowledgeGeneration}
      onNavigate={onNavigate}
      project={project}
      changeProject={changeProject}
      search={search}
      setSearch={setSearch}
      warehouse={warehouse}
      hasAnyTables={showTableTree && hasAnyTables}
      tables={showTableTree ? tables : []}
      exportOssie={exportOssie}
      exportingOssie={exportingOssie}
      showConcepts={showConcepts}
      conceptFirstPageFailed={conceptFirstPageFailed}
      retryConcepts={retryConcepts}
      tableFirstPageFailed={showTableTree && tableFirstPageFailed}
      retryTables={() => setTableRetry((value) => value + 1)}
      tableMoreFailed={showTableTree && tableMoreFailed}
      retryMoreTables={() => void loadMoreTables()}
      treeScrollRef={treeScrollRef}
      expandedKeys={expandedKeys}
      setExpandedKeys={setExpandedKeys}
      treeHeight={treeHeight}
      treeSelection={treeSelection}
      treeData={treeData}
      conceptRef={conceptRef}
      proposalStatus={proposalStatus}
      unfilteredTables={showTableTree ? unfilteredTables : null}
      selected={selected}
      setSelected={setSelected}
      detail={detail}
      detailLoading={detailLoading}
      detailError={detailError}
      detailRetry={detailRetry}
      setDetailRetry={setDetailRetry}
      tableCandidates={tableCandidates}
      chooseTableCandidate={chooseTableCandidate}
      expandedColumn={expandedColumn}
      setExpandedColumn={setExpandedColumn}
      setCorrectionTarget={setCorrectionTarget}
      setLineage={setLineage}
      lineage={lineage}
      linkedDocument={linkedDocument}
      openLinkedDocument={openLinkedDocument}
      selectTableByName={selectTableByName}
      readingDoc={readingDoc}
      showRawDoc={showRawDoc}
      setShowRawDoc={setShowRawDoc}
      error={error}
      exportError={exportError}
      setExportError={setExportError}
      setExportingOssie={setExportingOssie}
      openDocument={openDocument}
      correctionTarget={correctionTarget}
      setProposalStatus={setProposalStatus}
      setProposalRefresh={setProposalRefresh}
    />
  );
}
