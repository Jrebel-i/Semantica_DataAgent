import { useCallback, useEffect, useRef, useState } from "react";
import { Alert, Button, Checkbox, Modal, Upload } from "antd";
import type { components } from "../api";
import type { Messages } from "../i18n";
import { markdownWriteLockMessage, readErrorDetail } from "../httpErrors";

type SourceCommit = components["schemas"]["SourceCommit"];
type Category = { name: string; ref?: string };
type Preview = {
  category: string;
  target: string;
  added: string[];
  overwritten: string[];
  unchanged: string[];
  deleted: string[];
  counts: {
    added: number;
    overwritten: number;
    unchanged: number;
    deleted: number;
  };
  truncated: boolean;
  write_lock?: components["schemas"]["MarkdownWriteLock"] | null;
};

function FilePicker({
  label,
  files,
  emptyLabel,
  countLabel,
  chooseLabel,
  directory = false,
  onChange,
}: {
  label: string;
  files: File[];
  emptyLabel: string;
  countLabel: string;
  chooseLabel: string;
  directory?: boolean;
  onChange: (files: File[]) => void;
}) {
  const id = directory ? "source-folder-picker" : "source-file-picker";
  const value = files.length
    ? files.length === 1
      ? files[0].name
      : `${files.length} ${countLabel}`
    : emptyLabel;
  return (
    <Upload
      id={id}
      className="file-picker"
      aria-label={label}
      multiple
      directory={directory}
      showUploadList={false}
      beforeUpload={(_file, selected) => {
        onChange(selected);
        return false;
      }}
    >
      <span className="file-picker-button">{chooseLabel}</span>
      <span
        className={`file-picker-value${files.length ? "" : " is-empty"}`}
        title={
          files.length > 1
            ? files.map((file) => file.name).join(", ")
            : undefined
        }
      >
        {value}
      </span>
    </Upload>
  );
}

function encoded(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(reader.error);
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1]);
    reader.readAsDataURL(file);
  });
}

export function UploadDialog({
  projectId: project,
  token,
  messages: t,
  defaultCategory = "",
  focusNewCategory = false,
  onSuccess,
  onCancel,
  onUnavailable,
  useCategoryRefs = false,
  appendOnly = false,
  gapId,
}: {
  projectId: string;
  token: string;
  messages: Messages;
  defaultCategory?: string;
  focusNewCategory?: boolean;
  onSuccess: (
    result: SourceCommit,
    documents: { paths: string[]; truncated: boolean } | null,
  ) => void;
  onCancel: () => void;
  useCategoryRefs?: boolean;
  onUnavailable?: () => void;
  appendOnly?: boolean;
  gapId?: string;
}) {
  const unavailableCallback = useRef(onUnavailable);
  unavailableCallback.current = onUnavailable;
  const [categories, setCategories] = useState<Category[]>([]);
  const [uploadMode, setUploadMode] = useState<"category" | "target">(
    "category",
  );
  const [targetDir, setTargetDir] = useState("ossie");
  const [category, setCategory] = useState(defaultCategory);
  const [newCategory, setNewCategory] = useState("");
  const [subfolder, setSubfolder] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [replace, setReplace] = useState(false);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [projectUnavailable, setProjectUnavailable] = useState(false);
  const unavailable = useRef(false);
  const previewVersion = useRef(0);
  const approvedPreview = useRef<{
    version: number;
    project: string;
    body: string;
  } | null>(null);
  const invalidatePreview = () => {
    previewVersion.current++;
    approvedPreview.current = null;
    setPreview(null);
    setError("");
  };
  const request = useCallback(
    async (url: string, init?: RequestInit) => {
      const response = await fetch(
        `${url}?project=${encodeURIComponent(project)}`,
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
          previewVersion.current++;
          approvedPreview.current = null;
          setProjectUnavailable(true);
          unavailableCallback.current?.();
        }
        throw new Error(message);
      }
      return response.json();
    },
    [project, token, appendOnly, t],
  );
  useEffect(() => {
    void request("/api/v1/categories")
      .then((value) => setCategories(value as Category[]))
      .catch(() => setCategories([]));
  }, [request]);
  useEffect(
    () => () => {
      previewVersion.current++;
      approvedPreview.current = null;
    },
    [project],
  );
  const selectedCategory = newCategory.trim() || category;
  const canPreviewUpload = Boolean(
    files.length &&
    (uploadMode === "target" ? targetDir.trim() : selectedCategory),
  );
  function chooseFiles(next: File[]) {
    invalidatePreview();
    setFiles(next);
    if (!next.length || uploadMode !== "category") return;
    const root = next[0].webkitRelativePath?.split("/")[0];
    if (root) {
      setNewCategory(root);
      setCategory("");
    }
  }
  async function body(): Promise<Record<string, unknown>> {
    const archive =
      files.length === 1 && files[0].name.toLowerCase().endsWith(".zip");
    const values = archive
      ? { archive_base64: await encoded(files[0]) }
      : {
          files: await Promise.all(
            files.map(async (file) => ({
              path: file.webkitRelativePath
                ? file.webkitRelativePath.split("/").slice(1).join("/")
                : file.name,
              content_base64: await encoded(file),
            })),
          ),
        };
    if (uploadMode === "target") {
      return {
        target: targetDir.trim(),
        replace,
        ...(appendOnly ? { append_only: true, knowledge_gap_id: gapId } : {}),
        ...values,
      };
    }
    return {
      category: selectedCategory,
      ...(subfolder.trim() ? { subfolder: subfolder.trim() } : {}),
      replace,
      ...(appendOnly ? { append_only: true, knowledge_gap_id: gapId } : {}),
      ...values,
    };
  }
  async function loadPreview() {
    if (!canPreviewUpload) return;
    invalidatePreview();
    const version = previewVersion.current;
    setBusy(true);
    try {
      const requestBody = JSON.stringify(await body());
      if (version !== previewVersion.current || unavailable.current) return;
      const result = (await request("/api/v1/source/upload/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: requestBody,
      })) as Preview;
      if (version !== previewVersion.current || unavailable.current) return;
      approvedPreview.current = { version, project, body: requestBody };
      setPreview(result);
      setError("");
    } catch (failure) {
      if (version === previewVersion.current && !unavailable.current)
        setError(failure instanceof Error ? failure.message : t.sourceError);
    } finally {
      setBusy(false);
    }
  }
  async function send() {
    try {
      const approved = approvedPreview.current;
      if (
        !preview ||
        preview.write_lock ||
        !approved ||
        unavailable.current ||
        approved.version !== previewVersion.current ||
        approved.project !== project
      )
        throw new Error();
      setBusy(true);
      const result = (await request("/api/v1/source/upload", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: approved.body,
      })) as SourceCommit;
      setError("");
      const skipped = new Set(result.skipped_generated);
      const markdown = [
        ...preview.added,
        ...preview.overwritten,
        ...preview.unchanged,
      ].filter((path) => path.endsWith(".md") && !skipped.has(path));
      onSuccess(
        result,
        markdown.length || preview.truncated
          ? { paths: markdown, truncated: preview.truncated }
          : null,
      );
      setPreview(null);
      approvedPreview.current = null;
    } catch (failure) {
      invalidatePreview();
      setError(
        failure instanceof Error && failure.message
          ? failure.message
          : t.sourceError,
      );
    } finally {
      setBusy(false);
    }
  }
  return (
    <Modal
      open
      title={t.sourceUpload}
      onCancel={onCancel}
      footer={null}
      width={640}
    >
      <div
        className="stack admin-page form-card"
        style={{ border: 0, padding: 0, margin: 0, boxShadow: "none" }}
      >
        {error && <Alert type="error" title={error} />}
        <div className="filter-pills">
          <Button
            size="small"
            type={uploadMode === "category" ? "primary" : "default"}
            onClick={() => {
              invalidatePreview();
              setUploadMode("category");
            }}
          >
            {t.sourceModeCategory}
          </Button>
          <Button
            size="small"
            type={uploadMode === "target" ? "primary" : "default"}
            onClick={() => {
              invalidatePreview();
              setUploadMode("target");
            }}
          >
            {t.sourceModeTarget}
          </Button>
        </div>
        <div className="field">
          <span className="field-label">{t.sourceFiles}</span>
          <FilePicker
            label={t.sourceFiles}
            files={files}
            emptyLabel={t.sourceNoFile}
            countLabel={t.sourceFileCount}
            chooseLabel={t.sourceChoose}
            onChange={chooseFiles}
          />
        </div>
        <div className="field">
          <span className="field-label">{t.sourceFolder}</span>
          <FilePicker
            label={t.sourceFolder}
            files={files}
            emptyLabel={t.sourceNoFile}
            countLabel={t.sourceFileCount}
            chooseLabel={t.sourceChoose}
            directory
            onChange={chooseFiles}
          />
        </div>
        {uploadMode === "category" ? (
          <>
            <label className="field">
              <span className="field-label">{t.sourceCategory}</span>
              <select
                aria-label={t.sourceCategory}
                value={category}
                onChange={(e) => {
                  invalidatePreview();
                  setCategory(e.target.value);
                  setNewCategory("");
                }}
              >
                <option value="">{t.sourceCategoryPlaceholder}</option>
                {categories.map((item) => (
                  <option
                    value={
                      useCategoryRefs && item.ref?.startsWith("category:")
                        ? item.ref.slice(9)
                        : item.name
                    }
                    key={item.ref ?? item.name}
                  >
                    {item.name}
                  </option>
                ))}
              </select>
            </label>
            <label className="field">
              <span className="field-label">{t.sourceNewCategory}</span>
              <input
                autoFocus={focusNewCategory}
                aria-label={t.sourceNewCategory}
                placeholder={t.sourceNewCategoryPlaceholder}
                value={newCategory}
                onChange={(e) => {
                  invalidatePreview();
                  setNewCategory(e.target.value);
                  setCategory("");
                }}
              />
            </label>
            <label className="field">
              <span className="field-label">{t.sourceSubfolder}</span>
              <input
                aria-label={t.sourceSubfolder}
                placeholder={t.sourceSubfolderPlaceholder}
                value={subfolder}
                onChange={(e) => {
                  invalidatePreview();
                  setSubfolder(e.target.value);
                }}
              />
            </label>
          </>
        ) : (
          <div className="stack">
            <div className="filter-pills">
              {(["ossie", "canonical"] as const).map((preset) => (
                <Button
                  key={preset}
                  size="small"
                  type={targetDir === preset ? "primary" : "default"}
                  onClick={() => {
                    invalidatePreview();
                    setTargetDir(preset);
                  }}
                >
                  {preset}/
                </Button>
              ))}
            </div>
            <label className="field">
              <span className="field-label">{t.sourceTargetDir}</span>
              <input
                aria-label={t.sourceTargetDir}
                placeholder={t.sourceTargetDirPlaceholder}
                value={targetDir}
                onChange={(e) => {
                  invalidatePreview();
                  setTargetDir(e.target.value);
                }}
              />
            </label>
          </div>
        )}
        {!appendOnly && (
          <details className="advanced-options">
            <summary>{t.sourceAdvanced}</summary>
            <Checkbox
              className="plugin-enable"
              checked={replace}
              onChange={(e) => {
                invalidatePreview();
                setReplace(e.target.checked);
              }}
            >
              {t.sourceReplace}
            </Checkbox>
          </details>
        )}
        <p className="field-hint">{t.sourceIndexHint}</p>
        {preview && (
          <div className="upload-preview">
            {preview.write_lock && (
              <Alert
                type="warning"
                title={markdownWriteLockMessage(preview.write_lock, t)}
              />
            )}
            <p className="preview-counts">
              <span className="preview-added">
                {t.sourcePreviewAdded.replace(
                  "{count}",
                  String(preview.counts.added),
                )}
              </span>{" "}
              <span className="preview-overwritten">
                {t.sourcePreviewOverwritten.replace(
                  "{count}",
                  String(preview.counts.overwritten),
                )}
              </span>{" "}
              <span className="muted">
                {t.sourcePreviewUnchanged.replace(
                  "{count}",
                  String(preview.counts.unchanged),
                )}
              </span>
            </p>
            {preview.counts.deleted > 0 && (
              <Alert
                type="error"
                title={t.sourcePreviewDeleted.replace(
                  "{count}",
                  String(preview.counts.deleted),
                )}
              />
            )}
            <details>
              <summary>{t.sourcePreviewPaths}</summary>
              {(
                [
                  ["added", t.sourcePreviewAddedTitle],
                  ["overwritten", t.sourcePreviewOverwrittenTitle],
                  ["unchanged", t.sourcePreviewUnchangedTitle],
                  ["deleted", t.sourcePreviewDeletedTitle],
                ] as const
              ).map(([key, label]) =>
                preview[key].length ? (
                  <div key={key}>
                    <h4 className={`preview-${key}`}>{label}</h4>
                    <ul>
                      {preview[key].map((item) => (
                        <li className="mono" key={item}>
                          {item}
                        </li>
                      ))}
                    </ul>
                  </div>
                ) : null,
              )}
            </details>
          </div>
        )}
        <div className="save-bar" style={{ marginTop: 0 }}>
          <button
            type="button"
            disabled={busy || projectUnavailable || !canPreviewUpload}
            onClick={() => void loadPreview()}
          >
            {t.sourcePreview}
          </button>
          <button
            type="button"
            className={replace && preview ? "danger" : undefined}
            disabled={
              busy ||
              projectUnavailable ||
              !preview ||
              Boolean(preview.write_lock)
            }
            onClick={() => void send()}
          >
            {replace && preview
              ? t.sourceConfirmDelete.replace(
                  "{count}",
                  String(preview.counts.deleted),
                )
              : t.sourceConfirm}
          </button>
        </div>
      </div>
    </Modal>
  );
}
