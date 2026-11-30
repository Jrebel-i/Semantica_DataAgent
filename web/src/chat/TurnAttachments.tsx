import { FileOutlined, PictureOutlined } from "@ant-design/icons";
import type { Messages } from "../i18n";
import { formatAttachmentSize } from "./attachments";
import type { LiveAttachment } from "./types";

/** Renders uploaded attachment cards inside a user turn bubble. */
export function TurnAttachments({
  attachments,
  messages,
}: {
  attachments: LiveAttachment[];
  messages: Messages;
}) {
  if (attachments.length === 0) return null;
  return (
    <div className="turn-attachments" aria-label={messages.attachments}>
      {attachments.map((item, index) => (
        <div
          className="turn-attachment"
          key={`${item.name}-${item.size}-${index}`}
        >
          {item.is_image && item.previewUrl ? (
            <img
              className="turn-attachment-thumb"
              src={item.previewUrl}
              alt={item.name}
            />
          ) : item.is_image ? (
            <PictureOutlined className="turn-attachment-icon" />
          ) : (
            <FileOutlined className="turn-attachment-icon" />
          )}
          <div className="turn-attachment-text">
            <span className="turn-attachment-name" title={item.name}>
              {item.name}
            </span>
            <span className="turn-attachment-size">
              {formatAttachmentSize(item.size)}
            </span>
          </div>
        </div>
      ))}
    </div>
  );
}
