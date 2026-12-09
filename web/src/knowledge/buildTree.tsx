import { Button, Tag } from "antd";
import type { TreeDataNode } from "antd";
import type { Messages } from "../i18n";
import { conceptSourceText } from "../KnowledgeConcepts";
import { safeDecodePath } from "../paths";
import type { TableSummary } from "../tableDetail";
import { TABLE_PAGE_SIZE, warehouseLayer } from "./warehouse";
import type { Category, LayerId, ProjectBound } from "./types";

type ConceptItem = {
  ref: string;
  name: string;
  source?: "overrides" | "ossie" | "discovery" | null;
};

export function buildKnowledgeTree({
  messages,
  visibleTables,
  visibleCategories,
  tableLayers,
  tableLimits,
  setTableLimits,
  setSelected,
  openDocument,
  showConcepts,
  conceptItems,
  conceptTotal,
  conceptRemaining,
  conceptsLoading,
  conceptFirstPageFailed,
  conceptMoreFailed,
  showMoreConcepts,
  tableRemaining,
  tableMoreLoading,
  tableMoreFailed,
  loadMoreTables,
  pendingConcepts,
  project,
  selectConcept,
  warehouse,
  showTables,
}: {
  messages: Messages;
  visibleTables: TableSummary[];
  visibleCategories: Category[];
  tableLayers: Array<{
    id: LayerId;
    label: string;
    count: number;
    databases: Array<[string, TableSummary[]]>;
  }>;
  tableLimits: Record<string, number>;
  setTableLimits: (
    updater: (current: Record<string, number>) => Record<string, number>,
  ) => void;
  setSelected: (row: TableSummary) => void;
  openDocument: (ref: string) => void;
  showConcepts: boolean;
  conceptItems?: ConceptItem[];
  conceptTotal: number;
  conceptRemaining: number;
  conceptsLoading: boolean;
  conceptFirstPageFailed: boolean;
  conceptMoreFailed: boolean;
  showMoreConcepts: () => void;
  tableRemaining: number;
  tableMoreLoading: boolean;
  tableMoreFailed: boolean;
  loadMoreTables: () => void;
  pendingConcepts: ProjectBound<{
    counts: Map<string, number>;
    total: number;
  }> | null;
  project: string;
  selectConcept: (ref: string) => void;
  warehouse: boolean;
  showTables: boolean;
}) {
  const tableChildren = tableLayers.map((layer) => ({
    key: `layer:${layer.id}`,
    title: `${layer.label} (${layer.count})`,
    children: layer.databases.map(([databaseName, rows]) => {
      const limit = tableLimits[databaseName] ?? TABLE_PAGE_SIZE;
      const shown = rows.slice(0, limit);
      const remaining = rows.length - shown.length;
      return {
        key: `database:${databaseName}`,
        title: `${databaseName} (${rows.length})`,
        children: [
          ...shown.map((row) => ({
            key: row.ref,
            title: (
              <button
                type="button"
                className="tree-table-link"
                aria-label={row.name}
                onClick={() => setSelected(row)}
              >
                <span className="tree-table-name" title={row.name}>
                  {row.name}
                </span>
                {row.comment && (
                  <span
                    className="category-tree-description"
                    title={row.comment}
                  >
                    {row.comment}
                  </span>
                )}
              </button>
            ),
            isLeaf: true,
          })),
          ...(remaining > 0
            ? [
                {
                  key: `more:${databaseName}`,
                  isLeaf: true,
                  title: (
                    <button
                      type="button"
                      className="tree-doc-link"
                      onClick={() =>
                        setTableLimits((current) => ({
                          ...current,
                          [databaseName]:
                            (current[databaseName] ?? TABLE_PAGE_SIZE) +
                            TABLE_PAGE_SIZE,
                        }))
                      }
                    >
                      {messages.showMore} ({remaining})
                    </button>
                  ),
                },
              ]
            : []),
        ],
      };
    }),
  }));
  const docChildren = visibleCategories.map((category) => ({
    key: category.ref,
    title: category.name,
    children: category.documents.map((document) => ({
      key: document.ref,
      isLeaf: true,
      title: (
        <button
          type="button"
          className="tree-doc-link"
          aria-label={safeDecodePath(document.path)}
          onClick={() => openDocument(document.ref)}
        >
          {safeDecodePath(document.path)}
          {document.coexistence?.divergent === true && (
            <Tag color="orange">{messages.documentDivergence}</Tag>
          )}
        </button>
      ),
    })),
  }));
  const tableMore =
    tableRemaining > 0
      ? [
          {
            key: "more:tables",
            isLeaf: true,
            title: (
              <button
                type="button"
                className="tree-doc-link"
                disabled={tableMoreLoading}
                onClick={loadMoreTables}
              >
                {tableMoreFailed
                  ? messages.conceptMoreUnavailable
                  : messages.loadMore}{" "}
                ({tableRemaining})
              </button>
            ),
          },
        ]
      : [];
  const groups: TreeDataNode[] = [
    {
      key: "group:docs",
      title: `${messages.knowledgeDocuments} (${visibleCategories.reduce(
        (sum, category) => sum + category.documents.length,
        0,
      )})`,
      children: docChildren,
    },
  ];
  if (showTables) {
    groups.push({
      key: "group:tables",
      title: `${messages.dataTables} (${visibleTables.length + tableRemaining})`,
      children: [...tableChildren, ...tableMore],
    });
  }
  if (showConcepts) {
    const pending =
      pendingConcepts?.project === project ? pendingConcepts.value : null;
    const pendingBadge = (count = 0) =>
      count > 0 ? (
        <Tag
          color="blue"
          aria-label={`${messages.statusPending} ${count}`}
          title={messages.statusPending}
        >
          {count}
        </Tag>
      ) : null;
    const children: TreeDataNode[] = (conceptItems ?? []).map((item) => ({
      key: item.ref,
      isLeaf: true,
      title: (
        <button
          type="button"
          className="tree-table-link tree-concept-link"
          onClick={() => selectConcept(item.ref)}
        >
          <span className="tree-table-name" title={item.name}>
            {item.name}
          </span>
          <Tag>{conceptSourceText(item.source ?? null, messages)}</Tag>
          {pendingBadge(pending?.counts.get(item.ref))}
        </button>
      ),
    }));
    if (conceptRemaining > 0) {
      children.push({
        key: "more:concepts",
        isLeaf: true,
        title: (
          <button
            type="button"
            className="tree-doc-link"
            disabled={conceptsLoading}
            onClick={showMoreConcepts}
          >
            {conceptMoreFailed
              ? messages.conceptMoreUnavailable
              : messages.showMore}{" "}
            ({conceptRemaining})
          </button>
        ),
      });
    }
    groups.push({
      key: "group:concepts",
      isLeaf: false,
      title: (
        <>
          <span>
            {conceptFirstPageFailed
              ? messages.knowledgeBusinessTerms
              : `${messages.knowledgeBusinessTerms} (${conceptTotal})`}
          </span>
          {pendingBadge(pending?.total)}
        </>
      ),
      children,
    });
  }
  return groups;
}
