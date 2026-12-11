import { useState } from "react";
import { Button, Input } from "antd";
import type { components } from "../api";
import type { Messages } from "../i18n";
import { useKnowledgeConcepts } from "../KnowledgeConcepts";
import { ListState } from "./ListState";
import "./BusinessConceptList.css";

type Concept = components["schemas"]["ConceptSummary"];

export function BusinessConceptList({
  token,
  project,
  messages: t,
  onSelect,
}: {
  token: string;
  project: string;
  messages: Messages;
  onSelect: (concept: Concept) => void;
}) {
  const [search, setSearch] = useState("");
  const [origin, setOrigin] = useState("");
  const [mapping, setMapping] = useState("");
  const [classification, setClassification] = useState("");
  const needle = search.trim();
  const concepts = useKnowledgeConcepts(token, project, needle, true);
  const origins = {
    dtb: t.conceptOriginDtb,
    md: t.conceptOriginMigration,
    human: t.conceptOriginManual,
    llm: t.businessConceptLlm,
  };
  const mappings = {
    mapped: t.modelMapped,
    unmapped: t.modelUnmapped,
    dangling: t.modelDangling,
  };
  const filters = [
    {
      label: t.conceptOrigin,
      value: origin,
      change: setOrigin,
      options: Object.entries(origins),
    },
    {
      label: t.businessConceptMapping,
      value: mapping,
      change: setMapping,
      options: Object.entries(mappings),
    },
    {
      label: t.businessConceptClass,
      value: classification,
      change: setClassification,
      options: ["1", "2", "3"].map((value) => [
        value,
        t.businessConceptClassValue.replace("{class}", value),
      ]),
    },
  ];
  const filtered = Boolean(origin || mapping || classification);
  const items = (concepts.items ?? []).filter(
    (item) =>
      (!origin || item.origin === origin) &&
      (!mapping || item.mapping_state === mapping) &&
      (!classification || String(item.class) === classification),
  );

  return (
    <section aria-label={t.modelBusinessView}>
      <div className="business-concept-filters">
        <Input
          aria-label={t.businessConceptSearch}
          placeholder={t.businessConceptSearch}
          data-zone-search
          allowClear
          value={search}
          onChange={(event) => setSearch(event.target.value)}
        />
        {filters.map(({ label, value, change, options }) => (
          <label key={label}>
            {label}{" "}
            <select
              value={value}
              onChange={(event) => change(event.target.value)}
            >
              <option value="">{t.businessConceptAll}</option>
              {options.map(([key, name]) => (
                <option key={key} value={key}>
                  {name}
                </option>
              ))}
            </select>
          </label>
        ))}
      </div>
      {concepts.forbidden ? (
        <ListState kind="forbidden" messages={t} />
      ) : concepts.firstPageFailed ? (
        <ListState
          kind="first-error"
          messages={t}
          onRetry={concepts.retryFirstPage}
        />
      ) : !concepts.items ? (
        <ListState kind="loading" messages={t} />
      ) : (
        <>
          {filtered && (
            <p role="status" className="muted">
              {t.businessConceptFiltered
                .replace("{loaded}", String(concepts.items.length))
                .replace("{matched}", String(items.length))}
            </p>
          )}
          {items.length === 0 && (
            <ListState
              kind="empty"
              messages={t}
              emptyLabel={
                needle || filtered
                  ? t.businessConceptNoMatch
                  : t.businessConceptEmpty
              }
            />
          )}
          <ul className="business-concept-cards">
            {items.map((item) => {
              const synonyms = item.synonyms?.slice(0, 3) ?? [];
              return (
                <li key={item.ref}>
                  <button type="button" onClick={() => onSelect(item)}>
                    <strong>{item.name}</strong>
                    <span
                      className="business-concept-tag"
                      data-mapping={item.mapping_state}
                    >
                      {mappings[item.mapping_state]}
                    </span>
                    {item.origin && <span>{origins[item.origin]}</span>}
                    {synonyms.length > 0 && (
                      <span>
                        {t.conceptSynonyms}
                        {t.businessConceptSeparator}
                        {synonyms.join(" · ")}
                      </span>
                    )}
                    <span>
                      {t.businessConceptMetrics.replace(
                        "{count}",
                        String(item.metric_count),
                      )}
                    </span>
                    <span>
                      {t.businessConceptTargets.replace(
                        "{count}",
                        String(item.maps_to_count),
                      )}
                    </span>
                  </button>
                </li>
              );
            })}
          </ul>
          {concepts.moreFailed ? (
            <ListState
              kind="more-error"
              messages={t}
              onRetry={concepts.showMore}
            />
          ) : (
            concepts.remaining > 0 && (
              <Button
                className="zone-load-more"
                loading={concepts.loading}
                onClick={concepts.showMore}
              >
                {t.loadMore} ({concepts.remaining})
              </Button>
            )
          )}
        </>
      )}
    </section>
  );
}
