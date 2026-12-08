import { useEffect, useState } from "react";

export function pathMatches(path: string, prefix: string) {
  return path === prefix || path.startsWith(`${prefix}/`);
}

export function formatGenerationTime(value: string | null | undefined) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (part: number) => String(part).padStart(2, "0");
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`;
}

export function conversationIdFromPath(pathname: string) {
  if (!pathname.startsWith("/chat/")) return "";
  const encoded = pathname.slice("/chat/".length).replace(/\/+$/, "");
  if (!encoded) return "";
  try {
    return decodeURIComponent(encoded);
  } catch {
    return encoded;
  }
}

export function shareIdFromPath(pathname: string) {
  if (!pathname.startsWith("/share/")) return "";
  const raw = pathname.slice("/share/".length).replace(/\/+$/, "");
  if (!raw || raw.includes("/")) return "";
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

function matchMediaQuery(query: string): MediaQueryList | null {
  try {
    return window.matchMedia(query);
  } catch {
    return null;
  }
}

export function useMediaMatches(queryText: string) {
  const [matches, setMatches] = useState(
    () => matchMediaQuery(queryText)?.matches ?? false,
  );
  useEffect(() => {
    const query = matchMediaQuery(queryText);
    if (!query) return;
    const onChange = (event: MediaQueryListEvent) => setMatches(event.matches);
    setMatches(query.matches);
    if (query.addEventListener) query.addEventListener("change", onChange);
    else query.addListener(onChange);
    return () => {
      if (query.removeEventListener)
        query.removeEventListener("change", onChange);
      else query.removeListener(onChange);
    };
  }, [queryText]);
  return matches;
}
