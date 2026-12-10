import { useEffect, useMemo, useState } from "react";
import { Alert, Button, Skeleton, Table, Tag } from "antd";
import type { components } from "../api";
import type { Messages } from "../i18n";
import { ProjectSelector } from "../ProjectSelector";

import { MigrationActions } from "./MigrationActions";
import {
  mergeMigrationRows,
  migrationError,
  migrationLabel,
  type CoverageReport,
  type FreezeMatrix,
  type MigrationStatus,
  type MigrationRow as Row,
  type Obligation,
  type Adjudication,
} from "./migrationStatus";

type Schema = components["schemas"];
interface Snapshot {
  status: MigrationStatus;
  obligations: Obligation[];
  adjudications: Adjudication[];
}

interface PageData {
  coverage: CoverageReport | null;
  matrix: FreezeMatrix | null;
  snapshot: Snapshot | null;
  documents: Array<{
    id: string;
    obligations: Obligation[];
    adjudications: Adjudication[];
  }>;
}

interface MigrationPageProps {
  token: string;
  messages: Messages;
  project: string;
  onProjectChange: (project: string) => void;
  canManageDiscovery: boolean;
  onNavigateInbox: () => void;
}

function snapshotPath(id: string) {
  return "/api/v1/migrations/" + encodeURIComponent(id);
}

function ratio(value: number | null | undefined, denominator: number) {
  if (!denominator || value === null || value === undefined) return "—";
  return `${Math.round(value * 100)}%`;
}

export function MigrationPage(props: MigrationPageProps) {
  return (
    <ProjectMigrationPage
      key={JSON.stringify([props.project, props.token])}
      {...props}
    />
  );
}

function ProjectMigrationPage({
  token,
  messages: t,
  project,
  onProjectChange,
  canManageDiscovery,
  onNavigateInbox,
}: MigrationPageProps) {
  const [data, setData] = useState<PageData | null>(null);
  const [loading, setLoading] = useState(true);
  const [failed, setFailed] = useState(false);
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState("");
  const [revision, setRevision] = useState(0);
  const projectPath = "/api/v1/projects/" + encodeURIComponent(project);
  const { coverage, matrix, snapshot, documents } = data ?? {
    coverage: null,
    matrix: null,
    snapshot: null,
    documents: [],
  };
  const status = snapshot?.status ?? null;

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const headers = { Authorization: "Bearer " + token };
    setLoading(true);
    setFailed(false);

    async function read<T>(path: string, optionalStatuses: number[] = []) {
      const response = await fetch(path, { headers, signal });
      if (optionalStatuses.includes(response.status)) return null;
      if (!response.ok) throw new Error(String(response.status));
      return (await response.json()) as T;
    }

    async function readSnapshot() {
      const active = await read<Schema["ActiveSnapshot"]>(
        projectPath + "/migration-snapshot",
        [403],
      );
      if (!active?.snapshot_id || signal.aborted) return null;
      const path = snapshotPath(active.snapshot_id);
      const [status, obligations, adjudications] = await Promise.all([
        read<MigrationStatus>(path + "/status"),
        read<Obligation[]>(path + "/obligations"),
        read<Adjudication[]>(path + "/adjudications"),
      ]);
      if (!status || !obligations || !adjudications) {
        throw new Error("Incomplete migration snapshot");
      }
      return { status, obligations, adjudications };
    }

    async function readDocuments() {
      const documents: PageData["documents"] = [];
      let cursor: string | null = null;
      do {
        const query: string = cursor
          ? "?cursor=" + encodeURIComponent(cursor)
          : "";
        const page: Schema["DocumentMigrationList"] | null = await read<
          Schema["DocumentMigrationList"]
        >(
          projectPath + "/migrate-documents" + query,
          [403],
        );
        if (!page || !Array.isArray(page.items)) break;
        for (const item of page.items) {
          const task = await read<Schema["DocumentMigrationTask"]>(
            projectPath +
              "/migrate-documents/" +
              encodeURIComponent(item.task_id),
          );
          if (!task?.snapshot_id) continue;
          const path = snapshotPath(task.snapshot_id);
          const [obligations, adjudications] = await Promise.all([
            read<Obligation[]>(path + "/obligations"),
            read<Adjudication[]>(path + "/adjudications"),
          ]);
          if (obligations && adjudications)
            documents.push({
              id: task.snapshot_id,
              obligations,
              adjudications,
            });
        }
        cursor = page.next_cursor;
      } while (cursor && !signal.aborted);
      return documents;
    }

    void Promise.all([
      read<CoverageReport>(
        "/api/v1/coverage?" + new URLSearchParams({ project }),
        [403],
      ),
      read<FreezeMatrix>(projectPath + "/category-freezes", [403]),
      readSnapshot(),
      readDocuments(),
    ])
      .then(([coverage, matrix, snapshot, documents]) => {
        if (!signal.aborted) setData({ coverage, matrix, snapshot, documents });
      })
      .catch(() => {
        if (!signal.aborted) setFailed(true);
      })
      .finally(() => {
        if (!signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [project, projectPath, revision, token]);

  const rows = useMemo(
    () => mergeMigrationRows(coverage, matrix, status),
    [coverage, matrix, status],
  );
  const writesDisabled =
    !canManageDiscovery || loading || failed || Boolean(busy);
  const snapshotDisabled =
    writesDisabled ||
    status?.overall === "abandoned" ||
    status?.overall === "superseded";

  function refresh() {
    setLoading(true);
    setRevision((value) => value + 1);
  }

  async function post(path: string, body: object | undefined, action: string) {
    if (writesDisabled) return t.migrationConflict;
    setBusy(action);
    setActionError("");
    try {
      const response = await fetch(path, {
        method: "POST",
        headers: {
          Authorization: "Bearer " + token,
          "Content-Type": "application/json",
        },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
      if (!response.ok) {
        const payload: unknown = await response.json().catch(() => null);
        return migrationError(response.status, payload, t);
      }
      return null;
    } catch {
      return t.operationFailed;
    } finally {
      setBusy("");
    }
  }

  async function submitSnapshot(suffix: string, body: object) {
    if (!status || snapshotDisabled) return t.migrationConflict;
    const failure = await post(
      snapshotPath(status.snapshot_id) + suffix,
      body,
      suffix,
    );
    if (!failure) refresh();
    return failure;
  }

  async function scan(restart: boolean) {
    if (!status || snapshotDisabled || (!restart && status.next_page === null))
      return;
    const failure = await post(
      snapshotPath(status.snapshot_id) + "/scan",
      { run_id: status.run_id, page: restart ? 0 : status.next_page, restart },
      "/scan",
    );
    if (failure) setActionError(failure);
    // A failed page can rotate the run ID and leave a new retry cursor.
    refresh();
  }

  async function mutate(row: Row, action: "freeze" | "unfreeze") {
    const failure = await post(
      projectPath +
        "/category-freezes/" +
        encodeURIComponent(row.category) +
        "/" +
        action,
      action === "freeze" ? { source_commit: row.sourceCommit } : undefined,
      row.category + ":" + action,
    );
    if (failure) setActionError(failure);
    else refresh();
  }

  const columns = [
    {
      title: t.migrationCategory,
      dataIndex: "category",
      key: "category",
      render: (category: string, row: Row) => (
        <div>
          <strong>{category}</strong>
          <div className="muted">
            {row.freeze?.state ?? t.migrationUnfrozen}
          </div>
        </div>
      ),
    },
    {
      title: t.migrationCoverage,
      key: "coverage",
      render: (_: unknown, row: Row) => {
        const report = row.coverage;
        if (!report) return "—";
        return (
          <span>
            {ratio(report.reconciled_statement_ratio, report.denominator)}
            <small className="muted">
              {" "}
              ({report.counts?.expressed ?? 0}/{report.denominator})
            </small>
          </span>
        );
      },
    },
    {
      title: t.migrationAdmission,
      key: "admission",
      render: (_: unknown, row: Row) => {
        const blockers = row.status
          ? row.status.blockers.map((code) =>
              migrationLabel(t.migrationBlockers, code),
            )
          : row.coverage?.admission_blockers;
        if (!blockers) return "—";
        return blockers.length ? (
          <span className="zone-blockers">{blockers.join(" · ")}</span>
        ) : (
          <span className="muted">{t.migrationNoBlockers}</span>
        );
      },
    },
    {
      title: t.migrationSourceCommit,
      key: "source",
      render: (_: unknown, row: Row) => (
        <code>{row.sourceCommit?.slice(0, 12) ?? "—"}</code>
      ),
    },
    {
      title: t.migrationState,
      key: "state",
      render: (_: unknown, row: Row) => {
        const frozen =
          row.freeze?.state === "frozen" || row.freeze?.write_locked;
        return frozen ? (
          <Tag color="orange">{t.migrationFrozen}</Tag>
        ) : (
          <Tag>{t.migrationUnfrozen}</Tag>
        );
      },
    },
    {
      title: "",
      key: "action",
      render: (_: unknown, row: Row) => {
        const frozen =
          row.freeze?.state === "frozen" || row.freeze?.write_locked;
        const blockers = row.coverage?.admission_blockers ?? [];
        const disabled =
          writesDisabled ||
          (!frozen && (!row.sourceCommit || blockers.length > 0));
        const reason = !canManageDiscovery
          ? t.listNoPermission
          : !frozen && !row.sourceCommit
            ? t.migrationFreezeUnavailable
            : !frozen && blockers.length > 0
              ? blockers.join("；")
              : frozen
                ? t.frozenReason.replace(
                    "{commit}",
                    row.freeze?.source_commit?.slice(0, 12) ?? "—",
                  )
                : undefined;
        return (
          <Button
            size="small"
            disabled={disabled}
            title={reason}
            loading={
              busy === row.category + ":" + (frozen ? "unfreeze" : "freeze")
            }
            danger={frozen}
            onClick={() => void mutate(row, frozen ? "unfreeze" : "freeze")}
          >
            {frozen ? t.migrationUnfreeze : t.migrationFreeze}
          </Button>
        );
      },
    },
  ];

  return (
    <div className="migration-page">
      <header className="zone-header">
        <div>
          <h1>{t.migrationTitle}</h1>
          <p className="muted">{t.migrationHint}</p>
        </div>
        <ProjectSelector
          token={token}
          value={project}
          onChange={onProjectChange}
          messages={t}
          includeMemberProjects
        />
      </header>
      {actionError && <Alert type="error" title={actionError} />}
      {data && !coverage && !snapshot && (
        <Alert
          type="warning"
          title={t.migrationFreezeUnavailable}
          action={
            <Button size="small" onClick={onNavigateInbox}>
              {t.governanceInbox}
            </Button>
          }
        />
      )}
      {coverage && (
        <div className="migration-manifest">
          <span>
            {t.migrationSourceCommit}:{" "}
            <code>
              {coverage.statement_manifest_commit?.slice(0, 12) ??
                matrix?.source_head?.slice(0, 12) ??
                "—"}
            </code>
          </span>
          <span>
            {t.migrationCoverage}: {coverage.statement_manifest_version ?? "—"}
          </span>
          <span>
            {t.generationCurrent}: <code>{coverage.generation}</code>
          </span>
        </div>
      )}
      {loading && !data && (
        <div role="status" aria-label={t.listLoading}>
          <Skeleton active paragraph={{ rows: 8 }} />
        </div>
      )}
      {failed && (
        <Alert
          type={data ? "warning" : "error"}
          title={data ? t.listMoreFailed : t.listFirstPageFailed}
          action={
            <Button size="small" onClick={refresh}>
              {t.listRetry}
            </Button>
          }
        />
      )}
      {!loading && !failed && coverage && !status && (
        <Alert
          type="info"
          title={rows.length ? t.migrationNoSnapshot : t.listEmpty}
        />
      )}
      {status && (
        <>
          <div className="migration-manifest">
            <span>
              {t.migrationSnapshot}{" "}
              <code title={status.snapshot_id}>
                {status.snapshot_id.slice(0, 12)}
              </code>
            </span>
            <span>
              {t.migrationTargetGeneration} <code>{status.generation}</code>
            </span>
            <Tag>{t.migrationStatuses[status.overall]}</Tag>
            {!status.snapshot_rescan_required && status.next_page !== null && (
              <Button
                size="small"
                loading={busy === "/scan"}
                disabled={snapshotDisabled}
                onClick={() => void scan(false)}
              >
                {t.migrationScanPage.replace(
                  "{page}",
                  String(status.next_page),
                )}
              </Button>
            )}
            <Button
              size="small"
              loading={busy === "/scan"}
              disabled={snapshotDisabled}
              onClick={() => void scan(true)}
            >
              {t.migrationRestart}
            </Button>
          </div>
          {status.snapshot_rescan_required && (
            <Alert type="warning" title={t.migrationRescanRequired} />
          )}
        </>
      )}
      {rows.length > 0 && (
        <Table<Row>
          rowKey="category"
          dataSource={rows}
          columns={
            status
              ? [
                  ...columns.slice(0, 2),
                  ...snapshotColumns(t),
                  ...columns.slice(2),
                ]
              : columns
          }
          pagination={false}
          size="small"
          scroll={status ? { x: 1120 } : undefined}
        />
      )}
      {documents.map((document) => (
        <section key={document.id} className="migration-section">
          <h2>
            {t.migrationDocumentSnapshots}: <code>{document.id}</code>
          </h2>
          <MigrationActions
            status={null}
            documentMode
            obligations={document.obligations}
            adjudications={document.adjudications.filter(
              (row) => row.snapshot_id === document.id,
            )}
            disabled={writesDisabled}
            submit={async (suffix, body) => {
              const failure = await post(
                snapshotPath(document.id) + suffix,
                body,
                document.id + suffix,
              );
              if (!failure) refresh();
              return failure;
            }}
            messages={t}
          />
        </section>
      ))}
      {snapshot && (
        <MigrationActions
          key={snapshot.status.snapshot_id}
          status={snapshot.status}
          obligations={snapshot.obligations}
          adjudications={snapshot.adjudications}
          disabled={snapshotDisabled}
          submit={submitSnapshot}
          messages={t}
        />
      )}
    </div>
  );
}

function snapshotColumns(t: Messages) {
  return [
    {
      title: t.migrationInput,
      key: "input",
      render: (_: unknown, row: Row) => {
        const input = row.status?.input;
        if (!input) return "—";
        return (
          <div>
            {t.migrationTotal.replace("{count}", String(input.total))}
            {[input.by_kind, input.by_scan_state].map((counts, index) => (
              <div className="muted" key={index}>
                {Object.entries(counts)
                  .map(
                    ([code, count]) =>
                      migrationLabel(t.migrationUnitLabels, code) + " " + count,
                  )
                  .join(" · ")}
              </div>
            ))}
            {input.missing_units.length > 0 && (
              <div>
                {t.migrationMissingUnits} {input.missing_units.length}
              </div>
            )}
            {input.unscanned_reasons.length > 0 && (
              <div>
                {t.migrationInputReasons}{" "}
                {input.unscanned_reasons
                  .map((code) => migrationLabel(t.migrationUnitLabels, code))
                  .join(" · ")}
              </div>
            )}
          </div>
        );
      },
    },
    {
      title: t.migrationObligations,
      key: "obligations",
      render: (_: unknown, row: Row) => {
        if (!row.status) return "—";
        const { obligations: counts, adjudications } = row.status;
        return (
          <div>
            {t.migrationTotal.replace("{count}", String(counts.total))}
            <div>
              {t.migrationSettled} {counts.settled} · {t.migrationUnsettled}{" "}
              {counts.unsettled}
            </div>
            <div className="muted">
              {t.migrationAdjudicated} {adjudications.terminal}
              {adjudications.hash_semantic > 0 && (
                <>
                  {" "}
                  · {t.migrationUnitLabels.hash_semantic}{" "}
                  {adjudications.hash_semantic}
                </>
              )}
            </div>
          </div>
        );
      },
    },
    {
      title: t.migrationEffective,
      key: "effective",
      render: (_: unknown, row: Row) => {
        const counts = row.status?.effective;
        if (!counts) return "—";
        return (
          <div>
            {t.migrationTotal.replace("{count}", String(counts.total))}
            <div>
              {t.migrationExpressed} {counts.expressed} ·{" "}
              {t.migrationUnexpressed} {counts.unexpressed}
            </div>
          </div>
        );
      },
    },
    {
      title: t.migrationSnapshot,
      key: "completion",
      render: (_: unknown, row: Row) => {
        const criteria = row.status?.status;
        if (!criteria) return "—";
        return (
          <>
            <div>
              {criteria.scan_complete
                ? t.migrationScanComplete
                : t.migrationScanIncomplete}
            </div>
            {criteria.empty_category && (
              <div>{t.migrationKinds.empty_category}</div>
            )}
            {criteria.all_expressed && <div>{t.migrationAllExpressed}</div>}
            {criteria.all_settled && <div>{t.migrationAllSettled}</div>}
            <Tag color={criteria.admitted ? "green" : undefined}>
              {criteria.admitted ? t.migrationAdmitted : t.migrationNotAdmitted}
            </Tag>
          </>
        );
      },
    },
  ];
}
