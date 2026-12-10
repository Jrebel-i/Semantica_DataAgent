import { useEffect, useState } from "react";
import { Button } from "antd";
import type { Messages } from "../i18n";
import { ListState } from "./ListState";

type Row = {
  ref?: string;
  name?: string;
  concept_ref?: string | null;
  dialect?: string;
  expression?: string;
  mapping_state?: string;
  section?: string;
  target?: string;
  source?: string;
  status?: string;
};

export function ModelLists({
  section,
  token,
  project,
  messages,
}: {
  section: "metrics" | "overrides";
  token: string;
  project: string;
  messages: Messages;
}) {
  const [items, setItems] = useState<Row[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [retry, setRetry] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const [forbidden, setForbidden] = useState(false);
  useEffect(() => {
    setPage(1);
    setItems([]);
    setTotal(0);
  }, [project, section]);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(false);
    setForbidden(false);
    const params = new URLSearchParams({ project, page: String(page) });
    void fetch(`/api/v1/${section}?${params}`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then(async (response) => {
        if (response.status === 403) {
          setForbidden(true);
          return null;
        }
        if (!response.ok) throw new Error(String(response.status));
        return (await response.json()) as { items: Row[]; total: number };
      })
      .then((result) => {
        if (!controller.signal.aborted && result) {
          setItems((previous) =>
            page === 1 ? result.items : [...previous, ...result.items],
          );
          setTotal(result.total);
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) setError(true);
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [section, token, project, page, retry]);
  return (
    <>
      {forbidden && <ListState kind="forbidden" messages={messages} />}
      {error && (
        <ListState
          kind={page === 1 ? "first-error" : "more-error"}
          messages={messages}
          onRetry={() => setRetry((value) => value + 1)}
        />
      )}
      {loading && !items.length && (
        <ListState kind="loading" messages={messages} />
      )}
      {!loading && !error && !forbidden && !items.length && (
        <ListState kind="empty" messages={messages} />
      )}
      <ul className="zone-option-list">
        {items.map((item) => (
          <li
            key={item.ref ?? `${item.section}:${item.target}`}
            className="zone-option"
          >
            <span>{item.name ?? item.target}</span>
            <code>{item.ref ?? item.section}</code>
            <span>
              {item.concept_ref} {item.dialect}{" "}
              {item.mapping_state === "mapped"
                ? messages.modelMapped
                : item.mapping_state === "unmapped"
                  ? messages.modelUnmapped
                  : item.mapping_state === "dangling"
                    ? messages.modelDangling
                    : ""}{" "}
              {item.status === "applied" ? messages.modelApplied : item.status}
            </span>
            <code>{item.expression ?? item.source}</code>
          </li>
        ))}
      </ul>
      {items.length < total && (
        <Button loading={loading} onClick={() => setPage((value) => value + 1)}>
          {messages.loadMore} ({total - items.length})
        </Button>
      )}
    </>
  );
}
