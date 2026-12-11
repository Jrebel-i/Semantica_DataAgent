import { useEffect, useState } from "react";
import { Button, Input } from "antd";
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

function rowRef(item: Row) {
  if (item.ref) return item.ref;
  if (!item.source) return undefined;
  const file = item.source.split("/").pop() ?? "";
  const stem = file.replace(/\.ya?ml$/i, "");
  return stem ? `override:${stem}` : undefined;
}

export function ModelLists({
  section,
  token,
  project,
  messages,
  onOpen,
}: {
  section: "metrics" | "overrides";
  token: string;
  project: string;
  messages: Messages;
  onOpen?: (ref: string) => void;
}) {
  const [items, setItems] = useState<Row[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [search, setSearch] = useState("");
  const [retry, setRetry] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const [forbidden, setForbidden] = useState(false);
  useEffect(() => {
    setPage(1);
    setItems([]);
    setTotal(0);
    setSearch("");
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
  const needle = search.trim().toLowerCase();
  const filtered = items.filter((item) =>
    [item.name, item.ref, item.target, item.section]
      .filter((value): value is string => Boolean(value))
      .join(" ")
      .toLowerCase()
      .includes(needle),
  );
  return (
    <>
      <Input
        aria-label={messages.modelListSearch}
        placeholder={messages.modelListSearch}
        allowClear
        value={search}
        onChange={(event) => setSearch(event.target.value)}
      />
      {needle && (
        <p role="status" className="muted">
          {filtered.length
            ? messages.modelListFiltered
                .replace("{loaded}", String(items.length))
                .replace("{matched}", String(filtered.length))
            : messages.modelListNoMatch}
        </p>
      )}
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
        {filtered.map((item) => {
          const ref = rowRef(item);
          const content = (
            <>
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
                {item.status === "applied"
                  ? messages.modelApplied
                  : item.status}
              </span>
              <code>{item.expression ?? item.source}</code>
            </>
          );
          return (
            <li key={item.ref ?? `${item.section}:${item.target}`}>
              {onOpen && ref ? (
                <button
                  type="button"
                  className="zone-option"
                  onClick={() => onOpen(ref)}
                >
                  {content}
                </button>
              ) : (
                <div className="zone-option">{content}</div>
              )}
            </li>
          );
        })}
      </ul>
      {items.length < total && (
        <Button loading={loading} onClick={() => setPage((value) => value + 1)}>
          {messages.loadMore} ({total - items.length})
        </Button>
      )}
    </>
  );
}
