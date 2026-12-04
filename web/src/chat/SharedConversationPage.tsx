import { useEffect, useState } from "react";
import { Alert, Button } from "antd";
import { CopyOutlined } from "@ant-design/icons";
import type { components } from "../api";
import type { Language, Messages } from "../i18n";
import { LanguageSwitcher } from "../LanguageSwitcher";
import { readErrorDetail } from "../httpErrors";
import { copyText } from "./sse";
import { TurnBlock } from "./TurnBlock";

export type SharedTurn = components["schemas"]["SharedTurnView"];
export type SharedConversation =
  components["schemas"]["SharedConversationDetail"];

function shortConversationId(id: string) {
  return id.length > 12 ? `${id.slice(0, 8)}…` : id;
}

function formatSharedTime(value: string) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString();
}

export function SharedConversationPage({
  shareId,
  messages: t,
  language,
  isDark,
  loggedIn,
  onChangeLanguage,
  onToggleTheme,
  onBackToWorkbench,
}: {
  shareId: string;
  messages: Messages;
  language: Language;
  isDark: boolean;
  loggedIn: boolean;
  onChangeLanguage: () => void;
  onToggleTheme: () => void;
  onBackToWorkbench: () => void;
}) {
  const [loading, setLoading] = useState(true);
  const [notFound, setNotFound] = useState(false);
  const [error, setError] = useState("");
  const [detail, setDetail] = useState<SharedConversation | null>(null);
  const [copied, setCopied] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    if (!shareId) {
      setLoading(false);
      setNotFound(true);
      setDetail(null);
      return;
    }
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    setNotFound(false);
    setError("");
    setDetail(null);
    void fetch(`/api/v1/shared/${encodeURIComponent(shareId)}`, {
      signal: controller.signal,
    })
      .then(async (response) => {
        if (response.status === 404) {
          if (active) setNotFound(true);
          return null;
        }
        if (!response.ok) {
          throw new Error(await readErrorDetail(response, t.operationFailed));
        }
        return (await response.json()) as SharedConversation;
      })
      .then((data) => {
        if (!active || !data) return;
        setDetail(data);
      })
      .catch((caught) => {
        if (!active || controller.signal.aborted) return;
        setError(caught instanceof Error ? caught.message : t.operationFailed);
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [shareId, t.operationFailed]);

  async function copySql(sql: string) {
    setError("");
    setCopied("");
    try {
      const { verified } = await copyText(sql);
      if (verified) setCopied(sql);
      else setError(t.copyUnverified);
    } catch {
      setError(t.copyError);
    }
  }

  async function handleCopyConversationId(id: string) {
    setError("");
    setNotice("");
    try {
      const { verified } = await copyText(id);
      if (verified) setNotice(t.conversationIdCopied);
      else setError(t.copyUnverified);
    } catch {
      setError(t.copyError);
    }
  }

  return (
    <div className="shared-page">
      <header className="shared-page-header">
        <div className="shared-page-topbar">
          <div className="shared-page-brand-group">
            <span className="shared-page-brand">
              semantica<span className="brand-slash">/</span>workbench
            </span>
            <span className="shared-page-readonly-badge">
              {t.sharedReadOnlyBadge}
            </span>
          </div>
          <div className="shared-page-controls">
            <Button
              size="small"
              autoInsertSpace={false}
              onClick={onToggleTheme}
            >
              {isDark ? t.themeSwitchLight : t.themeSwitchDark}
            </Button>
            <LanguageSwitcher language={language} onChange={onChangeLanguage} />
            {loggedIn && (
              <Button
                size="small"
                type="primary"
                autoInsertSpace={false}
                onClick={onBackToWorkbench}
              >
                {t.backToWorkbench}
              </Button>
            )}
          </div>
        </div>
        {detail && (
          <div className="shared-page-summary">
            <h1 className="shared-page-title">{detail.title}</h1>
            <div className="shared-page-meta">
              {detail.project_name && (
                <span className="chat-header-project">
                  {detail.project_name}
                </span>
              )}
              {detail.model && (
                <span className="shared-page-model">{detail.model}</span>
              )}
              <button
                type="button"
                className="chat-header-id mono"
                title={detail.conversation_id}
                aria-label={`${t.copyConversationId}: ${detail.conversation_id}`}
                onClick={() =>
                  void handleCopyConversationId(detail.conversation_id)
                }
              >
                <CopyOutlined aria-hidden="true" />
                <span>ID: {shortConversationId(detail.conversation_id)}</span>
              </button>
              {detail.shared_at && (
                <span className="shared-page-time">
                  {t.sharedAt}: {formatSharedTime(detail.shared_at)}
                </span>
              )}
            </div>
          </div>
        )}
      </header>
      <div className="shared-page-body">
        {loading && <p className="muted">{t.loadingConversation}</p>}
        {!loading && error && (
          <Alert
            type={error === t.copyUnverified ? "warning" : "error"}
            title={error}
          />
        )}
        {!loading && notFound && (
          <section className="shared-page-empty" aria-live="polite">
            <h2>{t.sharedNotFoundTitle}</h2>
            <p className="muted">{t.sharedNotFoundDesc}</p>
            {loggedIn && (
              <Button
                type="primary"
                autoInsertSpace={false}
                onClick={onBackToWorkbench}
              >
                {t.backToWorkbench}
              </Button>
            )}
          </section>
        )}
        {!loading && detail && (
          <div className="shared-page-turns">
            {notice && (
              <Alert
                type="success"
                title={notice}
                closable
                onClose={() => setNotice("")}
              />
            )}
            {detail.turns.map((turn) => (
              <TurnBlock
                key={turn.id}
                turn={turn}
                messages={t}
                copied={copied}
                onCopy={(sql) => void copySql(sql)}
                readOnly
              />
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
