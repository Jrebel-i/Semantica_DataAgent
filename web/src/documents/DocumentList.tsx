import { Tag } from "antd";
import {
  Fragment,
  useMemo,
  useRef,
  useState,
  type Dispatch,
  type ReactNode,
  type SetStateAction,
} from "react";
import { ListState } from "../app/ListState";
import { documentMigrationState } from "../app/documentMigrationState";
import type { Messages } from "../i18n";
import type { Category, Document } from "../knowledge/types";
import { parseRef } from "../refs";
import { DocumentMigrationTag } from "./DocumentMigrationTag";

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

function buildDocumentTree(
  documents: CategoryDocument[],
  sort: DocumentSort,
): DocumentTreeNode[] {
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
      .sort((left, right) =>
        compareDocuments(left.document, right.document, sort),
      );
    return [...directories, ...files];
  };
  return toNodes(root);
}

function flattenDocumentTree(nodes: DocumentTreeNode[]): CategoryDocument[] {
  return nodes.flatMap((node) =>
    node.kind === "file" ? [node.document] : flattenDocumentTree(node.children),
  );
}

function documentTreeIndent(depth: number) {
  return 6 + depth * 14;
}

export function formatFileSize(bytes: number | null | undefined) {
  if (bytes === null || bytes === undefined) return "";
  if (bytes < 1024) return `${bytes} B`;
  let value = bytes / 1024;
  let unit = "KB";
  if (value >= 1024) {
    value /= 1024;
    unit = "MB";
  }
  if (value >= 1024) {
    value /= 1024;
    unit = "GB";
  }
  return `${value >= 10 ? value.toFixed(0) : value.toFixed(1)} ${unit}`;
}

function formatUpdatedAt(value: string) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString();
}

export function categoryMatchesSearch(category: Category, search: string) {
  const needle = search.trim().toLowerCase();
  return (
    category.name.toLowerCase().includes(needle) ||
    category.ref.toLowerCase().includes(needle)
  );
}

export function visibleDocumentsFor(category: Category, search: string) {
  if (categoryMatchesSearch(category, search)) return category.documents;
  const needle = search.trim().toLowerCase();
  return category.documents.filter((row) =>
    row.path.toLowerCase().includes(needle),
  );
}

export type DocumentStatusFilter = "pending" | "migrated" | "retired";
export type DocumentSort = "path" | "updated";
export type DocumentStates = Record<string, NonNullable<Document["state"]>>;

export function documentStatusGroup(
  document: CategoryDocument,
): DocumentStatusFilter {
  const state = documentMigrationState(document);
  if (state === "retired") return "retired";
  if (state === "pending") return "pending";
  return "migrated";
}

export function resolvedDocument(
  document: CategoryDocument,
  documentStates: DocumentStates,
): CategoryDocument & { state?: Document["state"] } {
  const liveState = documentStates[document.ref];
  return liveState ? { ...document, state: liveState } : document;
}

export function filteredDocumentsFor(
  category: Category,
  search: string,
  statuses: DocumentStatusFilter[],
  documentStates: DocumentStates,
) {
  return visibleDocumentsFor(category, search)
    .map((row) => resolvedDocument(row, documentStates))
    .filter((row) => statuses.includes(documentStatusGroup(row)));
}

function compareDocuments(
  left: CategoryDocument,
  right: CategoryDocument,
  sort: DocumentSort,
) {
  if (sort === "updated") {
    const leftTime = left.updated_at ? Date.parse(left.updated_at) : NaN;
    const rightTime = right.updated_at ? Date.parse(right.updated_at) : NaN;
    const leftValid = Number.isFinite(leftTime);
    const rightValid = Number.isFinite(rightTime);
    if (leftValid && rightValid && leftTime !== rightTime)
      return rightTime - leftTime;
    if (leftValid !== rightValid) return leftValid ? -1 : 1;
  }
  return compareDocumentName(left.path, right.path);
}

interface DocumentListProps {
  category: Category;
  search: string;
  messages: Messages;
  onClearSearch: () => void;
  statuses: DocumentStatusFilter[];
  setStatuses: Dispatch<SetStateAction<DocumentStatusFilter[]>>;
  migrationDisabled: boolean;
  migrationRefs: string[];
  setMigrationRefs: Dispatch<SetStateAction<string[]>>;
  documentStates: DocumentStates;
  onOpenDocument: (path: string, rev?: string) => void;
}

type DocumentRowProps = Pick<
  DocumentListProps,
  "messages" | "onOpenDocument"
> & {
  row: CategoryDocument;
  depth: number;
  checked: boolean;
  migrationDisabled: boolean;
  onCheck: (checked: boolean, shiftKey: boolean) => void;
};

function DocumentRow({
  row,
  depth,
  checked,
  migrationDisabled,
  messages: t,
  onCheck,
  onOpenDocument,
}: DocumentRowProps) {
  return (
    <div
      className={`documents-row${checked ? " is-selected" : ""}`}
      data-depth={depth}
      data-document-path={row.path}
      style={{ paddingLeft: documentTreeIndent(depth) }}
    >
      <input
        type="checkbox"
        aria-label={t.documentSelect.replace("{path}", row.path)}
        checked={checked}
        disabled={
          migrationDisabled || documentMigrationState(row) !== "pending"
        }
        onChange={(event) =>
          onCheck(
            event.target.checked,
            (event.nativeEvent as MouseEvent).shiftKey === true,
          )
        }
      />
      <button
        type="button"
        className="zone-document-link"
        aria-label={row.path.split("/").pop()}
        onClick={() => {
          const parsed = parseRef(row.ref);
          onOpenDocument(parsed?.id ?? row.path, parsed?.rev);
        }}
      >
        <span className="zone-document-main">
          <span className="zone-document-name" title={row.path}>
            {row.path.split("/").pop()}
          </span>
          <span className="documents-row-meta">
            {row.updated_at && (
              <time dateTime={row.updated_at} title={row.updated_at}>
                {formatUpdatedAt(row.updated_at)}
              </time>
            )}
            {row.size_bytes !== null && row.size_bytes !== undefined && (
              <span>{formatFileSize(row.size_bytes)}</span>
            )}
            {row.section_count !== null && row.section_count !== undefined && (
              <span>
                {t.documentSectionCount.replace(
                  "{count}",
                  String(row.section_count),
                )}
              </span>
            )}
          </span>
        </span>
        {row.coexistence?.divergent === true && (
          <Tag color="orange">{t.documentDivergence}</Tag>
        )}
      </button>
      <DocumentMigrationTag document={row} messages={t} />
    </div>
  );
}

export function DocumentList({
  category,
  search,
  messages: t,
  onClearSearch,
  statuses,
  setStatuses,
  migrationDisabled,
  migrationRefs,
  setMigrationRefs,
  documentStates,
  onOpenDocument,
}: DocumentListProps) {
  const [sort, setSort] = useState<DocumentSort>("path");
  const anchorRef = useRef<string | null>(null);
  const nodes = useMemo(
    () =>
      buildDocumentTree(
        filteredDocumentsFor(category, search, statuses, documentStates),
        sort,
      ),
    [category, documentStates, search, statuses, sort],
  );
  const visibleDocuments = useMemo(() => flattenDocumentTree(nodes), [nodes]);
  const selectedRefs = new Set(migrationRefs);
  const selectDocument = (
    document: CategoryDocument,
    checked: boolean,
    shiftKey: boolean,
  ) => {
    const anchor = anchorRef.current;
    if (shiftKey && anchor && anchor !== document.ref) {
      const refs = visibleDocuments.map((row) => row.ref);
      const anchorIndex = refs.indexOf(anchor);
      const targetIndex = refs.indexOf(document.ref);
      if (anchorIndex >= 0 && targetIndex >= 0) {
        const [start, end] =
          anchorIndex < targetIndex
            ? [anchorIndex, targetIndex]
            : [targetIndex, anchorIndex];
        const range = visibleDocuments
          .slice(start, end + 1)
          .filter((row) => documentMigrationState(row) === "pending")
          .map((row) => row.ref);
        setMigrationRefs((previous) => {
          const next = new Set(previous);
          for (const ref of range) {
            if (checked) next.add(ref);
            else next.delete(ref);
          }
          return Array.from(next);
        });
        anchorRef.current = document.ref;
        return;
      }
    }
    setMigrationRefs((previous) =>
      checked
        ? previous.includes(document.ref)
          ? previous
          : [...previous, document.ref]
        : previous.filter((item) => item !== document.ref),
    );
    anchorRef.current = document.ref;
  };
  const renderNodes = (items: DocumentTreeNode[], depth: number): ReactNode =>
    items.map((node) =>
      node.kind === "directory" ? (
        <Fragment key={node.name}>
          <div
            className="documents-directory"
            data-depth={depth}
            style={{ paddingLeft: documentTreeIndent(depth) }}
          >
            <span className="documents-directory-name">{node.name}</span>
            <span className="muted documents-directory-count">
              {t.documentCount.replace("{count}", String(node.count))}
            </span>
          </div>
          {renderNodes(node.children, depth + 1)}
        </Fragment>
      ) : (
        <DocumentRow
          key={node.document.ref}
          row={node.document}
          depth={depth}
          checked={selectedRefs.has(node.document.ref)}
          migrationDisabled={migrationDisabled}
          messages={t}
          onOpenDocument={onOpenDocument}
          onCheck={(checked, shiftKey) =>
            selectDocument(node.document, checked, shiftKey)
          }
        />
      ),
    );

  const statusOptions: { value: DocumentStatusFilter; label: string }[] = [
    { value: "pending", label: t.documentsFilterPending },
    { value: "migrated", label: t.documentsFilterMigrated },
    { value: "retired", label: t.documentsFilterRetired },
  ];
  const sortOptions: { value: DocumentSort; label: string }[] = [
    { value: "path", label: t.documentsSortPath },
    { value: "updated", label: t.documentsSortUpdated },
  ];
  return (
    <>
      <div
        className="documents-filters"
        role="group"
        aria-label={t.documentsFilterLabel}
      >
        <div className="documents-filter-chips">
          {statusOptions.map((option) => (
            <label key={option.value} className="documents-filter-chip">
              <input
                type="checkbox"
                checked={statuses.includes(option.value)}
                onChange={(event) =>
                  setStatuses((previous) =>
                    event.target.checked
                      ? [...previous, option.value]
                      : previous.filter((value) => value !== option.value),
                  )
                }
              />
              {option.label}
            </label>
          ))}
        </div>
        <div
          className="documents-sort"
          role="group"
          aria-label={t.documentsSortBy}
        >
          <span>{t.documentsSortBy}</span>
          {sortOptions.map((option) => (
            <button
              key={option.value}
              type="button"
              aria-pressed={sort === option.value}
              onClick={() => setSort(option.value)}
            >
              {option.label}
            </button>
          ))}
        </div>
      </div>
      {nodes.length > 0 ? (
        <div
          className="documents-branch"
          aria-label={t.documentDirectory.replace("{category}", category.name)}
        >
          {renderNodes(nodes, 0)}
        </div>
      ) : (
        <ListState
          kind="empty"
          messages={t}
          onClearSearch={search ? onClearSearch : undefined}
        />
      )}
    </>
  );
}
