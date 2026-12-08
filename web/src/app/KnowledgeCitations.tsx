import { useEffect, useState } from "react";
import { Button } from "antd";
import type { Messages } from "../i18n";

interface Citation {
  conversation_id: string;
  turn_id: number;
  sequence: number;
  cited_at: string;
}

export function KnowledgeCitations({
  token,
  project,
  entry,
  generation,
  rev,
  messages: t,
}: {
  token: string;
  project: string;
  entry: string;
  generation?: string;
  rev?: string;
  messages: Messages;
}) {
  const [rows, setRows] = useState<Citation[]>();
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const query = new URLSearchParams({ project, entry_id: entry });
    if (generation) query.set("generation", generation);
    if (rev) query.set("rev", rev);
    setFailed(false);
    void fetch(`/api/v1/knowledge-citations?${query}`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then(async (response) => {
        if (!response.ok) throw new Error(String(response.status));
        const result = await response.json();
        if (!Array.isArray(result)) throw new Error("Invalid citation list");
        if (!controller.signal.aborted) setRows(result);
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => controller.abort();
  }, [entry, generation, project, rev, retry, token]);

  if (failed)
    return (
      <p role="alert">
        {t.citationsFailed}{" "}
        <Button onClick={() => setRetry(retry + 1)}>{t.retry}</Button>
      </p>
    );
  if (!rows) return <p role="status">{t.listLoading}</p>;
  if (!rows.length) return <p>{t.citationsEmpty}</p>;
  return (
    <ul>
      {rows.map((row) => (
        <li
          key={JSON.stringify([row.conversation_id, row.turn_id, row.sequence])}
        >
          <a
            href={`/chat/${encodeURIComponent(row.conversation_id)}#turn-${row.turn_id}`}
          >
            {t.citedAnswer.replace("{turn}", String(row.turn_id))}
          </a>
          {" · "}
          <time dateTime={row.cited_at}>{row.cited_at}</time>
        </li>
      ))}
    </ul>
  );
}
