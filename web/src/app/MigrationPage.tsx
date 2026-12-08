import { useCallback, useEffect, useMemo, useState } from "react";
import { Alert, Button, Skeleton, Table, Tag } from "antd";
import type { components } from "../api";
import type { Messages } from "../i18n";
import { ProjectSelector } from "../ProjectSelector";

type CoverageReport = components["schemas"]["CoverageReport"];
type CategoryCoverage = components["schemas"]["CategoryCoverage"];
type FreezeMatrix = components["schemas"]["CategoryFreezeMatrix"];
type FreezeView = components["schemas"]["CategoryFreezeView"];

interface Row {
  category: string;
  coverage?: CategoryCoverage;
  freeze?: FreezeView;
  sourceCommit: string | null;
}

function ratio(value: number | null | undefined, denominator: number) {
  if (!denominator || value === null || value === undefined) return "—";
  return `${Math.round(value * 100)}%`;
}

export function MigrationPage({
  token,
  messages: t,
  project,
  onProjectChange,
  canManageDiscovery,
  onNavigateInbox,
}: {
  token: string;
  messages: Messages;
  project: string;
  onProjectChange: (project: string) => void;
  canManageDiscovery: boolean;
  onNavigateInbox: () => void;
}) {
  const [coverage, setCoverage] = useState<CoverageReport | null>(null);
  const [matrix, setMatrix] = useState<FreezeMatrix | null>(null);
  const [loading, setLoading] = useState(true);
  const [failed, setFailed] = useState(false);
  const [forbidden, setForbidden] = useState(false);
  const [stale, setStale] = useState(false);
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState("");
  const [retry, setRetry] = useState(0);

  const load = useCallback(
    (signal: AbortSignal) => {
      setLoading(true);
      setFailed(false);
      return Promise.all([
        fetch(`/api/v1/coverage?${new URLSearchParams({ project })}`, {
          headers: { Authorization: `Bearer ${token}` },
          signal,
        })
          .then(async (response) => {
            if (response.status === 403) {
              setForbidden(true);
              return null;
            }
            if (!response.ok) throw new Error(`coverage: ${response.status}`);
            setForbidden(false);
            return (await response.json()) as CoverageReport;
          })
          .catch((error: unknown) => {
            if (!signal.aborted) throw error;
            return null;
          }),
        fetch(
          `/api/v1/projects/${encodeURIComponent(project)}/category-freezes`,
          {
            headers: { Authorization: `Bearer ${token}` },
            signal,
          },
        )
          .then(async (response) => {
            if (!response.ok) return null;
            return (await response.json()) as FreezeMatrix;
          })
          .catch(() => null),
      ]).then(([report, nextMatrix]) => {
        if (signal.aborted) return;
        if (report) setCoverage(report);
        if (nextMatrix) setMatrix(nextMatrix);
        if (!report) setStale(Boolean(coverage));
        setLoading(false);
      });
    },
    [coverage, project, token],
  );

  useEffect(() => {
    const controller = new AbortController();
    setMatrix(null);
    setCoverage(null);
    setForbidden(false);
    setActionError("");
    setFailed(false);
    setStale(false);
    void load(controller.signal).catch(() => {
      if (!controller.signal.aborted) {
        setFailed(true);
        setStale(Boolean(coverage));
        setLoading(false);
      }
    });
    return () => controller.abort();
    // coverage is intentionally read for stale-state detection only.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [project, retry, token]);

  const rows = useMemo<Row[]>(() => {
    const categories = new Set<string>([
      ...Object.keys(coverage?.categories ?? {}),
      ...(matrix?.categories ?? []).map((row) => row.category),
    ]);
    const byCategory = new Map(
      (matrix?.categories ?? []).map((row) => [row.category, row]),
    );
    return Array.from(categories)
      .sort((left, right) => left.localeCompare(right))
      .map((category) => {
        const freeze = byCategory.get(category);
        return {
          category,
          coverage: coverage?.categories[category],
          freeze,
          sourceCommit:
            freeze?.source_commit ??
            matrix?.source_head ??
            matrix?.build.effective_source_commit ??
            null,
        };
      });
  }, [coverage, matrix]);

  async function mutate(row: Row, action: "freeze" | "unfreeze") {
    if (busy) return;
    const category = encodeURIComponent(row.category);
    setBusy(`${row.category}:${action}`);
    setActionError("");
    try {
      const response = await fetch(
        `/api/v1/projects/${encodeURIComponent(project)}/category-freezes/${category}/${action}`,
        {
          method: "POST",
          headers: {
            Authorization: `Bearer ${token}`,
            "Content-Type": "application/json",
          },
          body:
            action === "freeze"
              ? JSON.stringify({ source_commit: row.sourceCommit })
              : undefined,
        },
      );
      if (!response.ok) throw new Error(String(response.status));
      setRetry((value) => value + 1);
    } catch {
      setActionError(t.operationFailed);
    } finally {
      setBusy("");
    }
  }

  if (forbidden && !coverage) {
    return (
      <div className="migration-page">
        <h1>{t.migrationTitle}</h1>
        <Alert
          type="warning"
          title={t.migrationFreezeUnavailable}
          action={
            <Button size="small" onClick={onNavigateInbox}>
              {t.governanceInbox}
            </Button>
          }
        />
      </div>
    );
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
      render: (_: unknown, row: Row) =>
        row.coverage?.admission_blockers?.length ? (
          <span className="zone-blockers">
            {row.coverage.admission_blockers.join("；")}
          </span>
        ) : (
          <span className="muted">{t.migrationNoBlockers}</span>
        ),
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
          !canManageDiscovery ||
          busy === `${row.category}:${frozen ? "unfreeze" : "freeze"}` ||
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
            loading={disabled && busy.startsWith(row.category)}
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
      {stale && <Alert type="warning" title={t.listMoreFailed} />}
      {actionError && <Alert type="error" title={actionError} />}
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
      {loading && !coverage && (
        <div role="status" aria-label={t.listLoading}>
          <Skeleton active paragraph={{ rows: 8 }} />
        </div>
      )}
      {failed && !coverage && (
        <Alert
          type="error"
          title={t.listFirstPageFailed}
          action={
            <Button size="small" onClick={() => setRetry((value) => value + 1)}>
              {t.listRetry}
            </Button>
          }
        />
      )}
      {!loading && !failed && rows.length === 0 && (
        <Alert type="info" title={t.listEmpty} />
      )}
      {rows.length > 0 && (
        <Table<Row>
          rowKey="category"
          dataSource={rows}
          columns={columns}
          pagination={false}
          size="small"
        />
      )}
    </div>
  );
}
