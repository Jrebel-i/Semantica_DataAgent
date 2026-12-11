import { Alert, Button, Modal } from "antd";
import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type Dispatch,
  type SetStateAction,
} from "react";
import type { components } from "../api";
import { DocumentTaskSnapshot } from "../app/DocumentTaskSnapshot";
import type { Messages } from "../i18n";

export function useDocumentMigration({
  project,
  token,
  migrationRefs,
  setMigrationRefs,
  onCompleted,
}: {
  project: string;
  token: string;
  migrationRefs: string[];
  setMigrationRefs: Dispatch<SetStateAction<string[]>>;
  onCompleted: () => void;
}) {
  const [migrationConfirm, setMigrationConfirm] = useState(false);
  const [migrationConfirmRefs, setMigrationConfirmRefs] = useState<string[]>(
    [],
  );
  const [migrationPreview, setMigrationPreview] = useState<
    components["schemas"]["DocumentMigrationPreview"] | null
  >(null);
  const [migrationPreviewLoading, setMigrationPreviewLoading] = useState(false);
  const [migrationPreviewFailed, setMigrationPreviewFailed] = useState(false);
  const [migrationBusy, setMigrationBusy] = useState(false);
  const [migrationTask, setMigrationTask] = useState<
    components["schemas"]["DocumentMigrationTask"] | null
  >(null);
  const [migrationError, setMigrationError] = useState("");
  const [migrationSkipped, setMigrationSkipped] = useState<string[]>([]);
  const [migrationTaskId, setMigrationTaskId] = useState<string | null>(null);
  const [migrationListOpen, setMigrationListOpen] = useState(false);
  const [migrationList, setMigrationList] = useState<
    Array<{
      task_id: string;
      status: string;
      processed: number;
      total: number;
      failed_count: number;
    }>
  >([]);
  const [migrationListError, setMigrationListError] = useState(false);

  const migrationScope = useRef({ project, token });
  migrationScope.current = { project, token };
  const migrationGeneration = useRef(0);
  const migrationTimer = useRef<number | undefined>(undefined);
  const migrationPreviewRequest = useRef(0);
  useEffect(() => {
    const generation = ++migrationGeneration.current;
    setMigrationRefs([]);
    setMigrationConfirm(false);
    setMigrationConfirmRefs([]);
    setMigrationPreview(null);
    setMigrationPreviewLoading(false);
    setMigrationPreviewFailed(false);
    setMigrationBusy(false);
    setMigrationTask(null);
    setMigrationError("");
    setMigrationSkipped([]);
    setMigrationListOpen(false);
    setMigrationTaskId(sessionStorage.getItem(`document-migration:${project}`));
    return () => {
      window.clearTimeout(migrationTimer.current);
      if (migrationGeneration.current === generation)
        migrationGeneration.current++;
    };
  }, [project, token]);
  const startMigration = async (refs: string[] = migrationConfirmRefs) => {
    const submitted = refs;
    if (submitted.length === 0) return;
    const generation = migrationGeneration.current;
    const scope = { project, token };
    const valid = () =>
      generation === migrationGeneration.current &&
      migrationScope.current.project === scope.project &&
      migrationScope.current.token === scope.token;
    const base = `/api/v1/projects/${encodeURIComponent(project)}/migrate-documents`;
    setMigrationConfirm(false);
    setMigrationConfirmRefs([]);
    setMigrationPreview(null);
    setMigrationPreviewFailed(false);
    setMigrationBusy(true);
    setMigrationError("");
    setMigrationSkipped([]);
    setMigrationTask(null);
    try {
      const response = await fetch(base, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ document_refs: submitted }),
      });
      if (!valid()) return;
      if (!response.ok) {
        const error: Partial<
          components["schemas"]["DocumentMigrationError"]
        > | null = await response.json().catch(() => null);
        const { roots, closure, limit } = error?.counts ?? {};
        const detail = typeof error?.detail === "string" ? error.detail : "";
        switch (error?.code) {
          case "selection_too_many":
            if (typeof roots === "number" && typeof limit === "number")
              throw new Error(`已选 ${roots} 篇，超过上限 ${limit} 篇`);
            break;
          case "closure_too_many":
            if (
              typeof roots === "number" &&
              typeof closure === "number" &&
              typeof limit === "number"
            )
              throw new Error(
                `选择 ${roots} 篇，引用闭包带入 ${closure} 篇，合计超过上限 ${limit}`,
              );
            break;
          case "document_too_large":
            if (detail)
              throw new Error(`文档 ${detail} 超过单篇上限，请拆分后再迁移`);
            break;
          case "no_readable_generation":
            throw new Error("当前没有可读的知识代，请先完成构建");
          case "storage_unavailable":
            throw new Error("存储不可用，请稍后重试");
          case "permission_denied":
            throw new Error("无迁移权限");
        }
        throw new Error(
          detail
            ? `迁移提交失败：${detail}`
            : `迁移提交失败 (${response.status})`,
        );
      }
      const result: components["schemas"]["DocumentMigrationResponse"] =
        await response.json();
      if (!valid()) return;
      setMigrationSkipped(result.skipped);
      setMigrationRefs((previous) =>
        previous.filter((ref) => !submitted.includes(ref)),
      );
      sessionStorage.setItem(`document-migration:${project}`, result.task_id);
      setMigrationTaskId(result.task_id);
    } catch (error) {
      if (!valid()) return;
      setMigrationError(
        error instanceof Error ? error.message : "迁移提交失败",
      );
      setMigrationBusy(false);
    }
  };

  useEffect(() => {
    if (
      !migrationTaskId ||
      sessionStorage.getItem(`document-migration:${project}`) !==
        migrationTaskId
    )
      return;
    let active = true;
    const key = `document-migration:${project}`;
    const base = `/api/v1/projects/${encodeURIComponent(project)}/migrate-documents`;
    setMigrationBusy(true);
    const poll = async () => {
      try {
        const response = await fetch(
          `${base}/${encodeURIComponent(migrationTaskId)}`,
          {
            headers: { Authorization: `Bearer ${token}` },
          },
        );
        if (!response.ok)
          throw new Error(`任务状态查询失败 (${response.status})`);
        const task: components["schemas"]["DocumentMigrationTask"] =
          await response.json();
        if (!active) return;
        setMigrationTask(task);
        if (task.status !== "running" && (task.status as string) !== "queued") {
          sessionStorage.removeItem(key);
          setMigrationTaskId(null);
          setMigrationBusy(false);
          if (
            task.status !== "completed" &&
            task.status !== "completed_with_errors"
          )
            setMigrationError(task.error || "迁移未完成");
          onCompleted();
          return;
        }
        migrationTimer.current = window.setTimeout(poll, 3000);
      } catch (error) {
        if (!active) return;
        setMigrationError(
          error instanceof Error ? error.message : "任务状态查询失败",
        );
        setMigrationBusy(false);
      }
    };
    void poll();
    return () => {
      active = false;
      window.clearTimeout(migrationTimer.current);
    };
  }, [project, token, migrationTaskId, onCompleted]);

  const retryMigration = async (taskId: string) => {
    const generation = migrationGeneration.current;
    setMigrationError("");
    try {
      const response = await fetch(
        `/api/v1/projects/${encodeURIComponent(project)}/migrate-documents/${encodeURIComponent(taskId)}/retry`,
        {
          method: "POST",
          headers: { Authorization: `Bearer ${token}` },
        },
      );
      const result = await response.json();
      if (!response.ok)
        throw new Error(result.detail || `Retry failed (${response.status})`);
      if (generation !== migrationGeneration.current) return;
      setMigrationTask(null);
      setMigrationListOpen(false);
      sessionStorage.setItem(`document-migration:${project}`, result.task_id);
      setMigrationTaskId(result.task_id);
    } catch (error) {
      if (generation === migrationGeneration.current)
        setMigrationError(
          error instanceof Error ? error.message : "Retry failed",
        );
    }
  };

  const openMigrationTask = (taskId: string) => {
    setMigrationListOpen(false);
    setMigrationError("");
    sessionStorage.setItem(`document-migration:${project}`, taskId);
    setMigrationTaskId(taskId);
  };

  const showMigrationList = async () => {
    const generation = migrationGeneration.current;
    setMigrationListOpen(true);
    setMigrationListError(false);
    try {
      const response = await fetch(
        `/api/v1/projects/${encodeURIComponent(project)}/migrate-documents`,
        {
          headers: { Authorization: `Bearer ${token}` },
        },
      );
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (generation === migrationGeneration.current)
        setMigrationList(data.items);
    } catch {
      if (generation === migrationGeneration.current)
        setMigrationListError(true);
    }
  };

  const loadMigrationPreview = async (refs: string[]) => {
    const request = ++migrationPreviewRequest.current;
    const generation = migrationGeneration.current;
    setMigrationPreview(null);
    setMigrationPreviewFailed(false);
    setMigrationPreviewLoading(true);
    try {
      const response = await fetch(
        `/api/v1/projects/${encodeURIComponent(project)}/migrate-documents/preview`,
        {
          method: "POST",
          headers: {
            Authorization: `Bearer ${token}`,
            "Content-Type": "application/json",
          },
          body: JSON.stringify({ document_refs: refs }),
        },
      );
      if (
        request !== migrationPreviewRequest.current ||
        generation !== migrationGeneration.current
      )
        return;
      if (!response.ok) throw new Error();
      const preview = (await response.json()) as
        | components["schemas"]["DocumentMigrationPreview"]
        | null;
      if (
        request !== migrationPreviewRequest.current ||
        generation !== migrationGeneration.current
      )
        return;
      if (
        !preview ||
        !Array.isArray(preview.selected) ||
        !Array.isArray(preview.closure) ||
        !Array.isArray(preview.excluded_frozen)
      )
        throw new Error();
      setMigrationPreview(preview);
    } catch {
      if (
        request === migrationPreviewRequest.current &&
        generation === migrationGeneration.current
      )
        setMigrationPreviewFailed(true);
    } finally {
      if (
        request === migrationPreviewRequest.current &&
        generation === migrationGeneration.current
      )
        setMigrationPreviewLoading(false);
    }
  };

  const openMigrationConfirm = (refs: string[], withPreview = true) => {
    if (refs.length === 0) return;
    setMigrationConfirmRefs(refs);
    setMigrationConfirm(true);
    setMigrationPreview(null);
    setMigrationPreviewFailed(false);
    setMigrationPreviewLoading(false);
    if (withPreview) void loadMigrationPreview(refs);
  };

  const closeMigrationConfirm = () => {
    migrationPreviewRequest.current += 1;
    setMigrationConfirm(false);
    setMigrationConfirmRefs([]);
    setMigrationPreview(null);
    setMigrationPreviewLoading(false);
    setMigrationPreviewFailed(false);
  };

  return {
    migrationRefs,
    migrationBusy,
    migrationConfirm,
    setMigrationConfirm,
    migrationConfirmRefs,
    migrationPreview,
    migrationPreviewLoading,
    migrationPreviewFailed,
    openMigrationConfirm,
    closeMigrationConfirm,
    requestMigration: openMigrationConfirm,
    migrationListOpen,
    setMigrationListOpen,
    migrationListError,
    migrationList,
    openMigrationTask,
    showMigrationList,
    startMigration,
    retryMigration,
    migrationError,
    migrationSkipped,
    migrationTask,
    setMigrationRefs,
  };
}

export type SelectedMigrationDocument = {
  ref: string;
  name: string;
  category: string;
};

export function MigrationBar({
  token,
  messages: t,
  migration,
  selectedDocuments,
  canMigrate,
  blockedReason,
}: {
  token: string;
  messages: Messages;
  migration: ReturnType<typeof useDocumentMigration>;
  selectedDocuments: SelectedMigrationDocument[];
  canMigrate: boolean;
  blockedReason?: string;
}) {
  const {
    migrationRefs,
    migrationBusy,
    migrationConfirm,
    migrationPreview,
    migrationPreviewLoading,
    migrationPreviewFailed,
    openMigrationConfirm,
    closeMigrationConfirm,
    migrationListOpen,
    setMigrationListOpen,
    migrationListError,
    migrationList,
    openMigrationTask,
    showMigrationList,
    startMigration,
    retryMigration,
    migrationError,
    migrationSkipped,
    migrationTask,
    setMigrationRefs,
  } = migration;
  const [selectionOpen, setSelectionOpen] = useState(false);
  useEffect(() => {
    if (migrationRefs.length === 0) setSelectionOpen(false);
  }, [migrationRefs.length]);
  const selectionGroups = useMemo(() => {
    const groups = new Map<string, SelectedMigrationDocument[]>();
    for (const doc of selectedDocuments) {
      const key = doc.category || t.documentsUncategorized;
      const bucket = groups.get(key);
      if (bucket) bucket.push(doc);
      else groups.set(key, [doc]);
    }
    return Array.from(groups.entries());
  }, [selectedDocuments, t.documentsUncategorized]);
  const removeSelected = (ref: string) => {
    setMigrationRefs((previous) => previous.filter((item) => item !== ref));
  };
  return (
    <>
      {(migrationError ||
        migrationSkipped.length > 0 ||
        migrationTask ||
        migrationBusy) && (
        <div className="documents-migration-results">
          {migrationError && <Alert type="error" title={migrationError} />}
          {migrationSkipped.length > 0 && (
            <Alert
              type="warning"
              title={t.documentsSkipped}
              description={
                <ul>
                  {migrationSkipped.map((item, index) => (
                    <li key={index}>
                      {typeof item === "string"
                        ? t.documentsSkippedReason.replace("{document}", item)
                        : JSON.stringify(item)}
                    </li>
                  ))}
                </ul>
              }
            />
          )}
          {migrationTask && (
            <p role="status">
              {t.documentsMigrationStatus.replace(
                "{status}",
                migrationTask.status,
              )}{" "}
              · {migrationTask.progress.processed}/
              {migrationTask.progress.total}
              {migrationTask.truncated
                ? ` · ${t.documentsMigrationTruncated}`
                : ""}
              {migrationTask.snapshot_id
                ? ` · ${t.documentsMigrationSnapshot.replace("{snapshot}", migrationTask.snapshot_id)}`
                : ""}
            </p>
          )}
          {migrationTask && (migrationTask.failed?.length ?? 0) > 0 && (
            <div>
              <strong>{t.documentsMigrationFailures}</strong>
              <ul>
                {migrationTask.failed.map((item, index) => (
                  <li key={index}>
                    {item.doc_ref} · {item.code} · {item.detail}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {migrationTask?.status === "completed_with_errors" &&
            !migrationBusy && (
              <Button
                onClick={() => void retryMigration(migrationTask.task_id)}
              >
                {t.documentsMigrationRetry}
              </Button>
            )}
          {migrationTask?.snapshot_id && !migrationBusy && (
            <DocumentTaskSnapshot
              snapshotId={migrationTask.snapshot_id}
              token={token}
            />
          )}
          {migrationBusy && !migrationTask && (
            <p role="status">{t.documentsMigrationSubmitting}</p>
          )}
        </div>
      )}
      {selectionOpen && migrationRefs.length > 0 && (
        <div
          className="documents-migration-results"
          role="region"
          aria-label={t.documentsSelectionPanel}
        >
          {selectionGroups.map(([category, docs]) => (
            <div key={category}>
              <strong>{category}</strong>
              <ul>
                {docs.map((doc) => (
                  <li key={doc.ref}>
                    <span>{doc.name}</span>{" "}
                    <Button
                      type="link"
                      size="small"
                      aria-label={t.documentsRemoveSelected.replace(
                        "{name}",
                        doc.name,
                      )}
                      onClick={() => removeSelected(doc.ref)}
                    >
                      {t.documentsRemove}
                    </Button>
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </div>
      )}
      <div className="documents-migrate">
        {migrationRefs.length > 0 ? (
          <Button
            type="link"
            aria-expanded={selectionOpen}
            onClick={() => setSelectionOpen((open) => !open)}
          >
            {t.documentsSelected.replace(
              "{count}",
              String(migrationRefs.length),
            )}
          </Button>
        ) : (
          <span>
            {t.documentsSelected.replace(
              "{count}",
              String(migrationRefs.length),
            )}
          </span>
        )}
        <Button
          type="primary"
          disabled={!canMigrate || migrationBusy || migrationRefs.length === 0}
          onClick={() => openMigrationConfirm(migrationRefs)}
        >
          {t.documentsMigrate}
        </Button>
        {migrationRefs.length > 0 && (
          <Button
            autoInsertSpace={false}
            disabled={migrationBusy}
            onClick={() => setMigrationRefs([])}
          >
            {t.documentsClearSelection}
          </Button>
        )}
        <Button onClick={() => void showMigrationList()}>
          {t.documentsMigrationTasks}
        </Button>
        <Modal
          title={t.documentsMigrationTasks}
          open={migrationListOpen}
          onCancel={() => setMigrationListOpen(false)}
          footer={null}
        >
          {migrationListError ? (
            <p>{t.documentsMigrationTasksError}</p>
          ) : migrationList.length === 0 ? (
            <p>{t.documentsMigrationTasksEmpty}</p>
          ) : (
            <ul>
              {migrationList.map((item) => (
                <li key={item.task_id}>
                  <Button
                    type="link"
                    onClick={() => openMigrationTask(item.task_id)}
                  >
                    {item.task_id}
                  </Button>{" "}
                  · {item.status} · {item.processed}/{item.total} ·{" "}
                  {t.documentsMigrationFailures}: {item.failed_count}
                  {item.status === "completed_with_errors" && (
                    <Button onClick={() => void retryMigration(item.task_id)}>
                      {t.documentsMigrationRetry}
                    </Button>
                  )}
                </li>
              ))}
            </ul>
          )}
        </Modal>
        <Modal
          title={t.documentsMigrateTitle}
          open={migrationConfirm}
          onOk={() => void startMigration()}
          onCancel={closeMigrationConfirm}
          okText={t.documentsMigrateConfirm}
          cancelText={t.cancel}
          okButtonProps={{ disabled: !canMigrate }}
        >
          {migrationPreviewLoading && (
            <p role="status">{t.documentsMigratePreviewLoading}</p>
          )}
          {migrationPreview && (
            <div>
              <p>
                <strong>
                  {t.documentsMigratePreviewTitle.replace(
                    "{count}",
                    String(
                      migrationPreview.selected.length +
                        migrationPreview.closure.length,
                    ),
                  )}
                </strong>
              </p>
              <p>
                {t.documentsMigratePreviewSelected.replace(
                  "{count}",
                  String(migrationPreview.selected.length),
                )}
              </p>
              <details>
                <summary>
                  {t.documentsMigratePreviewClosure.replace(
                    "{count}",
                    String(migrationPreview.closure.length),
                  )}
                </summary>
                <ul>
                  {migrationPreview.closure.map((ref) => (
                    <li key={ref}>{ref}</li>
                  ))}
                </ul>
              </details>
              {migrationPreview.estimated_obligations !== null && (
                <p>
                  {t.documentsMigratePreviewEstimate.replace(
                    "{count}",
                    String(migrationPreview.estimated_obligations),
                  )}
                </p>
              )}
              {migrationPreview.excluded_frozen.length > 0 && (
                <Alert
                  type="warning"
                  title={t.documentsMigratePreviewExcluded.replace(
                    "{count}",
                    String(migrationPreview.excluded_frozen.length),
                  )}
                  description={
                    <ul>
                      {migrationPreview.excluded_frozen.map((ref) => (
                        <li key={ref}>{ref}</li>
                      ))}
                    </ul>
                  }
                />
              )}
              {migrationPreview.truncated && (
                <p>{t.documentsMigratePreviewTruncated}</p>
              )}
            </div>
          )}
          {migrationPreviewFailed && (
            <Alert
              type="warning"
              title={t.documentsMigratePreviewUnavailable}
            />
          )}
          <p>{t.documentsMigrateDescription}</p>
        </Modal>
        {blockedReason && (
          <small className="zone-frozen-reason">{blockedReason}</small>
        )}
        <small>{t.documentsMigrateHint}</small>
      </div>
    </>
  );
}
