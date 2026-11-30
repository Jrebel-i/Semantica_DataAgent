import type { Messages } from "./i18n";

type QueryHistoryEvidence = {
  query_history_sample?: unknown;
  query_history_frequency?: unknown;
};

export function formatQueryHistoryFrequency(
  evidence: QueryHistoryEvidence,
  messages: Messages,
): string | null {
  if (!Object.hasOwn(evidence, "query_history_sample")) {
    const count = evidence.query_history_frequency;
    return typeof count === "number" && Number.isFinite(count) && count >= 0
      ? `${messages.discoveryEvidenceFrequency}: ${count}`
      : null;
  }

  const sample = evidence.query_history_sample;
  if (sample === null || typeof sample !== "object" || Array.isArray(sample)) {
    return null;
  }
  const { matches, size } = sample as Record<string, unknown>;
  if (
    typeof matches !== "number" ||
    !Number.isFinite(matches) ||
    matches < 0 ||
    typeof size !== "number" ||
    !Number.isFinite(size) ||
    size <= 0 ||
    matches > size
  ) {
    return null;
  }

  return messages.discoveryEvidenceHistorySample
    .replace("{matches}", String(matches))
    .replace("{size}", String(size));
}
