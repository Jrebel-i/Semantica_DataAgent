import { useEffect, useState } from "react";
import { Alert, Button } from "antd";
import { Markdown } from "../Markdown";
import { TableScroll } from "../TableScroll";
import type { Messages } from "../i18n";
import type { Document } from "../knowledge/types";
import { parseRef, tablePartsFromRef } from "../refs";
import { ProvenanceTicks, type ProvenanceTuple } from "../theme";

type Properties = Record<string, unknown>;
type Detail = {
  attributes: Properties;
  document?: Document;
  markdown?: string;
};

function object(value: unknown): Properties | undefined {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Properties)
    : undefined;
}

function show(value: unknown) {
  if (value === undefined || value === null) return "—";
  return typeof value === "string" ? value : JSON.stringify(value);
}

async function metricOverrideId(id: string) {
  // Match override_entry_path("metrics", key) for published metric overrides.
  const payload = new TextEncoder().encode(
    `[${JSON.stringify("metrics")}, ${JSON.stringify(id)}]`,
  );
  const digest = await crypto.subtle.digest("SHA-256", payload);
  return (
    "override-" +
    Array.from(new Uint8Array(digest), (byte) =>
      byte.toString(16).padStart(2, "0"),
    ).join("")
  );
}

async function loadDetail(
  ref: string,
  from: string | undefined,
  request: (path: string, query: URLSearchParams) => Promise<unknown>,
): Promise<Detail | null> {
  const parsed = parseRef(ref);
  if (!parsed) return null;
  if (parsed.kind === "relationship") {
    // The HTTP list exposes relationships awaiting cardinality review.
    if (parsed.rev) return null;
    const table =
      from && parseRef(from)?.kind === "table" ? tablePartsFromRef(from) : null;
    if (table) {
      const query = new URLSearchParams();
      if (table.catalog !== undefined) query.set("catalog", table.catalog);
      const result = object(
        await request(
          `/api/v1/tables/${encodeURIComponent(table.database)}/${encodeURIComponent(table.name)}`,
          query,
        ),
      );
      const match = Array.isArray(result?.relationships)
        ? result.relationships.find((row) => row?.ref === ref)
        : undefined;
      if (match) return { attributes: match };
    }
    const size = 100;
    for (let offset = 0; ; offset += size) {
      const result = object(
        await request(
          "/api/v1/relationships/cardinality",
          new URLSearchParams({
            offset: String(offset),
            limit: String(size),
          }),
        ),
      );
      const rows = result?.relationships;
      if (!Array.isArray(rows)) throw new Error("Invalid relationship list");
      const match = rows.find((row) => row?.ref === ref);
      if (match) return { attributes: match };
      if (rows.length < size) return null;
    }
  }

  if (
    parsed.kind === "metric" &&
    !parsed.rev &&
    from &&
    parseRef(from)?.kind === "concept"
  ) {
    const result = object(
      await request(
        `/api/v1/concepts/${encodeURIComponent(from)}`,
        new URLSearchParams(),
      ),
    );
    const match = Array.isArray(result?.metrics)
      ? result.metrics.find((row) => row?.ref === ref)
      : undefined;
    if (match) return { attributes: match };
  }
  const id =
    parsed.kind === "metric"
      ? await metricOverrideId(decodeURIComponent(parsed.id))
      : parsed.id;
  if (!["knowledge", "override", "entry", "metric"].includes(parsed.kind))
    return null;
  const query = new URLSearchParams({ doc_id: `knowledge:${id}` });
  if (parsed.rev) query.set("rev", parsed.rev);
  const payload = await request("/api/v1/document", query);
  if (!payload) return null;
  const document = payload as Document;
  if (typeof document.content !== "string") throw new Error("Invalid document");
  const entry = document.knowledge?.find(
    (item) => item.id === decodeURIComponent(id),
  );
  let structured: Properties | undefined;
  if (
    parsed.kind === "override" ||
    parsed.kind === "metric" ||
    id.startsWith("override-")
  ) {
    structured = object(JSON.parse(document.content));
  }
  return {
    document,
    attributes: structured
      ? {
          ...object(structured.value),
          section: structured.section,
          key: structured.key,
        }
      : { id: entry?.id, rev: entry?.rev, source: entry?.source },
    markdown: structured ? undefined : document.content,
  };
}

function ModelObjectAttributes({
  token,
  project,
  modelRef,
  from,
  messages: t,
  onKnowledgeRef,
  metricApi = false,
}: {
  metricApi?: boolean;
  token: string;
  project: string;
  modelRef: string;
  from?: string;
  messages: Messages;
  onKnowledgeRef: (modelRef: string, ref: string) => void;
}) {
  const [detail, setDetail] = useState<Detail | null>();
  const [error, setError] = useState<"failed" | "forbidden">();
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setError(undefined);
    const request = async (path: string, query: URLSearchParams) => {
      query.set("project", project);
      const response = await fetch(`${path}?${query}`, {
        headers: { Authorization: `Bearer ${token}` },
        signal: controller.signal,
      });
      if (response.status === 404) return null;
      if (!response.ok) throw response.status;
      return response.json();
    };
    void (
      metricApi
        ? request(
            `/api/v1/metrics/${encodeURIComponent(modelRef)}`,
            new URLSearchParams(),
          ).then((value) =>
            value ? { attributes: value as Properties } : null,
          )
        : loadDetail(modelRef, from, request)
    )
      .then((result) => {
        if (!controller.signal.aborted) setDetail(result);
      })
      .catch((status) => {
        if (!controller.signal.aborted)
          setError(status === 403 ? "forbidden" : "failed");
      });
    return () => controller.abort();
  }, [from, modelRef, project, retry, token, metricApi]);
  const knowledgeRef = detail?.document?.knowledge_ref;
  useEffect(() => {
    if (knowledgeRef) onKnowledgeRef(modelRef, knowledgeRef);
  }, [knowledgeRef, modelRef, onKnowledgeRef]);

  if (error)
    return (
      <Alert
        type="warning"
        title={
          error === "forbidden" ? t.listNoPermission : t.listFirstPageFailed
        }
        action={
          error === "failed" && (
            <Button onClick={() => setRetry(retry + 1)}>{t.retry}</Button>
          )
        }
      />
    );
  if (detail === undefined) return <p role="status">{t.listLoading}</p>;
  if (detail === null)
    return <Alert type="info" title={t.zoneObjectUnavailable} />;
  const state = detail.document?.state ?? object(detail.attributes.state);
  const provenance = object(object(detail.attributes.provenance)?.attributes);
  return (
    <section className="zone-detail">
      <h2>{modelRef}</h2>
      <dl>
        <dt>{t.objectLifecycle}</dt>
        <dd>{show(state?.lifecycle)}</dd>
        <dt>{t.objectCredibility}</dt>
        <dd>{show(state?.credibility)}</dd>
        <dt>{t.objectReview}</dt>
        <dd>{show(object(state?.review)?.status)}</dd>
      </dl>
      <TableScroll label={t.objectAttributes}>
        <table className="zone-field-table">
          <thead>
            <tr>
              {[
                t.objectAttributes,
                t.objectValue,
                t.objectLayer,
                t.inspectorSource,
                t.objectVerified,
              ].map((heading) => (
                <th key={heading} scope="col">
                  {heading}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {Object.entries(detail.attributes)
              .filter(
                ([name, value]) =>
                  value !== undefined &&
                  !["provenance", "state"].includes(name),
              )
              .map(([name, value]) => {
                const source = object(provenance?.[name]);
                const layer = source?.layer;
                const ticks: ProvenanceTuple = [
                  layer === "L0a" || layer === "L0b",
                  layer === "L1",
                  layer === "L2",
                ];
                const verified = source?.verified;
                const verifiedLabel =
                  verified === true
                    ? t.objectConfirmed
                    : verified === false
                      ? t.objectUnconfirmed
                      : "—";
                return (
                  <tr key={name}>
                    <th scope="row">{name}</th>
                    <td>{show(value)}</td>
                    <td>{show(layer)}</td>
                    <td>
                      {source ? (
                        <ProvenanceTicks
                          ticks={ticks}
                          status={verified === true ? "verified" : "inferred"}
                          statusLabel={show(source.origin)}
                          ariaLabel={`${show(layer)} · ${show(source.origin)}`}
                          evidenceLabel={t.inspectorEvidence}
                          emptyEvidenceLabel={t.inspectorNoEvidence}
                          evidence={
                            Array.isArray(source.evidence_refs) &&
                            source.evidence_refs.length ? (
                              <ul>
                                {source.evidence_refs.map((ref) => (
                                  <li key={String(ref)}>{String(ref)}</li>
                                ))}
                              </ul>
                            ) : undefined
                          }
                        />
                      ) : (
                        "—"
                      )}
                    </td>
                    <td>{verifiedLabel}</td>
                  </tr>
                );
              })}
          </tbody>
        </table>
      </TableScroll>
      {detail.markdown && <Markdown text={detail.markdown} messages={t} />}
    </section>
  );
}

type DetailProps = {
  token: string;
  project: string;
  modelRef: string;
  from?: string;
  messages: Messages;
  onKnowledgeRef: (modelRef: string, ref: string) => void;
  metricTabs?: boolean;
};

export function ModelObjectDetail(props: DetailProps) {
  const [specTab, setSpecTab] = useState(false);
  const [spec, setSpec] = useState<Properties | null>();
  const [requested, setRequested] = useState(false);
  useEffect(() => {
    setSpecTab(false);
    setSpec(undefined);
    setRequested(false);
  }, [props.modelRef, props.project, props.token]);
  useEffect(() => {
    if (!props.metricTabs || !specTab || requested) return;
    setRequested(true);
    const query = new URLSearchParams({ project: props.project });
    void fetch(
      `/api/v1/metrics/${encodeURIComponent(props.modelRef)}?${query}`,
      { headers: { Authorization: `Bearer ${props.token}` } },
    )
      .then((response) => (response.ok ? response.json() : null))
      .then((value) => setSpec(object(value) ?? null))
      .catch(() => setSpec(null));
  }, [
    props.metricTabs,
    props.modelRef,
    props.project,
    props.token,
    specTab,
    requested,
  ]);
  if (!props.metricTabs) return <ModelObjectAttributes {...props} />;
  const t = props.messages;
  return (
    <>
      <div
        className="concept-tabs"
        role="tablist"
        aria-label={t.semanticSpecAttributes}
      >
        <button
          type="button"
          role="tab"
          aria-selected={!specTab}
          onClick={() => setSpecTab(false)}
        >
          {t.semanticSpecAttributes}
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={specTab}
          onClick={() => setSpecTab(true)}
        >
          {t.semanticTabSpec}
        </button>
      </div>
      <div hidden={specTab}>
        <ModelObjectAttributes {...props} metricApi />
      </div>
      {specTab &&
        (spec === undefined ? (
          <p role="status">{t.listLoading}</p>
        ) : spec === null ? (
          <Alert type="info" title={t.zoneObjectUnavailable} />
        ) : (
          <MetricSpecPanel detail={spec} messages={t} />
        ))}
    </>
  );
}

function MetricSpecPanel({
  detail: d,
  messages: t,
}: {
  detail: Properties;
  messages: Messages;
}) {
  const sources = Array.isArray(d.source_tables) ? d.source_tables : [];
  const filters = Array.isArray(d.filter_conditions) ? d.filter_conditions : [];
  const supported = Array.isArray(d.supported_dimensions)
    ? d.supported_dimensions
    : [];
  const unsupported = Array.isArray(d.unsupported_dimensions)
    ? d.unsupported_dimensions
    : [];
  const time = object(d.time_semantics);
  const sql = object(d.canonical_sql);
  const pitfalls = Array.isArray(d.pitfall_notes) ? d.pitfall_notes : [];
  const table = (rows: Properties[], columns: string[]) => (
    <TableScroll label={columns.join(", ")}>
      <table className="zone-field-table">
        <thead>
          <tr>
            {columns.map((c) => (
              <th scope="col" key={c}>
                {c}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, i) => (
            <tr
              key={i}
              className={
                row.is_mandatory === true ? "metric-mandatory" : undefined
              }
            >
              {columns.map((c) => (
                <td key={c}>
                  {show(c === "value" ? (row.value ?? row.values) : row[c])}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </TableScroll>
  );
  return (
    <section className="metric-spec">
      {d.generation_status === "fallback" && (
        <div className="metric-warning" role="alert">
          {t.semanticFallbackWarning} {show(d.generation_note)}
        </div>
      )}
      {!d.aggregation && !d.expression ? (
        <p>{t.semanticNotConfigured}</p>
      ) : (
        <section>
          <h3>{t.semanticSpecCalculation}</h3>
          {d.aggregation != null && (
            <span className="metric-badge">{show(d.aggregation)}</span>
          )}
          {d.expression != null && (
            <pre>
              <code>{show(d.expression)}</code>
            </pre>
          )}
          {d.result_alias != null && (
            <p>
              {show(d.result_alias)} — {t.semanticSpecAlias}
            </p>
          )}
        </section>
      )}
      {sources.length > 0 && (
        <section>
          <h3>{t.semanticSpecSources}</h3>
          {table(sources, [
            "table_ref",
            "engine",
            "key_field",
            "qualifier",
            "note",
          ])}
        </section>
      )}
      <section>
        <h3>{t.semanticSpecDimensions}</h3>
        {supported.length + unsupported.length === 0 ? (
          <p>{t.semanticSpecDimensionsEmpty}</p>
        ) : (
          <div>
            {supported.map((v: string) => (
              <span className="metric-dimension-supported" key={v}>
                {v}
              </span>
            ))}
            {unsupported.map((v: Properties, i: number) => (
              <span
                className="metric-dimension-unsupported"
                title={show(v.reason)}
                key={i}
              >
                {show(v.dimension_field)}
              </span>
            ))}
          </div>
        )}
      </section>
      {filters.length > 0 && (
        <section>
          <h3>{t.semanticSpecFilters}</h3>
          {table(filters, [
            "field",
            "operator",
            "value",
            "is_mandatory",
            "value_stability",
          ])}
        </section>
      )}
      {time && (
        <section>
          <h3>{t.semanticSpecTime}</h3>
          <dl>
            {["default_time_column", "time_predicate_style", "snapshot_rule"]
              .filter((k) => time[k] != null)
              .map((k) => (
                <div key={k}>
                  <dt>{k}</dt>
                  <dd>{show(time[k])}</dd>
                </div>
              ))}
          </dl>
          {time.cross_snapshot_prohibited === true && (
            <p className="metric-warning">{t.semanticSpecSnapshotWarning}</p>
          )}
        </section>
      )}
      {sql && (
        <section>
          <h3>{t.semanticSpecSql}</h3>
          {sql.expression != null && (
            <pre>
              <code>{show(sql.expression)}</code>
            </pre>
          )}
          {Array.isArray(sql.equivalent_forms) &&
            sql.equivalent_forms.length > 0 && (
              <details>
                <summary>{t.semanticSpecEquivalent}</summary>
                <ul>
                  {sql.equivalent_forms.map((v: string, i: number) => (
                    <li key={i}>{v}</li>
                  ))}
                </ul>
              </details>
            )}
        </section>
      )}
      {pitfalls.length > 0 && (
        <section>
          <h3>{t.semanticSpecPitfalls}</h3>
          {pitfalls.map((v: string, i: number) => (
            <p className="metric-warning" key={i}>
              🚫 {v}
            </p>
          ))}
        </section>
      )}
    </section>
  );
}
