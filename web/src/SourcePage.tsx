import { useCallback, useEffect, useRef, useState } from "react";
import { Alert, Button, Modal, Switch, Tag } from "antd";
import type { components } from "./api";
import { DiffViewer } from "./DiffViewer";
import { readErrorDetail } from "./httpErrors";
import { UploadDialog } from "./source/UploadDialog";
import type { Messages } from "./i18n";
import { Markdown } from "./Markdown";
import { safeDecodePath } from "./paths";
import { ProjectSelector, storedProject, useProjects } from "./ProjectSelector";
import { UploadProgress } from "./UploadProgress";

type Version = components["schemas"]["SourceHistory"];
type SourceCommit = components["schemas"]["SourceCommit"];
type SourceStatus = components["schemas"]["ProjectSourceStatus"];
type AutoBuildView = components["schemas"]["AutoBuildView"];
type Tree = { directories: Record<string, Tree>; files: string[] };
const statusColors: Record<SourceStatus["state"], string> = {
  pending: "gold",
  building: "blue",
  effective: "green",
  candidate_ready: "cyan",
  failed: "red",
  unknown: "default",
};

function statusLabel(status: SourceStatus, t: Messages) {
  const seconds = Math.max(0, Math.ceil(status.due_in_seconds ?? 0));
  switch (status.state) {
    case "pending":
      return status.error === "auto_build_disabled"
        ? t.uploadWaitingForBuild
        : status.due_in_seconds === null
          ? t.sourceStatusPendingNoTime
          : t.sourceStatusPending.replace("{seconds}", String(seconds));
    case "building":
      return t.sourceStatusBuilding;
    case "effective":
      return t.sourceStatusEffective;
    case "candidate_ready":
      return t.sourceStatusCandidateReady;
    case "failed":
      return status.error
        ? t.sourceStatusFailed.replace("{reason}", status.error)
        : t.sourceStatusFailedNoReason;
    default:
      return t.sourceStatusUnknown;
  }
}

function statusHeading(status: SourceStatus | null, t: Messages) {
  switch (status?.state) {
    case "effective":
      return t.sourceStatusEffectiveHeading;
    case "candidate_ready":
      return t.sourceStatusCandidateReady;
    case "pending":
      return t.sourceStatusPendingHeading;
    case "building":
      return t.sourceStatusBuildingHeading;
    case "failed":
      return t.sourceStatusFailedHeading;
    default:
      return t.sourceStatusUnknownHeading;
  }
}

function isMarkdownPath(pathname: string) {
  const lower = pathname.toLowerCase();
  return lower.endsWith(".md") || lower.endsWith(".markdown");
}

function tree(paths: string[]): Tree {
  const root: Tree = { directories: {}, files: [] };
  for (const path of paths) {
    const parts = path.split("/");
    const name = parts.pop()!;
    let node = root;
    for (const part of parts)
      node = node.directories[part] ??= { directories: {}, files: [] };
    node.files.push(name);
  }
  return root;
}

function FileTree({
  node,
  prefix,
  defaultOpen,
  activePath,
  open,
}: {
  node: Tree;
  prefix: string;
  defaultOpen: boolean;
  activePath: string;
  open: (path: string) => void;
}) {
  return (
    <ul>
      {Object.entries(node.directories).map(([name, child]) => (
        <li key={name}>
          <details open={defaultOpen}>
            <summary>{name}</summary>
            <FileTree
              node={child}
              prefix={`${prefix}${name}/`}
              defaultOpen={defaultOpen}
              activePath={activePath}
              open={open}
            />
          </details>
        </li>
      ))}
      {node.files.map((name) => {
        const fullPath = prefix + name;
        return (
          <li key={name}>
            <button
              type="button"
              className={activePath === fullPath ? "active" : undefined}
              onClick={() => open(fullPath)}
            >
              <span className="source-file-icon" aria-hidden="true">
                ▤
              </span>
              {name}
            </button>
          </li>
        );
      })}
    </ul>
  );
}

export function SourcePage({
  token,
  messages: t,
  onNavigateBuilds,
}: {
  token: string;
  messages: Messages;
  onNavigateBuilds?: () => void;
}) {
  const params = new URLSearchParams(window.location.search);
  const instance = params.get("instance")?.trim() || undefined;
  const [project, setProject] = useState(
    () => params.get("project") || storedProject(),
  );
  const [uploadOpen, setUploadOpen] = useState(false);
  if (params.has("gap")) {
    return (
      <GapSourcePage
        project={params.get("project") || ""}
        gapId={params.get("gap") || ""}
        token={token}
        messages={t}
      />
    );
  }
  return (
    <ProjectSourcePage
      key={project}
      project={project}
      setProject={setProject}
      token={token}
      messages={t}
      onNavigateBuilds={onNavigateBuilds}
      instance={instance}
      uploadOpen={uploadOpen}
      setUploadOpen={setUploadOpen}
    />
  );
}

function GapSourcePage({
  project,
  gapId,
  token,
  messages: t,
}: {
  project: string;
  gapId: string;
  token: string;
  messages: Messages;
}) {
  const { projects, loaded } = useProjects(token);
  const [validGap, setValidGap] = useState<boolean | null>(null);
  useEffect(() => {
    let active = true;
    setValidGap(null);
    if (!project || !gapId) {
      setValidGap(false);
      return;
    }
    void fetch(
      `/api/v1/knowledge-gaps?project=${encodeURIComponent(project)}`,
      { headers: { Authorization: `Bearer ${token}` } },
    )
      .then((response) => (response.ok ? response.json() : Promise.reject()))
      .then((rows: { id: string; status: string }[]) => {
        if (active)
          setValidGap(
            rows.some((row) => row.id === gapId && row.status === "confirmed"),
          );
      })
      .catch(() => {
        if (active) setValidGap(false);
      });
    return () => {
      active = false;
    };
  }, [project, gapId, token]);
  if (!loaded) return null;
  if (
    !project ||
    !gapId ||
    validGap === false ||
    !projects.some(
      (p) => p.id === project && p.status === "active" && p.my_role === "admin",
    )
  ) {
    return <Alert type="error" title={t.gapSourceUnavailable} />;
  }
  if (validGap === null) return null;
  return (
    <ProjectSourcePage
      key={project}
      project={project}
      setProject={() => {}}
      token={token}
      messages={t}
      appendOnly
      gapId={gapId}
    />
  );
}

function ProjectSourcePage({
  project,
  setProject,
  token,
  messages: t,
  onNavigateBuilds,
  appendOnly = false,
  gapId,
  instance,
  uploadOpen: controlledUploadOpen,
  setUploadOpen: setControlledUploadOpen,
}: {
  project: string;
  setProject: (project: string) => void;
  token: string;
  messages: Messages;
  onNavigateBuilds?: () => void;
  appendOnly?: boolean;
  gapId?: string;
  instance?: string;
  uploadOpen?: boolean;
  setUploadOpen?: (open: boolean) => void;
}) {
  const [paths, setPaths] = useState<string[]>([]);
  const [localUploadOpen, setLocalUploadOpen] = useState(appendOnly);
  const uploadOpen = controlledUploadOpen ?? localUploadOpen;
  const setUploadOpen = setControlledUploadOpen ?? setLocalUploadOpen;
  const [historyOpen, setHistoryOpen] = useState(false);
  const [viewMode, setViewMode] = useState<"read" | "raw">("read");
  const [fileFilter, setFileFilter] = useState("");
  const [treeExpand, setTreeExpand] = useState({ open: true, seq: 0 });
  const [busy, setBusy] = useState(false);
  const [path, setPath] = useState("");
  const [content, setContent] = useState("");
  const [binary, setBinary] = useState(false);
  const [versions, setVersions] = useState<Version[]>([]);
  const [before, setBefore] = useState("");
  const [after, setAfter] = useState("");
  const [diff, setDiff] = useState("");
  const [error, setError] = useState("");
  const [uploadResult, setUploadResult] = useState<SourceCommit | null>(null);
  const [documentUpload, setDocumentUpload] = useState<{
    paths: string[];
    truncated: boolean;
  } | null>(null);
  const [uploadSequence, setUploadSequence] = useState(0);
  const [buildNotice, setBuildNotice] = useState("");
  const [status, setStatus] = useState<SourceStatus | null>(null);
  const [autoBuild, setAutoBuild] = useState<boolean | null>(null);
  const [statusRefresh, setStatusRefresh] = useState(0);
  const [projectUnavailable, setProjectUnavailable] = useState(false);
  const unavailable = useRef(false);
  const request = useCallback(
    async (url: string, init?: RequestInit) => {
      const separator = url.includes("?") ? "&" : "?";
      const response = await fetch(
        `${url}${separator}project=${encodeURIComponent(project)}`,
        {
          ...init,
          headers: {
            Authorization: `Bearer ${token}`,
            ...(init?.headers ?? {}),
          },
        },
      );
      if (!response.ok) {
        const message =
          response.status === 409
            ? await readErrorDetail(response, t.sourceError, t)
            : t.sourceError;
        if (
          appendOnly &&
          ([401, 403, 404].includes(response.status) ||
            (response.status === 409 && message === t.sourceError))
        ) {
          unavailable.current = true;
          setProjectUnavailable(true);
        }
        throw new Error(message);
      }
      return response.json();
    },
    [project, token, appendOnly, t],
  );
  const refresh = useCallback(async () => {
    setPaths((await request("/api/v1/source/files")) as string[]);
  }, [request]);
  useEffect(() => {
    void request("/api/v1/categories").catch(() => {});
  }, [request]);
  useEffect(() => {
    void refresh().catch(() => setError(t.sourceError));
  }, [refresh, t.sourceError]);
  useEffect(() => {
    let active = true;
    let timer: number | undefined;
    async function poll() {
      try {
        const next = (await request(
          `/api/v1/projects/${encodeURIComponent(project)}/source-status`,
        )) as SourceStatus;
        if (!active) return;
        setStatus(next);
        const wait =
          next.state === "pending" || next.state === "building" ? 3000 : 30000;
        timer = window.setTimeout(() => void poll(), wait);
      } catch {
        if (!active) return;
        setStatus(null);
        timer = window.setTimeout(() => void poll(), 30000);
      }
    }
    void poll();
    return () => {
      active = false;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [project, request, statusRefresh]);
  useEffect(() => {
    let active = true;
    void request(`/api/v1/projects/${encodeURIComponent(project)}/auto-build`)
      .then((value) => {
        if (active) setAutoBuild(Boolean((value as AutoBuildView).enabled));
      })
      .catch(() => {
        if (active) setAutoBuild(null);
      });
    return () => {
      active = false;
    };
  }, [project, request, statusRefresh]);
  async function triggerQuickBuild() {
    setBusy(true);
    try {
      await request("/api/v1/builds", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ build_type: "incremental" }),
      });
      setError("");
      setBuildNotice(t.sourceBuildQueued);
      setStatusRefresh((value) => value + 1);
    } catch {
      setBuildNotice("");
      setError(t.sourceError);
    } finally {
      setBusy(false);
    }
  }
  async function open(pathname: string) {
    try {
      const query = new URLSearchParams({ path: pathname });
      const [file, history] = (await Promise.all([
        request(`/api/v1/source/file?${query}`),
        request(`/api/v1/source/history?${query}`),
      ])) as [{ content: string; encoding: string }, Version[]];
      setPath(pathname);
      setContent(file.content);
      setBinary(file.encoding === "base64");
      setVersions(history);
      setBefore(history[1]?.commit ?? history[0]?.commit ?? "");
      setAfter(history[0]?.commit ?? "");
      setDiff("");
      setViewMode("read");
      setError("");
    } catch {
      setError(t.sourceError);
    }
  }
  async function compare() {
    try {
      const result = (await request(
        `/api/v1/source/diff?${new URLSearchParams({ path, before, after })}`,
      )) as { diff: string };
      setDiff(result.diff);
      setError("");
    } catch {
      setError(t.sourceError);
    }
  }
  const trimmedFilter = fileFilter.trim().toLowerCase();
  const visiblePaths = trimmedFilter
    ? paths.filter((p) => p.toLowerCase().includes(trimmedFilter))
    : paths;
  const decodedPath = safeDecodePath(path);
  const fileBasename = decodedPath.split("/").pop() || decodedPath;

  return (
    <section className="stack admin-page">
      <div className="page-header">
        <div>
          <h1 className="page-title">{t.source}</h1>
          <p className="page-subtitle">
            {instance
              ? t.sourceInstanceScope.replace("{instance}", instance)
              : t.sourceHint}
          </p>
        </div>
        <div className="page-actions">
          {!appendOnly && (
            <ProjectSelector
              token={token}
              value={project}
              onChange={setProject}
              messages={t}
            />
          )}
          <Button
            type="primary"
            disabled={projectUnavailable}
            onClick={() => setUploadOpen(true)}
          >
            {t.sourceOpenUpload}
          </Button>
        </div>
      </div>

      <section className="card section-card source-status-bar">
        <div className="source-status-meta">
          {status && (
            <Tag
              color={statusColors[status.state]}
              title={statusLabel(status, t)}
            >
              {statusLabel(status, t)}
            </Tag>
          )}
          <div>
            <div className="source-status-heading">
              {statusHeading(status, t)}
            </div>
            {status?.state === "effective" && status.candidate_pending && (
              <div className="muted">{t.sourceStatusCandidateReady}</div>
            )}
            {(status?.last_build_id || status?.serving_commit) && (
              <div className="muted source-status-sub">
                {status.last_build_id ? `#${status.last_build_id}` : ""}
                {status.last_build_id && status.serving_commit ? " · " : ""}
                {status.serving_commit
                  ? `${t.sourceServingCommit} ${status.serving_commit.slice(0, 7)}`
                  : ""}
              </div>
            )}
          </div>
        </div>
        <div className="page-actions source-status-actions">
          {autoBuild !== null && (
            <label className="source-auto-build">
              <span className="muted">{t.autoBuild}</span>
              <Switch
                aria-label={t.autoBuild}
                checked={autoBuild}
                onChange={async (enabled) => {
                  try {
                    const saved = (await request(
                      `/api/v1/projects/${encodeURIComponent(project)}/auto-build`,
                      {
                        method: "PUT",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ enabled }),
                      },
                    )) as AutoBuildView;
                    setAutoBuild(Boolean(saved.enabled));
                    setStatusRefresh((value) => value + 1);
                  } catch {
                    setError(t.sourceError);
                  }
                }}
              />
            </label>
          )}
          {onNavigateBuilds && (
            <Button autoInsertSpace={false} onClick={onNavigateBuilds}>
              {t.sourceViewBuilds}
            </Button>
          )}
          <Button
            autoInsertSpace={false}
            disabled={busy}
            onClick={() => void triggerQuickBuild()}
          >
            {t.sourceQuickBuild}
          </Button>
        </div>
      </section>

      {projectUnavailable && (
        <Alert type="error" title={t.gapSourceUnavailable} />
      )}
      {error && !uploadOpen && <Alert type="error" title={error} />}
      {buildNotice && <Alert type="success" title={buildNotice} />}
      {uploadResult?.message && (
        <Alert type="info" title={uploadResult.message} />
      )}
      {uploadResult?.commit && (
        <Alert type="success" title={`${t.uploaded}: ${uploadResult.commit}`} />
      )}
      {uploadResult?.commit && documentUpload && (
        <UploadProgress
          key={uploadSequence}
          commit={uploadResult.commit}
          paths={documentUpload.paths}
          truncated={documentUpload.truncated}
          project={project}
          token={token}
          status={status}
          autoBuild={autoBuild}
          t={t}
        />
      )}

      <div className="source-layout">
        <section className="card section-card source-tree-card">
          <div className="source-tree-toolbar">
            <h2 className="card-title" style={{ margin: 0 }}>
              {t.sourceBrowse}{" "}
              <span className="muted" style={{ fontWeight: 400, fontSize: 13 }}>
                (
                {trimmedFilter
                  ? `${visiblePaths.length}/${paths.length}`
                  : paths.length}
                )
              </span>
            </h2>
            <div className="filter-pills">
              <Button
                size="small"
                onClick={() =>
                  setTreeExpand((prev) => ({ open: true, seq: prev.seq + 1 }))
                }
              >
                {t.sourceExpandAll}
              </Button>
              <Button
                size="small"
                onClick={() =>
                  setTreeExpand((prev) => ({ open: false, seq: prev.seq + 1 }))
                }
              >
                {t.sourceCollapseAll}
              </Button>
            </div>
          </div>
          <div className="stack" style={{ marginBottom: 10 }}>
            <input
              aria-label={t.sourceFilterFiles}
              placeholder={t.sourceFilterFiles}
              value={fileFilter}
              onChange={(e) => setFileFilter(e.target.value)}
            />
          </div>
          <div className="source-tree source-tree--tall" key={treeExpand.seq}>
            <FileTree
              node={tree(visiblePaths)}
              prefix=""
              defaultOpen={treeExpand.open}
              activePath={path}
              open={(p) => void open(p)}
            />
          </div>
        </section>

        <div className="source-stack">
          {path ? (
            <section className="card section-card source-reader-card">
              <div className="card-title-row">
                <div>
                  <h2 className="card-title">{fileBasename}</h2>
                  <div className="mono muted source-file-path">
                    {decodedPath}
                  </div>
                </div>
                <div className="page-actions">
                  <Button onClick={() => setHistoryOpen(true)}>
                    {t.sourceHistoryModal}
                  </Button>
                  {!binary && (
                    <a
                      className="ant-btn ant-btn-default"
                      href={`data:text/plain;charset=utf-8,${encodeURIComponent(content)}`}
                      download={fileBasename}
                    >
                      {t.sourceDownloadFile}
                    </a>
                  )}
                </div>
              </div>

              {binary ? (
                <div className="empty-state">
                  <a
                    href={`data:application/octet-stream;base64,${content}`}
                    download={fileBasename}
                  >
                    {t.sourceDownload}
                  </a>
                </div>
              ) : (
                <>
                  <div className="source-view-tabs">
                    <button
                      type="button"
                      className={viewMode === "read" ? "active" : ""}
                      onClick={() => setViewMode("read")}
                    >
                      {t.sourceTabRead}
                    </button>
                    <button
                      type="button"
                      className={viewMode === "raw" ? "active" : ""}
                      onClick={() => setViewMode("raw")}
                    >
                      {t.sourceTabRaw}
                    </button>
                  </div>
                  {viewMode === "read" ? (
                    isMarkdownPath(path) ? (
                      <div className="markdown source-doc-read">
                        <Markdown text={content} messages={t} />
                      </div>
                    ) : (
                      <pre className="source-preview">{content}</pre>
                    )
                  ) : (
                    <pre className="source-preview source-preview--numbered">
                      {content.split("\n").map((line, idx) => (
                        <div key={idx}>
                          <span className="source-line-num">{idx + 1}</span>
                          {line}
                        </div>
                      ))}
                    </pre>
                  )}
                </>
              )}
            </section>
          ) : (
            <section className="card section-card source-reader-empty">
              <div className="source-reader-empty-inner">
                <div style={{ fontSize: 28, opacity: 0.45 }}>▤</div>
                <div>{t.sourceEmptyHint}</div>
              </div>
            </section>
          )}
        </div>
      </div>

      {uploadOpen && (
        <UploadDialog
          projectId={project}
          token={token}
          messages={t}
          appendOnly={appendOnly}
          gapId={gapId}
          onCancel={() => setUploadOpen(false)}
          onUnavailable={() => setProjectUnavailable(true)}
          onSuccess={(result, documents) => {
            setError("");
            setDocumentUpload(documents);
            setUploadSequence((value) => value + 1);
            setUploadResult(result);
            setUploadOpen(false);
            void refresh().catch(() => setError(t.sourceError));
            setStatusRefresh((value) => value + 1);
          }}
        />
      )}

      <Modal
        open={historyOpen}
        title={t.sourceHistoryModal}
        onCancel={() => setHistoryOpen(false)}
        footer={null}
        width={900}
      >
        <div className="stack admin-page">
          <div className="mono muted">{decodedPath}</div>
          <h3 className="card-title">{t.sourceHistory}</h3>
          <ul className="source-history">
            {versions.map((v) => (
              <li key={v.commit}>
                {v.commit.slice(0, 12)} {v.author} {v.date} {v.message}
              </li>
            ))}
          </ul>
          <div className="source-compare">
            <label className="field">
              <span className="field-label">{t.sourceBefore}</span>
              <select
                aria-label={t.sourceBefore}
                value={before}
                onChange={(e) => setBefore(e.target.value)}
              >
                {versions.map((v) => (
                  <option value={v.commit} key={v.commit}>
                    {v.commit.slice(0, 12)} {v.author}
                  </option>
                ))}
              </select>
            </label>
            <label className="field">
              <span className="field-label">{t.sourceAfter}</span>
              <select
                aria-label={t.sourceAfter}
                value={after}
                onChange={(e) => setAfter(e.target.value)}
              >
                {versions.map((v) => (
                  <option value={v.commit} key={v.commit}>
                    {v.commit.slice(0, 12)} {v.author}
                  </option>
                ))}
              </select>
            </label>
            <button
              type="button"
              disabled={!before || !after}
              onClick={() => void compare()}
            >
              {t.sourceCompare}
            </button>
          </div>
          {diff && (
            <DiffViewer
              diff={diff}
              messages={t}
              title={decodedPath}
              defaultMode="split"
            />
          )}
        </div>
      </Modal>
    </section>
  );
}
