import { useMemo } from "react";
import { Alert, Button, Space } from "antd";
import type { Messages } from "../i18n";
import { Markdown } from "../Markdown";
import {
  citationsFromRefs,
  citationsOf,
  normalizeSql,
  sqlBlocks,
  stripCitationRefs,
  stripMatchingSql,
} from "./citations";
import { CitationList } from "./CitationList";
import { ClarificationList } from "./ClarificationList";
import { QuestionText } from "./QuestionText";
import { ResultTable } from "./ResultTable";
import { SqlList } from "./SqlList";
import { ToolList } from "./ToolList";
import { TurnAttachments } from "./TurnAttachments";
import {
  clarificationAnswersOf,
  clarificationsOfTurn,
  queryEvent,
  resultCountText,
  toolsOfTurn,
  turnFailed,
} from "./turnEvents";
import type {
  ClarificationAnswers,
  ClarificationChoice,
  QueryPlan,
  QueryResult,
  Turn,
  TurnBlockTurn,
} from "./types";

function hasLocalValidatedSql(turn: TurnBlockTurn, sqlCount: number): boolean {
  if (sqlCount === 0) return false;
  return (turn.events ?? []).some((event) => {
    if (event.type === "query_plan" && event.data) {
      const sql = (event.data as Record<string, unknown>).sql;
      return typeof sql === "string" && sql.trim().length > 0;
    }
    if (event.type !== "tool_end" || !event.data) return false;
    const data = event.data as Record<string, unknown>;
    const name = String(data.name ?? "")
      .split("__")
      .pop();
    if (name === "propose_query" && !data.is_error) return true;
    return (
      name === "validate_sql" &&
      !data.is_error &&
      String(data.summary ?? "").includes("status=pass")
    );
  });
}

export function TurnBlock<T extends TurnBlockTurn = Turn>({
  turn,
  anchorId,
  messages,
  copied,
  onCopy,
  onOpen,
  onClarify,
  localClarificationAnswers,
  onExecute,
  onDownload,
  onCopyLink,
  executing = false,
  expiredPlans = [],
  onMarkAccurate,
  onOpenCorrection,
  markingAccurate = false,
  actionsDisabled = false,
  readOnly = false,
}: {
  turn: T;
  anchorId?: string;
  messages: Messages;
  copied: string;
  onCopy: (sql: string) => void;
  onOpen?: (ref: string) => void;
  onClarify?: (choices: ClarificationChoice[]) => void;
  localClarificationAnswers?: ClarificationAnswers;
  onExecute?: (turn: T, plan: QueryPlan) => void;
  onDownload?: (id: string, format: string) => void;
  onCopyLink?: (id: string) => void;
  executing?: boolean;
  expiredPlans?: string[];
  onMarkAccurate?: (turn: T) => void;
  onOpenCorrection?: (turn: T) => void;
  markingAccurate?: boolean;
  actionsDisabled?: boolean;
  readOnly?: boolean;
}) {
  const plan = queryEvent<QueryPlan>(turn.events ?? [], "query_plan");
  const result = queryEvent<QueryResult>(turn.events ?? [], "query_result");
  const rawSql = sqlBlocks(turn.sql);
  const executedSql =
    result?.executed_sql ?? rawSql.find((block) => block.executed);
  const planStatus =
    (executedSql ? "succeeded" : plan?.execution_status) ??
    (turn.status === "awaiting_confirmation" ? "planned" : undefined);
  const cancelled = turn.status === "cancelled";
  const running = turn.status === "running";
  const canExecutePlan =
    !cancelled && (planStatus === "planned" || planStatus === "failed");
  const planSqlText = !executedSql && plan?.sql?.trim() ? plan.sql : "";
  const planSql = planSqlText ? normalizeSql(planSqlText) : "";
  const interpretingResult = executedSql && turn.status === "running";
  const partialAnswer = running
    ? (turn.events ?? [])
        .flatMap(({ type, data }) =>
          type === "text_delta" && typeof data.text === "string"
            ? [data.text]
            : [],
        )
        .join("")
    : "";
  const strippedAnswer = stripCitationRefs(
    interpretingResult ? "" : turn.answer || partialAnswer,
  );
  const answer = planSqlText
    ? stripMatchingSql(strippedAnswer.text, planSqlText)
    : strippedAnswer.text;
  const citations = [
    ...citationsOf(turn.citations),
    ...citationsFromRefs(strippedAnswer.refs),
  ];
  const tools = toolsOfTurn(turn.events ?? []);
  const clarifications = useMemo(
    () => clarificationsOfTurn(turn.events ?? []),
    [turn.events],
  );
  const latestSql = rawSql.length > 1 ? rawSql.slice(-1) : rawSql;
  const matchingPlanSql = planSql
    ? latestSql.find((block) => normalizeSql(block.sql) === planSql)
    : undefined;
  const sql = executedSql
    ? [executedSql]
    : latestSql.filter(
        (block) => !planSql || normalizeSql(block.sql) !== planSql,
      );
  const planExpired = plan ? expiredPlans.includes(plan.id) : false;
  const executeLabel = planExpired
    ? messages.confirmExpired
    : planStatus === "succeeded"
      ? messages.confirmExecuted
      : executing || planStatus === "running"
        ? messages.confirmExecuting
        : planStatus === "failed"
          ? messages.confirmRetry
          : messages.confirmExecute;
  return (
    <article
      className="turn"
      id={anchorId}
      tabIndex={anchorId ? -1 : undefined}
    >
      <div className="message" data-role="user">
        <span className="avatar user" aria-hidden="true">
          我
        </span>
        <div className="message-body">
          {turn.skill_name && (
            <div className="turn-skill-row">
              <span className="turn-skill-badge mono">/{turn.skill_name}</span>
            </div>
          )}
          <TurnAttachments
            attachments={turn.attachments ?? []}
            messages={messages}
          />
          <QuestionText text={turn.question} messages={messages} />
        </div>
      </div>
      <div className="message" data-role="ai">
        <span className="avatar ai" aria-hidden="true">
          AI
        </span>
        <div className="message-body">
          <ToolList
            tools={tools}
            messages={messages}
            failed={turnFailed(turn)}
          />
          {!readOnly && !cancelled && plan && planStatus ? (
            <section className="card query-confirmation">
              {planSqlText && (
                <SqlList
                  blocks={[
                    { sql: planSqlText, dialect: matchingPlanSql?.dialect },
                  ]}
                  messages={messages}
                  copied={copied}
                  onCopy={onCopy}
                />
              )}
              {canExecutePlan && (
                <p className="query-confirmation-hint">
                  {messages.confirmExecuteHint}
                </p>
              )}
              <Button
                type="primary"
                disabled={executing || planExpired || !canExecutePlan}
                onClick={() => onExecute?.(turn, plan)}
              >
                {executeLabel}
              </Button>
            </section>
          ) : (
            planSqlText && (
              <SqlList
                blocks={[
                  { sql: planSqlText, dialect: matchingPlanSql?.dialect },
                ]}
                messages={messages}
                copied={copied}
                onCopy={onCopy}
              />
            )
          )}
          {result && (
            <div className="card query-result-preview">
              <ResultTable
                result={result}
                limit={20}
                label={messages.queryResults}
              />
              <p>{resultCountText(messages, result.row_count)}</p>
              {plan &&
                result.row_count >=
                  Math.min(
                    plan.row_limit,
                    plan.execution_limit ?? plan.row_limit,
                  ) && <p>结果可能被截断</p>}
              {!readOnly && (
                <>
                  <Space wrap>
                    {[
                      ["csv", "CSV"],
                      ["xlsx", "Excel"],
                      ["json", "JSON"],
                    ].map(([fmt, label]) => (
                      <Button
                        key={fmt}
                        onClick={() => onDownload?.(result.id, fmt)}
                      >
                        下载 {label}
                      </Button>
                    ))}
                    <Button onClick={() => onCopyLink?.(result.id)}>
                      复制链接
                    </Button>
                  </Space>
                  <p className="muted">
                    {result.row_count > 20
                      ? messages.downloadLinkHint
                      : messages.downloadResultHint}
                  </p>
                </>
              )}
            </div>
          )}
          {answer && !running && <div className="answered-badge">已回答</div>}
          <div className="answer">
            <Markdown text={answer} messages={messages} />
          </div>
          {cancelled && (
            <Alert
              type="info"
              title={
                turn.error === "app_restarted"
                  ? messages.turnRestarted
                  : messages.turnCancelled
              }
            />
          )}
          {running && !answer && !interpretingResult && (
            <p className="muted">{messages.turnRunning}</p>
          )}
          {!cancelled && turn.error && (
            <Alert type="error" title={turn.error} />
          )}
          <SqlList
            blocks={sql}
            messages={messages}
            copied={copied}
            onCopy={onCopy}
          />
          <CitationList
            citations={citations}
            messages={messages}
            onOpen={readOnly ? () => {} : (onOpen ?? (() => {}))}
          />
          <ClarificationList
            groups={clarifications}
            answered={clarificationAnswersOf(
              turn.events ?? [],
              localClarificationAnswers,
            )}
            messages={messages}
            disabled={readOnly || executing || actionsDisabled}
            onSelect={readOnly ? () => {} : (onClarify ?? (() => {}))}
          />
          {!readOnly &&
            turn.status !== "running" &&
            (onMarkAccurate || onOpenCorrection) &&
            (() => {
              const hasValidatedSql = Boolean(
                turn.has_validated_sql ||
                hasLocalValidatedSql(turn, sql.length + (planSqlText ? 1 : 0)),
              );
              return (
                <div className="turn-actions">
                  {onMarkAccurate && (
                    <Button
                      size="small"
                      autoInsertSpace={false}
                      type={turn.feedback_accurate ? "primary" : "default"}
                      loading={markingAccurate}
                      disabled={
                        actionsDisabled ||
                        markingAccurate ||
                        (!turn.feedback_accurate && !hasValidatedSql)
                      }
                      title={
                        turn.feedback_accurate
                          ? messages.turnAccurateCancelHint
                          : hasValidatedSql
                            ? undefined
                            : messages.turnAccurateNeedsSql
                      }
                      aria-pressed={Boolean(turn.feedback_accurate)}
                      onClick={() => onMarkAccurate(turn)}
                    >
                      {turn.feedback_accurate
                        ? messages.turnAccurateDone
                        : messages.turnAccurateBtn}
                    </Button>
                  )}
                  {onOpenCorrection && (
                    <Button
                      size="small"
                      autoInsertSpace={false}
                      disabled={actionsDisabled}
                      onClick={() => onOpenCorrection(turn)}
                    >
                      {messages.turnCorrectBtn}
                    </Button>
                  )}
                </div>
              );
            })()}
        </div>
      </div>
    </article>
  );
}
