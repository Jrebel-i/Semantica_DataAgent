import { Alert, Button } from "antd";
import { CloseOutlined } from "@ant-design/icons";
import { ColumnLineage } from "../ColumnLineage";
import type { Messages } from "../i18n";
import { Markdown } from "../Markdown";
import { safeDecodePath } from "../paths";
import { TaskLineage } from "../TaskLineage";
import {
  tablePartsFromRef,
  type TableDetail,
  type TableCandidate,
} from "../tableDetail";
import type { CitationDetail, CitationLabel } from "./types";

export function ContextDrawer({
  messages,
  citationRef,
  citationHeading,
  citationDetail,
  selectedTable,
  citationLoading,
  citationError,
  citationCandidates,
  onChooseCandidate,
  token,
  project,
  onOpenKnowledge,
  onClose,
}: {
  messages: Messages;
  citationRef: string;
  citationHeading: CitationLabel | null;
  citationDetail: CitationDetail | null;
  selectedTable: TableDetail | null;
  citationLoading: boolean;
  citationError: string;
  citationCandidates: TableCandidate[];
  onChooseCandidate: (candidate: TableCandidate) => void;
  token: string;
  project?: string;
  onOpenKnowledge?: () => void;
  onClose: () => void;
}) {
  const t = messages;
  const conceptLinkOnly = onOpenKnowledge && citationRef.startsWith("concept:");
  return (
    <aside className="chat-context">
      <div className="context-header">
        <div className="context-heading">
          <strong title={citationHeading?.title}>
            {citationHeading?.label ?? t.citations}
          </strong>
          {citationDetail?.kind === "document" && (
            <div className="context-ref">
              {safeDecodePath(citationDetail.document.path)}
            </div>
          )}
        </div>
        <Button type="text" aria-label={t.close} onClick={onClose}>
          <CloseOutlined />
        </Button>
      </div>
      <div className="context-body">
        {onOpenKnowledge && (
          <Button onClick={onOpenKnowledge}>{t.openKnowledgeDetail}</Button>
        )}
        {citationLoading && <p>{t.loadingCitation}</p>}
        {citationError && <Alert type="error" title={citationError} />}
        {citationCandidates.length > 0 && (
          <div role="alert">
            <p>{t.selectCatalog}</p>
            {citationCandidates.map((candidate) => (
              <Button
                key={JSON.stringify(candidate)}
                onClick={() => onChooseCandidate(candidate)}
              >
                {[candidate.catalog, candidate.database, candidate.name]
                  .filter(Boolean)
                  .join(".")}
              </Button>
            ))}
          </div>
        )}
        {selectedTable ? (
          <div className="context-schema">
            <div className="context-schema-head">
              <div className="context-schema-title">
                <strong>
                  {safeDecodePath(
                    `${selectedTable.catalog ? `${selectedTable.catalog}.` : ""}${selectedTable.database}.${selectedTable.name}`,
                  )}
                </strong>
                {selectedTable.comment && (
                  <span className="muted">{selectedTable.comment}</span>
                )}
              </div>
            </div>
            <div
              className="context-schema-body"
              tabIndex={0}
              role="region"
              aria-label={t.fields}
            >
              <table className="schema-table">
                <thead>
                  <tr>
                    <th>{t.field}</th>
                    <th>{t.dataType}</th>
                    <th>{t.comment}</th>
                  </tr>
                </thead>
                <tbody>
                  {selectedTable.fields.map((field) => (
                    <tr key={field.name}>
                      <td>{field.name}</td>
                      <td>{field.type}</td>
                      <td>
                        {field.comment}
                        {field.partition ? ` · ${t.partition}` : ""}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {citationRef.startsWith("field:") ? (
                <ColumnLineage
                  token={token}
                  project={project}
                  table={`${selectedTable.catalog ? `${selectedTable.catalog}.` : ""}${selectedTable.database}.${selectedTable.name}`}
                  column={citationRef
                    .slice(6)
                    .split(".")
                    .slice(tablePartsFromRef(citationRef)?.catalog ? 3 : 2)
                    .join(".")}
                />
              ) : (
                <TaskLineage
                  token={token}
                  project={project}
                  messages={t}
                  table={`${selectedTable.catalog ? `${selectedTable.catalog}.` : ""}${selectedTable.database}.${selectedTable.name}`}
                  showTasks={false}
                />
              )}
            </div>
          </div>
        ) : citationDetail?.kind === "document" ? (
          <article className="context-document">
            <div className="doc-content">
              {safeDecodePath(citationDetail.document.path)
                .toLowerCase()
                .endsWith(".md") ? (
                <Markdown
                  text={citationDetail.document.content}
                  messages={messages}
                />
              ) : (
                <pre>{citationDetail.document.content}</pre>
              )}
            </div>
          </article>
        ) : (
          !conceptLinkOnly && (
            <div className="empty-state">{t.emptyContext}</div>
          )
        )}
        {citationDetail?.kind === "message" && !conceptLinkOnly && (
          <Alert type="info" title={citationDetail.message} />
        )}
      </div>
    </aside>
  );
}
