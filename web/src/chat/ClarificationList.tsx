import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Button } from "antd";
import type { Messages } from "../i18n";
import { citationDisplayName, citationLabel } from "./citations";
import { clarificationOptionIsUsable } from "./turnEvents";
import type {
  Clarification,
  ClarificationAnswers,
  ClarificationChoice,
} from "./types";

function ClarificationOption({
  option,
  messages,
  disabled,
  selected,
  onSelect,
}: {
  option: NonNullable<Clarification["options"]>[number];
  messages: Messages;
  disabled: boolean;
  selected: boolean;
  onSelect: () => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const [overflowing, setOverflowing] = useState(false);
  const labelRef = useRef<HTMLSpanElement | null>(null);
  const source = option.ref ? citationLabel(option.ref) : undefined;

  useLayoutEffect(() => {
    if (expanded) return;
    const label = labelRef.current;
    if (!label) return;
    const measure = () =>
      setOverflowing(label.scrollHeight > label.clientHeight + 1);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(label);
    return () => observer.disconnect();
  }, [expanded, option.label]);

  return (
    <div className="clarification-option-item">
      <Button
        className={`clarification-option${selected ? " is-selected" : ""}`}
        role="radio"
        aria-checked={selected}
        disabled={disabled}
        onClick={onSelect}
      >
        <span className="radio-dot" aria-hidden="true"></span>
        <span className="clarification-option-content">
          <span
            ref={labelRef}
            className={
              expanded
                ? "clarification-option-label is-expanded"
                : "clarification-option-label"
            }
          >
            {option.label}
          </span>
          {source && (
            <span className="clarification-source" title={source.title}>
              {citationDisplayName(source)}
            </span>
          )}
        </span>
      </Button>
      {overflowing && (
        <button
          type="button"
          className="clarification-option-toggle"
          aria-expanded={expanded}
          onClick={() => setExpanded((value) => !value)}
        >
          {expanded ? messages.collapseMessage : messages.expandMessage}
        </button>
      )}
    </div>
  );
}

/** Renders single- or multi-question clarification cards and dispatches chosen options. */
export function ClarificationList({
  groups,
  answered,
  messages,
  disabled,
  onSelect,
}: {
  groups: Clarification[][];
  answered?: ClarificationAnswers;
  messages: Messages;
  disabled: boolean;
  onSelect: (choices: ClarificationChoice[]) => void;
}) {
  const [selected, setSelected] = useState<Record<string, string>>({});
  const rows = useMemo(
    () =>
      groups.map((questions, groupIndex) =>
        questions.map((question, questionIndex) => {
          const options = question.options ?? [];
          const usable = options.filter(clarificationOptionIsUsable);
          return {
            key:
              question.id ??
              JSON.stringify([groupIndex, questionIndex, question.question]),
            question,
            usable,
            lost: options.length > 0 && usable.length < options.length,
          };
        }),
      ),
    [groups],
  );
  const questionSet = JSON.stringify(
    rows
      .flat()
      .map(({ key }) => key)
      .sort(),
  );
  const actionable = rows
    .flat()
    .filter(
      ({ question, usable }) =>
        usable.length > 0 && !(question.id && answered?.has(question.id)),
    );
  function optionKey(option: ClarificationChoice["option"]) {
    return option.id ?? JSON.stringify([option.label, option.ref]);
  }

  useEffect(() => {
    setSelected({});
  }, [questionSet]);

  if (groups.length === 0) return null;

  const isMulti = actionable.length > 1;
  const selectedCount = actionable.filter((item) =>
    item.usable.some((option) => optionKey(option) === selected[item.key]),
  ).length;

  function handleSubmit() {
    if (disabled) return;
    const choices: ClarificationChoice[] = [];
    for (const item of actionable) {
      const option = item.usable.find(
        (option) => optionKey(option) === selected[item.key],
      );
      if (!option) return;
      choices.push({ question: item.question, option });
    }
    if (choices.length > 0) {
      onSelect(choices);
    }
  }

  return (
    <section className="clarification-card" aria-label={messages.clarification}>
      <h4 className="context-section-title">{messages.clarification}</h4>
      <p className="muted">
        {isMulti ? messages.clarificationHintMulti : messages.clarificationHint}
      </p>
      {rows.map((questions, groupIndex) => (
        <div key={groupIndex}>
          {questions.map(({ key, question, usable, lost }) => {
            const answer = question.id ? answered?.get(question.id) : undefined;
            return (
              <article key={key}>
                <p>{question.question}</p>
                {usable.length > 0 && (
                  <div
                    className="clarification-options"
                    role="radiogroup"
                    aria-label={question.question}
                  >
                    {usable.map((option, optionIndex) => (
                      <ClarificationOption
                        key={
                          option.id ??
                          `${option.label}-${option.ref}-${optionIndex}`
                        }
                        option={option}
                        messages={messages}
                        disabled={disabled || answer !== undefined}
                        selected={
                          (answer ?? selected[key]) === optionKey(option)
                        }
                        onSelect={() => {
                          if (disabled || answer !== undefined) return;
                          setSelected((current) => ({
                            ...current,
                            [key]: optionKey(option),
                          }));
                          if (!isMulti) {
                            onSelect([{ question, option }]);
                          }
                        }}
                      />
                    ))}
                  </div>
                )}
                {lost && (
                  <p className="muted clarification-options-lost">
                    {messages.clarificationOptionsLost}
                  </p>
                )}
              </article>
            );
          })}
        </div>
      ))}
      {isMulti && (
        <div className="clarification-actions">
          <span className="clarification-progress muted">
            {messages.clarificationProgress
              .replace("{selected}", String(selectedCount))
              .replace("{total}", String(actionable.length))}
          </span>
          <Button
            type="primary"
            disabled={disabled || selectedCount < actionable.length}
            onClick={handleSubmit}
          >
            {messages.clarificationSubmit}
          </Button>
        </div>
      )}
    </section>
  );
}
