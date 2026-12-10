import { useEffect, useState } from "react";
import type { Messages } from "../i18n";
import { DetailDrawer } from "./DetailDrawer";

type RecordValue = Record<string, unknown>;
type Templates = {
  ontology_template: RecordValue | null;
  semantic_template: RecordValue | null;
};
const object = (value: unknown): RecordValue =>
  value && typeof value === "object" && !Array.isArray(value)
    ? (value as RecordValue)
    : {};

function fields(schema: unknown, entity: string) {
  const root = object(schema);
  const definitions = object(root.$defs ?? root.definitions ?? root.entities);
  const definition = object(
    definitions[entity] ?? root[entity] ?? object(root.properties)[entity],
  );
  const properties = object(definition.properties ?? definition.fields);
  const required = Array.isArray(definition.required)
    ? definition.required
    : [];
  return Object.entries(properties).map(([name, raw]) => {
    const field = object(raw);
    const requirement =
      field.requirement ?? field.required_tier ?? field.required;
    return {
      name,
      requirement:
        typeof requirement === "string"
          ? requirement
          : required.includes(name) || requirement === true
            ? "required"
            : requirement === false
              ? "optional"
              : "",
      meaning:
        typeof field.description === "string"
          ? field.description
          : typeof field.business_meaning === "string"
            ? field.business_meaning
            : "",
    };
  });
}

export function OntologySchemaPanel({
  open,
  project,
  token,
  messages: t,
  onClose,
}: {
  open: boolean;
  project: string;
  token: string;
  messages: Messages;
  onClose: () => void;
}) {
  const [tab, setTab] = useState<"ontology" | "semantic">("ontology");
  const [data, setData] = useState<Templates | null>(null);
  const [error, setError] = useState(false);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setData(null);
    setError(false);
    const query = new URLSearchParams({ project });
    void fetch(`/api/v1/settings/ontology-schema?${query}`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: controller.signal,
    })
      .then((response) => {
        if (!response.ok) throw new Error();
        return response.json();
      })
      .then((value) => {
        if (!controller.signal.aborted) setData(value);
      })
      .catch(() => {
        if (!controller.signal.aborted) setError(true);
      });
    return () => controller.abort();
  }, [open, project, token]);
  const template =
    tab === "ontology" ? data?.ontology_template : data?.semantic_template;
  const entities =
    tab === "ontology"
      ? ["Concept", "ConceptRelation"]
      : ["MetricDefinition", "FilterCondition", "TimeSemantics"];
  const explanations =
    tab === "ontology"
      ? [
          ["untracked", t.ontologySchemaUntracked],
          ["current", t.ontologySchemaCurrent],
          ["pending", t.ontologySchemaPending],
          ["incompatible", t.ontologySchemaIncompatible],
        ]
      : [
          ["declared", t.ontologySchemaDeclared],
          ["llm_pick", t.ontologySchemaLlmPick],
          ["value_confirmed", t.ontologySchemaValueConfirmed],
          ["value_match", t.ontologySchemaValueMatch],
          ["meaning_judged", t.ontologySchemaMeaningJudged],
          ["extension_key", t.ontologySchemaExtensionKey],
          ["manual", t.ontologySchemaManual],
        ];
  return (
    <div className="ontology-schema-panel">
      <DetailDrawer
        open={open}
        project={project}
        zone="model"
        onClose={onClose}
      >
        {open && (
          <section>
            <h2>{t.ontologySchemaTitle}</h2>
            <p className="ontology-schema-intro">{t.ontologySchemaIntro}</p>
            <div role="tablist" className="ontology-schema-tabs">
              <button
                role="tab"
                aria-selected={tab === "ontology"}
                onClick={() => setTab("ontology")}
              >
                {t.ontologySchemaOntology}
                <small>{t.ontologySchemaOntologySubtitle}</small>
              </button>
              <button
                role="tab"
                aria-selected={tab === "semantic"}
                onClick={() => setTab("semantic")}
              >
                {t.ontologySchemaSemantic}
                <small>{t.ontologySchemaSemanticSubtitle}</small>
              </button>
            </div>
            {error ? (
              <p role="alert">{t.ontologySchemaError}</p>
            ) : !data ? (
              <p>{t.ontologySchemaLoading}</p>
            ) : !template ? (
              <p>{t.ontologySchemaEmpty}</p>
            ) : (
              <>
                {entities.map((entity) => (
                  <section key={entity}>
                    <h3>{entity}</h3>
                    <table>
                      <thead>
                        <tr>
                          <th>{t.ontologySchemaField}</th>
                          <th>{t.ontologySchemaRequired}</th>
                          <th>{t.ontologySchemaMeaning}</th>
                        </tr>
                      </thead>
                      <tbody>
                        {fields(template.schema, entity).map((field) => (
                          <tr key={field.name}>
                            <td>{field.name}</td>
                            <td>
                              {field.requirement === "required"
                                ? t.ontologySchemaRequiredYes
                                : field.requirement === "optional"
                                  ? t.ontologySchemaOptional
                                  : field.requirement || "—"}
                            </td>
                            <td>{field.meaning || "—"}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </section>
                ))}
                <h3>
                  {tab === "ontology"
                    ? t.ontologySchemaStatuses
                    : t.ontologySchemaMethods}
                </h3>
                <dl>
                  {explanations.map(([name, description]) => (
                    <div key={name}>
                      <dt>{name}</dt>
                      <dd>{description}</dd>
                    </div>
                  ))}
                </dl>
              </>
            )}
          </section>
        )}
      </DetailDrawer>
    </div>
  );
}
