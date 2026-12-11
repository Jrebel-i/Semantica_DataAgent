import { DocumentBrowser } from "../documents/DocumentBrowser";
import { BusinessConceptList } from "./BusinessConceptList";
import { ZoneHeader } from "./ZoneHeader";
import { ModelLists } from "./ModelLists";
import { EffectivePage } from "./EffectivePage";
import { ModelObjectDetail } from "./ModelObjectDetail";
import { useCallback, useEffect, useRef, useState } from "react";
import { Alert, Button, Input } from "antd";
import { OntologySchemaPanel } from "./OntologySchemaPanel";
import { CorrectionDraftDrawer } from "../chat/CorrectionDraftDrawer";
import { KnowledgeConceptDetail } from "../KnowledgeConcepts";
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

export type ZoneId = "model" | "documents" | "datasource";

type ZoneSelection = InspectorSelection &
  (
    | { kind: "table"; table?: TableSummary }
    | { kind: "concept" }
    | { kind: "field" }
    | { kind: "metric" }
    | { kind: "sourceDocument" }
  );

interface CorrectionTarget {
  target: string;
  label?: string;
  category?: string;
  sourceGenerated?: boolean;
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

interface ZonePageProps {
  zone: ZoneId;
  token: string;
  messages: Messages;
  project: string;
  onProjectChange: (project: string) => void;
  initialRef?: string;
  focus?: string;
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
}

export function ZonePage(props: ZonePageProps) {
  if (props.zone === "documents")
    return <DocumentBrowser key={props.project} {...props} />;
  return <DataZonePage {...props} zone={props.zone} />;
}

function DataZonePage({
  zone,
  token,
  messages: t,
  project,
  onProjectChange,
  initialRef,
  focus,
  initialField,
  initialFrom,
  instanceId,
  canTriggerPull,
  generation,
  modelSection = "concepts",
  originHref,
  onReturnToOrigin,
  navigate,
}: ZonePageProps & { zone: "model" | "datasource" }) {
  const { projects, loaded } = useProjects(token);
  const projectRow = projects.find((row) => row.id === project);
  const documentProject = projectRow?.type === "document";
  const section = zone === "model" ? modelSection : null;
  const [engineeringView, setEngineeringView] = useState(() => {
    if (initialRef) return true;
    const kind = focus ? parseRef(focus)?.kind.toLowerCase() : undefined;
    return kind === "table" || kind === "field";
  });
  const showEngineeringGraph =
    section === "tables" || (section === "graph" && engineeringView);
  const showBusinessConcepts =
    section === "concepts" || (section === "graph" && !engineeringView);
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
  const [onlyMapped, setOnlyMapped] = useState(true);
  const [graphCounts, setGraphCounts] = useState<{
    concepts: number;
    tables: number;
    truncated: boolean;
  } | null>(null);
  useEffect(() => {
    if (!showEngineeringGraph || documentProject) return;
    const controller = new AbortController();
    setGraphCounts(null);
    const query = new URLSearchParams({
      project,
      limit: "500",
      kinds: "concept,metric,table",
      include_tables: "true",
    });
    if (onlyMapped) query.set("mapped", "only");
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
  }, [
    showEngineeringGraph,
    documentProject,
    project,
    token,
    generation,
    onlyMapped,
  ]);
  const [showSourceDocuments, setShowSourceDocuments] = useState(false);
  const [correctionTarget, setCorrectionTarget] =
    useState<CorrectionTarget | null>(null);
  const [proposalStatus, setProposalStatus] = useState("");
  const [tableDetail, setTableDetail] = useState<TableDetail | null>(null);
  const [tableDetailLoading, setTableDetailLoading] = useState(false);
  const [tableDetailError, setTableDetailError] = useState(false);
  const projectGeneration = useRef(0);
  const tableRequest = useRef(0);
  const deepLinkedField = useRef<HTMLTableRowElement>(null);
  const tableTarget = useRef<Parameters<typeof openTable> | null>(null);

  const tablePage = useTablePage({
    token,
    project,
    generation,
    enabled: zone === "datasource" && loaded && !documentProject,
  });

  useEffect(() => {
    projectGeneration.current += 1;
    tableRequest.current += 1;
    setGraphSearch("");
    setDatabaseDrawer(null);
    setPullsOpen(false);
    setDrawerOpen(false);
    setSelection(null);
    setTableDetail(null);
    setTableDetailLoading(false);
    setTableDetailError(false);
    setCorrectionTarget(null);
    tableTarget.current = null;
  }, [generation, project, token, zone]);

  useEffect(() => {
    if (!initialRef || !loaded || documentProject) return;
    const parsed = parseRef(initialRef);
    if (!parsed) return;
    if (zone === "model") {
      if (section === "tables" || section === "graph") {
        const parts = tablePartsFromRef(initialRef);
        if (parts) {
          setDrawerOpen(true);
          void openTable(parts.database, parts.name, parts.catalog);
        }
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

  const focusParsed = focus ? parseRef(focus) : null;
  const focusKind = focusParsed?.kind.toLowerCase();
  const focusRef =
    focus &&
    focusKind &&
    ["table", "field", "concept", "metric"].includes(focusKind)
      ? focus
      : undefined;
  useEffect(() => {
    if (!focusRef || !loaded || documentProject || zone !== "model") return;
    if (
      !showBusinessConcepts ||
      (focusKind !== "concept" && focusKind !== "metric")
    )
      return;
    const parsed = parseRef(focusRef);
    if (!parsed) return;
    setSelection({
      ref: focusRef,
      label: parsed.id,
      kind: focusKind,
      rev: parsed.rev,
      generation,
    });
    setDrawerOpen(true);
  }, [
    documentProject,
    focusKind,
    focusRef,
    generation,
    loaded,
    showBusinessConcepts,
    zone,
  ]);

  useEffect(() => {
    if (deepLinkedField.current) {
      deepLinkedField.current.scrollIntoView?.({ block: "nearest" });
      deepLinkedField.current.focus({ preventScroll: true });
    }
  }, [initialField, tableDetail]);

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
  const projectSelector = (
    <ProjectSelector
      token={token}
      value={project}
      onChange={(next) => {
        setSelection(null);
        onProjectChange(next);
      }}
      messages={t}
      includeMemberProjects
    />
  );

  if (loaded && documentProject) {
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

  if (zone === "model" && section === "schema") {
    return (
      <div className="zone-page">
        <ZoneHeader title={t.ontologySchemaTitle} hint={t.zoneModelHint}>
          {projectSelector}
        </ZoneHeader>
        <div className="zone-workspace">
          <div className="zone-main">
            <OntologySchemaPanel project={project} token={token} messages={t} />
          </div>
        </div>
      </div>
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
    focusRef ??
    (initialRef &&
    initialKind &&
    ["table", "field", "concept", "metric"].includes(initialKind)
      ? initialRef
      : undefined);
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
  return (
    <div className="zone-page">
      <ZoneHeader
        title={zone === "model" ? modelTitle : t.zoneDatasource}
        hint={zone === "model" ? modelHint : t.zoneDatasourceHint}
        total={
          zone === "datasource"
            ? instanceId
              ? undefined
              : tablePage.firstPageFailed ||
                  tablePage.forbidden ||
                  (tablePage.loading && tablePage.items.length === 0)
                ? undefined
                : tablePage.total
            : undefined
        }
      >
        {projectSelector}
      </ZoneHeader>
      <div className="zone-workspace">
        <div className="zone-main">
          {zone === "model" &&
            (showEngineeringGraph || showBusinessConcepts) && (
              <>
                {(section === "graph" || showEngineeringGraph) && (
                  <div className="zone-l0a-actions">
                    {section === "graph" && (
                      <div role="group" aria-label={modelTitle}>
                        {[false, true].map((engineering) => (
                          <Button
                            key={String(engineering)}
                            aria-pressed={engineeringView === engineering}
                            type={
                              engineeringView === engineering
                                ? "primary"
                                : "default"
                            }
                            onClick={() => {
                              if (engineering === engineeringView) return;
                              setEngineeringView(engineering);
                              setDrawerOpen(false);
                              setSelection(null);
                            }}
                          >
                            {engineering
                              ? t.modelEngineeringView
                              : t.modelBusinessView}
                          </Button>
                        ))}
                      </div>
                    )}
                    {showEngineeringGraph && (
                      <>
                        <label>
                          <input
                            type="checkbox"
                            checked={onlyMapped}
                            onChange={(event) =>
                              setOnlyMapped(event.target.checked)
                            }
                          />
                          {t.ontologyGraphOnlyMappedConcepts}
                        </label>
                        <label>
                          <input
                            type="checkbox"
                            checked={showSourceDocuments}
                            onChange={(event) => {
                              const checked = event.target.checked;
                              setShowSourceDocuments(checked);
                              if (
                                !checked &&
                                selection?.kind === "sourceDocument"
                              ) {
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
                            {t.ontologyGraphCounts
                              .replace(
                                "{concepts}",
                                String(graphCounts.concepts),
                              )
                              .replace("{tables}", String(graphCounts.tables))}
                          </span>
                        )}
                      </>
                    )}
                  </div>
                )}
                {showBusinessConcepts && loaded && (
                  <BusinessConceptList
                    key={JSON.stringify([project, generation, section])}
                    token={token}
                    project={project}
                    messages={t}
                    onSelect={(item) => {
                      setSelection({
                        ref: item.ref,
                        label: item.name,
                        kind: "concept",
                        generation,
                      });
                      setDrawerOpen(true);
                    }}
                  />
                )}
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
                          key={selection.ref}
                          conceptRef={selection.ref}
                          showSpecTabs
                          token={token}
                          project={project}
                          tables={[]}
                          messages={t}
                          onSelectTable={(table) => {
                            const href = hrefFor(table.ref, { project });
                            if (href) navigate(href);
                          }}
                          onOpenMetric={(ref) => {
                            const href = hrefFor(ref, {
                              project,
                              from: showBusinessConcepts
                                ? selection.ref
                                : undefined,
                            });
                            if (href) navigate(href);
                          }}
                          onOpenDocument={(ref, anchor) => {
                            const href = hrefFor(ref, { project, anchor });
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
                            key={selection.ref}
                            token={token}
                            project={project}
                            modelRef={selection.ref}
                            metricTabs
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
                              onOpenDocument={(ref, anchor) => {
                                const href = hrefFor(ref, {
                                  project,
                                  anchor,
                                });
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
                        <div>
                          <a
                            href={datasourceTableHref(selectedTable, project)}
                            onClick={(event) => {
                              event.preventDefault();
                              navigate(
                                datasourceTableHref(selectedTable, project),
                              );
                            }}
                          >
                            {t.viewInDtbData}
                          </a>{" "}
                          <a
                            href={tablePullHistoryHref(selectedTable, project)}
                            onClick={(event) => {
                              event.preventDefault();
                              navigate(
                                tablePullHistoryHref(selectedTable, project),
                              );
                            }}
                          >
                            {t.viewPullHistory}
                          </a>
                        </div>
                      )}
                    </>
                  )}
                </DetailDrawer>
                {showEngineeringGraph && (
                  <OntologyGraph
                    token={token}
                    project={project}
                    messages={t}
                    generation={generation}
                    focus={graphFocus}
                    kinds="concept,metric,table"
                    onlyMapped={onlyMapped}
                    allowTableExpansion={false}
                    includeDocuments={showSourceDocuments}
                    includeTables
                    onSelect={selectGraphNode}
                  />
                )}
              </>
            )}

          {zone === "model" && section === "concepts" && (
            <>
              {!drawerOpen &&
                conceptRef &&
                conceptRef === initialRef &&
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
              {!drawerOpen &&
                conceptRef &&
                conceptRef === initialRef &&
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
                      onOpenDocument={(ref, anchor) => {
                        const href = hrefFor(ref, { project, anchor });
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
            (section === "metrics" || section === "overrides") &&
            (conceptRef ? (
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
              <ModelLists
                key={`${project}:${section}`}
                section={section}
                token={token}
                project={project}
                messages={t}
                onOpen={(ref) => {
                  const href = hrefFor(ref, { project });
                  if (href) navigate(href);
                }}
              />
            ))}

          {zone === "model" && section === "knowledge" && (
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
