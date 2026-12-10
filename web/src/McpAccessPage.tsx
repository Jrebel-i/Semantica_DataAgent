import { useCallback, useEffect, useState } from "react";
import { Alert, Button, Input, Space, Tag, Typography } from "antd";
import type { Messages } from "./i18n";
import { copyText } from "./chat/sse";

const SERVER_NAME = "semantica-dataagent";
const MASK = "••••••••";
const SA_PLACEHOLDER = "<YOUR_MCP_SA_TOKEN>";

type PersonalSaStatus = {
  configured: boolean;
  id?: string | null;
  masked_preview?: string | null;
  created_at?: string | null;
  last_used_at?: string | null;
};

type PersonalSaCreated = PersonalSaStatus & {
  token: string;
};

function formatTime(value: string | null | undefined) {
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
  const [saStatus, setSaStatus] = useState<PersonalSaStatus>({
    configured: false,
  });
  const [saBusy, setSaBusy] = useState(false);
  const [createdSaToken, setCreatedSaToken] = useState("");

  const loadSaStatus = useCallback(async () => {
    try {
      const response = await fetch("/api/v1/me/sa", {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!response.ok) return;
      const data = (await response.json()) as PersonalSaStatus;
      if (data && typeof data.configured === "boolean") {
        setSaStatus(data);
      }
    } catch {
      // Non-fatal in environments without SA endpoint stubbed.
    }
  }, [token]);

  useEffect(() => {
    void loadSaStatus();
  }, [loadSaStatus]);

  const effectiveToken =
    createdSaToken || (authMethod === "token" ? token : "");
  const displayToken = effectiveToken || SA_PLACEHOLDER;
  const connectionUrl = url.trim();
  const cursorConfig = JSON.stringify(
    {
      mcpServers: {
        [SERVER_NAME]: {
          url: connectionUrl,
          headers: {
            Authorization: `Bearer ${displayToken}`,
          },
        },
      },
    },
    null,
    2,
  );
  const claudeCommand = `claude mcp add --transport http ${SERVER_NAME} ${connectionUrl} --header "Authorization: Bearer ${displayToken}"`;
  const codexConfig = `[mcp_servers.${SERVER_NAME}]\nurl = "${connectionUrl}"\nhttp_headers = { "Authorization" = "Bearer ${displayToken}" }`;
  const masked = (value: string) =>
    revealed || !effectiveToken
      ? value
      : value.split(effectiveToken).join(MASK);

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

  async function handleGenerateOrRotateSa() {
    setSaBusy(true);
    setNotice("");
    setError("");
    try {
      const response = await fetch("/api/v1/me/sa", {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!response.ok) throw new Error();
      const created = (await response.json()) as PersonalSaCreated;
      setSaStatus(created);
      setCreatedSaToken(created.token);
      setRevealed(true);
      setNotice(t.personalSaGeneratedNotice);
    } catch {
      setError(t.personalSaActionError);
    } finally {
      setSaBusy(false);
    }
  }

  async function handleRevokeSa() {
    setSaBusy(true);
    setNotice("");
    setError("");
    try {
      const response = await fetch("/api/v1/me/sa", {
        method: "DELETE",
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!response.ok) throw new Error();
      setSaStatus({ configured: false });
      setCreatedSaToken("");
      setNotice(t.personalSaRevokedNotice);
    } catch {
      setError(t.personalSaActionError);
    } finally {
      setSaBusy(false);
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
            <h2 className="card-title">{t.personalSaTitle}</h2>
            <p className="field-hint">{t.personalSaHint}</p>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            {saStatus.configured && saStatus.masked_preview && (
              <Tag style={{ fontFamily: "monospace", marginInlineEnd: 0 }}>
                {saStatus.masked_preview}
              </Tag>
            )}
            <Tag
              color={saStatus.configured ? "success" : "default"}
              style={{ marginInlineEnd: 0 }}
            >
              {saStatus.configured
                ? t.personalSaConfigured
                : t.personalSaUnconfigured}
            </Tag>
          </div>
        </div>
        {saStatus.configured && (
          <Space wrap style={{ marginBottom: 12 }}>
            <Typography.Text type="secondary">
              {t.personalSaCreatedAt}: {formatTime(saStatus.created_at)}
            </Typography.Text>
            <Typography.Text type="secondary">
              {t.personalSaLastUsedAt}: {formatTime(saStatus.last_used_at)}
            </Typography.Text>
          </Space>
        )}
        <Space wrap>
          <Button
            type="primary"
            loading={saBusy}
            onClick={() => void handleGenerateOrRotateSa()}
          >
            {saStatus.configured ? t.personalSaRotate : t.personalSaGenerate}
          </Button>
          {saStatus.configured && (
            <Button
              danger
              loading={saBusy}
              onClick={() => void handleRevokeSa()}
            >
              {t.personalSaRevoke}
            </Button>
          )}
        </Space>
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
            <h2 className="card-title">{t.cursorConfig}</h2>
            <Button onClick={() => void copy(cursorConfig, t.cursorCopied)}>
              {t.copyCursor}
            </Button>
          </div>
          <div className="code-panel">
            <pre aria-label={t.cursorConfig}>
              <code>{masked(cursorConfig)}</code>
            </pre>
          </div>
        </section>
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
