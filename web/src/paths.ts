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
