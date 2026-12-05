import { useEffect, useState } from "react";
import type { components } from "./api";
import type { Messages } from "./i18n";

type Job = components["schemas"]["JobView"];
type SourceStatus = components["schemas"]["ProjectSourceStatus"];
const PAGE_SIZE = 200;
const LONG_PENDING_MS = 60_000;
const terminal = new Set<Job["status"]>(["succeeded", "failed", "skipped"]);

export function UploadProgress({
  commit,
  paths,
  truncated,
  project,
  token,
  status,
  autoBuild,
  t,
}: {
  commit: string;
  paths: string[];
  truncated: boolean;
  project: string;
  token: string;
  status: SourceStatus | null;
  autoBuild: boolean | null;
  t: Messages;
}) {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [unavailable, setUnavailable] = useState(false);
  const [longPending, setLongPending] = useState(false);

  useEffect(() => {
    const timer = window.setTimeout(
      () => setLongPending(true),
      LONG_PENDING_MS,
    );
    return () => window.clearTimeout(timer);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let timer: number | undefined;

    async function poll() {
      try {
        const expected = new Set(paths);
        const matched: Job[] = [];
        const params = new URLSearchParams({
          project,
          limit: String(PAGE_SIZE),
        });
        for (;;) {
          const response = await fetch(
            `/api/v1/documents/extraction-jobs?${params}`,
            {
              signal: controller.signal,
              headers: { Authorization: `Bearer ${token}` },
            },
          );
          if (!response.ok) throw new Error("extraction status request failed");
          const page: Job[] = await response.json();
          const uploadJobs = page.filter((job) => job.source_commit === commit);
          matched.push(
            ...uploadJobs.filter(
              (job) => truncated || expected.has(job.doc_path),
            ),
          );
          const last = page.at(-1);
          if (
            page.length < PAGE_SIZE ||
            !last ||
            (matched.length && last.source_commit !== commit)
          )
            break;
          params.set("before", String(last.id));
        }
        if (controller.signal.aborted) return;
        setJobs(matched);
        setUnavailable(false);
        const complete =
          matched.length > 0 &&
          (truncated ||
            paths.every((path) =>
              matched.some((job) => job.doc_path === path),
            )) &&
          matched.every((job) => terminal.has(job.status));
        if (complete) return;
      } catch {
        if (controller.signal.aborted) return;
        setUnavailable(true);
      }
      timer = window.setTimeout(() => void poll(), 3000);
    }
    void poll();
    return () => {
      controller.abort();
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [commit, paths, project, token, truncated]);

  const byPath = new Map(jobs.map((job) => [job.doc_path, job]));
  const documents = [...new Set([...paths, ...byPath.keys()])];
  const published = jobs.filter((job) => job.status !== "pending").length;
  const finished = jobs.filter((job) => terminal.has(job.status)).length;
  const built =
    (documents.length > 0 && published === documents.length) ||
    status?.source_commit === commit;
  const buildLabel = built
    ? t.sourceStatusEffectiveHeading
    : status?.state === "building"
      ? t.sourceStatusBuildingHeading
      : status?.state === "failed"
        ? t.sourceStatusFailedHeading
        : (status?.auto_build ?? autoBuild) === false || longPending
          ? t.uploadWaitingForBuild
          : t.sourceStatusPendingHeading;
  const labels: Record<Job["status"], string> = {
    pending: t.sourceStatusPendingNoTime,
    queued: t.uploadExtractionQueued,
    running: t.uploadExtractionRunning,
    succeeded: t.uploadExtractionSucceeded,
    failed: t.uploadExtractionFailed,
    skipped: t.uploadExtractionSkipped,
  };
  const total = Math.max(1, documents.length);
  const missingLabel = built ? t.uploadExtractionMissing : buildLabel;

  return (
    <section aria-live="polite">
      <div>
        <strong>{t.uploadBuildStage}</strong>{" "}
        <progress
          aria-label={t.uploadBuildStage}
          max={total}
          value={built ? total : published}
        />{" "}
        <span>{buildLabel}</span>
      </div>
      <div>
        <strong>{t.uploadExtractionStage}</strong>{" "}
        <progress
          aria-label={t.uploadExtractionStage}
          max={total}
          value={finished}
        />
      </div>
      {unavailable && <p>{t.uploadExtractionUnavailable}</p>}
      {documents.length > 0 && (
        <ul>
          {documents.map((path) => {
            const job = byPath.get(path);
            return (
              <li key={path}>
                <span>{path}</span>
                {" · "}
                <span>{job ? labels[job.status] : missingLabel}</span>
                {job?.message && <span>{` · ${job.message}`}</span>}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
