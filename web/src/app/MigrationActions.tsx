import { useMemo, useState } from "react";
import { Alert, Button, Input, Modal, Space, Table, Tag } from "antd";
import type { components } from "../api";
import type { Messages } from "../i18n";
import {
  migrationLabel,
  type Adjudication,
  type MigrationStatus,
  type Obligation,
} from "./migrationStatus";

type Schema = components["schemas"];
type Payload =
  | Schema["AdjudicationCreate"]
  | Schema["ReviewRequest"]
  | Schema["ReopenRequest"];
const terminalKinds = ["revoked", "merged", "non_semantic"] as const;
const reviewConclusions = ["confirmed", "rejected", "withdrawn"] as const;

type Action =
  | { type: "adjudicate" | "review"; row: Obligation }
  | { type: "reopen"; row: Adjudication };

export function MigrationActions({
  status,
  obligations,
  adjudications,
  disabled,
  submit,
  messages: t,
  documentMode = false,
}: {
  status: MigrationStatus | null;
  documentMode?: boolean;
  obligations: Obligation[];
  adjudications: Adjudication[];
  disabled: boolean;
  submit: (suffix: string, body: Payload) => Promise<string | null>;
  messages: Messages;
}) {
  const [category, setCategory] = useState("");
  const [search, setSearch] = useState("");
  const [action, setAction] = useState<Action>();
  const rows = useMemo(() => {
    const query = search.trim().toLowerCase();
    return obligations.filter(
      (row) =>
        (!category ||
          category ===
            (row.category === null
              ? "unattributed"
              : "category:" + row.category)) &&
        [row.doc_ref, row.obligation_key, row.statement].some((value) =>
          value?.toLowerCase().includes(query),
        ),
    );
  }, [category, obligations, search]);
  const categories =
    status?.categories.map((row) => row.category) ??
    Array.from(
      new Set(
        obligations.flatMap((row) => (row.category ? [row.category] : [])),
      ),
    );
  const reviewDisabled =
    disabled ||
    documentMode ||
    Boolean(status?.snapshot_rescan_required) ||
    Boolean(
      status?.categories.some(
        ({ blockers }) =>
          blockers.includes("generation_unreadable") ||
          blockers.includes("generation_abandoned"),
      ),
    );

  return (
    <>
      <section
        aria-label={t.migrationObligations}
        className="migration-section"
      >
        <h2>{t.migrationObligations}</h2>
        {obligations.length === 0 ? (
          <Alert type="info" title={t.migrationNoObligations} />
        ) : (
          <>
            <Space wrap>
              <select
                aria-label={t.migrationCategory}
                value={category}
                onChange={(event) => setCategory(event.target.value)}
              >
                <option value="">{t.migrationAllCategories}</option>
                {categories.map((category) => (
                  <option key={category} value={"category:" + category}>
                    {category}
                  </option>
                ))}
                {obligations.some((row) => row.category === null) && (
                  <option value="unattributed">
                    {t.migrationUnattributed}
                  </option>
                )}
              </select>
              <Input
                aria-label={t.migrationSearch}
                placeholder={t.migrationSearch}
                value={search}
                onChange={(event) => setSearch(event.target.value)}
              />
            </Space>
            <Table<Obligation>
              key={JSON.stringify([category, search])}
              rowKey={(row) =>
                JSON.stringify([row.doc_ref, row.obligation_key])
              }
              dataSource={rows}
              size="small"
              pagination={{ pageSize: 15 }}
              columns={[
                {
                  title: t.migrationCategory,
                  render: (_, row) => row.category ?? t.migrationUnattributed,
                },
                {
                  title: t.migrationDocument,
                  render: (_, row) => (
                    <div className="migration-reference">
                      {row.doc_ref}
                      <div className="muted" title={t.migrationKey}>
                        <code>{row.obligation_key}</code>
                      </div>
                    </div>
                  ),
                },
                {
                  title: t.migrationStatement,
                  render: (_, row) => row.statement ?? "—",
                },
                {
                  title: t.migrationState,
                  render: (_, row) => (
                    <>
                      {row.resolved_by !== null ? (
                        <Tag color="orange">{t.migrationAdjudicated}</Tag>
                      ) : row.status === "expressed" ? (
                        <Tag color="green">{t.migrationExpressed}</Tag>
                      ) : (
                        <Tag>{t.migrationUnsettled}</Tag>
                      )}
                      {row.review && (
                        <div className="muted migration-reference">
                          {t.migrationConclusions[row.review.conclusion]}
                          {" · "}
                          {row.review.evidence}
                        </div>
                      )}
                    </>
                  ),
                },
                {
                  title: t.migrationActions,
                  render: (_, row) =>
                    row.resolved_by === null && (
                      <Space wrap>
                        <Button
                          size="small"
                          disabled={disabled}
                          onClick={() => setAction({ type: "adjudicate", row })}
                        >
                          {t.migrationAdjudicate}
                        </Button>
                        <Button
                          size="small"
                          disabled={reviewDisabled}
                          onClick={() => setAction({ type: "review", row })}
                        >
                          {t.migrationReview}
                        </Button>
                      </Space>
                    ),
                },
              ]}
            />
          </>
        )}
      </section>
      {adjudications.length > 0 && (
        <section
          aria-label={t.migrationAdjudications}
          className="migration-section"
        >
          <h2>{t.migrationAdjudications}</h2>
          <Table<Adjudication>
            rowKey="id"
            size="small"
            dataSource={adjudications}
            pagination={{ pageSize: 15 }}
            columns={[
              { title: t.migrationCategory, dataIndex: "category" },
              {
                title: t.migrationDocument,
                render: (_, row) => (
                  <div className="migration-reference">
                    {row.doc_ref || "—"}
                    {row.obligation_key && (
                      <div className="muted" title={t.migrationKey}>
                        <code>{row.obligation_key}</code>
                      </div>
                    )}
                  </div>
                ),
              },
              {
                title: t.migrationAdjudicationKind,
                render: (_, row) => migrationLabel(t.migrationKinds, row.kind),
              },
              {
                title: t.migrationReason,
                render: (_, row) => (
                  <div className="migration-reference">{row.reason}</div>
                ),
              },
              {
                title: t.migrationState,
                render: (_, row) => (
                  <Space wrap>
                    <Tag>
                      {row.active ? t.migrationIsActive : t.migrationReopened}
                    </Tag>
                    <Tag>
                      {row.effective
                        ? t.migrationApplied
                        : t.migrationNotApplied}
                    </Tag>
                  </Space>
                ),
              },
              {
                title: t.migrationActions,
                render: (_, row) =>
                  row.active && (
                    <Button
                      size="small"
                      disabled={disabled}
                      onClick={() => setAction({ type: "reopen", row })}
                    >
                      {t.migrationReopen}
                    </Button>
                  ),
              },
            ]}
          />
        </section>
      )}
      {action && (
        <MigrationActionDialog
          action={action}
          categories={categories}
          disabled={action.type === "review" ? reviewDisabled : disabled}
          onClose={() => setAction(undefined)}
          submit={submit}
          messages={t}
        />
      )}
    </>
  );
}

function MigrationActionDialog({
  action,
  categories,
  disabled,
  onClose,
  submit,
  messages: t,
}: {
  action: Action;
  categories: string[];
  disabled: boolean;
  onClose: () => void;
  submit: (suffix: string, body: Payload) => Promise<string | null>;
  messages: Messages;
}) {
  const [category, setCategory] = useState(action.row.category ?? "");
  const [kind, setKind] = useState<(typeof terminalKinds)[number]>("revoked");
  const [conclusion, setConclusion] = useState<
    Schema["ReviewRequest"]["conclusion"]
  >(
    action.type === "review" && action.row.can_confirm
      ? "confirmed"
      : "rejected",
  );
  const [note, setNote] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const title = {
    adjudicate: t.migrationAdjudicate,
    review: t.migrationReview,
    reopen: t.migrationReopen,
  }[action.type];
  const noteLabel =
    action.type === "review" ? t.migrationReviewEvidence : t.migrationReason;

  async function save() {
    if (saving || disabled || !note.trim()) return;
    setError("");
    setSaving(true);
    const reason = note.trim();
    let failure: string | null;
    if (action.type === "reopen") {
      failure = await submit(
        "/adjudications/" + encodeURIComponent(action.row.id) + "/reopen",
        { reason },
      );
    } else {
      const key = {
        doc_ref: action.row.doc_ref,
        obligation_key: action.row.obligation_key,
      };
      failure =
        action.type === "adjudicate"
          ? await submit("/adjudications", { ...key, category, kind, reason })
          : await submit("/reviews", { ...key, conclusion, evidence: reason });
    }
    setSaving(false);
    if (failure) setError(failure);
    else onClose();
  }

  return (
    <Modal
      open
      title={title}
      onCancel={saving ? undefined : onClose}
      onOk={() => void save()}
      okText={title}
      cancelText={t.cancel}
      confirmLoading={saving}
      okButtonProps={{
        disabled:
          disabled ||
          !note.trim() ||
          (action.type === "adjudicate" && !category),
        danger: action.type === "reopen",
      }}
    >
      <div className="migration-section">
        {error && <Alert type="error" title={error} />}
        {action.type === "reopen" && (
          <Alert
            type="warning"
            title={
              action.row.scope === "project"
                ? t.migrationReopenConfirm
                : t.migrationReopenSnapshot
            }
          />
        )}
        <div className="migration-reference">
          {action.row.doc_ref}{" "}
          {action.row.category && " · " + action.row.category}
          {action.row.obligation_key && (
            <div>
              <code>{action.row.obligation_key}</code>
            </div>
          )}
          {"statement" in action.row && action.row.statement}
        </div>
        {action.type === "adjudicate" && (
          <>
            {action.row.category === null && (
              <label>
                {t.migrationCategory}{" "}
                <select
                  value={category}
                  onChange={(event) => setCategory(event.target.value)}
                >
                  <option value="">—</option>
                  {categories.map((option) => (
                    <option key={option}>{option}</option>
                  ))}
                </select>
              </label>
            )}
            <label>
              {t.migrationAdjudicationKind}{" "}
              <select
                value={kind}
                onChange={(event) => setKind(event.target.value as typeof kind)}
              >
                {terminalKinds.map((option) => (
                  <option key={option} value={option}>
                    {t.migrationKinds[option]}
                  </option>
                ))}
              </select>
            </label>
          </>
        )}
        {action.type === "review" && (
          <label>
            {t.migrationReviewConclusion}{" "}
            <select
              value={conclusion}
              onChange={(event) =>
                setConclusion(event.target.value as typeof conclusion)
              }
            >
              {reviewConclusions.map((option) => (
                <option
                  key={option}
                  value={option}
                  disabled={option === "confirmed" && !action.row.can_confirm}
                >
                  {t.migrationConclusions[option]}
                </option>
              ))}
            </select>
          </label>
        )}
        <label>
          {noteLabel}
          <Input.TextArea
            maxLength={action.type === "review" ? 4000 : undefined}
            value={note}
            disabled={saving}
            onChange={(event) => setNote(event.target.value)}
          />
        </label>
      </div>
    </Modal>
  );
}
