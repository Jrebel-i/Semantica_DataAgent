export function isKnowledgeDetailRef(ref: string): boolean {
  return /^(concept|document|field|table):.+$/.test(ref);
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

  return text
    .split(/(?<=\n)/)
    .map((line, index, lines) => {
      // The generated evidence is the final line of each choice.
      const nextLine = lines[index + 1];
      if (
        nextLine !== undefined &&
        !(multiple && /^问题 \d+：/.test(nextLine))
      ) {
        return line;
      }
      return line.replace(
        /^(证据：[ \t]*(?:category|concept|dimension_value|document|field|lineage|metric|table|task):)([^#\s]+)(#[^\s]*)?(?=[ \t]*(?:\r?\n)?$)/i,
        (_line, prefix: string, path: string, fragment = "") =>
          `${prefix}${safeDecodePath(path)}${fragment}`,
      );
    })
    .join("");
}
