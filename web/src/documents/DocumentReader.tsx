import { Alert, Button, Tag } from "antd";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { components } from "../api";
import { ListState } from "../app/ListState";
import {
  documentMigrationState,
  isDocumentMigratable,
} from "../app/documentMigrationState";
import { CorrectionDraftDrawer } from "../chat/CorrectionDraftDrawer";
import { Markdown, markdownHeadings } from "../Markdown";
import { markdownWriteLockMessage } from "../httpErrors";
import type { Messages } from "../i18n";
import type { Category, Document } from "../knowledge/types";
import { hrefFor, parseRef } from "../refs";
import { categoryKey, freezesForCategory } from "./CategoryTree";
import { DocumentMigrationTag } from "./DocumentMigrationTag";
import { documentMigrationLabel } from "./migrationLabels";

type FreezeView = components["schemas"]["CategoryFreezeView"];
type DocumentTarget = { path: string; rev?: string };

export function useDocumentReader({
  project,
  token,
  generation,
  enabled,
  initialRef,
}: {
  project: string;
  token: string;
  generation?: string;
  enabled: boolean;
  initialRef?: string;
}) {
  const [target, setTarget] = useState<DocumentTarget | null>(null);
  const [document, setDocument] = useState<Document | null>(null);
  const [documentStates, setDocumentStates] = useState<
    Record<string, NonNullable<Document["state"]>>
  >({});
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);
  const requestGeneration = useRef(0);

  const closeDocument = useCallback(() => {
    requestGeneration.current += 1;
    setTarget(null);
    setDocument(null);
    setLoading(false);
    setError(false);
  }, []);

  useEffect(() => {
    closeDocument();
    setDocumentStates({});
    return () => {
      requestGeneration.current += 1;
    };
  }, [project, token, generation, enabled, closeDocument]);

  const openDocument = useCallback(
    async (path: string, rev?: string) => {
      const request = ++requestGeneration.current;
      setTarget({ path, rev });
      setDocument(null);
      setLoading(true);
      setError(false);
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
        if (request !== requestGeneration.current) return;
        // Only a live read can supplement the summary's display label.
        // Migration eligibility continues to use the summary contract.
        if (!rev && row.state) {
          const state = row.state;
          setDocumentStates((previous) => ({
            ...previous,
            [`document:${path}`]: state,
          }));
        }
        setDocument(row);
      } catch {
        if (request === requestGeneration.current) setError(true);
      } finally {
        if (request === requestGeneration.current) setLoading(false);
      }
    },
    [project, token],
  );

  useEffect(() => {
    if (!enabled || !initialRef) return;
    const parsed = parseRef(initialRef);
    if (parsed?.kind.toLowerCase() === "document")
      void openDocument(parsed.id, parsed.rev);
  }, [enabled, generation, initialRef, openDocument]);

  return {
    target,
    document,
    documentStates,
    loading,
    error,
    openDocument,
    closeDocument,
  };
}

interface ReaderContext {
  token: string;
  project: string;
  messages: Messages;
  categories: Category[];
  freezes: FreezeView[] | null;
  navigate: (path: string) => void;
}

function DocumentHeader({
  document,
  target,
  categories,
  freezes,
  project,
  navigate,
  messages: t,
  onPropose,
  migrationDocument,
  canMigrate,
  documentProject,
  frozen,
  onMigrate,
}: Omit<ReaderContext, "token"> & {
  document: Document;
  target: DocumentTarget;
  onPropose: () => void;
  migrationDocument?: Category["documents"][number];
  canMigrate: boolean;
  documentProject: boolean;
  frozen: boolean;
  onMigrate: (ref: string) => void;
}) {
  const { rev } = target;
  const sourceRevision = parseRef(document.knowledge_ref ?? "")?.rev;
  const migrationReason = documentProject
    ? t.documentsMigrateProjectDisabled
    : !canMigrate
      ? t.documentsMigrateNoPermission
      : frozen
        ? t.documentsMigrateCategoryFrozen
        : !migrationDocument
          ? t.documentsMigrateStatusUnavailable
          : !isDocumentMigratable(migrationDocument)
            ? documentMigrationLabel(
                documentMigrationState(migrationDocument),
                t,
              )
            : undefined;
  return (
    <>
      <header className="zone-document-head">
        <h2>{document.path}</h2>
        {rev && <code>{rev}</code>}
        <DocumentMigrationTag document={document} messages={t} />
        {!rev && (
          <Button
            disabled={migrationReason !== undefined}
            title={migrationReason}
            onClick={() =>
              migrationDocument && onMigrate(migrationDocument.ref)
            }
          >
            {t.documentsMigrate}
          </Button>
        )}
        {document.coexistence && document.state?.lifecycle !== "retired" && (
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
      {!rev &&
        document.state?.lifecycle !== "retired" &&
        (() => {
          const category = categories.find(
            (row) =>
              row.name === document.category ||
              categoryKey(row) === document.category,
          );
          const categoryId = parseRef(document.ref)?.id.split("/")[0];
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
                <p className="muted">{t.freezeStatusUnavailable}</p>
              )}
              <Button disabled={freezes === null} onClick={onPropose}>
                {t.proposeCorrection}
              </Button>
            </>
          );
        })()}
      {rev && (
        <Button
          onClick={() => {
            const current = hrefFor(`document:${target.path}`, { project });
            if (current) navigate(current);
          }}
        >
          {t.documentCurrentRevision}
        </Button>
      )}
      {!rev && sourceRevision && (
        <Button
          onClick={() => {
            const href = hrefFor(`document:${target.path}`, {
              project,
              rev: sourceRevision,
            });
            if (href) navigate(href);
          }}
        >
          {t.documentRestoreRevision}
        </Button>
      )}
    </>
  );
}

export function DocumentReader({
  reader,
  token,
  messages: t,
  migrationDocument,
  canMigrate,
  documentProject,
  frozen,
  onMigrate,
  ...context
}: ReaderContext & {
  reader: ReturnType<typeof useDocumentReader>;
  migrationDocument?: Category["documents"][number];
  canMigrate: boolean;
  documentProject: boolean;
  frozen: boolean;
  onMigrate: (ref: string) => void;
}) {
  const { target, document, loading, error, openDocument } = reader;
  const [correctionDocument, setCorrectionDocument] = useState<Document | null>(
    null,
  );
  const headings = useMemo(
    () => markdownHeadings(document?.content ?? ""),
    [document],
  );
  const correctionOpen = document !== null && correctionDocument === document;
  return (
    <>
      {loading && <ListState kind="loading" messages={t} />}
      {error && target && (
        <ListState
          kind="first-error"
          messages={t}
          onRetry={() => void openDocument(target.path, target.rev)}
        />
      )}
      {document && target && (
        <article className="zone-detail zone-document">
          <DocumentHeader
            {...context}
            document={document}
            target={target}
            messages={t}
            onPropose={() => setCorrectionDocument(document)}
            migrationDocument={migrationDocument}
            canMigrate={canMigrate}
            documentProject={documentProject}
            frozen={frozen}
            onMigrate={onMigrate}
          />
          {document.content_sha256 && (
            <p className="muted">
              <code>{document.content_sha256}</code>
            </p>
          )}
          <div className="doc-layout">
            {headings.length > 0 && (
              <nav className="document-toc" aria-label={t.documentToc}>
                <details>
                  <summary>{t.documentToc}</summary>
                  <ul>
                    {headings.map((heading) => (
                      <li key={heading.id} data-level={heading.level}>
                        <a
                          href={`#${heading.id}`}
                          onClick={(event) => {
                            event.preventDefault();
                            globalThis.document
                              .getElementById(heading.id)
                              ?.scrollIntoView({
                                behavior: "smooth",
                                block: "start",
                              });
                          }}
                        >
                          {heading.text}
                        </a>
                      </li>
                    ))}
                  </ul>
                </details>
              </nav>
            )}
            <div className="doc-content doc-content--reader">
              <Markdown text={document.content} messages={t} />
            </div>
          </div>
        </article>
      )}
      {correctionOpen && (
        <CorrectionDraftDrawer
          open
          token={token}
          project={context.project}
          messages={t}
          target={document.ref || `document:${document.path}`}
          targetLabel={document.path}
          sourceGenerated={document.generated}
          defaultCategory="caliber"
          allowDirectEdit
          onClose={() => setCorrectionDocument(null)}
          onSubmitted={() => setCorrectionDocument(null)}
        />
      )}
    </>
  );
}
