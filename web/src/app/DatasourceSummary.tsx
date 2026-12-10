import { useEffect, useState } from "react";
import { Button } from "antd";
import type { components } from "../api";

type Pull = components["schemas"]["PullView"];

export function DatasourceSummary({
  token,
  project,
  total,
  canTriggerPull,
  onShowPulls,
}: {
  token: string;
  project: string;
  total?: number;
  canTriggerPull?: boolean;
  onShowPulls: () => void;
}) {
  const [instances, setInstances] = useState<number | null>(null);
  const [pulls, setPulls] = useState<Pull[] | null>(null);
  const [paths, setPaths] = useState<string[] | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    setInstances(null);
    setPulls(null);
    setPaths(null);
    const get = (url: string) =>
      fetch(url, {
        headers: { Authorization: `Bearer ${token}` },
        signal: controller.signal,
      }).then((response) => {
        if (!response.ok) throw new Error("unavailable");
        return response.json();
      });
    void get(`/api/v1/projects/${encodeURIComponent(project)}/pull-instances`)
      .then((data) => {
        if (!controller.signal.aborted && Array.isArray(data))
          setInstances(data.length);
      })
      .catch(() => {});
    void get(`/api/v1/pulls?project=${encodeURIComponent(project)}`)
      .then((data) => {
        if (!controller.signal.aborted && Array.isArray(data))
          setPulls(
            (data as Pull[]).sort((a, b) =>
              b.started_at.localeCompare(a.started_at),
            ),
          );
      })
      .catch(() => {});
    const sourceQuery = new URLSearchParams({ project, prefix: "ossie/" });
    void get(`/api/v1/source/files?${sourceQuery}`)
      .then((data) => {
        if (!controller.signal.aborted && Array.isArray(data)) setPaths(data);
      })
      .catch(() => {});
    return () => controller.abort();
  }, [token, project]);
  const groups = new Map<string, number>();
  for (const path of paths ?? []) {
    if (!path.startsWith("ossie/")) continue;
    const directory = path.includes("/")
      ? path.slice(0, path.lastIndexOf("/"))
      : path;
    groups.set(directory, (groups.get(directory) ?? 0) + 1);
  }
  return (
    <>
      <div className="datasource-stats">
        <span>
          <b>{instances ?? "—"}</b> 拉取实例
        </span>
        <span>
          <b>{total ?? "—"}</b> 表
        </span>
        <span>
          <b>—</b> 字段
        </span>
        <span>
          <b>
            {pulls?.[0] ? new Date(pulls[0].started_at).toLocaleString() : "—"}
          </b>{" "}
          最近拉取
        </span>
        {canTriggerPull && (
          <Button type="primary" onClick={onShowPulls}>
            发起拉取
          </Button>
        )}
      </div>
      <div className="datasource-cards">
        <section className="card">
          <h3>拉取历史</h3>
          {pulls?.slice(0, 3).map((pull) => (
            <div key={pull.id}>
              {new Date(pull.started_at).toLocaleString()} ·{" "}
              {pull.instance_id ?? "—"} · {pull.tables} 表 · {pull.status}
            </div>
          ))}
          <Button type="link" onClick={onShowPulls}>
            全部拉取记录
          </Button>
        </section>
        <section className="card">
          <h3>ossie 文件</h3>
          {Array.from(groups, ([path, count]) => (
            <div key={path}>
              {path} · {count} 文件
            </div>
          ))}
          {groups.size === 0 && <div>—</div>}
          <small>拉取器独占写入，不经大模型加工</small>
          <div>
            <a
              href={`/source?${new URLSearchParams([
                ["project", project],
                ["prefix", "ossie/"],
                ["prefix", "pulls/"],
              ])}`}
            >
              浏览源文件
            </a>
          </div>
        </section>
      </div>
    </>
  );
}
