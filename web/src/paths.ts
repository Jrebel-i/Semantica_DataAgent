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
  return text.replace(
    /^(证据：[ \t]*(?:concept|document|field|lineage|metric|table|task):)([^#\s]+)(#[^\s]*)?(?=[ \t]*$)/gim,
    (_line, prefix: string, path: string, fragment = "") =>
      `${prefix}${safeDecodePath(path)}${fragment}`,
  );
}
