import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { Alert, Button } from "antd";
import type { paths } from "./api";
import type { Messages } from "./i18n";
import { isKnowledgeDetailRef, safeDecodePath } from "./paths";
import { citationDisplayName, citationLabel } from "./chat/citations";
import type { ConceptQuestionDraft } from "./chat/types";
import { ProjectSelector, storedProject, useProjects } from "./ProjectSelector";

type Category =
  paths["/api/v1/categories"]["get"]["responses"][200]["content"]["application/json"][number];
type Hit =
  paths["/api/v1/search"]["get"]["responses"][200]["content"]["application/json"][number];
type Scope = "all" | "tables" | "fields" | "tasks" | "docs";

export function SearchPage({
  token,
  messages: t,
  onAskConcept,
  onNavigateKnowledge,
}: {
  token: string;
  messages: Messages;
  onAskConcept: (draft: ConceptQuestionDraft) => void;
  onNavigateKnowledge?: (ref: string, project: string) => void;
}) {
  const [project, setProject] = useState(storedProject);
  const { projects } = useProjects(token);
  const warehouse =
    projects.find((row) => row.id === project)?.type !== "document";
  const [query, setQuery] = useState("");
  const [scope, setScope] = useState<Scope>("all");
  const [category, setCategory] = useState("");
  const [categories, setCategories] = useState<Category[]>([]);
  const [categoryError, setCategoryError] = useState(false);
  const [error, setError] = useState(false);
  const [loading, setLoading] = useState(false);
  const [results, setResults] = useState<{
    hits: Hit[];
    project: string;
    question: string;
  } | null>(null);
  const [selection, setSelection] = useState<ConceptQuestionDraft | null>(null);
  const visibleResults = results?.project === project ? results : null;
  const selected = selection?.project === project ? selection : null;
  const pending = useRef<AbortController | null>(null);
  const previousProject = useRef(project);
  const projectGeneration = useRef(0);
  useEffect(() => {
    if (previousProject.current === project) return;
    previousProject.current = project;
    projectGeneration.current += 1;
    pending.current?.abort();
    setResults(null);
    setSelection(null);
    setCategories([]);
    setCategory("");
    setError(false);
    setLoading(false);
  }, [project]);
  useEffect(() => {
    const controller = new AbortController();
    const generation = projectGeneration.current;
    fetch(`/api/v1/categories?${new URLSearchParams({ project })}`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then(async (r) => {
        if (r.status === 403) {
          const error = (await r.json()) as { code?: string };
          if (error.code === "retrieval_mode_forbidden") return [];
        }
        if (!r.ok) throw new Error();
        return r.json() as Promise<Category[]>;
      })
      .then((data) => {
        if (
          controller.signal.aborted ||
          generation !== projectGeneration.current
        )
          return;
        setCategories(data);
        setCategoryError(false);
      })
      .catch(() => {
        if (
          !controller.signal.aborted &&
          generation === projectGeneration.current
        )
          setCategoryError(true);
      });
    return () => {
      controller.abort();
      pending.current?.abort();
    };
  }, [project, token]);
  useEffect(() => {
    if (!warehouse && scope !== "all" && scope !== "docs") setScope("all");
  }, [scope, warehouse]);
  async function submit(event: FormEvent) {
    event.preventDefault();
    const question = query.trim();
    if (!question) return;
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    const generation = projectGeneration.current;
    setLoading(true);
    setError(false);
    setResults(null);
    setSelection(null);
    const params = new URLSearchParams({
      query: question,
      scope,
    });
    if (category && (scope === "docs" || scope === "all"))
      params.set("category", category);
    params.set("project", project);
    try {
      const response = await fetch(`/api/v1/search?${params}`, {
        headers: { Authorization: `Bearer ${token}` },
        signal: controller.signal,
      });
      if (!response.ok) throw new Error();
      const hits = (await response.json()) as Hit[];
      if (
        !controller.signal.aborted &&
        generation === projectGeneration.current
      )
        setResults({ hits, project, question });
    } catch {
      if (
        !controller.signal.aborted &&
        generation === projectGeneration.current
      )
        setError(true);
    } finally {
      if (
        !controller.signal.aborted &&
        generation === projectGeneration.current
      )
        setLoading(false);
    }
  }
  const sources: Record<Hit["sources"][number], string> = {
    exact: t.sourceExact,
    fulltext: t.sourceFulltext,
    alias: t.sourceAlias,
    vector: t.sourceVector,
    graph: t.sourceGraph,
  };
  const confidence = {
    high: t.confidenceHigh,
    medium: t.confidenceMedium,
    low: t.confidenceLow,
  };
  const scopes: { value: Scope; label: string }[] = warehouse
    ? [
        { value: "all", label: t.allScopes },
        { value: "tables", label: t.scopeTables },
        { value: "fields", label: t.scopeFields },
        { value: "tasks", label: t.scopeTasks },
        { value: "docs", label: t.scopeDocs },
      ]
    : [
        { value: "all", label: t.allScopes },
        { value: "docs", label: t.scopeDocs },
      ];
  return (
    <section className="stack admin-page">
      <div className="page-header">
        <div>
          <h1 className="page-title">{t.searchDebug}</h1>
          <p className="page-subtitle">{t.searchHint}</p>
        </div>
        <ProjectSelector
          token={token}
          value={project}
          onChange={setProject}
          messages={t}
          includeMemberProjects
        />
      </div>
      {categoryError && <Alert type="error" title={t.categoryError} />}
      {error && <Alert type="error" title={t.searchError} />}
      <form className="search-form" onSubmit={(event) => void submit(event)}>
        <label className="field">
          <span className="field-label">{t.queryText}</span>
          <input
            aria-label={t.queryText}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            required
          />
        </label>
        <label className="field">
          <span className="field-label">{t.searchScope}</span>
          <select
            aria-label={t.searchScope}
            value={scope}
            onChange={(event) => {
              const value = event.target.value as Scope;
              setScope(value);
              if (value !== "all" && value !== "docs") setCategory("");
            }}
          >
            {scopes.map((item) => (
              <option key={item.value} value={item.value}>
                {item.label}
              </option>
            ))}
          </select>
        </label>
        <label className="field">
          <span className="field-label">{t.categories}</span>
          <select
            aria-label={t.categories}
            value={category}
            onChange={(event) => setCategory(event.target.value)}
            disabled={scope !== "all" && scope !== "docs"}
          >
            <option value="">{t.allCategories}</option>
            {categories.map((item) => (
              <option key={item.ref} value={item.name}>
                {item.name}
              </option>
            ))}
          </select>
        </label>
        <Button
          htmlType="submit"
          type="primary"
          disabled={loading || !query.trim()}
        >
          {loading ? t.searching : t.searchSubmit}
        </Button>
      </form>
      {visibleResults &&
        (visibleResults.hits.length === 0 ? (
          <div className="empty-state">{t.noResults}</div>
        ) : (
          <ol className="search-results">
            {visibleResults.hits.map((hit) => {
              const citation = citationLabel(hit.ref);
              return (
                <li key={hit.ref}>
                  <article className="search-result">
                    <h3>
                      {hit.name ||
                        (hit.path
                          ? safeDecodePath(hit.path)
                          : citationDisplayName(citation))}
                    </h3>
                    <p className="ref" title={citation.title}>
                      {citationDisplayName(citation)} ({hit.type})
                    </p>
                    {(hit.content || hit.comment || hit.description) && (
                      <p>{hit.content || hit.comment || hit.description}</p>
                    )}
                    <p>
                      {t.score}: {hit.score.toFixed(4)}
                    </p>
                    <p>
                      {t.sources}:{" "}
                      {hit.sources
                        .map((source) => sources[source] ?? source)
                        .join(", ")}
                    </p>
                    <p>
                      {t.confidence}:{" "}
                      <strong>{confidence[hit.confidence]}</strong>
                    </p>
                    {onNavigateKnowledge && isKnowledgeDetailRef(hit.ref) && (
                      <Button
                        size="small"
                        onClick={() =>
                          onNavigateKnowledge(hit.ref, visibleResults.project)
                        }
                      >
                        {t.openKnowledgeDetail}
                      </Button>
                    )}
                    <SearchConceptMatches
                      hit={hit}
                      search={visibleResults}
                      selected={selected}
                      onSelect={setSelection}
                      onAskConcept={onAskConcept}
                      onNavigateKnowledge={onNavigateKnowledge}
                      messages={t}
                    />
                    {hit.ambiguous && (
                      <div className="search-ambiguity">
                        <strong>{t.possibleAmbiguity}</strong>
                        <p>{t.ambiguityRefs}</p>
                        <ul>
                          {hit.ambiguity_refs.map((ref) => {
                            const label = citationLabel(ref);
                            return (
                              <li key={ref} title={label.title}>
                                {citationDisplayName(label)}
                              </li>
                            );
                          })}
                        </ul>
                      </div>
                    )}
                  </article>
                </li>
              );
            })}
          </ol>
        ))}
    </section>
  );
}

function SearchConceptMatches({
  hit,
  search,
  selected,
  onSelect,
  onAskConcept,
  onNavigateKnowledge,
  messages: t,
}: {
  hit: Hit;
  search: Pick<ConceptQuestionDraft, "project" | "question">;
  selected: ConceptQuestionDraft | null;
  onSelect: (draft: ConceptQuestionDraft) => void;
  onAskConcept: (draft: ConceptQuestionDraft) => void;
  onNavigateKnowledge?: (ref: string, project: string) => void;
  messages: Messages;
}) {
  const matches = hit.concept_matches ?? [];
  if (matches.length === 0) return null;

  const mappingRef =
    hit.ref.startsWith("field:") || hit.ref.startsWith("table:")
      ? hit.ref
      : null;
  return (
    <section className="search-concept-matches">
      <h4>{t.conceptMatch}</h4>
      <ul className="concept-items">
        {matches.map((match) => {
          const name = match.name || citationLabel(match.concept_ref).label;
          const draft = mappingRef
            ? {
                project: search.project,
                question: search.question,
                option: {
                  id: match.concept_ref,
                  label: [name, mappingRef, match.condition]
                    .filter(Boolean)
                    .join(" · "),
                  ref: mappingRef,
                },
              }
            : null;
          const chosen =
            selected?.option.id === match.concept_ref &&
            selected.option.ref === mappingRef;
          return (
            <li key={match.concept_ref}>
              <div className="concept-item-heading">
                {draft ? (
                  <label>
                    <input
                      type="radio"
                      name="concept-mapping"
                      aria-label={`${name} · ${match.concept_ref} · ${mappingRef}`}
                      checked={chosen}
                      onChange={() => onSelect(draft)}
                    />{" "}
                    <strong>{name}</strong>
                  </label>
                ) : (
                  <strong>{name}</strong>
                )}
                <code className="ref">{match.concept_ref}</code>
                {onNavigateKnowledge && match.concept_ref !== hit.ref && (
                  <Button
                    size="small"
                    onClick={() =>
                      onNavigateKnowledge(match.concept_ref, search.project)
                    }
                  >
                    {t.openKnowledgeDetail}
                  </Button>
                )}
                <span className="muted">
                  {match.is_primary
                    ? t.conceptMatchPrimary
                    : t.conceptMatchSecondary}
                </span>
              </div>
              {match.description && <p>{match.description}</p>}
              {match.condition && (
                <p>
                  {t.conceptCondition} <code>{match.condition}</code>
                </p>
              )}
              {draft && (
                <p>
                  {t.conceptMatchEvidence} <code>{mappingRef}</code>
                </p>
              )}
              {draft && chosen && (
                <Button size="small" onClick={() => onAskConcept(draft)}>
                  {t.conceptMatchAsk}
                </Button>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}
