import { Button, Input } from "antd";
import {
  useCallback,
  useEffect,
  useId,
  useState,
  type Dispatch,
  type SetStateAction,
} from "react";
import type { components } from "../api";
import { ListState, type ListStateKind } from "../app/ListState";
import { isDocumentMigratable } from "../app/documentMigrationState";
import type { Messages } from "../i18n";
import type { Category } from "../knowledge/types";
import {
  filteredDocumentsFor,
  type DocumentStatusFilter,
} from "./DocumentList";

type FreezeView = components["schemas"]["CategoryFreezeView"];
type FreezeMatrix = components["schemas"]["CategoryFreezeMatrix"];

export function categoryKey(category: Category) {
  return category.ref.startsWith("category:")
    ? category.ref.slice("category:".length)
    : category.name;
}

export function freezesForCategory(
  freezes: FreezeView[],
  category: Category,
): FreezeView | undefined {
  const key = categoryKey(category).toLowerCase();
  return freezes.find((row) => {
    const frozenKey = row.category.toLowerCase();
    return frozenKey === key || frozenKey === category.name.toLowerCase();
  });
}

export function focusAdjacentOption(event: React.KeyboardEvent<HTMLElement>) {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    event.currentTarget.click();
    return;
  }
  if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
  event.preventDefault();
  const list = event.currentTarget.closest('[role="listbox"]');
  if (!list) return;
  const options = Array.from(
    list.querySelectorAll<HTMLElement>('[role="option"]'),
  );
  const current = options.indexOf(event.currentTarget);
  const next = Math.min(
    options.length - 1,
    Math.max(0, current + (event.key === "ArrowDown" ? 1 : -1)),
  );
  options[next]?.focus();
}

export function useDocumentCategories({
  project,
  token,
  generation,
  documentProject,
  enabled,
}: {
  project: string;
  token: string;
  generation?: string;
  documentProject: boolean;
  enabled: boolean;
}) {
  const [categories, setCategories] = useState<Category[]>([]);
  const [freezes, setFreezes] = useState<FreezeView[] | null>(null);
  const [categoriesLoading, setCategoriesLoading] = useState(true);
  const [categoriesFailed, setCategoriesFailed] = useState(false);
  const [categoriesForbidden, setCategoriesForbidden] = useState(false);
  const [categoriesRetry, setCategoriesRetry] = useState(0);
  const refresh = useCallback(
    () => setCategoriesRetry((value) => value + 1),
    [],
  );

  useEffect(() => {
    setCategories([]);
    setFreezes(null);
    setCategoriesLoading(true);
    setCategoriesFailed(false);
    setCategoriesForbidden(false);
  }, [project, token, generation, enabled]);

  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    setCategoriesLoading(true);
    setCategoriesFailed(false);
    setCategoriesForbidden(false);
    void fetch(`/api/v1/categories?${new URLSearchParams({ project })}`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then(async (response) => {
        if (response.status === 403) {
          const body = (await response.json().catch(() => null)) as {
            code?: string;
          } | null;
          if (body?.code === "retrieval_mode_forbidden") return [];
          if (!controller.signal.aborted) setCategoriesForbidden(true);
          return [];
        }
        if (!response.ok) throw new Error(`categories: ${response.status}`);
        return (await response.json()) as Category[];
      })
      .then((rows) => {
        if (controller.signal.aborted) return;
        setCategories(Array.isArray(rows) ? rows : []);
        setCategoriesLoading(false);
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setCategoriesFailed(true);
        setCategoriesLoading(false);
      });
    void fetch(
      `/api/v1/projects/${encodeURIComponent(project)}/category-freezes`,
      {
        headers: { Authorization: `Bearer ${token}` },
        signal: controller.signal,
      },
    )
      .then((response) => {
        if (!response.ok) return null;
        return response.json() as Promise<FreezeMatrix>;
      })
      .then((matrix) => {
        if (controller.signal.aborted) return;
        setFreezes(matrix ? (matrix.categories ?? []) : null);
      })
      .catch(() => {
        // Freeze data is supplemental; the category list remains readable.
      });
    return () => controller.abort();
  }, [categoriesRetry, documentProject, generation, enabled, project, token]);

  const listState: ListStateKind | undefined = categoriesFailed
    ? "first-error"
    : categoriesForbidden
      ? "forbidden"
      : categoriesLoading
        ? "loading"
        : undefined;
  return { categories, freezes, refresh, listState };
}

interface CategoryTreeProps {
  collapsed: boolean;
  onToggle: () => void;
  messages: Messages;
  categories: Category[];
  freezes: FreezeView[] | null;
  listState?: ListStateKind;
  refresh: () => void;
  search: string;
  setSearch: (search: string) => void;
  activeSearch: string;
  statuses: DocumentStatusFilter[];
  selectedRef?: string;
  selectCategory: (category: Category) => void;
  migrationDisabled: boolean;
  migrationRefs: string[];
  setMigrationRefs: Dispatch<SetStateAction<string[]>>;
}

export function CategoryTree({
  collapsed,
  onToggle,
  messages: t,
  categories,
  freezes,
  listState,
  refresh,
  search,
  setSearch,
  activeSearch,
  statuses,
  selectedRef,
  selectCategory,
  migrationDisabled,
  migrationRefs,
  setMigrationRefs,
}: CategoryTreeProps) {
  const treeId = useId();
  return (
    <>
      <div className="documents-tree-head">
        <Button
          aria-controls={treeId}
          aria-expanded={!collapsed}
          onClick={onToggle}
        >
          {collapsed ? t.documentsExpandTree : t.documentsCollapseTree}
        </Button>
      </div>
      <div className="documents-tree" id={treeId} hidden={collapsed}>
        <Input
          allowClear
          aria-label={t.searchDocuments}
          data-zone-search="true"
          placeholder={t.searchDocuments}
          value={search}
          onChange={(event) => setSearch(event.target.value)}
        />
        {listState && (
          <ListState
            kind={listState}
            messages={t}
            onRetry={refresh}
            onClearSearch={search ? () => setSearch("") : undefined}
          />
        )}
        <ul
          className="zone-category-list"
          role="listbox"
          aria-label={t.navigationDocuments}
        >
          {categories.map((category) => {
            const refs = filteredDocumentsFor(category, activeSearch, statuses)
              .filter((row) => isDocumentMigratable(row))
              .map((row) => row.ref);
            const allSelected =
              refs.length > 0 &&
              refs.every((ref) => migrationRefs.includes(ref));
            const frozen =
              freezesForCategory(freezes ?? [], category)?.write_locked ===
              true;
            return (
              <li key={category.ref}>
                <div className="documents-category">
                  <input
                    type="checkbox"
                    aria-label={t.documentSelectAll.replace(
                      "{category}",
                      category.name,
                    )}
                    disabled={migrationDisabled || frozen || refs.length === 0}
                    checked={allSelected}
                    onChange={(event) =>
                      setMigrationRefs((previous) =>
                        event.target.checked
                          ? Array.from(new Set([...previous, ...refs]))
                          : previous.filter((ref) => !refs.includes(ref)),
                      )
                    }
                  />
                  <button
                    type="button"
                    role="option"
                    aria-selected={selectedRef === category.ref}
                    onKeyDown={focusAdjacentOption}
                    onClick={() => selectCategory(category)}
                  >
                    {category.name}{" "}
                    <span className="muted">
                      {t.documentCount.replace(
                        "{count}",
                        String(category.documents.length),
                      )}
                    </span>
                    {frozen && (
                      <span className="muted">
                        {" "}
                        {t.documentsMigrateCategoryFrozen}
                      </span>
                    )}
                  </button>
                </div>
              </li>
            );
          })}
        </ul>
        {!listState && categories.length === 0 && (
          <ListState
            kind="empty"
            messages={t}
            onClearSearch={search ? () => setSearch("") : undefined}
          />
        )}
      </div>
    </>
  );
}
