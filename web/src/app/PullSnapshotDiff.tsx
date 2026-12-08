import { useEffect, useState } from "react";
import { Alert, Button } from "antd";
import type { components } from "../api";
import { DiffViewer } from "../DiffViewer";
import type { Messages } from "../i18n";

type Pull = components["schemas"]["PullView"];

export function PullSnapshotDiff({
  token,
  project,
  instance,
  pulls,
  messages: t,
}: {
  token: string;
  project: string;
  instance: string;
  pulls: Pull[];
  messages: Messages;
}) {
  const snapshots = [
    ...new Map(
      pulls
        .filter((row) => row.status === "succeeded" && row.commit)
        .map((row) => [row.commit!, row]),
    ).values(),
  ];
  const [before, setBefore] = useState("");
  const [after, setAfter] = useState("");
  const [comparison, setComparison] = useState<{
    before: string;
    after: string;
  }>();
  const [files, setFiles] = useState<string[]>();
  const [error, setError] = useState<number>();
  const oldCommit = before || snapshots[1]?.commit || "";
  const newCommit = after || snapshots[0]?.commit || "";
  useEffect(() => {
    if (!comparison) return;
    const controller = new AbortController();
    const prefixes = [`ossie/${instance}`, `pulls/${instance}`];
    void Promise.all(
      prefixes.map(async (path) => {
        const query = new URLSearchParams({ project, path, ...comparison });
        const response = await fetch(`/api/v1/source/diff?${query}`, {
          headers: { Authorization: `Bearer ${token}` },
          signal: controller.signal,
        });
        if (!response.ok) throw response.status;
        const result = (await response.json()) as { diff: string };
        return result.diff
          .split(/(?=^diff --git )/m)
          .filter((file) => file.trim());
      }),
    )
      .then((diffs) => {
        if (!controller.signal.aborted) setFiles(diffs.flat());
      })
      .catch((status) => {
        if (!controller.signal.aborted)
          setError(typeof status === "number" ? status : 500);
        controller.abort();
      });
    return () => controller.abort();
  }, [comparison, instance, project, token]);

  const flags = [
    ["remote_truncated", t.snapshotTruncated],
    ["missing_values", t.snapshotMissingValues],
    ["not_observed", t.snapshotUnobserved],
  ] as const;
  const changedLines = files?.flatMap((file) =>
    file
      .split("\n")
      .filter((line) => /^[+-](?![+-])/.test(line))
      .map((line) => line.slice(1)),
  );
  const annotations = flags.filter(([flag]) =>
    changedLines?.some((line) => new RegExp(`\\b${flag}\\b`).test(line)),
  );

  return (
    <section className="stack">
      <h3>{t.snapshotDiff}</h3>
      {snapshots.length < 2 ? (
        <p>{t.snapshotNeedTwo}</p>
      ) : (
        <>
          <label>
            {t.snapshotBefore}{" "}
            <select
              value={oldCommit}
              onChange={(event) => setBefore(event.target.value)}
            >
              {snapshots.map((row) => (
                <option key={row.commit} value={row.commit!}>
                  {row.started_at} · {row.commit!.slice(0, 12)}
                </option>
              ))}
            </select>
          </label>
          <label>
            {t.snapshotAfter}{" "}
            <select
              value={newCommit}
              onChange={(event) => setAfter(event.target.value)}
            >
              {snapshots.map((row) => (
                <option key={row.commit} value={row.commit!}>
                  {row.started_at} · {row.commit!.slice(0, 12)}
                </option>
              ))}
            </select>
          </label>
          <Button
            disabled={oldCommit === newCommit}
            loading={!!comparison && !files && !error}
            onClick={() => {
              setError(undefined);
              setFiles(undefined);
              setComparison({ before: oldCommit, after: newCommit });
            }}
          >
            {t.snapshotCompare}
          </Button>
        </>
      )}
      {error && (
        <Alert
          type="warning"
          title={error === 403 ? t.listNoPermission : t.snapshotFailed}
        />
      )}
      {files?.length === 0 && <p>{t.snapshotUnchanged}</p>}
      {annotations.length > 0 && (
        <dl>
          {annotations.map(([flag, explanation]) => (
            <div key={flag}>
              <dt>
                <code>{flag}</code>
              </dt>
              <dd>{explanation}</dd>
            </div>
          ))}
        </dl>
      )}
      {files?.map((diff, index) => (
        <DiffViewer key={index} diff={diff} messages={t} />
      ))}
    </section>
  );
}
