import { Tag } from "antd";
import {
  Fragment,
  useMemo,
  type Dispatch,
  type ReactNode,
  type SetStateAction,
} from "react";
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

interface DocumentListProps {
  category: Category;
  search: string;
  messages: Messages;
  migrationDisabled: boolean;
  migrationRefs: string[];
  setMigrationRefs: Dispatch<SetStateAction<string[]>>;
  documentStates: Record<string, NonNullable<Document["state"]>>;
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
  state?: Document["state"];
  onCheck: (checked: boolean) => void;
};

function DocumentRow({
  row,
  depth,
  checked,
  migrationDisabled,
  state,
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
        onChange={(event) => onCheck(event.target.checked)}
      />
      <button
        type="button"
        className="zone-document-link"
        onClick={() => {
          const parsed = parseRef(row.ref);
          onOpenDocument(parsed?.id ?? row.path, parsed?.rev);
        }}
      >
        <span className="zone-document-name" title={row.path}>
          {row.path.split("/").pop()}
        </span>
        {row.coexistence?.divergent === true && (
          <Tag color="orange">{t.documentDivergence}</Tag>
        )}
      </button>
      <DocumentMigrationTag document={{ ...row, state }} messages={t} />
    </div>
  );
}

export function DocumentList({
  category,
  search,
  messages: t,
  migrationDisabled,
  migrationRefs,
  setMigrationRefs,
  documentStates,
  onOpenDocument,
}: DocumentListProps) {
  const nodes = useMemo(
    () => buildDocumentTree(visibleDocumentsFor(category, search)),
    [category, search],
  );
  const selectedRefs = new Set(migrationRefs);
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
          state={documentStates[node.document.ref]}
          messages={t}
          onOpenDocument={onOpenDocument}
          onCheck={(checked) => {
            const { ref } = node.document;
            setMigrationRefs((previous) =>
              checked
                ? [...previous, ref]
                : previous.filter((item) => item !== ref),
            );
          }}
        />
      ),
    );

  return (
    <div
      className="documents-branch"
      aria-label={t.documentDirectory.replace("{category}", category.name)}
    >
      {renderNodes(nodes, 0)}
    </div>
  );
}
