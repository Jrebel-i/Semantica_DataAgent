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
type MigrationResult = components["schemas"]["DocumentMigrationResult"];
type ObligationView = components["schemas"]["ObligationView"];
type MigrationResultState =
  | { status: "loading" }
  | { status: "missing" }
  | { status: "forbidden" }
  | { status: "error" }
  | { status: "ready"; result: MigrationResult };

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

function migrationUnavailableReason({
  documentProject,
  canMigrate,
  frozen,
  migrationDocument,
  messages: t,
}: {
  documentProject: boolean;
  canMigrate: boolean;
  frozen: boolean;
  migrationDocument?: Category["documents"][number];
  messages: Messages;
}) {
  return documentProject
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
}

function useDocumentMigrationResult({
  project,
  token,
  docRef,
  enabled,
}: {
  project: string;
  token: string;
  docRef?: string;
  enabled: boolean;
}) {
  const [state, setState] = useState<MigrationResultState>({
    status: "loading",
  });
  const [obligations, setObligations] = useState<
    Record<string, ObligationView>
  >({});

  useEffect(() => {
    if (!enabled || !docRef) return;
    const controller = new AbortController();
    let active = true;
    setState({ status: "loading" });
    setObligations({});
    void (async () => {
      try {
        const params = new URLSearchParams({ doc_ref: docRef });
        const response = await fetch(
          `/api/v1/projects/${encodeURIComponent(project)}/documents/migration-result?${params}`,
          {
            headers: { Authorization: `Bearer ${token}` },
            signal: controller.signal,
          },
        );
        if (!active || controller.signal.aborted) return;
        if (response.status === 404) {
          setState({ status: "missing" });
          return;
        }
        if (response.status === 403) {
          setState({ status: "forbidden" });
          return;
        }
        if (!response.ok)
          throw new Error(`migration result: ${response.status}`);
        const result = (await response.json()) as MigrationResult;
        if (!active || controller.signal.aborted) return;
        setState({ status: "ready", result });
        if (!result.snapshot_id || result.obligations.length === 0) return;
        const listed = await fetch(
          `/api/v1/migrations/${encodeURIComponent(result.snapshot_id)}/obligations`,
          {
            headers: { Authorization: `Bearer ${token}` },
            signal: controller.signal,
          },
        );
        if (!listed.ok || !active || controller.signal.aborted) return;
        const rows = (await listed.json()) as ObligationView[];
        const selected: Record<string, ObligationView> = {};
        for (const row of rows)
          if (row.doc_ref === docRef) selected[row.obligation_key] = row;
        if (active && !controller.signal.aborted) setObligations(selected);
      } catch {
        if (active && !controller.signal.aborted) setState({ status: "error" });
      }
    })();
    return () => {
      active = false;
      controller.abort();
    };
  }, [docRef, enabled, project, token]);

  return { state, obligations };
}

function normalizeAnchorText(text: string) {
  return text
    .normalize("NFC")
    .replace(/^\s*(?:\d+(?:\.\d+)*[.)）][ \t]+|\d+、[ \t]*)/, "")
    .replace(/\s+/g, " ")
    .trim();
}

function elementAnchorText(element: HTMLElement) {
  return normalizeAnchorText(element.innerText || element.textContent || "");
}

function matchStatementElement(container: HTMLElement, statement: string) {
  const target = normalizeAnchorText(statement);
  if (!target) return null;
  let partial: HTMLElement | null = null;
  for (const element of Array.from(
    container.querySelectorAll<HTMLElement>("p, li, blockquote, td, th, pre"),
  )) {
    const text = elementAnchorText(element);
    if (!text) continue;
    if (text === target) return element;
    if (
      !partial &&
      text.length >= 8 &&
      (target.startsWith(text) || (text.length >= 16 && target.includes(text)))
    )
      partial = element;
  }
  return partial;
}

function documentAnchorForLocation(path: string) {
  const location = globalThis.window?.location;
  if (!location) return undefined;
  const prefix = "/documents/";
  if (!location.pathname.startsWith(prefix)) return undefined;
  let routed: string;
  try {
    routed = location.pathname
      .slice(prefix.length)
      .split("/")
      .map((segment) => decodeURIComponent(segment))
      .join("/");
  } catch {
    return undefined;
  }
  if (routed !== path) return undefined;
  return new URLSearchParams(location.search).get("anchor") ?? undefined;
}

function migrationResultStatusText(
  status: MigrationResult["status"],
  t: Messages,
) {
  return {
    queued: t.structuredResultStatusQueued,
    running: t.structuredResultStatusRunning,
    succeeded: t.structuredResultStatusSucceeded,
    failed: t.structuredResultStatusFailed,
    skipped: t.structuredResultStatusSkipped,
  }[status];
}

function obligationStatusText(status: ObligationView["status"], t: Messages) {
  return status === "unsettled"
    ? t.structuredResultStatusUnsettled
    : status === "expressed"
      ? t.structuredResultStatusExpressed
      : t.structuredResultStatusAdjudicated;
}

function StructuredResultPanel({
  state,
  obligationViews,
  matches,
  onLocate,
  migrationReason,
  migrationRef,
  onMigrate,
  messages: t,
}: {
  state: MigrationResultState;
  obligationViews: Record<string, ObligationView>;
  matches: Record<string, boolean>;
  onLocate: (key: string) => void;
  migrationReason?: string;
  migrationRef?: string;
  onMigrate: (ref: string) => void;
  messages: Messages;
}) {
  const migrateAction = migrationRef && (
    <Button
      disabled={migrationReason !== undefined}
      title={migrationReason}
      onClick={() => onMigrate(migrationRef)}
    >
      {t.structuredResultMigrate}
    </Button>
  );
  const result = state.status === "ready" ? state.result : null;
  const unsettled =
    result?.obligations.filter((row) => row.status === "unsettled") ?? [];
  return (
    <section
      className="detail-section document-structured"
      aria-label={t.structuredResultTitle}
    >
      <details open>
        <summary className="detail-section-title">
          {t.structuredResultTitle}
        </summary>
        {state.status === "loading" && (
          <p className="muted">{t.structuredResultLoading}</p>
        )}
        {state.status === "missing" && (
          <>
            <p>{t.structuredResultNone}</p>
            <p className="muted">{t.structuredResultNoneHint}</p>
            {migrateAction}
          </>
        )}
        {state.status === "forbidden" && (
          <p className="muted">{t.structuredResultPermission}</p>
        )}
        {state.status === "error" && (
          <p className="muted">{t.structuredResultUnavailable}</p>
        )}
        {result && (
          <div>
            <p>
              {t.structuredResultStatus.replace(
                "{status}",
                migrationResultStatusText(result.status, t),
              )}
            </p>
            {result.status === "failed" && (
              <Alert
                type="error"
                title={result.failure_reason ?? t.structuredResultUnavailable}
                description={
                  result.failure_code
                    ? t.structuredResultFailureCode.replace(
                        "{code}",
                        result.failure_code,
                      )
                    : undefined
                }
              />
            )}
            {result.status === "succeeded" && (
              <>
                <p>
                  {t.structuredResultCounts
                    .replace("{concepts}", String(result.concept_refs.length))
                    .replace(
                      "{obligations}",
                      String(result.obligations.length),
                    )}
                </p>
                <h3>{t.structuredResultConcepts}</h3>
                {result.concept_refs.length === 0 ? (
                  <p className="muted">{t.structuredResultNoConcepts}</p>
                ) : (
                  <ul className="concept-items">
                    {result.concept_refs.map((ref) => (
                      <li key={ref}>
                        <code>{ref}</code>
                      </li>
                    ))}
                  </ul>
                )}
                <h3>{t.structuredResultObligations}</h3>
                {result.obligations.length === 0 ? (
                  <p className="muted">{t.structuredResultNoObligations}</p>
                ) : (
                  <ul className="concept-items">
                    {result.obligations.map((row) => {
                      const statement = obligationViews[row.key]?.statement;
                      return (
                        <li key={row.key}>
                          <button
                            className="concept-mapping-link"
                            type="button"
                            disabled={!matches[row.key] || !statement}
                            title={
                              matches[row.key]
                                ? undefined
                                : t.structuredResultLocateUnavailable
                            }
                            onClick={() => onLocate(row.key)}
                          >
                            {statement ?? <code>{row.key}</code>}
                          </button>{" "}
                          <Tag>{obligationStatusText(row.status, t)}</Tag>
                          {row.category && (
                            <span className="muted"> {row.category}</span>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                )}
                {unsettled.length > 0 && (
                  <section>
                    <h3>
                      {t.structuredResultUnsettledSection} ({unsettled.length})
                    </h3>
                    <ul className="concept-items">
                      {unsettled.map((row) => (
                        <li key={row.key}>
                          {obligationViews[row.key]?.statement ?? (
                            <code>{row.key}</code>
                          )}
                          <p className="muted">
                            {result.failure_reason ??
                              t.structuredResultNoReason}
                          </p>
                        </li>
                      ))}
                    </ul>
                  </section>
                )}
              </>
            )}
            {(result.status === "failed" || result.status === "skipped") &&
              migrateAction}
          </div>
        )}
      </details>
    </section>
  );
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
  ontologyFocus,
}: Omit<ReaderContext, "token"> & {
  document: Document;
  target: DocumentTarget;
  onPropose: () => void;
  migrationDocument?: Category["documents"][number];
  canMigrate: boolean;
  documentProject: boolean;
  frozen: boolean;
  onMigrate: (ref: string) => void;
  ontologyFocus?: string;
}) {
  const { rev } = target;
  const sourceRevision = parseRef(document.knowledge_ref ?? "")?.rev;
  const migrationReason = migrationUnavailableReason({
    documentProject,
    canMigrate,
    frozen,
    migrationDocument,
    messages: t,
  });
  const ontologyHref = ontologyFocus
    ? `/model?${new URLSearchParams({ project, focus: ontologyFocus })}`
    : "/model";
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
            href={ontologyHref}
            onClick={(event) => {
              event.preventDefault();
              navigate(ontologyHref);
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
  const contentRef = useRef<HTMLDivElement | null>(null);
  const matchedAnchors = useRef<Record<string, HTMLElement | null>>({});
  const [matches, setMatches] = useState<Record<string, boolean>>({});
  const highlightTimers = useRef<number[]>([]);
  const consumedAnchor = useRef("");
  const correctionOpen = document !== null && correctionDocument === document;
  const docRef = document?.ref ?? (target ? `document:${target.path}` : "");
  const migration = useDocumentMigrationResult({
    project: context.project,
    token,
    docRef,
    enabled: Boolean(document && target && !target.rev),
  });
  const migrationReason = migrationUnavailableReason({
    documentProject,
    canMigrate,
    frozen,
    migrationDocument,
    messages: t,
  });
  const result =
    migration.state.status === "ready" ? migration.state.result : null;

  const revealAnchor = useCallback((element: HTMLElement) => {
    element.scrollIntoView?.({ behavior: "smooth", block: "center" });
    const previous = {
      backgroundColor: element.style.backgroundColor,
      outline: element.style.outline,
      outlineOffset: element.style.outlineOffset,
    };
    element.style.backgroundColor = "#fef3c7";
    element.style.outline = "2px solid #d97706";
    element.style.outlineOffset = "2px";
    const timer = globalThis.window.setTimeout(() => {
      element.style.backgroundColor = previous.backgroundColor;
      element.style.outline = previous.outline;
      element.style.outlineOffset = previous.outlineOffset;
    }, 2400);
    highlightTimers.current.push(timer);
  }, []);

  useEffect(
    () => () => {
      for (const timer of highlightTimers.current)
        globalThis.window.clearTimeout(timer);
      highlightTimers.current = [];
    },
    [],
  );

  useEffect(() => {
    const container = contentRef.current;
    if (!document || !container || !result) {
      matchedAnchors.current = {};
      setMatches({});
      return;
    }
    const anchors: Record<string, HTMLElement | null> = {};
    const found: Record<string, boolean> = {};
    for (const row of result.obligations) {
      const statement = migration.obligations[row.key]?.statement ?? "";
      const element = statement
        ? matchStatementElement(container, statement)
        : null;
      anchors[row.key] = element;
      found[row.key] = Boolean(element);
    }
    matchedAnchors.current = anchors;
    setMatches(found);
  }, [document, migration.obligations, result]);

  useEffect(() => {
    if (!document || !target) return;
    const anchor = documentAnchorForLocation(target.path);
    if (!anchor) return;
    const key = `${target.path}|${anchor}`;
    if (consumedAnchor.current === key) return;
    const wanted = normalizeAnchorText(anchor).toLocaleLowerCase();
    const heading = headings.find(
      (row) => normalizeAnchorText(row.text).toLocaleLowerCase() === wanted,
    );
    if (!heading) return;
    const element = globalThis.document.getElementById(heading.id);
    if (!element) return;
    consumedAnchor.current = key;
    revealAnchor(element);
  }, [document, headings, revealAnchor, target]);

  const locateObligation = useCallback(
    (key: string) => {
      const element = matchedAnchors.current[key];
      if (element) revealAnchor(element);
    },
    [revealAnchor],
  );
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
            ontologyFocus={
              migration.state.status === "ready"
                ? migration.state.result.concept_refs?.[0]
                : undefined
            }
          />
          {document.content_sha256 && (
            <p className="muted">
              <code>{document.content_sha256}</code>
            </p>
          )}
          {!target.rev && (
            <StructuredResultPanel
              state={migration.state}
              obligationViews={migration.obligations}
              matches={matches}
              onLocate={locateObligation}
              migrationReason={migrationReason}
              migrationRef={migrationDocument?.ref}
              onMigrate={onMigrate}
              messages={t}
            />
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
            <div className="doc-content doc-content--reader" ref={contentRef}>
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
