import { useCallback, useEffect, useState } from "react";
import { Alert, Button, Input, Space, Table, Tag } from "antd";
import type { Messages } from "./i18n";
import { copyText } from "./chat/sse";
import { TableScroll } from "./TableScroll";

const SERVER_NAME = "semantica-dataagent";
const MASK = "••••••••";
const SA_PLACEHOLDER = "<YOUR_MCP_SA_TOKEN>";

type McpServiceAccountRow = {
  id: string;
  name: string;
  token_prefix: string;
  status: "active" | "revoked";
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
};

type McpServiceAccountCreated = McpServiceAccountRow & {
  token: string;
};

function formatTime(value: string | null) {
  return value ? new Date(value).toLocaleString() : "—";
}

export function defaultMcpUrl(location = window.location) {
  const directory = location.pathname.endsWith("/")
    ? location.pathname
    : location.pathname.slice(0, location.pathname.lastIndexOf("/") + 1);
  return new URL(`${directory}mcp/`, location.origin).toString();
}

export function McpAccessPage({
  token,
  messages: t,
  authMethod = "token",
}: {
  token: string;
  messages: Messages;
  authMethod?: "token" | "session";
}) {
  const [url, setUrl] = useState(defaultMcpUrl);
  const [revealed, setRevealed] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [saRows, setSaRows] = useState<McpServiceAccountRow[]>([]);
  const [saName, setSaName] = useState("");
  const [saBusy, setSaBusy] = useState(false);
  const [revokingId, setRevokingId] = useState<string | null>(null);
  const [createdSaToken, setCreatedSaToken] = useState("");

  const loadSaRows = useCallback(async () => {
    try {
      const response = await fetch("/api/v1/me/mcp-sa", {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!response.ok) return;
      const rows = (await response.json()) as McpServiceAccountRow[];
      if (Array.isArray(rows)) setSaRows(rows);
    } catch {
      // Non-fatal in environments without SA endpoint stubbed.
    }
  }, [token]);

  useEffect(() => {
    void loadSaRows();
  }, [loadSaRows]);

  const effectiveToken =
    createdSaToken || (authMethod === "token" ? token : "");
  const displayToken = effectiveToken || SA_PLACEHOLDER;
  const connectionUrl = url.trim();
  const claudeCommand = `claude mcp add --transport http ${SERVER_NAME} ${connectionUrl} --header "Authorization: Bearer ${displayToken}"`;
  const codexConfig = `[mcp_servers.${SERVER_NAME}]\nurl = "${connectionUrl}"\nhttp_headers = { "Authorization" = "Bearer ${displayToken}" }`;
  const masked = (value: string) =>
    revealed || !effectiveToken ? value : value.split(effectiveToken).join(MASK);

  async function copy(value: string, message: string) {
    setNotice("");
    setError("");
    try {
      const { verified } = await copyText(value);
      if (verified) setNotice(message);
      else setError(t.copyUnverified);
    } catch {
      setError(t.copyError);
    }
  }

  async function handleCreateSa() {
    const trimmed = saName.trim();
    if (!trimmed) return;
    setSaBusy(true);
    setNotice("");
    setError("");
    try {
      const response = await fetch("/api/v1/me/mcp-sa", {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ name: trimmed }),
      });
      if (!response.ok) throw new Error();
      const created = (await response.json()) as McpServiceAccountCreated;
      setCreatedSaToken(created.token);
      setRevealed(true);
      setSaName("");
      setNotice(t.mcpSaCreatedNotice);
      await loadSaRows();
    } catch {
      setError(t.mcpSaCreateError);
    } finally {
      setSaBusy(false);
    }
  }

  async function handleRevokeSa(saId: string) {
    setRevokingId(saId);
    setNotice("");
    setError("");
    try {
      const response = await fetch(`/api/v1/me/mcp-sa/${saId}`, {
        method: "DELETE",
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!response.ok) throw new Error();
      setNotice(t.mcpSaRevoked);
      await loadSaRows();
    } catch {
      setError(t.mcpSaRevokeError);
    } finally {
      setRevokingId(null);
    }
  }

  async function downloadSkill() {
    try {
      const response = await fetch("/api/v1/skill", {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!response.ok) throw new Error();
      const disposition = response.headers.get("Content-Disposition") || "";
      const filename =
        /filename="?([^";]+)"?/i.exec(disposition)?.[1] || "SKILL.md";
      const href = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = href;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(href);
      setError("");
    } catch {
      setError(t.downloadError);
    }
  }

  return (
    <section className="stack admin-page">
      <div className="page-header">
        <div>
          <h1 className="page-title">{t.mcpAccess}</h1>
          <p className="page-subtitle">{t.mcpIntro}</p>
        </div>
      </div>
      {notice && <Alert type="success" title={notice} />}
      {error && (
        <Alert
          type={error === t.copyUnverified ? "warning" : "error"}
          title={error}
        />
      )}
      <section className="card section-card">
        <div className="card-title-row">
          <div>
            <h2 className="card-title">{t.mcpSaTitle}</h2>
            <p className="field-hint">{t.mcpSaHint}</p>
          </div>
        </div>
        <Space.Compact style={{ width: "100%", maxWidth: 480, marginBottom: 16 }}>
          <Input
            aria-label={t.mcpSaNameColumn}
            placeholder={t.mcpSaNamePlaceholder}
            value={saName}
            onChange={(event) => setSaName(event.target.value)}
            onPressEnter={() => void handleCreateSa()}
          />
          <Button
            type="primary"
            loading={saBusy}
            disabled={!saName.trim()}
            onClick={() => void handleCreateSa()}
          >
            {t.mcpSaCreate}
          </Button>
        </Space.Compact>
        {saRows.length > 0 ? (
          <TableScroll label={t.mcpSaTitle}>
            <Table<McpServiceAccountRow>
              rowKey="id"
              size="small"
              pagination={false}
              dataSource={saRows}
              columns={[
                { title: t.mcpSaNameColumn, dataIndex: "name", key: "name" },
                {
                  title: t.mcpSaPrefixColumn,
                  dataIndex: "token_prefix",
                  key: "token_prefix",
                  render: (value: string) => <code>{value}…</code>,
                },
                {
                  title: t.mcpSaStatusColumn,
                  dataIndex: "status",
                  key: "status",
                  render: (value: "active" | "revoked") => (
                    <Tag color={value === "active" ? "green" : "default"}>
                      {value === "active"
                        ? t.mcpSaStatusActive
                        : t.mcpSaStatusRevoked}
                    </Tag>
                  ),
                },
                {
                  title: t.mcpSaCreatedAtColumn,
                  dataIndex: "created_at",
                  key: "created_at",
                  render: (value: string) => formatTime(value),
                },
                {
                  title: t.mcpSaLastUsedAtColumn,
                  dataIndex: "last_used_at",
                  key: "last_used_at",
                  render: (value: string | null) => formatTime(value),
                },
                {
                  title: t.mcpSaActionsColumn,
                  key: "actions",
                  render: (_: unknown, row: McpServiceAccountRow) =>
                    row.status === "active" ? (
                      <Button
                        size="small"
                        danger
                        loading={revokingId === row.id}
                        onClick={() => void handleRevokeSa(row.id)}
                      >
                        {t.mcpSaRevoke}
                      </Button>
                    ) : null,
                },
              ]}
            />
          </TableScroll>
        ) : (
          <p className="field-hint">{t.mcpSaEmpty}</p>
        )}
      </section>
      <div className="mcp-grid">
        <section className="card section-card">
          <div className="field">
            <label className="field-label" htmlFor="mcp-url">
              {t.mcpUrl}
            </label>
            <Input
              id="mcp-url"
              aria-label={t.mcpUrl}
              value={url}
              onChange={(event) => setUrl(event.target.value)}
            />
            <p className="field-hint">{t.mcpUrlHint}</p>
          </div>
        </section>
        <section className="card section-card">
          <div className="card-title-row">
            <h2 className="card-title">{t.currentToken}</h2>
            <Space wrap>
              <Button
                disabled={!effectiveToken}
                onClick={() => setRevealed((value) => !value)}
              >
                {revealed ? t.hideToken : t.showToken}
              </Button>
              <Button
                disabled={!effectiveToken}
                onClick={() => void copy(effectiveToken, t.tokenCopied)}
              >
                {t.copyToken}
              </Button>
            </Space>
          </div>
          {!effectiveToken ? (
            <p className="field-hint">{t.mcpSaGenerateHint}</p>
          ) : (
            <div className="code-panel">
              <pre aria-label={t.currentToken}>
                <code>{revealed ? effectiveToken : MASK}</code>
              </pre>
            </div>
          )}
        </section>
      </div>
      <div className="mcp-grid">
        <section className="card section-card">
          <div className="card-title-row">
            <h2 className="card-title">{t.claudeCommand}</h2>
            <Button onClick={() => void copy(claudeCommand, t.claudeCopied)}>
              {t.copyClaude}
            </Button>
          </div>
          <div className="code-panel">
            <pre aria-label={t.claudeCommand}>
              <code>{masked(claudeCommand)}</code>
            </pre>
          </div>
        </section>
        <section className="card section-card">
          <div className="card-title-row">
            <h2 className="card-title">{t.codexConfig}</h2>
            <Button onClick={() => void copy(codexConfig, t.codexCopied)}>
              {t.copyCodex}
            </Button>
          </div>
          <div className="code-panel">
            <pre aria-label={t.codexConfig}>
              <code>{masked(codexConfig)}</code>
            </pre>
          </div>
        </section>
      </div>
      <section className="card section-card">
        <div className="card-title-row">
          <h2 className="card-title">{t.downloadSkill}</h2>
        </div>
        <Button onClick={() => void downloadSkill()}>{t.downloadSkill}</Button>
      </section>
    </section>
  );
}
