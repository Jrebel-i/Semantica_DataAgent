import { useEffect, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Collapse,
  Divider,
  Input,
  Space,
  Typography,
} from "antd";
import type { Messages } from "./i18n";
import { readErrorDetail } from "./httpErrors";

export function Login({
  messages,
  onLogin,
  callbackLoading = false,
  callbackError = "",
}: {
  messages: Messages;
  onLogin: (token: string) => void;
  callbackLoading?: boolean;
  callbackError?: string;
}) {
  const [input, setInput] = useState("");
  const [dingtalkEnabled, setDingtalkEnabled] = useState(false);
  const [adminPasswordConfigured, setAdminPasswordConfigured] = useState<
    boolean | null
  >(null);
  const [dingtalkLoading, setDingtalkLoading] = useState(false);
  const [dingtalkError, setDingtalkError] = useState("");
  const [adminUsername, setAdminUsername] = useState("admin");
  const [adminPassword, setAdminPassword] = useState("");
  const [adminLoading, setAdminLoading] = useState(false);
  const [adminError, setAdminError] = useState("");

  useEffect(() => {
    let active = true;
    void fetch("/api/v1/auth/status")
      .then((res) => (res.ok ? res.json() : null))
      .then(
        (
          data: {
            dingtalk_enabled?: boolean;
            admin_password_configured?: boolean;
          } | null,
        ) => {
          if (!active || !data) return;
          if (data.dingtalk_enabled) setDingtalkEnabled(true);
          if (typeof data.admin_password_configured === "boolean") {
            setAdminPasswordConfigured(data.admin_password_configured);
          }
        },
      )
      .catch(() => {
        // Ignore status check failures and allow token login fallback.
      });
    return () => {
      active = false;
    };
  }, []);

  async function handleDingtalkLogin() {
    setDingtalkLoading(true);
    setDingtalkError("");
    setAdminError("");
    try {
      const response = await fetch("/api/v1/auth/dingtalk/start");
      if (!response.ok) throw new Error();
      const data = (await response.json()) as { authorize_url?: string };
      if (!data.authorize_url) throw new Error();
      window.location.href = data.authorize_url;
    } catch {
      setDingtalkError(messages.dingtalkLoginFailed);
      setDingtalkLoading(false);
    }
  }

  async function handleAdminLogin() {
    if (!adminUsername.trim() || !adminPassword) return;
    setAdminLoading(true);
    setAdminError("");
    setDingtalkError("");
    try {
      const response = await fetch("/api/v1/auth/admin/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: adminUsername.trim(),
          password: adminPassword,
        }),
      });
      if (!response.ok) {
        const detail = await readErrorDetail(response, messages.adminLoginFailed);
        setAdminError(detail);
        return;
      }
      const data = (await response.json()) as { token?: string };
      if (!data.token) {
        setAdminError(messages.adminLoginFailed);
        return;
      }
      setAdminPassword("");
      onLogin(data.token);
    } catch {
      setAdminError(messages.adminLoginFailed);
    } finally {
      setAdminLoading(false);
    }
  }

  const displayedError = callbackError || dingtalkError || adminError;

  return (
    <Card>
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        {displayedError && <Alert type="error" title={displayedError} />}
        {callbackLoading && (
          <Alert type="info" title={messages.dingtalkLoggingIn} />
        )}
        {dingtalkEnabled && (
          <>
            <Button
              type="primary"
              size="large"
              block
              loading={dingtalkLoading || callbackLoading}
              onClick={() => void handleDingtalkLogin()}
            >
              {messages.dingtalkLogin}
            </Button>
            <Divider plain style={{ margin: "4px 0" }}>
              {messages.adminLoginTitle}
            </Divider>
          </>
        )}
        {!dingtalkEnabled && (
          <Typography.Text strong>{messages.adminLoginTitle}</Typography.Text>
        )}
        {adminPasswordConfigured === false && (
          <Alert type="info" title={messages.adminPasswordNotConfigured} />
        )}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void handleAdminLogin();
          }}
        >
          <Space direction="vertical" size="small" style={{ width: "100%" }}>
            <Input
              aria-label={messages.adminUsernameLabel}
              placeholder={messages.adminUsernamePlaceholder}
              value={adminUsername}
              onChange={(e) => setAdminUsername(e.target.value)}
              autoComplete="username"
            />
            <Input.Password
              aria-label={messages.adminPasswordLabel}
              placeholder={messages.adminPasswordPlaceholder}
              value={adminPassword}
              onChange={(e) => setAdminPassword(e.target.value)}
              autoComplete="current-password"
            />
            <Button
              htmlType="submit"
              type={dingtalkEnabled ? "default" : "primary"}
              block
              loading={adminLoading}
              disabled={callbackLoading || !adminUsername.trim() || !adminPassword}
            >
              {messages.adminLoginSubmit}
            </Button>
          </Space>
        </form>
        <Collapse
          ghost
          size="small"
          items={[
            {
              key: "token-login",
              label: messages.advancedTokenLogin,
              forceRender: true,
              children: (
                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    onLogin(input);
                  }}
                >
                  <Space style={{ width: "100%" }}>
                    <Input.Password
                      aria-label={messages.token}
                      placeholder={messages.token}
                      value={input}
                      onChange={(e) => setInput(e.target.value)}
                    />
                    <Button
                      htmlType="submit"
                      type="default"
                      disabled={callbackLoading}
                    >
                      {messages.login}
                    </Button>
                  </Space>
                </form>
              ),
            },
          ]}
        />
      </Space>
    </Card>
  );
}
