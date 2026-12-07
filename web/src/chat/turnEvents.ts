import type { Messages } from "../i18n";
import type {
  Clarification,
  ClarificationAnswers,
  EventView,
  ToolCall,
} from "./types";

export function clarificationsOf(value: unknown): Clarification[] {
  if (!Array.isArray(value)) return [];
  return value.filter(
    (item): item is Clarification => typeof item === "object" && item !== null,
  );
}

export function clarificationOptionIsLost(
  option: NonNullable<Clarification["options"]>[number],
): boolean {
  return [option.id, option.label, option.ref].some(
    (value) => value?.trim() === "…",
  );
}

export function clarificationOptionIsUsable(
  option: NonNullable<Clarification["options"]>[number],
): boolean {
  return (
    !clarificationOptionIsLost(option) &&
    Boolean(option.label?.trim()) &&
    Boolean(option.ref?.trim())
  );
}

export function applyToolStart(
  tools: ToolCall[],
  data: Record<string, unknown>,
): ToolCall[] {
  const id = String(data.id ?? data.name ?? `${Date.now()}-${Math.random()}`);
  return [
    ...tools,
    {
      id,
      name: String(data.name ?? "tool"),
      summary: String(data.summary ?? ""),
      status: "running",
      input: String(data.input ?? data.summary ?? ""),
    },
  ];
}

export function applyToolEnd(
  tools: ToolCall[],
  data: Record<string, unknown>,
): ToolCall[] {
  const id = String(data.id ?? data.name ?? "");
  const next: ToolCall = {
    id,
    name: String(data.name ?? "tool"),
    summary: String(data.summary ?? ""),
    status: data.is_error ? "error" : "done",
    result: String(data.summary ?? ""),
  };
  const index = tools.findIndex((tool) => tool.id === id);
  const result = [...tools];
  if (index >= 0) result[index] = { ...result[index], ...next };
  else result.push(next);
  return result;
}

export function toolsOfTurn(events: EventView[]): ToolCall[] {
  let tools: ToolCall[] = [];
  for (const event of events) {
    if (event.type === "tool_start") tools = applyToolStart(tools, event.data);
    else if (event.type === "tool_end") tools = applyToolEnd(tools, event.data);
  }
  return tools;
}

export function clarificationsOfTurn(events: EventView[]): Clarification[][] {
  const groups: Clarification[][] = [];
  for (const event of events) {
    if (event.type !== "clarification") continue;
    const questions = clarificationsOf(event.data.questions);
    if (questions.length > 0) groups.push(questions);
  }
  return groups;
}

export function clarificationAnswersOf(
  events: EventView[],
  local?: ClarificationAnswers,
): ClarificationAnswers {
  const legacyIds = new Set<unknown>();
  const answers = new Map(local);
  for (const { type, data } of events) {
    if (type === "clarification" && Array.isArray(data.follow_up_option_ids)) {
      for (const id of data.follow_up_option_ids) legacyIds.add(id);
    }
    if (type !== "clarification_answered" || !Array.isArray(data.choices))
      continue;
    for (const choice of data.choices) {
      if (
        typeof choice?.question_id === "string" &&
        typeof choice.option_id === "string"
      ) {
        answers.set(choice.question_id, choice.option_id);
      }
    }
  }
  const selected = new Map<string, string>();
  for (const question of clarificationsOfTurn(events).flat()) {
    if (!question.id) continue;
    const answer = answers.get(question.id);
    for (const option of question.options ?? []) {
      if (!option.id || !clarificationOptionIsUsable(option)) continue;
      if (
        answer !== undefined ? option.id === answer : legacyIds.has(option.id)
      ) {
        selected.set(question.id, option.id);
        break;
      }
    }
  }
  return selected;
}

export function queryEvent<T>(
  events: EventView[],
  type: string,
): T | undefined {
  return [...events].reverse().find((event) => event.type === type)?.data as
    | T
    | undefined;
}

export function turnFailed(turn: {
  status: string;
  answer?: string;
  error?: string | null;
}) {
  return (
    turn.status === "failed" ||
    (turn.status !== "cancelled" && Boolean(turn.error)) ||
    (turn.status === "error" && !turn.answer)
  );
}

export function resultCountText(messages: Messages, count: number) {
  if (count > 20) {
    return messages.resultRowsLimited.replace("{count}", String(count));
  }
  return count === 1
    ? messages.resultRowSingle
    : messages.resultRows.replace("{count}", String(count));
}

export function toolLabel(name: string) {
  const base = name.replace(/^mcp__[^_]+__/, "");
  const labels: Record<string, string> = {
    search_knowledge: "检索知识",
    describe_tables: "查看表结构",
    get_lineage: "查看血缘",
    validate_sql: "校验 SQL",
    run_sql: "执行查询",
    get_capabilities: "读取能力",
    ask_dataagent: "委托问答",
  };
  return labels[base] ?? base.replace(/_/g, " ");
}
