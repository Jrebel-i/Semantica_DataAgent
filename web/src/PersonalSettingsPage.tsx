import { useEffect, useState } from "react";
import { Alert, Button, Input, Space, Tag, Typography } from "antd";
import type { Language, Messages } from "./i18n";
import { LanguageSwitcher } from "./LanguageSwitcher";
import { copyText } from "./chat/sse";
import { readErrorDetail } from "./httpErrors";

type PersonalSaStatus = {
  configured: boolean;
  id?: string | null;
  masked_preview?: string | null;
  created_at?: string | null;
  last_used_at?: string | null;
};

export function PersonalSettingsPage({
  token,
  messages: t,
  language,
  role,
  onChangeLanguage,
  onChanged,
}: {
  token: string;
  messages: Messages;
  language: Language;
  role?: string;
  onChangeLanguage: () => void;
  onChanged?: (value: boolean) => void;
}) {
  const [value, setValue] = useState("");
  const [configured, setConfigured] = useState(false);
  const [maskedPreview, setMaskedPreview] = useState<string | null>(null);
  const [llmKeyValue, setLlmKeyValue] = useState("");
  const [llmKeyConfigured, setLlmKeyConfigured] = useState(false);
  const [llmKeyMaskedPreview, setLlmKeyMaskedPreview] = useState<string | null>(
    null,
  );
  const [llmKeyBusy, setLlmKeyBusy] = useState(false);
  const [envVars, setEnvVars] = useState<
    Array<{ name: string; masked_preview?: string | null }>
  >([]);
  const [envKeyDraft, setEnvKeyDraft] = useState("");
  const [envValueDraft, setEnvValueDraft] = useState("");
  const [envBusy, setEnvBusy] = useState(false);
  const [envError, setEnvError] = useState("");
  const [error, setError] = useState("");
  const [saStatus, setSaStatus] = useState<PersonalSaStatus>({
    configured: false,
  });
  const [saPlaintext, setSaPlaintext] = useState("");
  const [saBusy, setSaBusy] = useState(false);
  const [saNotice, setSaNotice] = useState("");
  const [saError, setSaError] = useState("");
  const [oldPassword, setOldPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [pwBusy, setPwBusy] = useState(false);
  const [pwNotice, setPwNotice] = useState("");
  const [pwError, setPwError] = useState("");

  const headers = {
    Authorization: `Bearer ${token}`,
    "Content-Type": "application/json",
  };
  useEffect(() => {
    void fetch("/api/v1/me/dtb-token", {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then(async (r) => {
        if (!r.ok) throw new Error();
        const data = (await r.json()) as {
          configured: boolean;
          masked_preview?: string | null;
        };
        setConfigured(data.configured);
        setMaskedPreview(data.masked_preview ?? null);
        onChanged?.(data.configured);
      })
      .catch(() => setError(t.error));
    void fetch("/api/v1/me/llm-key", {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then(async (r) => {
        if (!r.ok) throw new Error();
        const data = (await r.json()) as {
          configured: boolean;
          masked_preview?: string | null;
        };
        setLlmKeyConfigured(data.configured);
        setLlmKeyMaskedPreview(data.masked_preview ?? null);
      })
      .catch(() => setError(t.error));
    void fetch("/api/v1/me/env-vars", {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then(async (r) =>
        r.ok
          ? ((await r.json()) as Array<{
              name: string;
              masked_preview?: string | null;
            }>)
          : [],
      )
      .then((rows) => setEnvVars(Array.isArray(rows) ? rows : []))
      .catch(() => setEnvVars([]));
    void fetch("/api/v1/me/sa", {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then(async (r) => (r.ok ? ((await r.json()) as PersonalSaStatus) : null))
      .then((data) => {
        if (data && typeof data.configured === "boolean") {
          setSaStatus(data);
        }
      })
      .catch(() => {
        // Non-fatal in unit tests that do not stub /api/v1/me/sa.
      });
  }, [token, t.error, onChanged]);

  async function save(next: string) {
    try {
      const response = await fetch("/api/v1/me/dtb-token", {
        method: "PUT",
        headers,
        body: JSON.stringify({ token: next }),
      });
      if (!response.ok) throw new Error();
      const data = (await response.json()) as {
        configured: boolean;
        masked_preview?: string | null;
      };
      setConfigured(data.configured);
      setMaskedPreview(data.masked_preview ?? null);
      onChanged?.(data.configured);
      setValue("");
      setError("");
    } catch {
      setError(t.error);
    }
  }

  async function saveLlmKey(next: string) {
    setLlmKeyBusy(true);
    try {
      const response = await fetch("/api/v1/me/llm-key", {
        method: "PUT",
        headers,
        body: JSON.stringify({ api_key: next }),
      });
      if (!response.ok) {
        throw new Error(await readErrorDetail(response, t.error));
      }
      const data = (await response.json()) as {
        configured: boolean;
        masked_preview?: string | null;
      };
      setLlmKeyConfigured(data.configured);
      setLlmKeyMaskedPreview(data.masked_preview ?? null);
      setLlmKeyValue("");
      setError("");
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t.error);
    } finally {
      setLlmKeyBusy(false);
    }
  }

  async function saveEnvVar() {
    const cleanKey = envKeyDraft.trim();
    const cleanVal = envValueDraft.trim();
    if (!cleanKey || !cleanVal) return;
    setEnvBusy(true);
    setEnvError("");
    try {
      const response = await fetch(
        `/api/v1/me/env-vars/${encodeURIComponent(cleanKey)}`,
        {
          method: "PUT",
          headers,
          body: JSON.stringify({ value: cleanVal }),
        },
      );
      if (!response.ok) {
        throw new Error(await readErrorDetail(response, t.error));
      }
      const saved = (await response.json()) as {
        name: string;
        masked_preview?: string | null;
      };
      setEnvVars((prev) => {
        const rest = prev.filter((item) => item.name !== saved.name);
        return [...rest, saved].sort((a, b) => a.name.localeCompare(b.name));
      });
      setEnvKeyDraft("");
      setEnvValueDraft("");
    } catch (caught) {
      setEnvError(caught instanceof Error ? caught.message : t.error);
    } finally {
      setEnvBusy(false);
    }
  }

  async function deleteEnvVar(name: string) {
    setEnvBusy(true);
    setEnvError("");
    try {
      const response = await fetch(
        `/api/v1/me/env-vars/${encodeURIComponent(name)}`,
        {
          method: "DELETE",
          headers: { Authorization: `Bearer ${token}` },
        },
      );
      if (!response.ok) {
        throw new Error(await readErrorDetail(response, t.error));
      }
      setEnvVars((prev) => prev.filter((item) => item.name !== name));
    } catch (caught) {
      setEnvError(caught instanceof Error ? caught.message : t.error);
    } finally {
      setEnvBusy(false);
    }
  }

  async function handleGenerateOrRotateSa() {
    setSaBusy(true);
    setSaNotice("");
    setSaError("");
    try {
      const response = await fetch("/api/v1/me/sa", {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!response.ok) {
        throw new Error(
          await readErrorDetail(response, t.personalSaActionError),
        );
      }
      const data = (await response.json()) as PersonalSaStatus & {
        token: string;
      };
      setSaStatus(data);
      setSaPlaintext(data.token);
      setSaNotice(t.personalSaGeneratedNotice);
    } catch (caught) {
      setSaError(
        caught instanceof Error ? caught.message : t.personalSaActionError,
      );
    } finally {
      setSaBusy(false);
    }
  }

  async function handleRevokeSa() {
    setSaBusy(true);
    setSaNotice("");
    setSaError("");
    try {
      const response = await fetch("/api/v1/me/sa", {
        method: "DELETE",
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!response.ok) {
        throw new Error(
          await readErrorDetail(response, t.personalSaActionError),
        );
      }
      setSaStatus({ configured: false });
      setSaPlaintext("");
      setSaNotice(t.personalSaRevokedNotice);
    } catch (caught) {
      setSaError(
        caught instanceof Error ? caught.message : t.personalSaActionError,
      );
    } finally {
      setSaBusy(false);
    }
  }

  async function handleCopySa() {
    if (!saPlaintext) return;
    try {
      const { verified } = await copyText(saPlaintext);
      if (verified) setSaNotice(t.tokenCopied);
      else setSaError(t.copyUnverified);
    } catch {
      setSaError(t.copyError);
    }
  }

  async function handleChangeAdminPassword() {
    setPwNotice("");
    setPwError("");
    if (newPassword.length < 8 || !newPassword.trim()) {
      setPwError(t.passwordTooShort);
      return;
    }
    if (newPassword !== confirmPassword) {
      setPwError(t.passwordMismatch);
      return;
    }
    setPwBusy(true);
    try {
      const response = await fetch("/api/v1/auth/admin/password", {
        method: "PUT",
        headers,
        body: JSON.stringify({
          old_password: oldPassword,
          new_password: newPassword,
        }),
      });
      if (!response.ok) {
        throw new Error(await readErrorDetail(response, t.error));
      }
      setOldPassword("");
      setNewPassword("");
      setConfirmPassword("");
      setPwNotice(t.passwordUpdated);
    } catch (caught) {
      setPwError(caught instanceof Error ? caught.message : t.error);
    } finally {
      setPwBusy(false);
    }
  }

  return (
    <div className="stack admin-page">
      <div className="page-header">
        <div>
          <h1 className="page-title">{t.personalSettings}</h1>
          <p className="page-subtitle">{t.personalSettingsHint}</p>
        </div>
      </div>
      {error && <Alert type="error" title={error} />}
      <section className="card section-card">
        <div className="card-title-row">
          <h2 className="card-title">{t.language}</h2>
        </div>
        <div className="row">
          <Typography.Text type="secondary">{t.languageHint}</Typography.Text>
          <LanguageSwitcher language={language} onChange={onChangeLanguage} />
        </div>
      </section>
      <section className="card section-card">
        <div className="card-title-row">
          <h2 className="card-title">{t.personalSaTitle}</h2>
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
        <p className="field-hint">{t.personalSaHint}</p>
        {saNotice && <Alert type="success" title={saNotice} />}
        {saError && <Alert type="error" title={saError} />}
        {saStatus.configured && (
          <Space wrap style={{ marginBottom: 12 }}>
            {saStatus.created_at && (
              <Typography.Text type="secondary">
                {t.personalSaCreatedAt}:{" "}
                {new Date(saStatus.created_at).toLocaleString()}
              </Typography.Text>
            )}
            {saStatus.last_used_at && (
              <Typography.Text type="secondary">
                {t.personalSaLastUsedAt}:{" "}
                {new Date(saStatus.last_used_at).toLocaleString()}
              </Typography.Text>
            )}
          </Space>
        )}
        {saPlaintext && (
          <div className="code-panel" style={{ marginBottom: 12 }}>
            <pre aria-label={t.personalSaTitle}>
              <code>{saPlaintext}</code>
            </pre>
            <Button size="small" onClick={() => void handleCopySa()}>
              {t.copyToken}
            </Button>
          </div>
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
      {role === "admin" && (
        <section className="card section-card">
          <div className="card-title-row">
            <h2 className="card-title">{t.adminPasswordCardTitle}</h2>
          </div>
          <p className="field-hint">{t.adminPasswordCardHint}</p>
          {pwNotice && (
            <div style={{ marginBottom: 12 }}>
              <Alert type="success" title={pwNotice} />
            </div>
          )}
          {pwError && (
            <div style={{ marginBottom: 12 }}>
              <Alert type="error" title={pwError} />
            </div>
          )}
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))",
              gap: 16,
              marginTop: 8,
            }}
          >
            <div className="field" style={{ marginBottom: 0 }}>
              <label className="field-label" htmlFor="admin-old-password">
                {t.oldPasswordLabel}
              </label>
              <Input.Password
                id="admin-old-password"
                aria-label={t.oldPasswordLabel}
                placeholder={t.oldPasswordLabel}
                value={oldPassword}
                onChange={(e) => setOldPassword(e.target.value)}
                autoComplete="current-password"
              />
            </div>
            <div className="field" style={{ marginBottom: 0 }}>
              <label className="field-label" htmlFor="admin-new-password">
                {t.newPasswordLabel}
              </label>
              <Input.Password
                id="admin-new-password"
                aria-label={t.newPasswordLabel}
                placeholder={t.newPasswordLabel}
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
                autoComplete="new-password"
              />
            </div>
            <div className="field" style={{ marginBottom: 0 }}>
              <label className="field-label" htmlFor="admin-confirm-password">
                {t.confirmNewPasswordLabel}
              </label>
              <Input.Password
                id="admin-confirm-password"
                aria-label={t.confirmNewPasswordLabel}
                placeholder={t.confirmNewPasswordLabel}
                value={confirmPassword}
                onChange={(e) => setConfirmPassword(e.target.value)}
                autoComplete="new-password"
              />
            </div>
          </div>
          <div className="save-bar" style={{ marginTop: 16 }}>
            <Button
              type="primary"
              loading={pwBusy}
              disabled={!oldPassword || !newPassword || !confirmPassword}
              onClick={() => void handleChangeAdminPassword()}
            >
              {t.updatePassword}
            </Button>
          </div>
        </section>
      )}
      <section className="card section-card">
        <div className="card-title-row">
          <h2 className="card-title">{t.dtbToken}</h2>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            {configured && maskedPreview && (
              <Tag style={{ fontFamily: "monospace", marginInlineEnd: 0 }}>
                {maskedPreview}
              </Tag>
            )}
            <Tag
              color={configured ? "success" : "default"}
              style={{ marginInlineEnd: 0 }}
            >
              {configured ? t.providerConfigured : t.providerNotConfigured}
            </Tag>
          </div>
        </div>
        <div className="field">
          <label className="field-label" htmlFor="dtb-token">
            {t.dtbToken}
          </label>
          <Input.Password
            id="dtb-token"
            aria-label={t.dtbToken}
            value={value}
            placeholder={
              configured
                ? maskedPreview
                  ? `${maskedPreview}（${t.dtbTokenSaved}）`
                  : t.dtbTokenSaved
                : t.dtbTokenPlaceholder
            }
            onChange={(event) => setValue(event.target.value)}
          />
          <p className="field-hint">{t.dtbTokenHint}</p>
        </div>
        <div className="save-bar">
          <Button
            type="primary"
            disabled={!value}
            onClick={() => void save(value)}
          >
            {t.saveSettings}
          </Button>
          <Button disabled={!configured} onClick={() => void save("")}>
            {t.deleteToken}
          </Button>
          <span className="save-reason">
            {!value ? t.notModified : t.unsavedChanges}
          </span>
        </div>
      </section>

      <section className="card section-card">
        <div className="card-title-row">
          <h2 className="card-title">{t.llmKeyTitle}</h2>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            {llmKeyConfigured && llmKeyMaskedPreview && (
              <Tag style={{ fontFamily: "monospace", marginInlineEnd: 0 }}>
                {llmKeyMaskedPreview}
              </Tag>
            )}
            <Tag
              color={llmKeyConfigured ? "success" : "default"}
              style={{ marginInlineEnd: 0 }}
            >
              {llmKeyConfigured
                ? t.providerConfigured
                : t.providerNotConfigured}
            </Tag>
          </div>
        </div>
        <div className="field">
          <label className="field-label" htmlFor="personal-llm-key">
            {t.llmKey}
          </label>
          <Input.Password
            id="personal-llm-key"
            aria-label={t.llmKey}
            value={llmKeyValue}
            placeholder={
              llmKeyConfigured
                ? llmKeyMaskedPreview
                  ? `${llmKeyMaskedPreview}（${t.llmKeySaved}）`
                  : t.llmKeySaved
                : t.llmKeyPlaceholder
            }
            onChange={(event) => setLlmKeyValue(event.target.value)}
          />
          <p className="field-hint">{t.llmKeyHint}</p>
        </div>
        <div className="save-bar">
          <Button
            type="primary"
            loading={llmKeyBusy}
            disabled={!llmKeyValue.trim()}
            onClick={() => void saveLlmKey(llmKeyValue)}
          >
            {t.saveSettings}
          </Button>
          <Button
            loading={llmKeyBusy}
            disabled={!llmKeyConfigured}
            onClick={() => void saveLlmKey("")}
          >
            {t.deleteToken}
          </Button>
          <span className="save-reason">
            {!llmKeyValue ? t.notModified : t.unsavedChanges}
          </span>
        </div>
      </section>

      <section className="card section-card">
        <div className="card-title-row">
          <h2 className="card-title">{t.personalEnvTitle}</h2>
        </div>
        <p className="field-hint">{t.personalEnvHint}</p>
        {envError && <Alert type="error" title={envError} />}
        <div
          className="row"
          style={{ gap: 8, marginTop: 8, marginBottom: 12, flexWrap: "wrap" }}
        >
          <Input
            aria-label={t.personalEnvKeyPlaceholder}
            placeholder={t.personalEnvKeyPlaceholder}
            value={envKeyDraft}
            onChange={(event) => setEnvKeyDraft(event.target.value)}
            style={{ maxWidth: 240, fontFamily: "monospace" }}
          />
          <Input.Password
            aria-label={t.personalEnvValuePlaceholder}
            placeholder={t.personalEnvValuePlaceholder}
            value={envValueDraft}
            onChange={(event) => setEnvValueDraft(event.target.value)}
            style={{ flex: 1, minWidth: 220 }}
          />
          <Button
            type="primary"
            loading={envBusy}
            disabled={!envKeyDraft.trim() || !envValueDraft.trim()}
            onClick={() => void saveEnvVar()}
          >
            {t.personalEnvAdd}
          </Button>
        </div>
        {envVars.length === 0 ? (
          <Typography.Text type="secondary">
            {t.personalEnvEmpty}
          </Typography.Text>
        ) : (
          <div className="stack" style={{ gap: 8 }}>
            {envVars.map((item) => (
              <div
                key={item.name}
                className="row"
                style={{
                  justifyContent: "space-between",
                  padding: "6px 10px",
                  border: "1px solid var(--border-color, #e5e7eb)",
                  borderRadius: 6,
                }}
              >
                <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                  <code style={{ fontWeight: 600 }}>{item.name}</code>
                  {item.masked_preview && (
                    <Tag
                      style={{ fontFamily: "monospace", marginInlineEnd: 0 }}
                    >
                      {item.masked_preview}
                    </Tag>
                  )}
                </div>
                <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                  <Button
                    size="small"
                    disabled={envBusy}
                    onClick={() => {
                      setEnvKeyDraft(item.name);
                      setEnvValueDraft("");
                    }}
                  >
                    {language === "zh" ? "修改" : "Edit"}
                  </Button>
                  <Button
                    size="small"
                    danger
                    disabled={envBusy}
                    onClick={() => void deleteEnvVar(item.name)}
                  >
                    {t.deleteToken}
                  </Button>
                </div>
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
