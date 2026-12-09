import { useCallback, useEffect, useRef, useState } from "react";
import type { components } from "../api";
import type { TableSummary } from "../tableDetail";

type TablePage = components["schemas"]["TablePage"];
type TableRow = TableSummary;

export const TABLE_PAGE_SIZE = 100;
const SEARCH_DEBOUNCE_MS = 180;

export interface TablePageState {
  items: TableRow[];
  total: number;
  nextCursor: string | null;
  loading: boolean;
  loadingMore: boolean;
  firstPageFailed: boolean;
  moreFailed: boolean;
  forbidden: boolean;
}

export interface UseTablePageOptions {
  token: string;
  project: string;
  generation?: string;
  search?: string;
  database?: string;
  exact?: boolean;
  enabled?: boolean;
  pageSize?: number;
}

const initialState: TablePageState = {
  items: [],
  total: 0,
  nextCursor: null,
  loading: true,
  loadingMore: false,
  firstPageFailed: false,
  moreFailed: false,
  forbidden: false,
};

function parsePage(payload: TableRow[] | TablePage): {
  items: TableRow[];
  total: number;
  nextCursor: string | null;
} {
  if (Array.isArray(payload)) {
    return { items: payload, total: payload.length, nextCursor: null };
  }
  return {
    items: Array.isArray(payload.items) ? (payload.items as TableRow[]) : [],
    total: Number.isFinite(payload.total) ? payload.total : 0,
    nextCursor: payload.next_cursor ?? null,
  };
}

export function useTablePage({
  token,
  project,
  generation = "",
  search = "",
  database = "",
  exact = false,
  enabled = true,
  pageSize = TABLE_PAGE_SIZE,
}: UseTablePageOptions) {
  const [state, setState] = useState<TablePageState>(initialState);
  const [retryKey, setRetryKey] = useState(0);
  const requestId = useRef(0);
  const scope = JSON.stringify([
    project,
    generation,
    search,
    database,
    exact,
    enabled,
  ]);
  const scopeRef = useRef(scope);
  scopeRef.current = scope;

  useEffect(() => {
    const controller = new AbortController();
    const request = ++requestId.current;
    setState({ ...initialState, loading: enabled });
    if (!enabled) {
      setState({ ...initialState, loading: false });
      return () => controller.abort();
    }
    const params = new URLSearchParams({
      project,
      view: "summary",
      page_size: String(pageSize),
    });
    if (search.trim()) params.set("search", search.trim());
    if (database) params.set("database", database);
    if (exact) params.set("exact", "true");

    const timer = window.setTimeout(
      () => {
        void fetch(`/api/v1/tables?${params}`, {
          headers: { Authorization: `Bearer ${token}` },
          signal: controller.signal,
        })
          .then(async (response) => {
            if (response.status === 403) {
              if (request === requestId.current) {
                setState((current) => ({
                  ...current,
                  loading: false,
                  forbidden: true,
                }));
              }
              return null;
            }
            if (!response.ok) throw new Error(`tables: ${response.status}`);
            return (await response.json()) as TableRow[] | TablePage;
          })
          .then((payload) => {
            if (payload === null || controller.signal.aborted) return;
            if (request !== requestId.current || scope !== scopeRef.current)
              return;
            const page = parsePage(payload);
            setState({
              items: page.items,
              total: page.total,
              nextCursor: page.nextCursor,
              loading: false,
              loadingMore: false,
              firstPageFailed: false,
              moreFailed: false,
              forbidden: false,
            });
          })
          .catch(() => {
            if (
              controller.signal.aborted ||
              request !== requestId.current ||
              scope !== scopeRef.current
            )
              return;
            setState((current) => ({
              ...current,
              loading: false,
              firstPageFailed: true,
            }));
          });
      },
      search.trim() ? SEARCH_DEBOUNCE_MS : 0,
    );

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [
    database,
    enabled,
    exact,
    generation,
    pageSize,
    project,
    retryKey,
    scope,
    search,
    token,
  ]);

  const retryFirstPage = useCallback(
    () => setRetryKey((value) => value + 1),
    [],
  );

  const loadMore = useCallback(() => {
    if (!state.nextCursor || state.loading || state.loadingMore) return;
    const controller = new AbortController();
    const request = ++requestId.current;
    const activeScope = scope;
    const cursor = state.nextCursor;
    const params = new URLSearchParams({
      project,
      view: "summary",
      page_size: String(pageSize),
      cursor,
    });
    if (search.trim()) params.set("search", search.trim());
    if (database) params.set("database", database);
    if (exact) params.set("exact", "true");
    setState((current) => ({
      ...current,
      loadingMore: true,
      moreFailed: false,
    }));
    void fetch(`/api/v1/tables?${params}`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then(async (response) => {
        if (!response.ok) throw new Error(`tables: ${response.status}`);
        return (await response.json()) as TableRow[] | TablePage;
      })
      .then((payload) => {
        if (
          controller.signal.aborted ||
          request !== requestId.current ||
          activeScope !== scopeRef.current
        )
          return;
        const page = parsePage(payload);
        setState((current) => {
          const known = new Set(current.items.map((row) => row.ref));
          return {
            ...current,
            items: [
              ...current.items,
              ...page.items.filter((row) => !known.has(row.ref)),
            ],
            total: page.total,
            nextCursor: page.nextCursor,
            loadingMore: false,
            moreFailed: false,
          };
        });
      })
      .catch(() => {
        if (
          controller.signal.aborted ||
          request !== requestId.current ||
          activeScope !== scopeRef.current
        )
          return;
        setState((current) => ({
          ...current,
          loadingMore: false,
          moreFailed: true,
        }));
      });
  }, [
    database,
    exact,
    pageSize,
    project,
    scope,
    search,
    state.loading,
    state.loadingMore,
    state.nextCursor,
    token,
  ]);

  return { ...state, retryFirstPage, loadMore };
}
