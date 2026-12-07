import { parseRef, zoneOf } from "./refs";

export function isKnowledgeDetailRef(ref: string): boolean {
  const parsed = parseRef(ref);
  return parsed !== null && zoneOf(parsed.kind) !== null;
}

export function safeDecodePath(value: string): string {
  return value
    .split("/")
    .map((segment) => {
      try {
        return decodeURIComponent(segment);
      } catch {
        return segment;
      }
    })
    .join("/");
}

export function decodeQuestionEvidence(text: string): string {
  // Match the headings emitted by clarificationPrompt in useAsk.ts.
  const [heading] = text.split(/\r?\n/, 1);
  const multiple =
    heading ===
    "澄清选择：请只针对当前问题按以下所选口径继续回答，不要把它们作为全局规则。";
  if (
    !multiple &&
    heading !==
      "澄清选择：请只针对当前问题按所选口径继续回答，不要把它作为全局规则。"
  ) {
    return text;
  }

  const lines = text.split(/(?<=\n)/);
  if (!lines[1]?.startsWith(multiple ? "问题 1：" : "问题：")) return text;

  let hasOption = false;
  let nextQuestion = 2;
  for (let index = 2; index < lines.length; index++) {
    const line = lines[index];
    hasOption ||= line.startsWith("选项：");
    if (!hasOption) continue;

    // Evidence ends a choice and is followed by the next question or end of text.
    const nextLine = lines[index + 1];
    if (
      nextLine !== undefined &&
      !(multiple && nextLine.startsWith(`问题 ${nextQuestion}：`))
    ) {
      continue;
    }
    lines[index] = line.replace(
      /^(证据：[ \t]*(?:category|concept|dimension_value|document|field|lineage|metric|table|task):)([^#\s]+)(#[^\s]*)?(?=[ \t]*(?:\r?\n)?$)/i,
      (_line, prefix: string, path: string, fragment = "") =>
        `${prefix}${safeDecodePath(path)}${fragment}`,
    );
    if (line.startsWith("证据：")) {
      hasOption = false;
      nextQuestion++;
    }
  }
  return lines.join("");
}
