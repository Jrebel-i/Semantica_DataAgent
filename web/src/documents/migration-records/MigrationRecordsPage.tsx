import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Empty,
  Input,
  Space,
  Table,
  Tag,
  type TableColumnsType,
} from "antd";
import type { components } from "../../api";
import { ZoneHeader } from "../../app/ZoneHeader";
import { readErrorDetail } from "../../httpErrors";
import type { Messages } from "../../i18n";
import { ProjectSelector } from "../../ProjectSelector";
import { MigrationTaskResults, migrationStatusLabel } from "../MigrationBar";

type MigrationListItem = components["schemas"]["DocumentMigrationListItem"];
type MigrationTask = components["schemas"]["DocumentMigrationTask"];

export const MIGRATION_RECORDS_PAGE_SIZE = 20;

const STATUS_FILTERS = [
  "queued",
  "running",
  "completed",
  "completed_with_errors",
  "failed",
  "incomplete",
] as const;

type RecordsFilters = {
  status: string;
  requester: string;
  since: string;
  until: string;
};

const EMPTY_FILTERS: RecordsFilters = {
  status: "",
  requester: "",
  since: "",
  until: "",
};

export function migrationBatchId(
  item: Pick<MigrationListItem, "task_id" | "created_at">,
) {
  const day = item.created_at.slice(0, 10).replaceAll("-", "");
  return `M-${day}-${item.task_id.slice(0, 8)}`;
}

export function formatRecordsTime(value: string) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (part: number) => String(part).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(
    date.getDate(),
  )} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function timeBoundary(value: string, endOfDay: boolean) {
  if (!value) return "";
  const date = new Date(`${value}T${endOfDay ? "23:59:59.999" : "00:00:00"}`);
  return Number.isNaN(date.getTime()) ? "" : date.toISOString();
}

function statusColor(status: string) {
  if (status === "completed") return "green";
  if (status === "completed_with_errors" || status === "running") return "blue";
  if (status === "failed" || status === "incomplete") return "red";
  return undefined;
}

function SnapshotLink({
  snapshotId,
  messages: t,
  navigate,
}: {
  snapshotId: string | null;
  messages: Messages;
  navigate: (path: string) => void;
}) {
  if (!snapshotId) return <span>—</span>;
  return (
    <a
      href="/migration"
      title={snapshotId}
      aria-label={t.migrationRecordsOpenSnapshot.replace(
        "{snapshot}",
        snapshotId,
      )}
      onClick={(event) => {
        event.preventDefault();
        navigate("/migration");
      }}
    >
      {snapshotId.slice(0, 8)}
    </a>
  );
}

function MigrationBatchDetail({
  taskId,
  token,
  project,
  messages: t,
  navigate,
}: {
  taskId: string;
  token: string;
  project: string;
  messages: Messages;
  navigate: (path: string) => void;
}) {
  const [task, setTask] = useState<MigrationTask | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    setTask(null);
    void (async () => {
      try {
        const response = await fetch(
          `/api/v1/projects/${encodeURIComponent(project)}/migrate-documents/${encodeURIComponent(taskId)}`,
          {
            headers: { Authorization: `Bearer ${token}` },
            signal: controller.signal,
          },
        );
        if (!response.ok) {
          throw new Error(
            await readErrorDetail(response, t.migrationRecordsDetailFailed),
          );
        }
        const data = (await response.json()) as MigrationTask;
        if (!controller.signal.aborted) setTask(data);
      } catch (failure) {
        if (controller.signal.aborted) return;
        setError(
          failure instanceof Error && failure.message
            ? failure.message
            : t.migrationRecordsDetailFailed,
        );
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    })();
    return () => controller.abort();
  }, [project, t, taskId, token]);

  return (
    <div className="migration-batch-detail" data-task-id={taskId}>
      {loading && <p role="status">{t.migrationRecordsDetailLoading}</p>}
      {error && <Alert type="error" title={error} />}
      {task && (
        <>
          <MigrationTaskResults
            task={task}
            accepted={[]}
            skipped={[]}
            documents={[]}
            messages={t}
            project={project}
            initialDetailsOpen
          />
          <p>
            {t.migrationRecordsObligations}:{" "}
            <strong>{task.obligations_created}</strong> ·{" "}
            {task.snapshot_id ? (
              <a
                href="/migration"
                title={task.snapshot_id}
                onClick={(event) => {
                  event.preventDefault();
                  navigate("/migration");
                }}
              >
                {t.documentsMigrationSnapshot.replace(
                  "{snapshot}",
                  task.snapshot_id,
                )}
              </a>
            ) : (
              t.migrationRecordsNoSnapshot
            )}
          </p>
        </>
      )}
    </div>
  );
}

export function MigrationRecordsPage({
  token,
  messages: t,
  project,
  onProjectChange,
  navigate,
}: {
  token: string;
  messages: Messages;
  project: string;
  onProjectChange: (project: string) => void;
  navigate: (path: string) => void;
}) {
  const [items, setItems] = useState<MigrationListItem[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [cursors, setCursors] = useState<Array<string | null>>([null]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [forbidden, setForbidden] = useState(false);
  const [draft, setDraft] = useState<RecordsFilters>(EMPTY_FILTERS);
  const [applied, setApplied] = useState<RecordsFilters>(EMPTY_FILTERS);
  const [reload, setReload] = useState(0);
  const [expandedKeys, setExpandedKeys] = useState<string[]>([]);

  const cursor = cursors[cursors.length - 1];
  const page = cursors.length;

  useEffect(() => {
    const controller = new AbortController();
    const params = new URLSearchParams({
      limit: String(MIGRATION_RECORDS_PAGE_SIZE),
    });
    if (cursor) params.set("cursor", cursor);
    if (applied.status) params.set("status", applied.status);
    const requester = applied.requester.trim();
    if (requester) params.set("requester", requester);
    const since = timeBoundary(applied.since, false);
    if (since) params.set("since", since);
    const until = timeBoundary(applied.until, true);
    if (until) params.set("until", until);

    setLoading(true);
    setError("");
    setForbidden(false);
    void (async () => {
      try {
        const response = await fetch(
          `/api/v1/projects/${encodeURIComponent(project)}/migrate-documents?${params}`,
          {
            headers: { Authorization: `Bearer ${token}` },
            signal: controller.signal,
          },
        );
        if (response.status === 403) {
          if (!controller.signal.aborted) {
            setForbidden(true);
            setItems([]);
            setNextCursor(null);
          }
          return;
        }
        if (!response.ok) {
          throw new Error(
            await readErrorDetail(response, t.migrationRecordsLoadFailed),
          );
        }
        const data = (await response.json()) as
          | components["schemas"]["DocumentMigrationList"]
          | null;
        if (!controller.signal.aborted) {
          setItems(Array.isArray(data?.items) ? data.items : []);
          setNextCursor(data?.next_cursor ?? null);
        }
      } catch (failure) {
        if (controller.signal.aborted) return;
        setItems([]);
        setNextCursor(null);
        setError(
          failure instanceof Error && failure.message
            ? failure.message
            : t.migrationRecordsLoadFailed,
        );
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    })();
    return () => controller.abort();
  }, [applied, cursor, project, reload, t, token]);

  const toggleExpanded = (taskId: string) => {
    setExpandedKeys((previous) =>
      previous.includes(taskId)
        ? previous.filter((key) => key !== taskId)
        : [...previous, taskId],
    );
  };

  const applyFilters = () => {
    setCursors([null]);
    setApplied({ ...draft });
    setExpandedKeys([]);
    setReload((value) => value + 1);
  };

  const resetFilters = () => {
    setDraft(EMPTY_FILTERS);
    setApplied(EMPTY_FILTERS);
    setCursors([null]);
    setExpandedKeys([]);
    setReload((value) => value + 1);
  };

  const columns = useMemo<TableColumnsType<MigrationListItem>>(
    () => [
      {
        title: t.migrationRecordsBatch,
        dataIndex: "task_id",
        render: (_value, item) => {
          const expanded = expandedKeys.includes(item.task_id);
          return (
            <Space size={4}>
              <span title={item.task_id}>{migrationBatchId(item)}</span>
              <Button
                autoInsertSpace={false}
                type="link"
                size="small"
                aria-expanded={expanded}
                onClick={() => toggleExpanded(item.task_id)}
              >
                {expanded
                  ? t.migrationRecordsHideDetail
                  : t.migrationRecordsShowDetail}
              </Button>
            </Space>
          );
        },
      },
      {
        title: t.migrationRecordsCreatedAt,
        dataIndex: "created_at",
        render: (value: string) => formatRecordsTime(value),
      },
      {
        title: t.migrationRecordsRequester,
        render: (_value, item) => item.requester_name || item.requester || "—",
      },
      {
        title: t.migrationRecordsDocuments,
        render: (_value, item) =>
          `${item.root_count ?? "—"} / ${item.closure_count ?? "—"}`,
      },
      {
        title: t.migrationRecordsResults,
        render: (_value, item) =>
          `${item.succeeded_count} / ${item.failed_count} / ${
            item.skipped_count ?? "—"
          }`,
      },
      {
        title: t.migrationRecordsObligations,
        dataIndex: "obligations_created",
      },
      {
        title: t.migrationRecordsStatus,
        render: (_value, item) => (
          <Tag color={statusColor(item.status)}>
            {migrationStatusLabel(item.status, t)}
          </Tag>
        ),
      },
      {
        title: t.migrationRecordsSnapshot,
        render: (_value, item) => (
          <SnapshotLink
            snapshotId={item.snapshot_id}
            messages={t}
            navigate={navigate}
          />
        ),
      },
    ],
    [expandedKeys, navigate, t],
  );

  return (
    <div className="zone-page">
      <ZoneHeader
        title={t.migrationRecordsTitle}
        hint={t.migrationRecordsHint}
        total={loading || error || forbidden ? undefined : items.length}
      >
        <ProjectSelector
          token={token}
          value={project}
          onChange={onProjectChange}
          messages={t}
          includeMemberProjects
        />
      </ZoneHeader>
      <div className="zone-workspace">
        <div className="zone-main">
          <form
            className="migration-records-filters"
            onSubmit={(event) => {
              event.preventDefault();
              applyFilters();
            }}
          >
            <label>
              {t.migrationRecordsStatus}
              <select
                aria-label={t.migrationRecordsStatus}
                value={draft.status}
                onChange={(event) =>
                  setDraft((previous) => ({
                    ...previous,
                    status: event.target.value,
                  }))
                }
              >
                <option value="">{t.migrationRecordsAllStatuses}</option>
                {STATUS_FILTERS.map((status) => (
                  <option key={status} value={status}>
                    {migrationStatusLabel(status, t)}
                  </option>
                ))}
              </select>
            </label>
            <label>
              {t.migrationRecordsRequester}
              <Input
                aria-label={t.migrationRecordsRequester}
                placeholder={t.migrationRecordsRequesterPlaceholder}
                value={draft.requester}
                onChange={(event) =>
                  setDraft((previous) => ({
                    ...previous,
                    requester: event.target.value,
                  }))
                }
              />
            </label>
            <label>
              {t.migrationRecordsSince}
              <Input
                type="date"
                aria-label={t.migrationRecordsSince}
                value={draft.since}
                onChange={(event) =>
                  setDraft((previous) => ({
                    ...previous,
                    since: event.target.value,
                  }))
                }
              />
            </label>
            <label>
              {t.migrationRecordsUntil}
              <Input
                type="date"
                aria-label={t.migrationRecordsUntil}
                value={draft.until}
                onChange={(event) =>
                  setDraft((previous) => ({
                    ...previous,
                    until: event.target.value,
                  }))
                }
              />
            </label>
            <Button autoInsertSpace={false} htmlType="submit">
              {t.migrationRecordsApply}
            </Button>
            <Button
              autoInsertSpace={false}
              htmlType="button"
              onClick={resetFilters}
            >
              {t.migrationRecordsReset}
            </Button>
          </form>
          {forbidden && <Alert type="warning" title={t.forbidden} />}
          {error && !forbidden && (
            <>
              <Alert type="error" title={t.migrationRecordsLoadFailed} />
              <Button
                autoInsertSpace={false}
                onClick={() => setReload((value) => value + 1)}
              >
                {t.migrationRecordsRetry}
              </Button>
            </>
          )}
          {!loading && !error && !forbidden && items.length === 0 && (
            <Empty description={t.migrationRecordsEmpty}>
              <Button
                autoInsertSpace={false}
                type="primary"
                onClick={() => navigate("/documents")}
              >
                {t.migrationRecordsGoDocuments}
              </Button>
            </Empty>
          )}
          {(loading || items.length > 0) && !forbidden && (
            <Table<MigrationListItem>
              rowKey="task_id"
              size="small"
              loading={loading}
              dataSource={items}
              columns={columns}
              scroll={{ x: 1080 }}
              pagination={false}
              expandable={{
                expandedRowKeys: expandedKeys,
                expandedRowRender: (item) => (
                  <MigrationBatchDetail
                    taskId={item.task_id}
                    token={token}
                    project={project}
                    messages={t}
                    navigate={navigate}
                  />
                ),
                showExpandColumn: false,
              }}
            />
          )}
          {!forbidden && (page > 1 || nextCursor) && (
            <Space>
              <Button
                autoInsertSpace={false}
                disabled={page <= 1 || loading}
                onClick={() => setCursors((previous) => previous.slice(0, -1))}
              >
                {t.migrationRecordsPrevious}
              </Button>
              <span>
                {t.migrationRecordsPage.replace("{page}", String(page))}
              </span>
              <Button
                autoInsertSpace={false}
                disabled={!nextCursor || loading}
                onClick={() => {
                  if (nextCursor)
                    setCursors((previous) => [...previous, nextCursor]);
                }}
              >
                {t.migrationRecordsNext}
              </Button>
            </Space>
          )}
        </div>
      </div>
    </div>
  );
}
