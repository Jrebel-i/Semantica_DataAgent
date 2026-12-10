import { useEffect, useState } from "react";
import type { components } from "../api";

type Obligation = components["schemas"]["ObligationView"];
type Adjudication = components["schemas"]["AdjudicationView"];

export function DocumentTaskSnapshot({
  snapshotId,
  token,
}: {
  snapshotId: string;
  token: string;
}) {
  const [data, setData] = useState<{
    obligations: Obligation[];
    adjudications: Adjudication[];
  }>();
  const [error, setError] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setData(undefined);
    setError(false);
    const read = async (suffix: string) => {
      const response = await fetch(
        `/api/v1/migrations/${encodeURIComponent(snapshotId)}/${suffix}`,
        {
          headers: { Authorization: `Bearer ${token}` },
          signal: controller.signal,
        },
      );
      if (!response.ok) throw new Error(String(response.status));
      return response.json();
    };
    void Promise.all([read("obligations"), read("adjudications")])
      .then(([obligations, adjudications]) => {
        if (!controller.signal.aborted) setData({ obligations, adjudications });
      })
      .catch(() => {
        if (!controller.signal.aborted) setError(true);
      });
    return () => controller.abort();
  }, [snapshotId, token]);
  return (
    <section aria-label="任务快照审核">
      <h3>任务快照审核</h3>
      <p>任务快照仅显示审核状态；逐条终局裁决需要生成快照。</p>
      {error && <p role="alert">任务快照读取失败</p>}
      {!data && !error && <p>加载中…</p>}
      {data && (
        <>
          {data.obligations.length === 0 && <p>暂无义务</p>}
          <ul>
            {data.obligations.map((row) => (
              <li key={JSON.stringify([row.doc_ref, row.obligation_key])}>
                {row.category ?? "未归类"} · {row.doc_ref} ·{" "}
                {row.obligation_key} · {row.statement ?? "—"} ·{" "}
                {row.resolved_by
                  ? "已裁决"
                  : row.status === "expressed"
                    ? "已表达"
                    : "未解决"}
              </li>
            ))}
          </ul>
          <ul>
            {data.adjudications.map((row) => (
              <li key={row.id}>
                {row.category} · {row.kind} · {row.reason} ·{" "}
                {row.active ? "有效" : "已重开"} ·{" "}
                {row.effective ? "已生效" : "未生效"}
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}
