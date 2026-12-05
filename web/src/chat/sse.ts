/**
 * Copies text and reports whether the copy is considered successful.
 * A successful textarea fallback counts as success even when the clipboard
 * cannot be read back. An async write without readback stays unverified. A
 * failed fallback or a mismatched readback rejects the promise.
 */
export async function copyText(value: string): Promise<{ verified: boolean }> {
  const clipboard = navigator.clipboard;
  let written = false;
  if (clipboard?.writeText) {
    try {
      await clipboard.writeText(value);
      written = true;
    } catch {
      // Try the textarea fallback when the async write is denied.
    }
  }
  const usedFallback = !written;
  if (usedFallback) copyWithTextarea(value);

  if (!clipboard?.readText) return { verified: usedFallback };
  let read: string;
  try {
    read = await clipboard.readText();
  } catch {
    return { verified: usedFallback };
  }
  if (read !== value) throw new Error("Copy verification failed");
  return { verified: true };
}

function copyWithTextarea(value: string) {
  const area = document.createElement("textarea");
  area.value = value;
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  let confirmed = false;
  const confirmCopy = (event: ClipboardEvent) => {
    if (!event.clipboardData) return;
    event.clipboardData.setData("text/plain", value);
    confirmed = true;
  };
  document.addEventListener("copy", confirmCopy, true);
  try {
    area.focus();
    area.select();
    area.setSelectionRange(0, value.length);
    if (!document.hasFocus() || !document.execCommand("copy") || !confirmed) {
      throw new Error("Copy failed");
    }
  } finally {
    document.removeEventListener("copy", confirmCopy, true);
    area.remove();
  }
}

export function parseSseBlock(
  block: string,
): { event: string; data: unknown } | null {
  let event = "message";
  const data: string[] = [];
  for (const line of block.split("\n")) {
    if (line.startsWith("event:")) event = line.slice(6).trim();
    else if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
  }
  if (data.length === 0) return null;
  try {
    return { event, data: JSON.parse(data.join("\n")) };
  } catch {
    return null;
  }
}

export async function readSse(
  response: Response,
  onEvent: (event: string, data: Record<string, unknown>) => void,
) {
  if (!response.body) throw new Error("Streaming is not supported");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { done, value } = await reader.read();
    buffer += decoder.decode(value, { stream: !done });
    buffer = buffer.replace(/\r\n/g, "\n");
    let boundary = buffer.indexOf("\n\n");
    while (boundary >= 0) {
      const parsed = parseSseBlock(buffer.slice(0, boundary));
      buffer = buffer.slice(boundary + 2);
      if (parsed && typeof parsed.data === "object" && parsed.data !== null) {
        onEvent(parsed.event, parsed.data as Record<string, unknown>);
      }
      boundary = buffer.indexOf("\n\n");
    }
    if (done) break;
  }
  const parsed = parseSseBlock(buffer);
  if (parsed && typeof parsed.data === "object" && parsed.data !== null) {
    onEvent(parsed.event, parsed.data as Record<string, unknown>);
  }
}
