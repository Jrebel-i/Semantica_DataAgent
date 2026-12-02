import { useState } from "react";
import type { Messages } from "../i18n";
import { mergeCitations } from "./citations";
import type { Citation, CitationLabel } from "./types";

export function CitationList({
  citations,
  messages,
  onOpen,
}: {
  citations: Citation[];
  messages: Messages;
  onOpen: (ref: string) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const groups = mergeCitations(citations);
  if (groups.length === 0) return null;
  const visible = expanded ? groups : groups.slice(0, 6);
  const kindLabels: Record<CitationLabel["kind"], string> = {
    table: messages.dataTables,
    document: messages.knowledgeDocuments,
    lineage: messages.contextLineage,
    concept: messages.knowledgeBusinessTerms,
    other: messages.citations,
  };
  return (
    <section aria-label={messages.citations}>
      <div className="citation-list">
        {visible.map((citation) => (
          <button
            type="button"
            className={`citation-chip ${citation.label.kind}`}
            key={citation.key}
            aria-label={citation.openRef}
            title={citation.label.title}
            onClick={() => onOpen(citation.openRef)}
          >
            <span className="citation-kind">
              {kindLabels[citation.label.kind]}
            </span>
            {citation.label.category && (
              <span className="citation-category">
                {citation.label.category}
              </span>
            )}
            <span className="citation-label">{citation.label.label}</span>
          </button>
        ))}
        {groups.length > 6 && (
          <button
            type="button"
            className="citation-chip citation-more"
            onClick={() => setExpanded((value) => !value)}
          >
            {expanded
              ? messages.close
              : `${messages.showMore} ${groups.length - 6} ${messages.moreCount}`}
          </button>
        )}
      </div>
    </section>
  );
}
