import { Button } from "antd";
import { useEffect, useMemo, useState } from "react";
import { ZoneHeader } from "../app/ZoneHeader";
import { markdownWriteLockMessage } from "../httpErrors";
import type { Messages } from "../i18n";
import type { Category } from "../knowledge/types";
import { ProjectSelector, useProjects } from "../ProjectSelector";
import { hrefFor, parseRef } from "../refs";
import { UploadDialog } from "../source/UploadDialog";
import {
  categoryKey,
  CategoryTree,
  freezesForCategory,
  useDocumentCategories,
} from "./CategoryTree";
import {
  categoryMatchesSearch,
  DOCUMENT_STATUS_FILTERS,
  DocumentList,
  type DocumentStatusFilter,
  visibleDocumentsFor,
} from "./DocumentList";
import { DocumentReader, useDocumentReader } from "./DocumentReader";
import {
  MigrationBar,
  useDocumentMigration,
  type SelectedMigrationDocument,
} from "./MigrationBar";

interface DocumentBrowserProps {
  token: string;
  messages: Messages;
  project: string;
  onProjectChange: (project: string) => void;
  initialRef?: string;
  initialCategory?: string;
  generation?: string;
  navigate: (path: string) => void;
}

export function DocumentBrowser({
  token,
  messages: t,
  project,
  onProjectChange,
  initialRef,
  initialCategory,
  generation,
  navigate,
}: DocumentBrowserProps) {
  const { projects, loaded } = useProjects(token);
  const projectRow = projects.find((row) => row.id === project);
  const documentProject = projectRow?.type === "document";
  const [identity, setIdentity] = useState<{
    permissions?: string[];
    role?: string;
    user_id?: string;
  } | null>(null);
  const [uploadMode, setUploadMode] = useState<"upload" | "category" | null>(
    null,
  );
  const [migrationRefs, setMigrationRefs] = useState<string[]>([]);
  useEffect(() => {
    let active = true;
    setIdentity(null);
    void fetch("/api/v1/me", { headers: { Authorization: `Bearer ${token}` } })
      .then((response) => (response.ok ? response.json() : null))
      .then((value) => {
        if (active) setIdentity(value);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [token]);
  const hasProjectPermission = (permission: string) =>
    Array.isArray(projectRow?.permissions)
      ? projectRow.permissions.includes(permission)
      : identity?.permissions
        ? identity.permissions.includes(permission)
        : identity?.role === "admin" || projectRow?.my_role === "admin";
  const canEditKnowledge = hasProjectPermission("knowledge.edit");
  const canManageDiscovery = hasProjectPermission("discovery.manage");

  const [treeCollapsed, setTreeCollapsed] = useState(false);
  const [search, setSearch] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [statuses, setStatuses] = useState<DocumentStatusFilter[]>([
    ...DOCUMENT_STATUS_FILTERS,
  ]);
  const [selectedCategoryRef, setSelectedCategoryRef] = useState<string>();
  const {
    categories,
    freezes,
    refresh: refreshCategories,
    listState,
  } = useDocumentCategories({
    project,
    token,
    generation,
    documentProject,
    enabled: loaded,
  });
  const reader = useDocumentReader({
    project,
    token,
    generation,
    enabled: loaded,
    initialRef,
  });
  const migration = useDocumentMigration({
    project,
    token,
    userId: identity?.user_id,
    messages: t,
    migrationRefs,
    setMigrationRefs,
    onCompleted: refreshCategories,
  });

  const openMigrationDocument = (ref: string) => {
    const parsed = parseRef(ref);
    if (!parsed || parsed.kind.toLowerCase() !== "document") return;
    const href = hrefFor(ref, { project });
    if (href) navigate(href);
    void reader.openDocument(parsed.id, parsed.rev);
  };

  useEffect(() => {
    setSearch("");
    setSearchQuery("");
    setStatuses([...DOCUMENT_STATUS_FILTERS]);
    setSelectedCategoryRef(undefined);
    setUploadMode(null);
  }, [project, token, generation]);

  useEffect(() => {
    if (!search.trim()) return;
    const timer = window.setTimeout(() => setSearchQuery(search), 200);
    return () => window.clearTimeout(timer);
  }, [search]);

  const activeSearch = search.trim() ? searchQuery : "";
  const filteredCategories = useMemo(() => {
    if (!activeSearch.trim()) return categories;
    return categories.filter(
      (category) =>
        categoryMatchesSearch(category, activeSearch) ||
        visibleDocumentsFor(category, activeSearch).length > 0,
    );
  }, [categories, activeSearch]);

  const linkedCategory =
    !selectedCategoryRef && reader.target
      ? filteredCategories.find((category) =>
          category.documents.some(
            (row) => parseRef(row.ref)?.id === reader.target?.path,
          ),
        )
      : undefined;
  const selectedCategory =
    filteredCategories.find((row) => row.ref === selectedCategoryRef) ??
    linkedCategory ??
    (initialCategory
      ? filteredCategories.find((row) => categoryKey(row) === initialCategory)
      : undefined) ??
    filteredCategories[0];
  const selectedFreeze = selectedCategory
    ? freezesForCategory(freezes ?? [], selectedCategory)
    : undefined;
  const migrationDisabled =
    documentProject || !canManageDiscovery || migration.migrationBusy;
  const blockedReason = documentProject
    ? t.documentsMigrateProjectDisabled
    : !canManageDiscovery
      ? t.documentsMigrateNoPermission
      : undefined;
  const selectedDocuments = useMemo<SelectedMigrationDocument[]>(() => {
    const documents = new Map(
      categories.flatMap((category) =>
        category.documents.map((document) => [document.ref, document] as const),
      ),
    );
    return migrationRefs.map((ref) => {
      const document = documents.get(ref);
      const category = categories.find((row) =>
        row.documents.some((item) => item.ref === ref),
      );
      return {
        ref,
        name: document?.path.split("/").pop() ?? ref,
        category: category?.name ?? "",
      };
    });
  }, [categories, migrationRefs]);
  const { document, openDocument } = reader;
  const readerDocument = reader.target
    ? categories
        .flatMap((category) => category.documents)
        .find((row) => row.ref === `document:${reader.target?.path}`)
    : undefined;
  const readerCategory = reader.target
    ? categories.find((category) =>
        category.documents.some(
          (row) => row.ref === `document:${reader.target?.path}`,
        ),
      )
    : undefined;
  const readerFreeze = readerCategory
    ? freezesForCategory(freezes ?? [], readerCategory)
    : undefined;

  function selectCategory(category: Category) {
    setSelectedCategoryRef(category.ref);
    reader.closeDocument();
  }

  return (
    <div className="zone-page">
      <ZoneHeader
        title={t.zoneDocuments}
        hint={t.zoneDocumentsHint}
        total={
          listState
            ? undefined
            : filteredCategories.reduce(
                (total, category) => total + category.documents.length,
                0,
              )
        }
      >
        <ProjectSelector
          token={token}
          value={project}
          onChange={(next) => {
            setSearch("");
            setSearchQuery("");
            setSelectedCategoryRef(undefined);
            reader.closeDocument();
            onProjectChange(next);
          }}
          messages={t}
          includeMemberProjects
        />
      </ZoneHeader>
      <div className="zone-workspace">
        <div className="zone-main zone-documents">
          <div className="documents-uploader">
            <span className="documents-upload-hint">
              {t.documentsUploadHint}
            </span>
            {canEditKnowledge && (
              <Button
                disabled={documentProject}
                onClick={() => setUploadMode("category")}
              >
                {t.documentsAddCategory}
              </Button>
            )}
            {canEditKnowledge && (
              <span
                title={
                  documentProject ? t.zoneDocumentProjectUnavailable : undefined
                }
              >
                <Button
                  type="primary"
                  disabled={documentProject}
                  onClick={() => setUploadMode("upload")}
                >
                  {t.documentsUpload}
                </Button>
              </span>
            )}
          </div>
          {uploadMode && (
            <UploadDialog
              projectId={project}
              token={token}
              messages={t}
              useCategoryRefs
              focusNewCategory={uploadMode === "category"}
              defaultCategory={
                document?.category ??
                (selectedCategory ? categoryKey(selectedCategory) : "")
              }
              onCancel={() => setUploadMode(null)}
              onSuccess={() => {
                setUploadMode(null);
                refreshCategories();
              }}
            />
          )}
          <div
            className="documents-grid"
            data-tree-collapsed={treeCollapsed}
            data-reading={reader.target !== null}
          >
            <CategoryTree
              collapsed={treeCollapsed}
              onToggle={() => setTreeCollapsed((collapsed) => !collapsed)}
              messages={t}
              categories={filteredCategories}
              freezes={freezes}
              listState={listState}
              refresh={refreshCategories}
              search={search}
              setSearch={(value) => {
                setSearch(value);
                if (!value.trim()) setSearchQuery("");
              }}
              activeSearch={activeSearch}
              statuses={statuses}
              selectedRef={selectedCategory?.ref}
              selectCategory={selectCategory}
              migrationDisabled={migrationDisabled}
              migrationRefs={migrationRefs}
              setMigrationRefs={setMigrationRefs}
            />
            <div className="documents-list">
              {selectedCategory && !reader.target && (
                <>
                  <h2>{selectedCategory.name}</h2>
                  {selectedCategory.description && (
                    <p>{selectedCategory.description}</p>
                  )}
                  {selectedFreeze?.write_locked && (
                    <p className="zone-frozen-reason">
                      {markdownWriteLockMessage(
                        {
                          code: `category_${selectedFreeze.state}`,
                          source_commit: selectedFreeze.source_commit,
                        },
                        t,
                      )}
                    </p>
                  )}
                </>
              )}
              {selectedCategory && (
                <DocumentList
                  category={selectedCategory}
                  search={activeSearch}
                  messages={t}
                  onClearSearch={() => {
                    setSearch("");
                    setSearchQuery("");
                  }}
                  statuses={statuses}
                  setStatuses={setStatuses}
                  migrationDisabled={migrationDisabled}
                  frozen={Boolean(selectedFreeze?.write_locked)}
                  migrationRefs={migrationRefs}
                  setMigrationRefs={setMigrationRefs}
                  onOpenDocument={(path, rev) => {
                    setSelectedCategoryRef(selectedCategory.ref);
                    void openDocument(path, rev);
                  }}
                />
              )}
            </div>
            <div className="documents-reading">
              {reader.target && (
                <Button
                  className="documents-back-to-list"
                  onClick={() => {
                    if (selectedCategory) selectCategory(selectedCategory);
                    else reader.closeDocument();
                  }}
                >
                  {t.documentsBackToList}
                </Button>
              )}
              <DocumentReader
                reader={reader}
                token={token}
                project={project}
                categories={categories}
                freezes={freezes}
                messages={t}
                navigate={navigate}
                migrationDocument={readerDocument}
                canMigrate={canManageDiscovery && !documentProject}
                documentProject={documentProject}
                frozen={Boolean(readerFreeze?.write_locked)}
                onMigrate={(ref) => migration.requestMigration([ref], false)}
              />
            </div>
          </div>
          <MigrationBar
            token={token}
            messages={t}
            project={project}
            categories={categories}
            migration={migration}
            selectedDocuments={selectedDocuments}
            canMigrate={canManageDiscovery && !documentProject}
            blockedReason={blockedReason}
            onOpenDocument={openMigrationDocument}
            onOpenMigrationRecords={() => navigate("/migration-records")}
          />
        </div>
      </div>
    </div>
  );
}
