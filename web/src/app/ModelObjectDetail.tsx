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

export function ModelObjectDetail({
  token,
  project,
  modelRef,
  from,
  messages: t,
  onKnowledgeRef,
}: {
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
    void loadDetail(modelRef, from, async (path, query) => {
      query.set("project", project);
      const response = await fetch(`${path}?${query}`, {
        headers: { Authorization: `Bearer ${token}` },
        signal: controller.signal,
      });
      if (response.status === 404) return null;
      if (!response.ok) throw response.status;
      return response.json();
    })
      .then((result) => {
        if (!controller.signal.aborted) setDetail(result);
      })
      .catch((status) => {
        if (!controller.signal.aborted)
          setError(status === 403 ? "forbidden" : "failed");
      });
    return () => controller.abort();
  }, [from, modelRef, project, retry, token]);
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
