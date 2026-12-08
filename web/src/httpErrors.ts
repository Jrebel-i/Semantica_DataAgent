import type { components } from "./api";
import type { Messages } from "./i18n";

export function markdownWriteLockMessage(
  lock: components["schemas"]["MarkdownWriteLock"],
  t: Messages,
): string {
  if (lock.code === "category_structured_authority")
    return t.structuredDocumentReadOnly;
  if (lock.code === "category_frozen") {
    return t.frozenReason.replace("{commit}", lock.source_commit ?? "—");
  }
  return t.freezeStatusUnavailable;
}

export async function readErrorDetail(
  response: Response,
  fallback: string,
  messages?: Messages,
): Promise<string> {
  try {
    const data = (await response.json()) as { detail?: unknown };
    if (typeof data.detail === "string" && data.detail.trim()) {
      return messages && data.detail === "已结构化，修改走条目/纠错"
        ? messages.structuredDocumentReadOnly
        : data.detail;
    }
    if (
      response.status === 409 &&
      messages &&
      data.detail &&
      typeof data.detail === "object"
    ) {
      const lock = data.detail as components["schemas"]["MarkdownWriteLock"];
      if (
        [
          "category_frozen",
          "category_structured_authority",
          "category_freeze_record_invalid",
        ].includes(lock.code)
      ) {
        return markdownWriteLockMessage(lock, messages);
      }
    }
  } catch {
    // Ignore non-JSON error responses
  }
  return fallback;
}
