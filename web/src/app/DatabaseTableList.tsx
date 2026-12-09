import { useEffect, useState } from "react";
import type { components } from "../api";
import type { Database } from "./PhysicalHierarchyGraph";

type Table = components["schemas"]["PhysicalTable"];
type Page = { items: { ref: string }[]; next_cursor: string | null };

export function DatabaseTableList({
  database,
  initialSearch,
  token,
  project,
  generation,
  onTableClick,
}: {
  database: Database;
  initialSearch: string;
  token: string;
  project: string;
  generation?: string;
  onTableClick: (table: Table) => void;
}) {
  const [search, setSearch] = useState(initialSearch);
  const [cursor, setCursor] = useState<string | null>(null);
  const [page, setPage] = useState<Page | null>(null);
  const [error, setError] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setPage(null);
    setError(false);
    const query = new URLSearchParams({
      project,
      database: database.name,
      view: "summary",
      page_size: "50",
    });
    if (search) query.set("search", search);
    if (cursor) query.set("cursor", cursor);
    void fetch(`/api/v1/tables?${query}`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then((response) => {
        if (!response.ok) throw new Error();
        return response.json() as Promise<Page>;
      })
      .then((value) => {
        if (!controller.signal.aborted) setPage(value);
      })
      .catch(() => {
        if (!controller.signal.aborted) setError(true);
      });
    return () => controller.abort();
  }, [database, token, project, generation, search, cursor]);
  const tables = new Map(database.tables.map((table) => [table.ref, table]));
  return (
    <section aria-label="表列表">
      <h2>{database.name || "未归属"} 的表</h2>
      <input
        aria-label="过滤表名"
        value={search}
        onChange={(event) => {
          setSearch(event.target.value);
          setCursor(null);
        }}
      />
      {error && <p role="alert">加载表列表失败</p>}
      {!error && !page && <p role="status">加载表列表中</p>}
      <ul>
        {page?.items.map((item) => {
          const table = tables.get(item.ref);
          return table &&
            table.name.toLowerCase().includes(search.toLowerCase()) ? (
            <li key={table.ref}>
              <button type="button" onClick={() => onTableClick(table)}>
                {table.name}
              </button>
            </li>
          ) : null;
        })}
      </ul>
      {page && (
        <button
          type="button"
          disabled={!cursor}
          onClick={() => setCursor(null)}
        >
          首页
        </button>
      )}
      {page?.next_cursor && (
        <button type="button" onClick={() => setCursor(page.next_cursor)}>
          下一页
        </button>
      )}
    </section>
  );
}
