import {
  Fragment,
  type Dispatch,
  type ReactNode,
  type RefObject,
  type SetStateAction,
} from "react";
import { Alert, Button, Input, Tag, Tree } from "antd";
import type { TreeDataNode } from "antd";
import { CorrectionDraftDrawer } from "../chat/CorrectionDraftDrawer";
import { KnowledgeConceptDetail } from "../KnowledgeConcepts";
import type { Messages } from "../i18n";
import { ProjectSelector } from "../ProjectSelector";
import { ColumnLineage } from "../ColumnLineage";
import { DimensionStatus } from "../DimensionStatus";
import { Markdown } from "../Markdown";
import { downloadOssieModel, exportErrorMessage } from "../ossieExport";
import { safeDecodePath } from "../paths";
import { TaskLineage, type TableLineage } from "../TaskLineage";
import type { TableCandidate, TableDetail, TableSummary } from "../tableDetail";
import type { Category, Document, LayerId, ProjectBound } from "./types";
import { InspectorPanel } from "../app/InspectorPanel";
import { PROVENANCE_TICK_AXES, ProvenanceTicks } from "../theme";
import {
  fieldProvenanceEvidence,
  fieldProvenanceStatus,
  fieldProvenanceTicks,
} from "./fieldProvenance";

export interface TableCorrectionTarget {
  target: string;
  label?: string;
  sourceGenerated?: boolean;
  category?: string;
}

export interface KnowledgePageViewProps {
  token: string;
  messages: Messages;
  initialProject?: string;
  originHref?: string;
  onReturnToOrigin?: () => void;
  readOnly?: boolean;
  generation?: string;
  onNavigate?: (path: string) => void;
  project: string;
  changeProject: (project: string) => void;
  search: string;
  setSearch: Dispatch<SetStateAction<string>>;
  warehouse: boolean;
  hasAnyTables: boolean;
  tables: TableSummary[];
  exportOssie: () => void;
  exportingOssie: boolean;
  showConcepts: boolean;
  conceptFirstPageFailed: boolean;
  retryConcepts: () => void;
  tableFirstPageFailed: boolean;
  retryTables: () => void;
  tableMoreFailed: boolean;
  retryMoreTables: () => void;
  treeScrollRef: RefObject<HTMLDivElement | null>;
  expandedKeys: string[];
  setExpandedKeys: (keys: string[]) => void;
  treeHeight: number;
  treeSelection?: string | null;
  treeData: TreeDataNode[];
  conceptRef: string | null;
  proposalStatus: string;
  unfilteredTables: ProjectBound<TableSummary[]> | null;
  selected: TableSummary | null;
  setSelected: (table: TableSummary | null, field?: string) => void;
  detail: TableDetail | null;
  detailLoading: boolean;
  detailError: boolean;
  detailRetry: number;
  setDetailRetry: Dispatch<SetStateAction<number>>;
  tableCandidates: {
    database: string;
    name: string;
    candidates: TableCandidate[];
    field?: string;
  } | null;
  chooseTableCandidate: (candidate: TableCandidate) => Promise<void>;
  expandedColumn: string;
  setExpandedColumn: Dispatch<SetStateAction<string>>;
  setCorrectionTarget: Dispatch<SetStateAction<TableCorrectionTarget | null>>;
  setLineage: Dispatch<SetStateAction<TableLineage | null>>;
  lineage: TableLineage | null;
  linkedDocument: Document | null;
  openLinkedDocument: (link: TableDetail["documents"][number]) => Promise<void>;
  selectTableByName: (name: string) => Promise<void>;
  readingDoc: Document | null;
  showRawDoc: boolean;
  setShowRawDoc: Dispatch<SetStateAction<boolean>>;
  error: boolean;
  exportError: string;
  setExportError: Dispatch<SetStateAction<string>>;
  setExportingOssie: Dispatch<SetStateAction<boolean>>;
  openDocument: (ref: string) => Promise<void>;
  correctionTarget: TableCorrectionTarget | null;
  setProposalStatus: Dispatch<SetStateAction<string>>;
  setProposalRefresh: Dispatch<SetStateAction<number>>;
}

export function KnowledgePageView(props: KnowledgePageViewProps) {
  const {
    token,
    messages,
    initialProject,
    originHref,
    onReturnToOrigin,
    readOnly = false,
    generation,
    onNavigate,
    project,
    changeProject,
    search,
    setSearch,
    warehouse,
    hasAnyTables,
    tables,
    exportOssie,
    exportingOssie,
    showConcepts,
    conceptFirstPageFailed,
    retryConcepts,
    tableFirstPageFailed,
    retryTables,
    tableMoreFailed,
    retryMoreTables,
    treeScrollRef,
    expandedKeys,
    setExpandedKeys,
    treeHeight,
    treeSelection,
    treeData,
    conceptRef,
    proposalStatus,
    unfilteredTables,
    selected,
    setSelected,
    detail,
    detailLoading,
    detailError,
    detailRetry,
    setDetailRetry,
    tableCandidates,
    chooseTableCandidate,
    expandedColumn,
    setExpandedColumn,
    setCorrectionTarget,
    setLineage,
    lineage,
    linkedDocument,
    openLinkedDocument,
    selectTableByName,
    readingDoc,
    showRawDoc,
    setShowRawDoc,
    error,
    exportError,
    setExportError,
    setExportingOssie,
    openDocument,
    correctionTarget,
    setProposalStatus,
    setProposalRefresh,
  } = props;
  const catalogPicker = tableCandidates && (
    <div role="alert">
      <p>{messages.selectCatalog}</p>
      {tableCandidates.candidates.map((candidate) => (
        <Button
          key={JSON.stringify(candidate)}
          onClick={() => void chooseTableCandidate(candidate)}
        >
          {[candidate.catalog, candidate.database, candidate.name]
            .filter(Boolean)
            .join(".")}
        </Button>
      ))}
    </div>
  );
  const inspectorSelection = conceptRef
    ? {
        ref: conceptRef,
        label: conceptRef,
        kind: "concept",
        rev: conceptRef.includes("@")
          ? conceptRef.split("@").at(-1)
          : undefined,
        generation,
      }
    : selected
      ? {
          ref: selected.ref,
          label: `${selected.catalog ? `${selected.catalog}.` : ""}${selected.database}.${selected.name}`,
          kind: "table",
          generation,
        }
      : readingDoc
        ? {
            knowledgeRef: readingDoc.knowledge_ref ?? undefined,
            ref: readingDoc.ref || `document:${readingDoc.path}`,
            label: safeDecodePath(readingDoc.path),
            kind: "document",
            generation,
            status: readingDoc.generated
              ? ("inferred" as const)
              : ("verified" as const),
          }
        : null;
  const navigate =
    onNavigate ??
    ((target: string) => {
      window.history.pushState(null, "", target);
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
  return (
    <>
      {error && <Alert type="error" title={messages.error} />}
      {exportError && <Alert type="error" title={exportError} />}
      {tableFirstPageFailed && (
        <Alert
          type="error"
          title={messages.listFirstPageFailed}
          action={
            <Button size="small" onClick={retryTables}>
              {messages.listRetry}
            </Button>
          }
        />
      )}
      {tableMoreFailed && (
        <Alert
          type="warning"
          title={messages.listMoreFailed}
          action={
            <Button size="small" onClick={retryMoreTables}>
              {messages.listRetry}
            </Button>
          }
        />
      )}
      <div className="knowledge-layout admin-page">
        <aside className="knowledge-tree-panel">
          <div className="knowledge-tree-head">
            {originHref && project === initialProject && (
              <a
                href={originHref}
                onClick={(event) => {
                  if (
                    !onReturnToOrigin ||
                    event.ctrlKey ||
                    event.metaKey ||
                    event.shiftKey ||
                    event.altKey
                  )
                    return;
                  event.preventDefault();
                  onReturnToOrigin();
                }}
              >
                {messages.returnToSourceTurn}
              </a>
            )}
            <ProjectSelector
              token={token}
              value={project}
              onChange={changeProject}
              messages={messages}
              includeMemberProjects
            />
            <Input
              allowClear
              aria-label={messages.searchKnowledge}
              data-zone-search="true"
              placeholder={messages.searchKnowledge}
              value={search}
              onChange={(event) => setSearch(event.target.value)}
            />
            {!readOnly && warehouse && (hasAnyTables || tables.length > 0) && (
              <Button
                size="small"
                loading={exportingOssie}
                onClick={() => {
                  setExportError("");
                  setExportingOssie(true);
                  void downloadOssieModel(token, project, "yaml")
                    .catch((err: unknown) => {
                      setExportError(
                        exportErrorMessage(err, messages.exportOssieFailed),
                      );
                    })
                    .finally(() => setExportingOssie(false));
                }}
              >
                {messages.exportOssie}
              </Button>
            )}
            {showConcepts && conceptFirstPageFailed && (
              <Alert
                type="error"
                title={messages.conceptListUnavailable}
                action={
                  <Button size="small" onClick={retryConcepts}>
                    {messages.retry}
                  </Button>
                }
              />
            )}
          </div>
          <div className="knowledge-tree-scroll" ref={treeScrollRef}>
            <Tree
              blockNode
              expandAction="click"
              expandedKeys={expandedKeys}
              onExpand={(keys) => setExpandedKeys(keys.map(String))}
              height={treeHeight || undefined}
              selectedKeys={treeSelection ? [treeSelection] : []}
              treeData={treeData}
            />
          </div>
        </aside>
        <main className="knowledge-detail">
          {conceptRef ? (
            <>
              {proposalStatus && (
                <Alert type="success" title={proposalStatus} />
              )}
              <KnowledgeConceptDetail
                key={JSON.stringify([project, conceptRef])}
                conceptRef={conceptRef}
                token={token}
                project={project}
                tables={
                  unfilteredTables?.project === project
                    ? unfilteredTables.value
                    : tables
                }
                onSelectTable={(table, field) =>
                  setSelected({ ...table, catalog: table.catalog ?? "" }, field)
                }
                onOpenDocument={(ref) => void openDocument(ref)}
                onProposeCorrection={(target, label) =>
                  setCorrectionTarget({ target, label, category: "caliber" })
                }
                messages={messages}
                readOnly={readOnly}
              />
            </>
          ) : selected ? (
            <>
              <div className="detail-header">
                <div>
                  <h1 className="detail-title">
                    {selected.catalog ? `${selected.catalog}.` : ""}
                    {selected.database}.{selected.name}
                  </h1>
                  <p className="detail-subtitle">
                    {selected.comment || messages.noDescription}
                  </p>
                </div>
                {!readOnly && (
                  <Button
                    onClick={() =>
                      setCorrectionTarget({
                        target: selected.ref,
                        label: `${selected.database}.${selected.name}`,
                        category: "metadata",
                      })
                    }
                  >
                    {messages.proposeCorrection}
                  </Button>
                )}
              </div>
              {proposalStatus && (
                <Alert
                  type={proposalStatus === messages.error ? "error" : "success"}
                  title={proposalStatus}
                />
              )}
              {detailError && (
                <Alert
                  type="error"
                  title={messages.tableDetailError}
                  action={
                    <Button
                      size="small"
                      onClick={() => setDetailRetry((value) => value + 1)}
                    >
                      {messages.retry}
                    </Button>
                  }
                />
              )}
              {catalogPicker}
              {detailLoading && !detail && (
                <p className="muted">{messages.loadingTable}</p>
              )}
              {detail && (
                <>
                  <section className="detail-section">
                    <h2 className="detail-section-title">
                      {messages.fields}
                      <span className="count">{detail.fields.length}</span>
                    </h2>
                    <div
                      className="knowledge-table-scroll"
                      tabIndex={0}
                      role="region"
                      aria-label={messages.fields}
                    >
                      <table className="data-table">
                        <thead>
                          <tr>
                            <th className="field-name">{messages.field}</th>
                            <th className="field-type">{messages.dataType}</th>
                            <th className="field-comment">
                              {messages.comment}
                            </th>
                            <th className="field-dimension">
                              {messages.dimStatus}
                            </th>
                            <th className="field-partition">
                              {messages.partition}
                            </th>
                            <th className="field-source">
                              {messages.inspectorSource}
                            </th>
                            <th className="field-actions">
                              {messages.actions}
                            </th>
                          </tr>
                        </thead>
                        <tbody>
                          {detail.fields.map((field) => {
                            const ticks = fieldProvenanceTicks(
                              field.provenance?.attributes,
                            );
                            const provenanceStatus = fieldProvenanceStatus(
                              field.provenance?.attributes,
                            );
                            const evidenceRefs = fieldProvenanceEvidence(
                              field.provenance?.attributes,
                            );
                            const statusLabel =
                              provenanceStatus === "verified"
                                ? messages.inspectorStatusVerified
                                : messages.inspectorStatusInferred;
                            return (
                              <Fragment key={field.name}>
                                <tr>
                                  <td className="field-name">
                                    <button
                                      type="button"
                                      aria-expanded={
                                        expandedColumn ===
                                        `${selected.database}.${selected.name}.${field.name}`
                                      }
                                      onClick={() => {
                                        const key = `${selected.database}.${selected.name}.${field.name}`;
                                        setExpandedColumn(
                                          expandedColumn === key ? "" : key,
                                        );
                                      }}
                                    >
                                      {field.name}
                                    </button>
                                  </td>
                                  <td className="field-type">{field.type}</td>
                                  <td className="field-comment">
                                    {field.comment}
                                  </td>
                                  <td className="field-dimension">
                                    <DimensionStatus
                                      count={field.dimension_count}
                                      tooMany={field.dimension_too_many}
                                      messages={messages}
                                    />
                                    {field.dimension_samples?.length ? (
                                      <span className="subtle">
                                        {" "}
                                        {field.dimension_samples.join(", ")}
                                      </span>
                                    ) : null}
                                  </td>
                                  <td className="field-partition">
                                    {field.partition
                                      ? messages.yes
                                      : messages.no}
                                  </td>
                                  <td className="field-source">
                                    {ticks ? (
                                      <ProvenanceTicks
                                        ariaLabel={`${messages.inspectorSource} · ${field.name} · ${PROVENANCE_TICK_AXES.filter((_, index) => ticks[index]).join(", ")}`}
                                        emptyEvidenceLabel={
                                          messages.inspectorNoEvidence
                                        }
                                        evidence={
                                          evidenceRefs.length ? (
                                            <ul>
                                              {evidenceRefs.map((ref) => (
                                                <li key={ref}>{ref}</li>
                                              ))}
                                            </ul>
                                          ) : undefined
                                        }
                                        evidenceLabel={
                                          messages.inspectorEvidence
                                        }
                                        status={provenanceStatus}
                                        statusLabel={statusLabel}
                                        ticks={ticks}
                                      />
                                    ) : (
                                      <span className="muted">
                                        {messages.fieldSourceUnknown}
                                      </span>
                                    )}
                                  </td>
                                  <td className="field-actions">
                                    {!readOnly && (
                                      <Button
                                        size="small"
                                        aria-label={`${messages.proposeCorrection} ${field.name}`}
                                        onClick={() =>
                                          setCorrectionTarget({
                                            target: `field:${selected.catalog ? `${selected.catalog}.` : ""}${selected.database}.${selected.name}.${field.name}`,
                                            label: `${selected.database}.${selected.name}.${field.name}`,
                                            category: "metadata",
                                          })
                                        }
                                      >
                                        {messages.proposeCorrectionShort}
                                      </Button>
                                    )}
                                  </td>
                                </tr>
                                {expandedColumn ===
                                  `${selected.database}.${selected.name}.${field.name}` && (
                                  <tr>
                                    <td colSpan={7}>
                                      <ColumnLineage
                                        table={`${selected.catalog ? `${selected.catalog}.` : ""}${selected.database}.${selected.name}`}
                                        column={field.name}
                                        token={token}
                                        project={project}
                                      />
                                    </td>
                                  </tr>
                                )}
                              </Fragment>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  </section>
                  {(detail.relationships ?? []).length > 0 && (
                    <section className="detail-section">
                      <h2 className="detail-section-title">
                        {messages.foreignKeys}
                        <span className="count">
                          {(detail.relationships ?? []).length}
                        </span>
                      </h2>
                      <ul className="fk-relationship-list">
                        {(detail.relationships ?? []).map((rel) => {
                          const twoPart = `${selected.database}.${selected.name}`;
                          const fullName = selected.catalog
                            ? `${selected.catalog}.${twoPart}`
                            : twoPart;
                          const isOutgoing = rel.from_table === fullName;
                          const peer = isOutgoing
                            ? rel.to_table
                            : rel.from_table;
                          return (
                            <li key={rel.ref}>
                              <code>{rel.name}</code>:{" "}
                              <span>
                                {rel.from_table} ({rel.from_columns.join(", ")})
                                {" → "}
                                {rel.to_table} ({rel.to_columns.join(", ")})
                              </span>{" "}
                              <Button
                                type="link"
                                size="small"
                                onClick={() => void selectTableByName(peer)}
                              >
                                {peer}
                              </Button>{" "}
                              {!readOnly && (
                                <Button
                                  size="small"
                                  aria-label={`${messages.proposeCorrection} ${rel.name}`}
                                  onClick={() =>
                                    setCorrectionTarget({
                                      target: rel.ref,
                                      label: rel.name,
                                      category: "relationship",
                                    })
                                  }
                                >
                                  {messages.proposeCorrectionShort}
                                </Button>
                              )}
                            </li>
                          );
                        })}
                      </ul>
                    </section>
                  )}
                  <section className="detail-section">
                    <h2 className="detail-section-title">
                      {messages.contextLineage}
                    </h2>
                    <TaskLineage
                      table={`${selected.catalog ? `${selected.catalog}.` : ""}${selected.database}.${selected.name}`}
                      token={token}
                      project={project}
                      messages={messages}
                      showTasks={false}
                      onData={setLineage}
                      onSelect={(name) => void selectTableByName(name)}
                    />
                  </section>
                  <section className="detail-section">
                    <h2 className="detail-section-title">
                      {messages.linkedDocuments}
                      <span className="count">
                        {(detail.documents ?? []).length}
                      </span>
                    </h2>
                    {(detail.documents ?? []).length === 0 ? (
                      <p className="muted">{messages.noLinkedDocuments}</p>
                    ) : (
                      <div className="doc-link-list">
                        {(detail.documents ?? []).map((doc) => (
                          <Button
                            type="link"
                            key={"ref" in doc ? doc.ref : doc.section_ref}
                            onClick={() => void openLinkedDocument(doc)}
                          >
                            {safeDecodePath(
                              "path" in doc ? doc.path : doc.doc_ref,
                            )}
                          </Button>
                        ))}
                      </div>
                    )}
                    {linkedDocument && (
                      <div className="doc-content">
                        <div className="context-ref">
                          <span>{safeDecodePath(linkedDocument.path)}</span>
                          {(linkedDocument.generated ||
                            (detail.documents ?? []).find(
                              (
                                item,
                              ): item is Extract<
                                TableDetail["documents"][number],
                                { ref: string }
                              > =>
                                "ref" in item &&
                                item.ref === linkedDocument.ref,
                            )?.generated) && (
                            <Tag>{messages.generatedReadOnly}</Tag>
                          )}
                          {!readOnly && (
                            <Button
                              size="small"
                              aria-label={`${messages.proposeCorrection} ${safeDecodePath(linkedDocument.path)}`}
                              disabled={
                                Boolean(linkedDocument.coexistence) ||
                                linkedDocument.state?.lifecycle === "retired"
                              }
                              title={
                                linkedDocument.coexistence
                                  ? messages.structuredDocumentReadOnly
                                  : undefined
                              }
                              onClick={() => {
                                const isGen = Boolean(
                                  linkedDocument.generated ||
                                  (detail.documents ?? []).find(
                                    (
                                      item,
                                    ): item is Extract<
                                      TableDetail["documents"][number],
                                      { ref: string }
                                    > =>
                                      "ref" in item &&
                                      item.ref === linkedDocument.ref,
                                  )?.generated,
                                );
                                setCorrectionTarget({
                                  target:
                                    linkedDocument.ref ||
                                    `document:${linkedDocument.path}`,
                                  label: safeDecodePath(linkedDocument.path),
                                  sourceGenerated: isGen,
                                  category: isGen ? "metadata" : "caliber",
                                });
                              }}
                            >
                              {messages.proposeCorrectionShort}
                            </Button>
                          )}
                        </div>
                        {linkedDocument.coexistence?.divergent === true && (
                          <Alert
                            type="warning"
                            title={messages.documentDivergence}
                          />
                        )}
                        {!readOnly && linkedDocument.coexistence && (
                          <p className="muted">
                            {messages.structuredDocumentReadOnly}
                          </p>
                        )}
                        <Markdown
                          text={linkedDocument.content}
                          messages={messages}
                        />
                      </div>
                    )}
                  </section>
                  {lineage && lineage.tasks.length > 0 && (
                    <section className="detail-section">
                      <h2 className="detail-section-title">
                        {messages.producingTasks}
                        <span className="count">{lineage.tasks.length}</span>
                      </h2>
                      <ul>
                        {lineage.tasks.map((task) => (
                          <li key={task.ref}>{task.name}</li>
                        ))}
                      </ul>
                    </section>
                  )}
                </>
              )}
            </>
          ) : readingDoc ? (
            <>
              <div className="detail-header">
                <div>
                  <h1 className="detail-title">
                    {safeDecodePath(readingDoc.path)}
                  </h1>
                  <p className="detail-subtitle">
                    {readingDoc.category}
                    {readingDoc.generated && (
                      <>
                        {" "}
                        <Tag>{messages.generatedReadOnly}</Tag>
                      </>
                    )}
                  </p>
                </div>
                <div className="page-actions">
                  <Button
                    size="small"
                    onClick={() => setShowRawDoc((value) => !value)}
                  >
                    {showRawDoc ? messages.readingView : messages.rawLineView}
                  </Button>
                  {!readOnly && (
                    <Button
                      disabled={
                        Boolean(readingDoc.coexistence) ||
                        readingDoc.state?.lifecycle === "retired"
                      }
                      title={
                        readingDoc.coexistence
                          ? messages.structuredDocumentReadOnly
                          : undefined
                      }
                      onClick={() =>
                        setCorrectionTarget({
                          target:
                            readingDoc.ref || `document:${readingDoc.path}`,
                          label: safeDecodePath(readingDoc.path),
                          sourceGenerated: Boolean(readingDoc.generated),
                          category: readingDoc.generated
                            ? "metadata"
                            : "caliber",
                        })
                      }
                    >
                      {readingDoc.generated
                        ? messages.proposeOverrideCorrection
                        : messages.proposeCorrection}
                    </Button>
                  )}
                </div>
              </div>
              {proposalStatus && (
                <Alert
                  type={proposalStatus === messages.error ? "error" : "success"}
                  title={proposalStatus}
                />
              )}
              {readingDoc.coexistence?.divergent === true && (
                <Alert type="warning" title={messages.documentDivergence} />
              )}
              {!readOnly && readingDoc.coexistence && (
                <p className="muted">{messages.structuredDocumentReadOnly}</p>
              )}
              <div className="doc-content">
                {showRawDoc ? (
                  <pre>
                    {readingDoc.content
                      .split("\n")
                      .map(
                        (line, index) =>
                          `${String(readingDoc.start_line + index).padStart(
                            4,
                            " ",
                          )}  ${line}`,
                      )
                      .join("\n")}
                  </pre>
                ) : (
                  <Markdown text={readingDoc.content} messages={messages} />
                )}
              </div>
            </>
          ) : (
            (catalogPicker ?? (
              <div className="empty-state">{messages.noSelection}</div>
            ))
          )}
        </main>
        <InspectorPanel
          token={token}
          messages={messages}
          selection={inspectorSelection}
          project={project}
          onNavigate={navigate}
        />
      </div>
      {!readOnly && (
        <CorrectionDraftDrawer
          open={correctionTarget !== null}
          token={token}
          project={project}
          messages={messages}
          target={correctionTarget?.target}
          targetLabel={correctionTarget?.label}
          sourceGenerated={Boolean(correctionTarget?.sourceGenerated)}
          defaultCategory={correctionTarget?.category || "caliber"}
          allowDirectEdit={
            !correctionTarget?.sourceGenerated &&
            !correctionTarget?.target.startsWith("relationship:") &&
            !correctionTarget?.target.startsWith("concept:")
          }
          onClose={() => setCorrectionTarget(null)}
          onSubmitted={() => {
            setProposalStatus(messages.correctionSubmitted);
            if (correctionTarget?.target.startsWith("concept:"))
              setProposalRefresh((value) => value + 1);
          }}
        />
      )}
    </>
  );
}
