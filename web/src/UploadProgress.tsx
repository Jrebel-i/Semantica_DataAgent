import { useEffect, useState } from "react";
import type { components } from "./api";
import type { Messages } from "./i18n";

type Job = components["schemas"]["JobView"];
type SourceStatus = components["schemas"]["ProjectSourceStatus"];
const PAGE_SIZE = 200;
const LONG_PENDING_MS = 60_000;
const terminal = new Set<Job["status"]>(["succeeded", "failed", "skipped"]);

export function uploadBuildState(
  jobStates: (Job["build_state"] | undefined)[],
): Job["build_state"] {
  if (
    !jobStates.length ||
    jobStates.some((state) => !state || state === "pending")
  )
    return "pending";
  return jobStates.includes("candidate_ready")
    ? "candidate_ready"
    : "effective";
}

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
          source_commit: commit,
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
          if (page.length < PAGE_SIZE || !last) break;
          params.set("before", String(last.id));
        }
        if (controller.signal.aborted) return;
        setJobs(matched);
        setUnavailable(false);
        const matchedPaths = new Set(matched.map((job) => job.doc_path));
        const complete =
          uploadBuildState(matched.map((job) => job.build_state)) ===
            "effective" &&
          paths.every((path) => matchedPaths.has(path)) &&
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

  const byPath = new Map([...jobs].reverse().map((job) => [job.doc_path, job]));
  const documents = [...new Set([...paths, ...byPath.keys()])];
  const buildStates = documents.map((path) => byPath.get(path)?.build_state);
  const published = buildStates.filter((state) => state === "effective").length;
  const finished = [...byPath.values()].filter((job) =>
    terminal.has(job.status),
  ).length;
  const buildState = uploadBuildState(buildStates);
  const buildLabel =
    buildState === "effective"
      ? t.sourceStatusEffectiveHeading
      : buildState === "candidate_ready"
        ? t.sourceStatusCandidateReady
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

  return (
    <section aria-live="polite">
      <div>
        <strong>{t.uploadBuildStage}</strong>{" "}
        <progress
          aria-label={t.uploadBuildStage}
          max={total}
          value={published}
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
                <span>{job ? labels[job.status] : buildLabel}</span>
                {job?.message && <span>{` · ${job.message}`}</span>}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
