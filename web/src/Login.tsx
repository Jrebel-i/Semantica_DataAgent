import { useEffect, useState } from "react";
import { Alert, Button, Card, Divider, Input, Space } from "antd";
import type { Messages } from "./i18n";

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
  const [dingtalkLoading, setDingtalkLoading] = useState(false);
  const [dingtalkError, setDingtalkError] = useState("");

  useEffect(() => {
    let active = true;
    void fetch("/api/v1/auth/status")
      .then((res) => (res.ok ? res.json() : null))
      .then((data: { dingtalk_enabled?: boolean } | null) => {
        if (active && data?.dingtalk_enabled) {
          setDingtalkEnabled(true);
        }
      })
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

  const displayedError = callbackError || dingtalkError;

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
              {messages.tokenLoginDivider}
            </Divider>
          </>
        )}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            onLogin(input);
          }}
        >
          <Space>
            <Input.Password
              aria-label={messages.token}
              placeholder={messages.token}
              value={input}
              onChange={(e) => setInput(e.target.value)}
            />
            <Button
              htmlType="submit"
              type={dingtalkEnabled ? "default" : "primary"}
              disabled={callbackLoading}
            >
              {messages.login}
            </Button>
          </Space>
        </form>
      </Space>
    </Card>
  );
}
