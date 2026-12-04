import { useEffect, useId, useRef, useState } from "react";
import { Alert, Button, Modal } from "antd";
import {
  CopyOutlined,
  DeleteOutlined,
  ExportOutlined,
  ShareAltOutlined,
} from "@ant-design/icons";
import type { components } from "../api";
import type { Messages } from "../i18n";
import { readErrorDetail } from "../httpErrors";
import { copyText } from "./sse";

export type ShareStatus = components["schemas"]["ConversationShareStatus"];

function formatShareTime(value: string | null | undefined) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString();
}

function selectCopyField(field: HTMLInputElement | null) {
  field?.focus();
  field?.select();
}

export function ShareModal({
  open,
  conversationId,
  conversationTitle,
  token,
  messages: t,
  onClose,
  onShareChanged,
}: {
  open: boolean;
  conversationId: string;
  conversationTitle?: string;
  token: string;
  messages: Messages;
  onClose: () => void;
  onShareChanged?: () => void;
}) {
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [status, setStatus] = useState<ShareStatus | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState<{
    type: "success" | "warning";
    title: string;
  } | null>(null);
  const idInput = useRef<HTMLInputElement>(null);
  const linkInput = useRef<HTMLInputElement>(null);
  const idLabel = useId();
  const shareUrl =
    status?.shared && status.share_path
      ? `${window.location.origin}${status.share_path}`
      : "";

  useEffect(() => {
    if (open) selectCopyField(linkInput.current ?? idInput.current);
  }, [open, conversationId, shareUrl, loading]);

  useEffect(() => {
    if (!open || !conversationId) return;
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    setError("");
    setNotice(null);
    setStatus(null);
    void fetch(
      `/api/v1/conversations/${encodeURIComponent(conversationId)}/share`,
      {
        headers: { Authorization: `Bearer ${token}` },
        signal: controller.signal,
      },
    )
      .then(async (response) => {
        if (!response.ok) {
          throw new Error(await readErrorDetail(response, t.operationFailed));
        }
        return (await response.json()) as ShareStatus;
      })
      .then((data) => {
        if (!active) return;
        setStatus(data);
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
  }, [open, conversationId, token, t.operationFailed]);

  async function handleCopy(
    value: string,
    successTitle: string,
    field: HTMLInputElement | null,
  ) {
    if (!value) return;
    setError("");
    setNotice(null);
    try {
      const { verified } = await copyText(value);
      if (verified) {
        setNotice({ type: "success", title: successTitle });
      } else {
        setNotice({ type: "warning", title: t.copyUnverified });
        selectCopyField(field);
      }
    } catch {
      setError(t.copyError);
      selectCopyField(field);
    }
  }

  async function handleCreateShare() {
    if (!conversationId || submitting) return;
    setSubmitting(true);
    setError("");
    setNotice(null);
    try {
      const response = await fetch(
        `/api/v1/conversations/${encodeURIComponent(conversationId)}/share`,
        {
          method: "POST",
          headers: { Authorization: `Bearer ${token}` },
        },
      );
      if (!response.ok) {
        throw new Error(await readErrorDetail(response, t.operationFailed));
      }
      const data = (await response.json()) as ShareStatus;
      setStatus(data);
      onShareChanged?.();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t.operationFailed);
    } finally {
      setSubmitting(false);
    }
  }

  async function handleRevokeShare() {
    if (!conversationId || submitting) return;
    setSubmitting(true);
    setError("");
    setNotice(null);
    try {
      const response = await fetch(
        `/api/v1/conversations/${encodeURIComponent(conversationId)}/share`,
        {
          method: "DELETE",
          headers: { Authorization: `Bearer ${token}` },
        },
      );
      if (!response.ok) {
        throw new Error(await readErrorDetail(response, t.operationFailed));
      }
      setStatus({
        shared: false,
        share_id: null,
        share_path: null,
        created_at: null,
      });
      setNotice({ type: "success", title: t.shareRevoked });
      onShareChanged?.();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t.operationFailed);
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <Modal
      destroyOnHidden
      open={open}
      afterOpenChange={(visible) => {
        if (visible) selectCopyField(linkInput.current ?? idInput.current);
      }}
      title={t.shareDialogTitle}
      onCancel={onClose}
      footer={[
        <Button key="close" autoInsertSpace={false} onClick={onClose}>
          {t.close}
        </Button>,
      ]}
    >
      <div className="share-modal-body">
        {conversationTitle && (
          <p className="share-modal-title">{conversationTitle}</p>
        )}
        <div className="share-modal-id-row">
          <div className="share-modal-id-info">
            <label className="share-modal-id-label" htmlFor={idLabel}>
              {t.conversationId}
            </label>
            <input
              ref={idInput}
              id={idLabel}
              className="share-modal-id-value"
              title={conversationId}
              value={conversationId}
              readOnly
              onFocus={(event) => event.currentTarget.select()}
            />
          </div>
          <Button
            size="small"
            autoInsertSpace={false}
            icon={<CopyOutlined aria-hidden="true" />}
            onClick={() =>
              void handleCopy(
                conversationId,
                t.conversationIdCopied,
                idInput.current,
              )
            }
          >
            {t.copyConversationId}
          </Button>
        </div>

        <p className="share-modal-notice">{t.sharePublicNotice}</p>

        {error && <Alert type="error" title={error} />}
        {notice && (
          <Alert
            className="share-modal-feedback"
            type={notice.type}
            title={notice.title}
            closable
            onClose={() => setNotice(null)}
          />
        )}

        {loading && <p className="muted">{t.loadingConversation}</p>}

        {!loading && status && !status.shared && (
          <div className="share-modal-actions">
            <Button
              type="primary"
              autoInsertSpace={false}
              icon={<ShareAltOutlined aria-hidden="true" />}
              loading={submitting}
              onClick={() => void handleCreateShare()}
            >
              {t.createShareLink}
            </Button>
          </div>
        )}

        {!loading && status?.shared && shareUrl && (
          <>
            <div className="share-modal-url-box">
              <input
                ref={linkInput}
                className="share-modal-url"
                aria-label={t.shareLink}
                title={shareUrl}
                value={shareUrl}
                readOnly
                onFocus={(event) => event.currentTarget.select()}
              />
              {status.created_at && (
                <div className="share-modal-meta">
                  {t.sharedAt}: {formatShareTime(status.created_at)}
                </div>
              )}
            </div>
            <div className="share-modal-actions">
              <Button
                type="primary"
                autoInsertSpace={false}
                icon={<CopyOutlined aria-hidden="true" />}
                onClick={() =>
                  void handleCopy(
                    shareUrl,
                    t.shareLinkCopied,
                    linkInput.current,
                  )
                }
              >
                {t.copyShareLink}
              </Button>
              <Button
                href={shareUrl}
                target="_blank"
                rel="noopener noreferrer"
                icon={<ExportOutlined aria-hidden="true" />}
                autoInsertSpace={false}
              >
                {t.openShareLink}
              </Button>
              <Button
                danger
                autoInsertSpace={false}
                icon={<DeleteOutlined aria-hidden="true" />}
                loading={submitting}
                onClick={() => void handleRevokeShare()}
              >
                {t.revokeShareLink}
              </Button>
            </div>
          </>
        )}
      </div>
    </Modal>
  );
}
