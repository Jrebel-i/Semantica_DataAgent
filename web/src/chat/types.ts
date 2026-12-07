import type { components, paths } from "../api";
import type { TableDetail } from "../tableDetail";

export type Agent = components["schemas"]["AgentView"];
export type AgentProfileView = components["schemas"]["AgentProfileView"];
export type AgentProfileCreate = components["schemas"]["AgentProfileCreate"];
export type AgentProfileUpdate = components["schemas"]["AgentProfileUpdate"];
export type AgentRunnerView = components["schemas"]["AgentRunnerView"];
export type AgentRunnerCreate = components["schemas"]["AgentRunnerCreate"];
export type AgentRunnerUpdate = components["schemas"]["AgentRunnerUpdate"];
export type AssistantCatalogView =
  components["schemas"]["AssistantCatalogView"];
export type PublishedAgentView = components["schemas"]["PublishedAgentView"];
export type PublishedProviderView =
  components["schemas"]["PublishedProviderView"];
export type AgentModelPair = components["schemas"]["AgentModelPair"];
export type UserAgentDefaultView =
  components["schemas"]["UserAgentDefaultView"];
export type Provider = components["schemas"]["ProviderView"];
export type ModelCapability = components["schemas"]["ModelCapability"];
export type EffortLevel = NonNullable<ModelCapability["effort_levels"]>[number];
export type ProviderProbeResult = components["schemas"]["ProviderProbeView"];
export type Conversation = components["schemas"]["ConversationView"];
export type Project = components["schemas"]["ProjectView"];
export type ConversationDetail = components["schemas"]["ConversationDetail"];
export type Turn = components["schemas"]["TurnView"];
export type EventView = components["schemas"]["EventView"];
export type AvailableSkill = components["schemas"]["AvailableSkillView"];
export type SkillView = components["schemas"]["SkillView"];
export type SkillMetadata = components["schemas"]["SkillMetadata"];
export type SkillAuditView = components["schemas"]["SkillAuditView"];
export type DocumentView =
  paths["/api/v1/document"]["get"]["responses"][200]["content"]["application/json"];

export type SqlBlock = { sql: string; dialect?: string; executed?: boolean };
export type Citation = { ref: string; type: string };
export type CitationLabel = {
  kind: "table" | "document" | "lineage" | "concept" | "other";
  label: string;
  category?: string;
  title: string;
};
export type CitationGroup = {
  key: string;
  openRef: string;
  refs: string[];
  label: CitationLabel;
  fields: string[];
};
export type ToolCall = {
  id: string;
  name: string;
  summary: string;
  status: "running" | "done" | "error";
  input?: string;
  result?: string;
};
export type Clarification = {
  id?: string;
  question?: string;
  options?: { id?: string; label?: string; ref?: string }[];
};
export type ClarificationChoice = {
  question: Clarification;
  option: NonNullable<Clarification["options"]>[number];
};
export type ClarificationAnswers = ReadonlyMap<string, string>;
export type ConceptQuestionDraft = {
  project: string;
  question: string;
  option: { id: string; label: string; ref: string };
};
export type TurnAttachment = components["schemas"]["TurnAttachmentView"];
export type LiveAttachment = TurnAttachment & { previewUrl?: string };
export type TurnBlockTurn = {
  id: number;
  sequence: number;
  question: string;
  skill_name?: string | null;
  attachments?: LiveAttachment[];
  status: string;
  answer: string;
  sql: Record<string, unknown>[];
  citations: Record<string, unknown>[];
  error: string | null;
  events?: EventView[];
  has_validated_sql?: boolean;
  feedback_accurate?: boolean;
};
export type QueryPlan = {
  id: string;
  sql: string;
  data_source: string;
  tables: string[];
  estimated_partitions: number | null;
  estimated_rows: number | null;
  row_limit: number;
  execution_limit?: number;
  execution_status?: "planned" | "running" | "succeeded" | "failed";
};
export type QueryResult = {
  id: string;
  columns: string[];
  rows: unknown[][];
  row_count: number;
  executed_sql?: SqlBlock;
};
export type LiveTurn = {
  turnId?: number;
  question: string;
  attachments: LiveAttachment[];
  text: string;
  tools: ToolCall[];
  sql: SqlBlock[];
  citations: Citation[];
  clarificationEvents: EventView[];
  status: "running" | "completed" | "failed" | "cancelled";
  error?: string;
};
export type CitationDetail =
  | { kind: "table"; ref: string; table: TableDetail }
  | { kind: "document"; ref: string; document: DocumentView }
  | { kind: "message"; ref: string; message: string };

export const PROVIDER_TYPES = [
  "anthropic-messages",
  "openai-completions",
  "openai-responses",
  "google-generative-ai",
];

export const EFFORT_LEVELS: EffortLevel[] = [
  "low",
  "medium",
  "high",
  "extra",
  "max",
];
