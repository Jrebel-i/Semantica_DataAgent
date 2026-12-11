import { Alert, Button, Modal, Tag } from "antd";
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
import type { Category } from "../knowledge/types";
import { hrefFor } from "../refs";

type DocumentMigrationTask = components["schemas"]["DocumentMigrationTask"];
type DocumentMigrationError = components["schemas"]["DocumentMigrationError"];
type DocumentMigrationResponse =
  components["schemas"]["DocumentMigrationResponse"];

export const MIGRATION_POLL_INTERVAL_MS = 3000;
export const MIGRATION_POLL_RETRY_DELAYS_MS = [3000, 6000, 12000, 24000, 48000];
export const MIGRATION_POLL_MAX_RETRIES = MIGRATION_POLL_RETRY_DELAYS_MS.length;
export const MIGRATION_POLL_TOTAL_TIMEOUT_MS = 10 * 60 * 1000;

export type MigrationPollPaused = "network" | "timeout";

export type MigrationResultDocument = {
  ref: string;
  path: string;
  migration_task_id?: string | null;
};

export type MigrationResultRow = {
  key: string;
  ref: string;
  path: string;
  status: "succeeded" | "failed" | "skipped";
  code?: string;
  detail?: string;
};

export function migrationStatusLabel(status: string, messages: Messages) {
  switch (status) {
    case "queued":
      return messages.documentsMigrationStatusQueued;
    case "running":
      return messages.documentsMigrationStatusRunning;
    case "completed":
      return messages.documentsMigrationStatusCompleted;
    case "completed_with_errors":
      return messages.documentsMigrationStatusCompletedWithErrors;
    case "failed":
      return messages.documentsMigrationStatusFailed;
    case "incomplete":
      return messages.documentsMigrationStatusIncomplete;
    default:
      return messages.documentsMigrationStatusUnknown.replace(
        "{status}",
        status,
      );
  }
}

export function isMigrationStatusTerminal(status: string) {
  return (
    status === "completed" ||
    status === "completed_with_errors" ||
    status === "failed" ||
    status === "incomplete"
  );
}

export function isMigrationRetryableStatus(status: string) {
  return (
    status === "completed_with_errors" ||
    status === "failed" ||
    status === "incomplete"
  );
}

export function migrationFailureMessage(
  code: string | null | undefined,
  messages: Messages,
  counts?: Record<string, number>,
) {
  const roots = counts?.roots;
  const closure = counts?.closure;
  const limit = counts?.limit;
  switch (code) {
    case "selection_too_many":
      return typeof roots === "number" && typeof limit === "number"
        ? messages.documentsMigrationFailureSelectionTooMany
            .replace("{roots}", String(roots))
            .replace("{limit}", String(limit))
        : messages.documentsMigrationFailureSelectionTooManyGeneric;
    case "closure_too_many":
      return typeof roots === "number" &&
        typeof closure === "number" &&
        typeof limit === "number"
        ? messages.documentsMigrationFailureClosureTooMany
            .replace("{roots}", String(roots))
            .replace("{closure}", String(closure))
            .replace("{limit}", String(limit))
        : messages.documentsMigrationFailureClosureTooManyGeneric;
    case "document_too_large":
      return messages.documentsMigrationFailureDocumentTooLarge;
    case "no_readable_generation":
      return messages.documentsMigrationFailureNoReadableGeneration;
    case "storage_unavailable":
      return messages.documentsMigrationFailureStorageUnavailable;
    case "model_invalid":
      return messages.documentsMigrationFailureModelInvalid;
    case "permission_denied":
      return messages.documentsMigrationFailurePermissionDenied;
    case "migration_failed":
      return messages.documentsMigrationFailureMigrationFailed;
    default:
      return messages.documentsMigrationFailureUnknown.replace(
        "{code}",
        code || "unknown",
      );
  }
}

function pathFromRef(ref: string) {
  return ref.startsWith("document:") ? ref.slice("document:".length) : ref;
}

export function migrationResultRows(
  task: DocumentMigrationTask,
  accepted: string[],
  skipped: string[],
  documents: MigrationResultDocument[],
): MigrationResultRow[] {
  const byRef = new Map(documents.map((doc) => [doc.ref, doc]));
  const failedItems = task.failed ?? [];
  const failedRefs = new Set(
    failedItems.map((item) => item.doc_ref).filter(Boolean),
  );
  const skippedRefs = new Set(skipped);
  const seen = new Set<string>();
  const rows: MigrationResultRow[] = [];
  const push = (
    row: Omit<MigrationResultRow, "key" | "path"> & { path?: string },
    key: string,
  ) => {
    if (!row.ref || seen.has(row.ref)) return;
    seen.add(row.ref);
    rows.push({
      ...row,
      key,
      path: row.path || byRef.get(row.ref)?.path || pathFromRef(row.ref),
    });
  };

  failedItems.forEach((item, index) => {
    const ref = item.doc_ref || "";
    push(
      {
        ref,
        status: "failed",
        code: item.code,
        detail: item.detail,
      },
      ref || `failed-${index}`,
    );
  });
  for (const ref of skipped) {
    if (failedRefs.has(ref)) continue;
    push({ ref, status: "skipped" }, ref);
  }
  const succeededCandidates = [
    ...accepted,
    ...documents
      .filter((doc) => doc.migration_task_id === task.task_id)
      .map((doc) => doc.ref),
  ];
  for (const ref of succeededCandidates) {
    if (failedRefs.has(ref) || skippedRefs.has(ref)) continue;
    push({ ref, status: "succeeded" }, ref);
  }
  return rows;
}

export function migrationResultCounts(
  task: DocumentMigrationTask,
  rows: MigrationResultRow[],
) {
  const succeededRows = rows.filter((row) => row.status === "succeeded").length;
  const failedRows = rows.filter((row) => row.status === "failed").length;
  const skippedRows = rows.filter((row) => row.status === "skipped").length;
  return {
    succeeded:
      typeof task.succeeded_count === "number"
        ? task.succeeded_count
        : succeededRows,
    failed:
      typeof task.failed_count === "number" ? task.failed_count : failedRows,
    skipped:
      typeof task.skipped_count === "number" ? task.skipped_count : skippedRows,
  };
}

export function migrationReceiptText(
  task: DocumentMigrationTask,
  counts: { succeeded: number; failed: number; skipped: number },
  messages: Messages,
) {
  const template =
    task.status === "completed"
      ? messages.documentsMigrationReceipt
      : messages.documentsMigrationReceiptIncomplete;
  return template
    .replace("{succeeded}", String(counts.succeeded))
    .replace("{failed}", String(counts.failed))
    .replace("{skipped}", String(counts.skipped));
}

export function migrationPointerKey(project: string, actorKey: string) {
  return `document-migration:${encodeURIComponent(actorKey)}:${project}`;
}

type MigrationPointer = {
  task_id: string;
  accepted?: string[];
  skipped?: string[];
};

function readMigrationPointer(key: string): MigrationPointer | null {
  try {
    const raw = sessionStorage.getItem(key);
    if (!raw) return null;
    try {
      const parsed = JSON.parse(raw) as
        | Partial<MigrationPointer>
        | string
        | null;
      if (typeof parsed === "string") return { task_id: parsed };
      if (parsed && typeof parsed.task_id === "string")
        return {
          task_id: parsed.task_id,
          accepted: Array.isArray(parsed.accepted) ? parsed.accepted : [],
          skipped: Array.isArray(parsed.skipped) ? parsed.skipped : [],
        };
    } catch {
      return { task_id: raw };
    }
    return { task_id: raw };
  } catch {
    return null;
  }
}

function writeMigrationPointer(key: string, pointer: MigrationPointer) {
  try {
    sessionStorage.setItem(key, JSON.stringify(pointer));
  } catch {
    /* Storage may be unavailable. */
  }
}

function removeMigrationPointer(key: string) {
  try {
    sessionStorage.removeItem(key);
  } catch {
    /* Storage may be unavailable. */
  }
}

export function useDocumentMigration({
  project,
  token,
  userId,
  messages,
  migrationRefs,
  setMigrationRefs,
  onCompleted,
}: {
  project: string;
  token: string;
  userId?: string;
  messages: Messages;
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
  const [migrationTask, setMigrationTask] =
    useState<DocumentMigrationTask | null>(null);
  const [migrationError, setMigrationError] = useState("");
  const [migrationSkipped, setMigrationSkipped] = useState<string[]>([]);
  const [migrationAccepted, setMigrationAccepted] = useState<string[]>([]);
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
  const [migrationPollAttempt, setMigrationPollAttempt] = useState(0);
  const [migrationPollPaused, setMigrationPollPaused] =
    useState<MigrationPollPaused | null>(null);
  const [migrationPollNonce, setMigrationPollNonce] = useState(0);

  const migrationScope = useRef({ project, token });
  migrationScope.current = { project, token };
  const migrationGeneration = useRef(0);
  const migrationTimer = useRef<number | undefined>(undefined);
  const migrationPreviewRequest = useRef(0);
  const onCompletedRef = useRef(onCompleted);
  onCompletedRef.current = onCompleted;
  const pointerKey = migrationPointerKey(project, userId || token);
  const fallbackPointerKey = migrationPointerKey(project, token);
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
    setMigrationAccepted([]);
    setMigrationListOpen(false);
    setMigrationTaskId(null);
    setMigrationPollAttempt(0);
    setMigrationPollPaused(null);
    return () => {
      window.clearTimeout(migrationTimer.current);
      if (migrationGeneration.current === generation)
        migrationGeneration.current++;
    };
  }, [project, token]);

  useEffect(() => {
    const pointer =
      readMigrationPointer(pointerKey) ??
      (userId ? readMigrationPointer(fallbackPointerKey) : null);
    if (!pointer) return;
    if (pointerKey !== fallbackPointerKey)
      writeMigrationPointer(pointerKey, pointer);
    setMigrationAccepted(pointer.accepted ?? []);
    setMigrationSkipped(pointer.skipped ?? []);
    setMigrationTaskId(pointer.task_id);
    setMigrationPollAttempt(0);
    setMigrationPollPaused(null);
  }, [fallbackPointerKey, pointerKey, userId]);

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
    setMigrationAccepted([]);
    setMigrationTask(null);
    setMigrationPollAttempt(0);
    setMigrationPollPaused(null);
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
        const error: Partial<DocumentMigrationError> | null = await response
          .json()
          .catch(() => null);
        if (error?.code) {
          const message = migrationFailureMessage(
            error.code,
            messages,
            error.counts,
          );
          throw new Error(
            error.code === "document_too_large" && error.detail
              ? `${message} (${error.detail})`
              : message,
          );
        }
        throw new Error(
          messages.documentsMigrationSubmitFailed.replace(
            "{status}",
            String(response.status),
          ),
        );
      }
      const result: DocumentMigrationResponse = await response.json();
      if (!valid()) return;
      const accepted = Array.isArray(result.accepted) ? result.accepted : [];
      const skipped = Array.isArray(result.skipped) ? result.skipped : [];
      setMigrationSkipped(skipped);
      setMigrationAccepted(accepted);
      setMigrationRefs((previous) =>
        previous.filter((ref) => !submitted.includes(ref)),
      );
      writeMigrationPointer(pointerKey, {
        task_id: result.task_id,
        accepted,
        skipped,
      });
      setMigrationTaskId(result.task_id);
    } catch (error) {
      if (!valid()) return;
      setMigrationError(
        error instanceof Error
          ? error.message
          : messages.documentsMigrationSubmitFailed.replace(
              "{status}",
              "unknown",
            ),
      );
      setMigrationBusy(false);
    }
  };

  useEffect(() => {
    if (!migrationTaskId) return;
    const key = pointerKey;
    const pointer = readMigrationPointer(key);
    if (!pointer || pointer.task_id !== migrationTaskId) return;
    const taskId = migrationTaskId;
    let active = true;
    let finished = false;
    let attempt = 0;
    const base = `/api/v1/projects/${encodeURIComponent(project)}/migrate-documents`;
    setMigrationBusy(true);
    setMigrationPollPaused(null);
    setMigrationPollAttempt(0);
    const totalTimer = window.setTimeout(() => {
      if (!active || finished) return;
      finished = true;
      window.clearTimeout(migrationTimer.current);
      setMigrationPollAttempt(0);
      setMigrationPollPaused("timeout");
      setMigrationBusy(false);
    }, MIGRATION_POLL_TOTAL_TIMEOUT_MS);
    const schedule = (delay: number) => {
      migrationTimer.current = window.setTimeout(() => {
        void poll();
      }, delay);
    };
    async function poll() {
      if (!active || finished) return;
      try {
        const response = await fetch(`${base}/${encodeURIComponent(taskId)}`, {
          headers: { Authorization: `Bearer ${token}` },
        });
        if (!active || finished) return;
        if (response.status === 404) {
          finished = true;
          window.clearTimeout(totalTimer);
          removeMigrationPointer(key);
          setMigrationTaskId(null);
          setMigrationError(messages.documentsMigrationTaskNotFound);
          setMigrationBusy(false);
          return;
        }
        if (!response.ok) {
          if (
            !(
              response.status >= 500 ||
              response.status === 408 ||
              response.status === 429
            )
          ) {
            finished = true;
            window.clearTimeout(totalTimer);
            setMigrationError(messages.documentsMigrationPollFailed);
            setMigrationBusy(false);
            return;
          }
          throw new Error(`poll ${response.status}`);
        }
        const task: DocumentMigrationTask = await response.json();
        if (!active || finished) return;
        attempt = 0;
        setMigrationPollAttempt(0);
        setMigrationError("");
        setMigrationTask(task);
        if (!isMigrationStatusTerminal(task.status)) {
          schedule(MIGRATION_POLL_INTERVAL_MS);
          return;
        }
        finished = true;
        window.clearTimeout(totalTimer);
        removeMigrationPointer(key);
        setMigrationTaskId(null);
        setMigrationBusy(false);
        setMigrationPollPaused(null);
        onCompletedRef.current();
      } catch {
        if (!active || finished) return;
        if (attempt >= MIGRATION_POLL_MAX_RETRIES) {
          finished = true;
          window.clearTimeout(totalTimer);
          setMigrationPollAttempt(0);
          setMigrationPollPaused("network");
          setMigrationBusy(false);
          return;
        }
        schedule(MIGRATION_POLL_RETRY_DELAYS_MS[attempt]);
        attempt += 1;
        setMigrationPollAttempt(attempt);
      }
    }
    void poll();
    return () => {
      active = false;
      window.clearTimeout(migrationTimer.current);
      window.clearTimeout(totalTimer);
    };
  }, [
    messages,
    migrationPollNonce,
    migrationTaskId,
    pointerKey,
    project,
    token,
  ]);

  const retryMigration = async (taskId: string) => {
    if (migrationBusy) return;
    const generation = migrationGeneration.current;
    const retryRefs = (migrationTask?.failed ?? [])
      .map((item) => item.doc_ref)
      .filter(Boolean);
    setMigrationError("");
    setMigrationPollPaused(null);
    setMigrationPollAttempt(0);
    setMigrationBusy(true);
    try {
      const response = await fetch(
        `/api/v1/projects/${encodeURIComponent(project)}/migrate-documents/${encodeURIComponent(taskId)}/retry`,
        {
          method: "POST",
          headers: { Authorization: `Bearer ${token}` },
        },
      );
      const result:
        | (Partial<DocumentMigrationError> & { task_id?: string })
        | null = await response.json().catch(() => null);
      if (!response.ok) {
        throw new Error(
          result?.code
            ? migrationFailureMessage(result.code, messages, result.counts)
            : messages.documentsMigrationRetryError,
        );
      }
      if (generation !== migrationGeneration.current) return;
      if (!result?.task_id)
        throw new Error(messages.documentsMigrationRetryError);
      setMigrationTask(null);
      setMigrationAccepted(retryRefs);
      setMigrationSkipped([]);
      setMigrationListOpen(false);
      writeMigrationPointer(pointerKey, {
        task_id: result.task_id,
        accepted: retryRefs,
        skipped: [],
      });
      setMigrationTaskId(result.task_id);
    } catch (error) {
      if (generation === migrationGeneration.current) {
        setMigrationError(
          error instanceof Error
            ? error.message
            : messages.documentsMigrationRetryError,
        );
        setMigrationBusy(false);
      }
    }
  };

  const openMigrationTask = (taskId: string) => {
    setMigrationListOpen(false);
    setMigrationError("");
    setMigrationTask(null);
    setMigrationPollPaused(null);
    setMigrationPollAttempt(0);
    const pointer = readMigrationPointer(pointerKey);
    if (!pointer || pointer.task_id !== taskId) {
      setMigrationAccepted([]);
      setMigrationSkipped([]);
      writeMigrationPointer(pointerKey, { task_id: taskId });
    } else {
      setMigrationAccepted(pointer.accepted ?? []);
      setMigrationSkipped(pointer.skipped ?? []);
    }
    setMigrationTaskId(taskId);
  };

  const continuePolling = () => {
    setMigrationError("");
    setMigrationPollPaused(null);
    setMigrationPollAttempt(0);
    setMigrationPollNonce((value) => value + 1);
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
    migrationAccepted,
    migrationTask,
    migrationPollAttempt,
    migrationPollPaused,
    continuePolling,
    setMigrationRefs,
  };
}

export type SelectedMigrationDocument = {
  ref: string;
  name: string;
  category: string;
};

export function MigrationTaskResults({
  task,
  accepted,
  skipped,
  documents,
  messages: t,
  project,
  onOpenDocument,
  onRetry,
  retryDisabled,
}: {
  task: DocumentMigrationTask;
  accepted: string[];
  skipped: string[];
  documents: MigrationResultDocument[];
  messages: Messages;
  project: string;
  onOpenDocument?: (ref: string) => void;
  onRetry?: () => void;
  retryDisabled?: boolean;
}) {
  const [detailsOpen, setDetailsOpen] = useState(false);
  useEffect(() => setDetailsOpen(false), [task.task_id]);
  const rows = useMemo(
    () => migrationResultRows(task, accepted, skipped, documents),
    [accepted, documents, skipped, task],
  );
  const counts = useMemo(() => migrationResultCounts(task, rows), [rows, task]);
  const receipt = migrationReceiptText(task, counts, t);
  const total = counts.succeeded + counts.failed + counts.skipped;
  const roots = task.counts?.roots;
  const closure = task.counts?.closure;
  const showMissingSuccess =
    counts.succeeded > 0 && rows.every((row) => row.status !== "succeeded");
  const alertType =
    task.status === "completed"
      ? "success"
      : task.status === "completed_with_errors"
        ? "warning"
        : "error";
  return (
    <div className="documents-migration-results" data-task={task.task_id}>
      <Alert type={alertType} title={receipt} showIcon />
      <div>
        <Button
          type="link"
          aria-expanded={detailsOpen}
          onClick={() => setDetailsOpen((open) => !open)}
        >
          {detailsOpen
            ? t.documentsMigrationHideDetails
            : t.documentsMigrationViewDetails}
        </Button>
        {isMigrationRetryableStatus(task.status) && onRetry && (
          <Button disabled={retryDisabled} onClick={onRetry}>
            {t.documentsMigrationRetry}
          </Button>
        )}
      </div>
      {detailsOpen && (
        <div role="region" aria-label={t.documentsMigrationDetails}>
          <p>
            {t.documentsMigrationDetailSummary
              .replace("{total}", String(total))
              .replace("{obligations}", String(task.obligations_created))}
          </p>
          {typeof roots === "number" && typeof closure === "number" && (
            <p>
              {t.documentsMigrationDetailCounts
                .replace("{roots}", String(roots))
                .replace("{closure}", String(closure))}
            </p>
          )}
          {task.status !== "completed" && (
            <p>{t.documentsMigrationTaskErrorHint}</p>
          )}
          {task.status !== "completed" && task.error && (
            <details>
              <summary>{t.documentsMigrationRawDetail}</summary>
              <code>{task.error}</code>
            </details>
          )}
          {showMissingSuccess && (
            <p>{t.documentsMigrationDetailMissingSuccess}</p>
          )}
          {total > 0 && rows.length < total && (
            <p>{t.documentsMigrationDetailPartial}</p>
          )}
          {rows.length > 0 && (
            <ul>
              {rows.map((row) => {
                const label = row.path || row.ref;
                const href =
                  row.status === "succeeded"
                    ? hrefFor(row.ref, { project })
                    : null;
                return (
                  <li key={row.key} data-status={row.status}>
                    <Tag
                      color={
                        row.status === "succeeded"
                          ? "green"
                          : row.status === "failed"
                            ? "red"
                            : undefined
                      }
                    >
                      {row.status === "succeeded"
                        ? t.documentsMigrationResultSucceeded
                        : row.status === "failed"
                          ? t.documentsMigrationResultFailed
                          : t.documentsMigrationResultSkipped}
                    </Tag>{" "}
                    {href ? (
                      <a
                        href={href}
                        aria-label={t.documentsMigrationOpenDocument.replace(
                          "{path}",
                          label,
                        )}
                        onClick={(event) => {
                          if (!onOpenDocument) return;
                          event.preventDefault();
                          onOpenDocument(row.ref);
                        }}
                      >
                        {label}
                      </a>
                    ) : (
                      <span>{label}</span>
                    )}
                    {row.status === "failed" && (
                      <div>
                        <span>{migrationFailureMessage(row.code, t)}</span>
                        {row.detail && row.detail !== row.ref && (
                          <details>
                            <summary>{t.documentsMigrationRawDetail}</summary>
                            <code>{row.detail}</code>
                          </details>
                        )}
                      </div>
                    )}
                    {row.status === "skipped" && (
                      <div>
                        {t.documentsSkippedReason.replace("{document}", label)}
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}

export function MigrationBar({
  token,
  messages: t,
  project,
  categories,
  migration,
  selectedDocuments,
  canMigrate,
  blockedReason,
  onOpenDocument,
}: {
  token: string;
  messages: Messages;
  project: string;
  categories: Category[];
  migration: ReturnType<typeof useDocumentMigration>;
  selectedDocuments: SelectedMigrationDocument[];
  canMigrate: boolean;
  blockedReason?: string;
  onOpenDocument?: (ref: string) => void;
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
    migrationAccepted,
    migrationTask,
    migrationPollAttempt,
    migrationPollPaused,
    continuePolling,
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
  const migrationDocuments = useMemo<MigrationResultDocument[]>(
    () =>
      categories.flatMap((category) =>
        category.documents.map((doc) => ({
          ref: doc.ref,
          path: doc.path,
          migration_task_id: doc.migration_task_id,
        })),
      ),
    [categories],
  );
  const removeSelected = (ref: string) => {
    setMigrationRefs((previous) => previous.filter((item) => item !== ref));
  };
  const terminal = migrationTask
    ? isMigrationStatusTerminal(migrationTask.status)
    : false;
  const retryingMessage = t.documentsMigrationPollRetrying
    .replace("{attempt}", String(migrationPollAttempt))
    .replace("{max}", String(MIGRATION_POLL_MAX_RETRIES));
  return (
    <>
      {(migrationError ||
        migrationPollPaused ||
        migrationPollAttempt > 0 ||
        migrationSkipped.length > 0 ||
        migrationTask ||
        migrationBusy) && (
        <div className="documents-migration-results">
          {migrationError && <Alert type="error" title={migrationError} />}
          {migrationPollPaused && (
            <Alert
              type={migrationPollPaused === "timeout" ? "info" : "warning"}
              title={
                migrationPollPaused === "timeout"
                  ? t.documentsMigrationPollTimedOut
                  : t.documentsMigrationPollPaused
              }
              description={
                <Button onClick={continuePolling}>
                  {t.documentsMigrationContinuePolling}
                </Button>
              }
            />
          )}
          {migrationSkipped.length > 0 && !migrationTask && (
            <Alert
              type="warning"
              title={t.documentsSkipped}
              description={
                <ul>
                  {migrationSkipped.map((item, index) => (
                    <li key={index}>
                      {t.documentsSkippedReason.replace("{document}", item)}
                    </li>
                  ))}
                </ul>
              }
            />
          )}
          {migrationTask && !terminal && (
            <p role="status">
              {t.documentsMigrationStatus.replace(
                "{status}",
                migrationStatusLabel(migrationTask.status, t),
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
          {migrationTask && !terminal && migrationPollAttempt > 0 && (
            <p role="status">{retryingMessage}</p>
          )}
          {migrationTask && terminal && (
            <MigrationTaskResults
              task={migrationTask}
              accepted={migrationAccepted}
              skipped={migrationSkipped}
              documents={migrationDocuments}
              messages={t}
              project={project}
              onOpenDocument={onOpenDocument}
              onRetry={() => void retryMigration(migrationTask.task_id)}
              retryDisabled={migrationBusy}
            />
          )}
          {migrationTask?.snapshot_id && !migrationBusy && (
            <DocumentTaskSnapshot
              snapshotId={migrationTask.snapshot_id}
              token={token}
            />
          )}
          {migrationBusy && !migrationTask && (
            <p role="status">
              {migrationPollAttempt > 0
                ? retryingMessage
                : t.documentsMigrationSubmitting}
            </p>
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
                  · {migrationStatusLabel(item.status, t)} · {item.processed}/
                  {item.total} · {t.documentsMigrationFailures}:{" "}
                  {item.failed_count}
                  {isMigrationRetryableStatus(item.status) && (
                    <Button
                      disabled={migrationBusy}
                      onClick={() => void retryMigration(item.task_id)}
                    >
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
