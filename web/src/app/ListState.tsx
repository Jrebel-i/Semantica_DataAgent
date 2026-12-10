import { Alert, Button, Skeleton } from "antd";
import type { Messages } from "../i18n";

export type ListStateKind =
  | "loading"
  | "first-error"
  | "more-error"
  | "forbidden"
  | "empty";

export function ListState({
  kind,
  messages,
  onRetry,
  onClearSearch,
  emptyLabel,
}: {
  kind: ListStateKind;
  messages: Messages;
  onRetry?: () => void;
  onClearSearch?: () => void;
  emptyLabel?: string;
}) {
  if (kind === "loading") {
    return (
      <div
        className="zone-list-state"
        role="status"
        aria-label={messages.listLoading}
      >
        <Skeleton active paragraph={{ rows: 4 }} />
      </div>
    );
  }
  if (kind === "first-error") {
    return (
      <Alert
        type="error"
        title={messages.listFirstPageFailed}
        action={
          onRetry ? (
            <Button size="small" onClick={onRetry}>
              {messages.listRetry}
            </Button>
          ) : undefined
        }
      />
    );
  }
  if (kind === "more-error") {
    return (
      <Alert
        type="warning"
        title={messages.listMoreFailed}
        action={
          onRetry ? (
            <Button size="small" onClick={onRetry}>
              {messages.listRetry}
            </Button>
          ) : undefined
        }
      />
    );
  }
  if (kind === "forbidden") {
    return <Alert type="warning" title={messages.listNoPermission} />;
  }
  return (
    <div className="empty-state" role="status">
      <span>{emptyLabel ?? messages.listEmpty}</span>
      {onClearSearch ? (
        <Button size="small" onClick={onClearSearch}>
          {messages.clearSearch}
        </Button>
      ) : undefined}
    </div>
  );
}
