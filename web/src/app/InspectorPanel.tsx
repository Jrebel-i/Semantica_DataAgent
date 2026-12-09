import { KnowledgeCitations } from "./KnowledgeCitations";
import { useEffect, useState } from "react";
import { Button } from "antd";
import { copyText } from "../chat/sse";
import type { Messages } from "../i18n";
import { datasourceHrefFor, hrefFor, parseRef, zoneOf } from "../refs";
import {
  ProvenanceTicks,
  Stamp,
  type ProvenanceStatus,
  type ProvenanceTuple,
} from "../theme";

export interface InspectorSelection {
  ref: string;
  knowledgeRef?: string;
  contextRef?: string;
  label: string;
  kind?: string;
  rev?: string;
  generation?: string;
  sourceCommit?: string | null;
  status?: ProvenanceStatus;
  provenance?: ProvenanceTuple;
}

function defaultProvenance(kind: string): ProvenanceTuple {
  if (kind === "table" || kind === "field" || kind === "dataset")
    return [true, false, false];
  if (kind === "document") return [true, false, false];
  return [true, true, false];
}

export function InspectorPanel({
  messages,
  selection,
  token,
  project,
  onNavigate,
}: {
  messages: Messages;
  selection: InspectorSelection | null;
  token?: string;
  project: string;
  onNavigate: (path: string) => void;
}) {
  const [copied, setCopied] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const ref = selection?.ref;
  useEffect(() => setCollapsed(false), [ref]);
  useEffect(() => {
    function onEscape(event: KeyboardEvent) {
      if (event.key === "Escape" && !event.defaultPrevented) {
        setCollapsed(true);
      }
    }
    window.addEventListener("keydown", onEscape);
    return () => window.removeEventListener("keydown", onEscape);
  }, []);
  const parsed = selection ? parseRef(selection.ref) : null;
  const entry = parseRef(selection?.knowledgeRef ?? selection?.ref ?? "");
  const kind = selection?.kind ?? parsed?.kind.toLowerCase() ?? "";
  const zone = kind ? zoneOf(kind) : null;
  const href = selection
    ? hrefFor(selection.ref, {
        project,
        rev: selection.rev,
        from: selection.contextRef,
      })
    : null;
  const datasourceHref = selection
    ? datasourceHrefFor(selection.ref, {
        project,
        rev: selection.rev,
        from: selection.contextRef,
      })
    : null;
  const copyHref =
    zone === "datasource" && datasourceHref ? datasourceHref : href;
  const effectiveHref = selection
    ? `/effective?${new URLSearchParams({
        ref: selection.ref,
        project,
        ...(selection.rev ? { rev: selection.rev } : {}),
      })}`
    : null;
  const status = selection?.status;
  const statusLabels = {
    verified: messages.inspectorStatusVerified,
    inferred: messages.inspectorStatusInferred,
    stale: messages.inspectorStatusStale,
    conflicted: messages.inspectorStatusConflicted,
  };
  const statusLabel = status ? statusLabels[status] : "—";
  const provenance = selection?.provenance ?? defaultProvenance(kind);

  const open = (target: string | null) => {
    if (!target) return;
    onNavigate(target);
  };

  return (
    <aside className="zone-inspector" aria-label={messages.inspector}>
      <div className="zone-inspector-head">
        <h2>{messages.inspector}</h2>
        {status && (
          <Stamp
            status={status}
            ariaLabel={`${messages.inspectorStatus} · ${statusLabel}`}
          >
            {statusLabel}
          </Stamp>
        )}
        {selection && (
          <Button
            type="text"
            size="small"
            aria-expanded={!collapsed}
            onClick={() => setCollapsed(!collapsed)}
          >
            {collapsed ? messages.expandMessage : messages.close}
          </Button>
        )}
      </div>
      {!selection ? (
        <p className="muted">{messages.inspectorNoSelection}</p>
      ) : (
        !collapsed && (
          <>
            <div className="zone-inspector-title">
              <strong>{selection.label}</strong>
              <code>{selection.ref}</code>
            </div>
            <dl className="zone-inspector-meta">
              <dt>{messages.inspectorSource}</dt>
              <dd>
                <ProvenanceTicks
                  ticks={provenance}
                  status={status ?? "inferred"}
                  statusLabel={statusLabel}
                  ariaLabel={`${messages.inspectorSource} · ${["L0a", "L1", "L2"].filter((_, index) => provenance[index]).join(", ")}`}
                  evidenceLabel={messages.inspectorEvidence}
                  emptyEvidenceLabel={messages.inspectorNoEvidence}
                />
              </dd>
              <dt>{messages.inspectorVersion}</dt>
              <dd>
                <code>{selection.rev ?? parsed?.rev ?? entry?.rev ?? "—"}</code>
              </dd>
              <dt>{messages.inspectorGeneration}</dt>
              <dd>
                <code>{selection.generation ?? "—"}</code>
              </dd>
              <dt>{messages.inspectorStatus}</dt>
              <dd>{statusLabel}</dd>
            </dl>
            {selection.sourceCommit && (
              <p className="zone-inspector-source-commit">
                <code>{selection.sourceCommit}</code>
              </p>
            )}
            <section
              className="zone-inspector-local"
              aria-label={messages.inspectorReverseRefs}
            >
              <h3>{messages.inspectorReverseRefs}</h3>
              {token && entry?.kind === "knowledge" ? (
                <KnowledgeCitations
                  key={JSON.stringify([
                    token,
                    project,
                    entry.id,
                    entry.rev ?? selection.rev,
                    selection.generation,
                  ])}
                  token={token}
                  project={project}
                  entry={decodeURIComponent(entry.id)}
                  generation={selection.generation}
                  rev={entry.rev ?? selection.rev}
                  messages={messages}
                />
              ) : (
                <p className="muted">{messages.citationsNoEntry}</p>
              )}
            </section>
            <section
              className="zone-inspector-local"
              aria-label={messages.inspectorImpact}
            >
              <h3>{messages.inspectorImpact}</h3>
              <span className="zone-unwired">{messages.inspectorUnwired}</span>
              <p className="muted">{messages.inspectorUnwiredReason}</p>
            </section>
            <div className="zone-inspector-actions">
              {effectiveHref && (
                <Button size="small" onClick={() => open(effectiveHref)}>
                  {messages.inspectorOpenEffective}
                </Button>
              )}
              {zone === "model" && href && (
                <Button size="small" onClick={() => open(href)}>
                  {messages.inspectorOpenModel}
                </Button>
              )}
              {zone === "documents" && href && (
                <Button size="small" onClick={() => open(href)}>
                  {messages.zoneDocuments}
                </Button>
              )}
              {zone === "datasource" && datasourceHref && (
                <Button size="small" onClick={() => open(datasourceHref)}>
                  {messages.inspectorOpenDatasource}
                </Button>
              )}
              <Button
                size="small"
                onClick={() => {
                  const target = copyHref ?? effectiveHref;
                  if (!target) return;
                  void copyText(target)
                    .then(() => {
                      setCopied(true);
                      window.setTimeout(() => setCopied(false), 1200);
                    })
                    .catch(() => setCopied(false));
                }}
              >
                {copied
                  ? messages.inspectorLinkCopied
                  : messages.inspectorCopyLink}
              </Button>
            </div>
          </>
        )
      )}
    </aside>
  );
}
