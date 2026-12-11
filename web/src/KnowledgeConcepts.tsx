import { useCallback, useEffect, useRef, useState } from "react";
import { Button, Tag } from "antd";
import { copyText } from "./chat/sse";
import type { components } from "./api";
import type { Messages } from "./i18n";
import type { TableSummary } from "./tableDetail";
import { hrefFor, parseRef } from "./refs";

type ConceptList = components["schemas"]["ConceptList"];
type ConceptDetail = components["schemas"]["ConceptDetail"];
type ConceptEvidence = NonNullable<ConceptDetail["evidence"]>[number];

const NO_EVIDENCE: ConceptEvidence[] = [];

function evidenceKey(row: ConceptEvidence) {
  return [
    row.doc_ref,
    row.section_ref ?? "",
    row.line_start ?? "",
    row.line_end ?? "",
  ].join("|");
}

function evidenceAnchor(row: ConceptEvidence) {
  return row.section_path?.length
    ? row.section_path[row.section_path.length - 1]
    : undefined;
}

function evidenceDocumentLabel(
  row: ConceptEvidence,
  names: Map<string, string>,
) {
  const named = names.get(row.doc_ref);
  if (named) return named;
  const parsed = parseRef(row.doc_ref);
  return parsed?.id ?? row.doc_ref;
}

function useEvidenceExcerpts(
  evidence: ConceptEvidence[],
  token: string,
  project: string,
) {
  const [excerpts, setExcerpts] = useState<Record<string, string>>({});
  useEffect(() => {
    const controller = new AbortController();
    const rows = new Map<string, ConceptEvidence>();
    for (const row of evidence) {
      if (!row.section_ref && (!row.line_start || !row.line_end)) continue;
      const key = evidenceKey(row);
      if (!rows.has(key)) rows.set(key, row);
    }
    if (rows.size === 0) {
      setExcerpts({});
      return () => controller.abort();
    }
    let active = true;
    void Promise.all(
      [...rows.entries()].map(async ([key, row]) => {
        try {
          const params = new URLSearchParams({
            doc_id: row.doc_ref,
            project,
          });
          if (row.section_ref) params.set("section_ref", row.section_ref);
          const headers: Record<string, string> = {
            Authorization: `Bearer ${token}`,
          };
          if (row.evidence_token)
            headers["X-Dataagent-Evidence"] = row.evidence_token;
          const response = await fetch(`/api/v1/document?${params}`, {
            headers,
            signal: controller.signal,
          });
          if (!response.ok) return [key, ""] as const;
          const document = (await response.json()) as {
            content?: string;
            start_line?: number;
          };
          let text = document.content ?? "";
          if (!row.section_ref && row.line_start && row.line_end) {
            const lines = text.split("\n");
            const offset = (document.start_line ?? 1) - 1;
            const start = Math.max(0, row.line_start - offset - 1);
            const end = Math.max(start + 1, row.line_end - offset);
            text = lines.slice(start, end).join("\n");
          }
          return [key, text.replace(/\s+/g, " ").trim().slice(0, 240)] as const;
        } catch {
          return [key, ""] as const;
        }
      }),
    ).then((pairs) => {
      if (active && !controller.signal.aborted)
        setExcerpts(Object.fromEntries(pairs));
    });
    return () => {
      active = false;
      controller.abort();
    };
  }, [evidence, project, token]);
  return excerpts;
}

function grainText(
  grain: NonNullable<components["schemas"]["ConceptMetric"]["grain"]>,
  t: Messages,
) {
  if (typeof grain === "string") return grain;
  if (
    grain.legacy_unstructured === true &&
    typeof grain.description === "string"
  )
    return grain.description;

  const keys = Array.isArray(grain.entity_keys)
    ? grain.entity_keys.filter((key): key is string => typeof key === "string")
    : [];
  const time = grain.time;
  const dimensions = [...keys];
  if (
    time &&
    typeof time === "object" &&
    "unit" in time &&
    "timezone" in time &&
    typeof time.unit === "string" &&
    typeof time.timezone === "string"
  )
    dimensions.push(`${time.unit} (${time.timezone})`);
  if (dimensions.length) return dimensions.join(" · ");
  if (
    Array.isArray(grain.entity_keys) &&
    !grain.entity_keys.length &&
    time === null
  )
    return t.conceptGrainScalar;
  return t.conceptGrainUnknown;
}

const CONCEPT_PAGE_SIZE = 200;
const SHOWN_SYNONYMS = 3;

class ConceptPermissionError extends Error {}

async function fetchConcepts<T>(
  path: string,
  params: URLSearchParams,
  token: string,
  signal: AbortSignal,
): Promise<T> {
  const response = await fetch(`/api/v1/concepts${path}?${params}`, {
    headers: { Authorization: `Bearer ${token}` },
    signal,
  });
  if (response.status === 403) throw new ConceptPermissionError();
  if (!response.ok) throw new Error(`concept request: ${response.status}`);
  return response.json() as Promise<T>;
}

export function useKnowledgeConcepts(
  token: string,
  project: string,
  needle: string,
  enabled: boolean,
) {
  const request = useRef<AbortController | null>(null);
  const [listing, setListing] = useState<
    (ConceptList & { project: string; needle: string; page: number }) | null
  >(null);
  const [loading, setLoading] = useState(false);
  const [forbidden, setForbidden] = useState(false);
  const [failedPage, setFailedPage] = useState<number | null>(null);
  const current =
    enabled && listing?.project === project && listing.needle === needle
      ? listing
      : null;

  const loadPage = useCallback(
    async (page: number, signal: AbortSignal) => {
      const params = new URLSearchParams({
        project,
        page: String(page),
        page_size: String(CONCEPT_PAGE_SIZE),
      });
      if (needle) params.set("name", needle);
      setLoading(true);
      setFailedPage(null);
      setForbidden(false);
      try {
        const result = await fetchConcepts<ConceptList>(
          "",
          params,
          token,
          signal,
        );
        if (signal.aborted) return;
        setListing((previous) => ({
          project,
          needle,
          page,
          total: result.total,
          items:
            page === 1 ||
            previous?.project !== project ||
            previous.needle !== needle
              ? result.items
              : [
                  ...new Map(
                    [...previous.items, ...result.items].map((item) => [
                      item.ref,
                      item,
                    ]),
                  ).values(),
                ],
        }));
      } catch (error) {
        if (signal.aborted) return;
        if (error instanceof ConceptPermissionError) {
          setForbidden(true);
        } else {
          setFailedPage(page);
        }
      } finally {
        if (!signal.aborted) setLoading(false);
      }
    },
    [needle, project, token],
  );

  useEffect(() => {
    setListing(null);
    setForbidden(false);
    setFailedPage(null);
    setLoading(false);
    if (!enabled) return;
    const controller = new AbortController();
    request.current = controller;
    void loadPage(1, controller.signal);
    return () => {
      controller.abort();
      request.current = null;
    };
  }, [enabled, loadPage]);

  const page = current?.page;
  const retryFirstPage = useCallback(() => {
    if (failedPage === 1 && request.current && !loading)
      void loadPage(1, request.current.signal);
  }, [failedPage, loadPage, loading]);
  const showMore = useCallback(() => {
    if (page && request.current && !loading)
      void loadPage(page + 1, request.current.signal);
  }, [loadPage, loading, page]);

  return {
    items: current?.items,
    total: current?.total ?? 0,
    remaining: current
      ? Math.max(0, current.total - current.page * CONCEPT_PAGE_SIZE)
      : 0,
    loading,
    forbidden,
    firstPageFailed: failedPage === 1,
    moreFailed: failedPage !== null && failedPage > 1,
    retryFirstPage,
    showMore,
  };
}

export function conceptSourceText(
  source: ConceptDetail["source"],
  t: Messages,
) {
  if (source === "overrides") return t.conceptSourceManual;
  if (source === "ossie") return t.conceptSourceOssie;
  return t.conceptSourceOther;
}

export function conceptOriginText(
  origin: ConceptDetail["origin"],
  t: Messages,
) {
  switch (origin) {
    case "dtb":
      return t.conceptOriginValueDtb;
    case "md":
      return t.conceptOriginValueMd;
    case "human":
      return t.conceptOriginValueHuman;
    case "llm":
      return t.conceptOriginValueLlm;
    default:
      return t.conceptOriginUnknown;
  }
}

function conceptMappingStateText(
  state: ConceptDetail["mapping_state"],
  t: Messages,
) {
  if (state === "mapped") return t.modelMapped;
  if (state === "unmapped") return t.modelUnmapped;
  if (state === "dangling") return t.modelDangling;
  return t.conceptFieldNotConfigured;
}

function mappingStateColor(state: ConceptDetail["mapping_state"]) {
  if (state === "mapped") return "green";
  if (state === "dangling") return "red";
  return "default";
}

function mappingTarget(ref: string, tables: TableSummary[]) {
  if (ref.startsWith("table:")) {
    const table = tables.find((row) => row.ref === ref);
    return table ? { table, field: undefined } : null;
  }
  if (!ref.startsWith("field:") || ref.includes("#")) return null;

  // The backend escapes dots inside ref segments, so only the last dot
  // separates the encoded field name from the exact parent table key.
  const separator = ref.lastIndexOf(".");
  if (separator < 0) return null;
  const tableRef = `table:${ref.slice("field:".length, separator)}`;
  const table = tables.find((row) => row.ref === tableRef);
  if (!table) return null;
  try {
    const field = decodeURIComponent(ref.slice(separator + 1));
    return field ? { table, field } : null;
  } catch {
    return null;
  }
}

function ConceptExpression({
  expression,
  messages: t,
}: {
  expression: string;
  messages: Messages;
}) {
  const [notice, setNotice] = useState("");

  async function copy() {
    setNotice("");
    try {
      const { verified } = await copyText(expression);
      setNotice(verified ? t.conceptExpressionCopied : t.copyUnverified);
    } catch {
      setNotice(t.copyError);
    }
  }

  return (
    <>
      <div className="concept-expression-actions">
        <Button size="small" onClick={() => void copy()}>
          {t.conceptCopyExpression}
        </Button>
        <span className="muted" role="status">
          {notice}
        </span>
      </div>
      <pre className="concept-expression">
        <code>{expression}</code>
      </pre>
    </>
  );
}

export function KnowledgeConceptDetail({
  conceptRef,
  token,
  project,
  tables,
  onSelectTable,
  onOpenDocument,
  onOpenMetric,
  onProposeCorrection,
  messages: t,
  readOnly = false,
  showSpecTabs = false,
}: {
  conceptRef: string;
  token: string;
  project: string;
  tables: TableSummary[];
  onSelectTable: (table: TableSummary, field?: string) => void;
  onOpenDocument: (ref: string, anchor?: string) => void;
  onOpenMetric?: (ref: string) => void;
  onProposeCorrection: (ref: string, name: string) => void;
  messages: Messages;
  readOnly?: boolean;
  showSpecTabs?: boolean;
}) {
  const [detail, setDetail] = useState<ConceptDetail | null | undefined>();
  const [allSynonyms, setAllSynonyms] = useState(false);
  const [specTab, setSpecTab] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    void fetchConcepts<ConceptDetail>(
      `/${encodeURIComponent(conceptRef)}`,
      new URLSearchParams({ project }),
      token,
      controller.signal,
    )
      .then((result) => {
        if (!controller.signal.aborted) setDetail(result);
      })
      .catch(() => {
        if (!controller.signal.aborted) setDetail(null);
      });
    return () => controller.abort();
  }, [conceptRef, project, token]);

  const evidence = detail?.evidence ?? NO_EVIDENCE;
  const excerpts = useEvidenceExcerpts(evidence, token, project);

  if (detail === undefined)
    return (
      <div className="empty-state" role="status">
        {t.loadingConcept}
      </div>
    );
  if (detail === null)
    return <div className="empty-state">{t.conceptDetailUnavailable}</div>;

  const synonyms = detail.synonyms ?? [];
  const documents = detail.documents ?? [];
  const danglingTargets = detail.dangling_targets ?? [];
  const documentNames = new Map(
    documents.map((document) => [document.ref, document.name]),
  );

  const tabs = showSpecTabs && (
    <div
      className="concept-tabs"
      role="tablist"
      aria-label={t.conceptDetailTab}
    >
      <button
        type="button"
        role="tab"
        aria-selected={!specTab}
        onClick={() => setSpecTab(false)}
      >
        {t.conceptDetailTab}
      </button>
      <button
        type="button"
        role="tab"
        aria-selected={specTab}
        onClick={() => setSpecTab(true)}
      >
        {t.conceptSpecTab}
      </button>
    </div>
  );
  if (showSpecTabs && specTab)
    return (
      <>
        {tabs}
        <ConceptSpecPanel
          detail={detail}
          project={project}
          onOpenDocument={onOpenDocument}
          messages={t}
        />
      </>
    );

  return (
    <>
      {tabs}
      <article className="knowledge-concept">
        <header className="detail-header">
          <div>
            <h1 className="detail-title">{detail.name}</h1>
            {detail.description && (
              <p className="detail-subtitle">{detail.description}</p>
            )}
          </div>
          <div>
            <Tag>{conceptSourceText(detail.source, t)}</Tag>
            {!readOnly && (
              <Button
                onClick={() => onProposeCorrection(detail.ref, detail.name)}
              >
                {t.proposeCorrection}
              </Button>
            )}
          </div>
        </header>
        <section className="detail-section">
          <h2 className="detail-section-title">{t.conceptMappingState}</h2>
          <p>
            <Tag color={mappingStateColor(detail.mapping_state)}>
              {conceptMappingStateText(detail.mapping_state, t)}
            </Tag>
          </p>
          <h3>{t.conceptDanglingTargets}</h3>
          {danglingTargets.length === 0 ? (
            <p className="muted">{t.conceptDanglingNone}</p>
          ) : (
            <ul className="concept-items">
              {danglingTargets.map((target) => (
                <li key={target}>
                  <code>{target}</code>
                </li>
              ))}
            </ul>
          )}
          <p>
            <strong>{t.conceptVerifiedByHuman}: </strong>
            {detail.verified_by_human == null ? (
              t.conceptFieldNotConfigured
            ) : (
              <Tag color={detail.verified_by_human ? "green" : "default"}>
                {detail.verified_by_human
                  ? t.conceptVerifiedYes
                  : t.conceptVerifiedNo}
              </Tag>
            )}
          </p>
          <p>
            <strong>{t.conceptOrigin}: </strong>
            <Tag>{conceptOriginText(detail.origin, t)}</Tag>
          </p>
        </section>
        {synonyms.length > 0 && (
          <section className="detail-section">
            <h2 className="detail-section-title">{t.conceptSynonyms}</h2>
            <ul className="concept-synonyms">
              {(allSynonyms ? synonyms : synonyms.slice(0, SHOWN_SYNONYMS)).map(
                (synonym, index) => (
                  <li key={index}>{synonym}</li>
                ),
              )}
            </ul>
            {synonyms.length > SHOWN_SYNONYMS && (
              <button
                className="tree-doc-link concept-synonym-toggle"
                type="button"
                aria-expanded={allSynonyms}
                onClick={() => setAllSynonyms(!allSynonyms)}
              >
                {allSynonyms ? t.collapseMessage : t.expandMessage}
              </button>
            )}
          </section>
        )}
        <section className="detail-section">
          <h2 className="detail-section-title">{t.conceptMappedFields}</h2>
          {detail.maps_to.length === 0 ? (
            <p className="muted">{t.conceptNoMappings}</p>
          ) : (
            <ul className="concept-items">
              {detail.maps_to.map((mapping) => {
                const target = mappingTarget(mapping.ref, tables);
                return (
                  <li key={mapping.ref}>
                    <div className="concept-item-heading">
                      {target ? (
                        <button
                          className="concept-mapping-link"
                          type="button"
                          onClick={() =>
                            onSelectTable(target.table, target.field)
                          }
                        >
                          {mapping.name}
                        </button>
                      ) : (
                        <strong>{mapping.name}</strong>
                      )}
                      {mapping.is_primary && (
                        <Tag>{t.conceptPreferredField}</Tag>
                      )}
                    </div>
                    {mapping.description && (
                      <div>
                        <span className="muted">{t.conceptMappingNote}</span>{" "}
                        {mapping.description}
                      </div>
                    )}
                    {mapping.condition && (
                      <div>
                        <span className="muted">{t.conceptCondition}</span>{" "}
                        <code>{mapping.condition}</code>
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </section>
        <section className="detail-section">
          <h2 className="detail-section-title">{t.conceptMetrics}</h2>
          {detail.metrics.length === 0 ? (
            <p className="muted">{t.conceptNoMetrics}</p>
          ) : (
            <ul className="concept-items">
              {detail.metrics.map((metric) => (
                <li key={metric.ref}>
                  {onOpenMetric ? (
                    <button
                      className="concept-mapping-link"
                      type="button"
                      onClick={() => onOpenMetric(metric.ref)}
                    >
                      {metric.name}
                    </button>
                  ) : (
                    <strong>{metric.name}</strong>
                  )}
                  <dl className="concept-metric-details">
                    <dt>{t.conceptExpression}</dt>
                    <dd>
                      <ConceptExpression
                        expression={metric.expression}
                        messages={t}
                      />
                    </dd>
                    <dt>{t.conceptDialect}</dt>
                    <dd>{metric.dialect}</dd>
                    {metric.grain && (
                      <>
                        <dt>{t.conceptGrain}</dt>
                        <dd>{grainText(metric.grain, t)}</dd>
                      </>
                    )}
                  </dl>
                </li>
              ))}
            </ul>
          )}
        </section>
        {evidence.length > 0 ? (
          <section className="detail-section">
            <h2 className="detail-section-title">{t.conceptEvidence}</h2>
            <ul className="concept-items">
              {evidence.map((row) => {
                const key = evidenceKey(row);
                const anchor = evidenceAnchor(row);
                const missing = row.status === "missing";
                const excerpt = excerpts[key];
                return (
                  <li key={key}>
                    <button
                      className="concept-mapping-link"
                      type="button"
                      title={row.doc_ref}
                      disabled={missing}
                      onClick={() => onOpenDocument(row.doc_ref, anchor)}
                    >
                      {evidenceDocumentLabel(row, documentNames)}
                    </button>
                    <div className="muted">
                      {row.section_path?.length && (
                        <span>{row.section_path.join(" / ")} </span>
                      )}
                      {row.line_start && row.line_end && (
                        <span>
                          {t.conceptEvidenceLines
                            .replace("{start}", String(row.line_start))
                            .replace("{end}", String(row.line_end))}{" "}
                        </span>
                      )}
                      <Tag
                        color={
                          row.status === "fresh"
                            ? "green"
                            : row.status === "drifted"
                              ? "gold"
                              : "red"
                        }
                      >
                        {row.status === "fresh"
                          ? t.conceptEvidenceFresh
                          : row.status === "drifted"
                            ? t.conceptEvidenceDrifted
                            : t.conceptEvidenceMissing}
                      </Tag>
                    </div>
                    {excerpt ? (
                      <blockquote className="markdown-quote">
                        {excerpt}
                      </blockquote>
                    ) : (
                      !missing && (
                        <p className="muted">
                          {t.conceptEvidenceExcerptUnavailable}
                        </p>
                      )
                    )}
                  </li>
                );
              })}
            </ul>
          </section>
        ) : (
          documents.length > 0 && (
            <section className="detail-section">
              <h2 className="detail-section-title">
                {t.conceptRelatedDocuments}
              </h2>
              <ul className="concept-items">
                {documents.map((document) => (
                  <li key={document.ref}>
                    <button
                      className="concept-mapping-link"
                      type="button"
                      title={document.ref}
                      onClick={() => onOpenDocument(document.ref)}
                    >
                      {document.name}
                    </button>
                  </li>
                ))}
              </ul>
            </section>
          )
        )}
      </article>
    </>
  );
}

function ConceptSpecPanel({
  detail,
  project,
  onOpenDocument,
  messages: t,
}: {
  detail: ConceptDetail;
  project: string;
  onOpenDocument: (ref: string) => void;
  messages: Messages;
}) {
  const synonyms = detail.synonyms ?? [];
  const evidence = detail.evidence ?? [];
  return (
    <article className="knowledge-concept concept-spec">
      <section className="detail-section">
        <h2 className="detail-section-title">{t.conceptIdentity}</h2>
        <p>
          <strong>{t.conceptName}: </strong>
          {detail.name || t.conceptFieldNotConfigured}
        </p>
        <p>
          <strong>{t.conceptSynonyms}: </strong>
          {synonyms.length
            ? synonyms.map((item, i) => <Tag key={i}>{item}</Tag>)
            : t.conceptFieldNotConfigured}
        </p>
        <p>
          <strong>{t.conceptOrigin}: </strong>
          {detail.origin ? (
            <Tag>{conceptOriginText(detail.origin, t)}</Tag>
          ) : (
            t.conceptFieldNotConfigured
          )}
        </p>
        <p>
          <strong>{t.conceptVerifiedByHuman}: </strong>
          {detail.verified_by_human == null ? (
            t.conceptFieldNotConfigured
          ) : (
            <Tag color={detail.verified_by_human ? "green" : "default"}>
              {detail.verified_by_human
                ? t.conceptVerifiedYes
                : t.conceptVerifiedNo}
            </Tag>
          )}
        </p>
      </section>
      <section className="detail-section">
        <h2 className="detail-section-title">{t.conceptEvidence}</h2>
        {evidence.length === 0 ? (
          <p className="muted">{t.conceptFieldNotConfigured}</p>
        ) : (
          <ul className="concept-items">
            {evidence.map((row, i) => {
              const href = hrefFor(row.doc_ref, { project });
              return (
                <li key={i}>
                  {href ? (
                    <a
                      href={href}
                      onClick={(event) => {
                        if (
                          !event.ctrlKey &&
                          !event.metaKey &&
                          !event.shiftKey &&
                          !event.altKey
                        ) {
                          event.preventDefault();
                          onOpenDocument(row.doc_ref);
                        }
                      }}
                    >
                      {row.doc_ref}
                    </a>
                  ) : (
                    row.doc_ref
                  )}{" "}
                  {row.status && (
                    <Tag
                      color={
                        row.status === "fresh"
                          ? "green"
                          : row.status === "drifted"
                            ? "gold"
                            : "red"
                      }
                    >
                      {row.status === "fresh"
                        ? t.conceptEvidenceFresh
                        : row.status === "drifted"
                          ? t.conceptEvidenceDrifted
                          : t.conceptEvidenceMissing}
                    </Tag>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </section>
    </article>
  );
}
