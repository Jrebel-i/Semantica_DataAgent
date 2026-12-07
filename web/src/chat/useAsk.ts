import { useCallback, useEffect, useRef, useState } from "react";
import type { MutableRefObject, Dispatch, SetStateAction } from "react";
import type { FormEvent } from "react";
import type { Messages } from "../i18n";
import { citationsOf, sqlBlocks } from "./citations";
import type {
  AvailableSkill,
  ClarificationAnswers,
  ClarificationChoice,
  ConceptQuestionDraft,
  Conversation,
  ConversationDetail,
  EffortLevel,
  LiveAttachment,
  LiveTurn,
  QueryPlan,
  Turn,
  TurnAttachment,
} from "./types";
import {
  releaseAttachment,
  validateAttachments,
  type PendingAttachment,
} from "./attachments";
import { readSse } from "./sse";
import { applyToolEnd, applyToolStart } from "./turnEvents";

function clarificationPrompt(choices: ClarificationChoice[]): string {
  const valid = choices
    .map(({ question: item, option }) => ({
      question: item.question ?? "",
      id: option.id?.trim() ?? "",
      label: option.label?.trim() ?? "",
      ref: option.ref?.trim() ?? "",
    }))
    .filter((item) => Boolean(item.label && item.ref));
  if (valid.length === 0) return "";
  return valid.length === 1
    ? [
        "澄清选择：请只针对当前问题按所选口径继续回答，不要把它作为全局规则。",
        `问题：${valid[0].question}`,
        ...(valid[0].id && valid[0].id !== "…"
          ? [`选项 id：${valid[0].id}`]
          : []),
        `选项：${valid[0].label}`,
        `证据：${valid[0].ref}`,
      ].join("\n")
    : [
        "澄清选择：请只针对当前问题按以下所选口径继续回答，不要把它们作为全局规则。",
        ...valid.flatMap((item, index) => [
          `问题 ${index + 1}：${item.question}`,
          ...(item.id && item.id !== "…" ? [`选项 id：${item.id}`] : []),
          `选项：${item.label}`,
          `证据：${item.ref}`,
        ]),
      ].join("\n");
}

function parseTurnAttachment(raw: unknown): TurnAttachment | null {
  if (typeof raw !== "object" || raw === null) return null;
  const item = raw as Record<string, unknown>;
  if (
    typeof item.name !== "string" ||
    typeof item.size !== "number" ||
    !Number.isFinite(item.size)
  ) {
    return null;
  }
  return {
    name: item.name,
    size: item.size,
    mime_type:
      typeof item.mime_type === "string"
        ? item.mime_type
        : "application/octet-stream",
    is_image: Boolean(item.is_image),
  };
}

function mergeLiveAttachments(
  existing: LiveAttachment[],
  incoming: unknown[],
): LiveAttachment[] {
  const parsed = incoming
    .map(parseTurnAttachment)
    .filter((item): item is TurnAttachment => item !== null);
  if (parsed.length === 0 && incoming.length > 0) return existing;
  const used = new Set<number>();
  return parsed.map((item, index) => {
    const byIndex = existing[index];
    if (
      byIndex &&
      !used.has(index) &&
      byIndex.name === item.name &&
      byIndex.previewUrl
    ) {
      used.add(index);
      return { ...item, previewUrl: byIndex.previewUrl };
    }
    const byNameIndex = existing.findIndex(
      (candidate, candidateIndex) =>
        !used.has(candidateIndex) &&
        candidate.name === item.name &&
        Boolean(candidate.previewUrl),
    );
    if (byNameIndex >= 0) {
      used.add(byNameIndex);
      return { ...item, previewUrl: existing[byNameIndex].previewUrl };
    }
    const fallbackPreview =
      byIndex &&
      !used.has(index) &&
      byIndex.is_image === item.is_image &&
      byIndex.previewUrl
        ? byIndex.previewUrl
        : undefined;
    if (fallbackPreview) used.add(index);
    return fallbackPreview ? { ...item, previewUrl: fallbackPreview } : item;
  });
}

export function useAsk({
  token,
  messages: t,
  agentId,
  agentProfileId,
  providerId,
  model,
  effort,
  projectId,
  visionEnabled,
  projectArchived,
  blockedByConversationState = false,
  currentConversationId,
  setCurrentConversationId,
  sending,
  setSending,
  resumable,
  archivedConversations,
  selectionTouched,
  askSequence,
  resetCitation,
  setLive,
  setTurns,
  setError,
  setExpiredPlans,
  refreshConversations,
  openConversation,
  loadCompletedConversation,
  selectedSkill = null,
  clearSelectedSkill,
  agentSupportsSkills = true,
  onConversationCreated,
}: {
  token: string;
  messages: Messages;
  agentId: string;
  agentProfileId?: string;
  providerId: string;
  model: string;
  effort: EffortLevel | "";
  projectId: string;
  visionEnabled: boolean;
  projectArchived: boolean;
  blockedByConversationState?: boolean;
  currentConversationId: string;
  setCurrentConversationId: Dispatch<SetStateAction<string>>;
  sending: boolean;
  setSending: Dispatch<SetStateAction<boolean>>;
  resumable: boolean;
  archivedConversations: Conversation[];
  selectionTouched: MutableRefObject<boolean>;
  askSequence: MutableRefObject<number>;
  resetCitation: () => void;
  setLive: Dispatch<SetStateAction<LiveTurn | null>>;
  setTurns: Dispatch<SetStateAction<Turn[]>>;
  setError: Dispatch<SetStateAction<string>>;
  setExpiredPlans: Dispatch<SetStateAction<string[]>>;
  refreshConversations: () => Promise<void>;
  openConversation: (id: string) => Promise<void>;
  loadCompletedConversation: (id: string, sequence: number) => Promise<void>;
  selectedSkill?: AvailableSkill | null;
  clearSelectedSkill?: () => void;
  agentSupportsSkills?: boolean;
  onConversationCreated?: (id: string) => void;
}) {
  const [question, setQuestion] = useState("");
  const [conceptQuestion, setConceptQuestion] =
    useState<ConceptQuestionDraft | null>(null);
  const [localClarificationAnswers, setLocalClarificationAnswers] = useState<
    ReadonlyMap<number, ClarificationAnswers>
  >(() => new Map());
  useEffect(
    () => setLocalClarificationAnswers(new Map()),
    [currentConversationId],
  );

  const conceptSelection =
    conceptQuestion?.project === projectId ? conceptQuestion : null;
  useEffect(() => {
    setConceptQuestion((draft) =>
      draft?.project === projectId ? draft : null,
    );
  }, [projectId]);
  const [attachments, setAttachments] = useState<PendingAttachment[]>([]);
  const [attachmentError, setAttachmentError] = useState("");
  const askAbort = useRef<AbortController | null>(null);
  const attachmentsRef = useRef<PendingAttachment[]>([]);
  attachmentsRef.current = attachments;
  const livePreviewUrls = useRef<string[]>([]);

  const revokeLivePreviewUrls = useCallback(
    (keep: string[] = [], includePendingAttachments = false) => {
      const pendingUrls = includePendingAttachments
        ? []
        : attachmentsRef.current
            .map((item) => item.previewUrl)
            .filter((url): url is string => Boolean(url));
      if (typeof URL.revokeObjectURL === "function") {
        for (const url of livePreviewUrls.current) {
          if (!keep.includes(url) && !pendingUrls.includes(url)) {
            URL.revokeObjectURL(url);
          }
        }
      }
      livePreviewUrls.current = livePreviewUrls.current.filter((url) =>
        keep.includes(url),
      );
    },
    [],
  );

  const abortAsk = useCallback(() => {
    askSequence.current += 1;
    askAbort.current?.abort();
    askAbort.current = null;
    revokeLivePreviewUrls();
    setSending(false);
  }, [askSequence, revokeLivePreviewUrls, setSending]);

  useEffect(
    () => () => {
      askAbort.current?.abort();
      revokeLivePreviewUrls([], true);
    },
    [revokeLivePreviewUrls],
  );

  function addAttachments(files: File[]) {
    setAttachmentError("");
    const result = validateAttachments(files, attachments, t, visionEnabled);
    if (result.error) {
      setAttachmentError(result.error);
      return;
    }
    setAttachments((current) => [...current, ...result.items]);
  }

  function removeAttachment(id: string) {
    setAttachments((current) => {
      const removed = current.find((item) => item.id === id);
      if (removed) {
        if (removed.previewUrl) {
          livePreviewUrls.current = livePreviewUrls.current.filter(
            (url) => url !== removed.previewUrl,
          );
        }
        releaseAttachment(removed);
      }
      return current.filter((item) => item.id !== id);
    });
  }

  function clearAttachments() {
    setAttachments((current) => {
      for (const item of current) {
        if (item.previewUrl) {
          livePreviewUrls.current = livePreviewUrls.current.filter(
            (url) => url !== item.previewUrl,
          );
        }
        releaseAttachment(item);
      }
      return [];
    });
    setAttachmentError("");
  }

  const [execution, setExecution] = useState<{
    turnId: number;
    sequence: number;
  }>();
  const executingTurnId =
    execution?.sequence === askSequence.current ? execution?.turnId : undefined;

  async function executePlan(turn: Turn, plan: QueryPlan) {
    if (sending || !currentConversationId) return;
    askAbort.current?.abort();
    const controller = new AbortController();
    askAbort.current = controller;
    const sequence = ++askSequence.current;
    setExecution({ turnId: turn.id, sequence });
    const conversationUrl = `/api/v1/conversations/${encodeURIComponent(currentConversationId)}`;
    let refreshPlan = Boolean(plan.execution_status);
    let confirmationAccepted = false;
    setSending(true);
    setError("");
    setTurns((current) =>
      current.map((item) =>
        item.id === turn.id ? { ...item, error: null } : item,
      ),
    );
    try {
      const response = await fetch(
        `${conversationUrl}/turns/${turn.id}/queries/${encodeURIComponent(plan.id)}/execute`,
        {
          method: "POST",
          headers: { Authorization: `Bearer ${token}` },
          signal: controller.signal,
        },
      );
      if (sequence !== askSequence.current) return;
      if (!response.ok) {
        const body = (await response.json().catch(() => null)) as {
          detail?: string;
        } | null;
        if (sequence !== askSequence.current) return;
        if (response.status === 410) {
          refreshPlan = false;
          setExpiredPlans((current) =>
            current.includes(plan.id) ? current : [...current, plan.id],
          );
        }
        throw new Error(body?.detail || t.askError);
      }
      confirmationAccepted = true;
      setTurns((current) =>
        current.map((item) =>
          item.id === turn.id ? { ...item, status: "running" } : item,
        ),
      );
      await readSse(response, (name, data) => {
        if (sequence !== askSequence.current) return;
        if (name === "query_result") {
          setTurns((current) =>
            current.map((item) => {
              if (item.id !== turn.id) return item;
              const events = (item.events ?? []).map((event) =>
                event.type === "query_plan" &&
                event.data.id === data.id &&
                event.data.execution_status !== undefined
                  ? {
                      ...event,
                      data: { ...event.data, execution_status: "succeeded" },
                    }
                  : event,
              );
              return {
                ...item,
                status: "running",
                events: [
                  ...events,
                  {
                    seq:
                      typeof data.seq === "number"
                        ? data.seq
                        : (events.at(-1)?.seq ?? -1) + 1,
                    type: name,
                    data,
                  },
                ],
              };
            }),
          );
        } else if (name === "done") {
          setTurns((current) =>
            current.map((item) =>
              item.id === turn.id
                ? {
                    ...item,
                    status: "completed",
                    answer:
                      typeof data.text === "string" ? data.text : item.answer,
                  }
                : item,
            ),
          );
        } else if (name === "error") {
          const message = String(data.message ?? t.answerFailed);
          setError(message);
          setTurns((current) =>
            current.map((item) =>
              item.id === turn.id ? { ...item, error: message } : item,
            ),
          );
        }
      });
      if (sequence !== askSequence.current) return;
      await openConversation(currentConversationId);
    } catch (caught) {
      if (sequence !== askSequence.current || controller.signal.aborted) return;
      if (confirmationAccepted) {
        await loadCompletedConversation(currentConversationId, sequence);
        return;
      }
      const message = caught instanceof Error ? caught.message : t.askError;
      setError(message);
      setTurns((current) =>
        current.map((item) =>
          item.id === turn.id ? { ...item, error: message } : item,
        ),
      );
      if (refreshPlan) {
        try {
          const response = await fetch(conversationUrl, {
            headers: { Authorization: `Bearer ${token}` },
            signal: AbortSignal.any([
              controller.signal,
              AbortSignal.timeout(30_000),
            ]),
          });
          if (response.ok) {
            const detail = (await response.json()) as ConversationDetail;
            const updatedTurn = detail.turns.find(
              (item) => item.id === turn.id,
            );
            if (updatedTurn && sequence === askSequence.current) {
              setTurns((current) =>
                current.map((item) =>
                  item.id === turn.id
                    ? { ...updatedTurn, error: message }
                    : item,
                ),
              );
            }
          }
        } catch {
          // Keep the existing plan state if the detail is unavailable.
        }
      }
    } finally {
      setExecution((current) =>
        current?.sequence === sequence ? undefined : current,
      );
      if (askAbort.current === controller) {
        askAbort.current = null;
      }
      if (sequence === askSequence.current) {
        setSending(false);
      }
    }
  }

  function updateLive(change: (current: LiveTurn) => LiveTurn) {
    setLive((current) => (current ? change(current) : current));
  }

  const skillBlocked = Boolean(
    selectedSkill && (!selectedSkill.ready || !agentSupportsSkills),
  );

  async function submitPrompt(
    prompt: string,
    files: PendingAttachment[] = [],
    clarification?: { turnId: number; choices: ClarificationChoice[] },
    concept?: ConceptQuestionDraft,
  ): Promise<boolean> {
    const trimmed = prompt.trim();
    if (
      !trimmed ||
      !providerId ||
      !model ||
      sending ||
      !resumable ||
      projectArchived ||
      blockedByConversationState ||
      skillBlocked ||
      archivedConversations.some((row) => row.id === currentConversationId)
    )
      return false;
    const submittedSkillName = selectedSkill?.name ?? null;
    selectionTouched.current = true;
    askAbort.current?.abort();
    const controller = new AbortController();
    askAbort.current = controller;
    const sequence = ++askSequence.current;
    let conversationId = currentConversationId;
    let requestAccepted = false;
    let turnIdentified = false;
    let clarificationSaved = false;
    let optimisticAnswers: ClarificationAnswers | undefined;
    resetCitation();
    setSending(true);
    setError("");
    const nextPreviewUrls = files
      .map((item) => item.previewUrl)
      .filter((url): url is string => Boolean(url));
    revokeLivePreviewUrls(nextPreviewUrls);
    livePreviewUrls.current = nextPreviewUrls;
    const liveAttachments: LiveAttachment[] = files.map((item) => ({
      name: item.file.name,
      size: item.file.size,
      mime_type: item.file.type || "application/octet-stream",
      is_image: item.isImage,
      ...(item.previewUrl ? { previewUrl: item.previewUrl } : {}),
    }));
    setLive({
      question: trimmed,
      attachments: liveAttachments,
      text: "",
      tools: [],
      sql: [],
      citations: [],
      clarificationEvents: [],
      status: "running",
    });
    try {
      if (clarification && conversationId) {
        const { turnId } = clarification;
        const choices = clarification.choices.flatMap(({ question, option }) =>
          question.id && option.id
            ? [{ question_id: question.id, option_id: option.id }]
            : [],
        );
        if (choices.length > 0) {
          const nextAnswers = new Map(localClarificationAnswers.get(turnId));
          for (const { question_id, option_id } of choices) {
            nextAnswers.set(question_id, option_id);
          }
          optimisticAnswers = nextAnswers;
          setLocalClarificationAnswers((current) =>
            new Map(current).set(turnId, nextAnswers),
          );
          try {
            const response = await fetch(
              `/api/v1/conversations/${encodeURIComponent(conversationId)}/turns/${turnId}/clarifications/answer`,
              {
                method: "POST",
                headers: {
                  Authorization: `Bearer ${token}`,
                  "Content-Type": "application/json",
                },
                body: JSON.stringify({ choices }),
                signal: AbortSignal.any([
                  controller.signal,
                  AbortSignal.timeout(5000),
                ]),
              },
            );
            clarificationSaved = response.ok;
            if (!response.ok) console.warn("澄清应答保存失败", response.status);
          } catch (error) {
            if (!controller.signal.aborted)
              console.warn("澄清应答保存失败", error);
          }
          if (sequence !== askSequence.current || controller.signal.aborted)
            return false;
        }
      }
      const conceptSelection = concept && {
        ...concept.option,
        question: concept.question,
      };
      const fields: Record<string, string> = {
        question: prompt,
        agent: agentId,
        ...(agentProfileId ? { agent_profile_id: agentProfileId } : {}),
        provider_id: providerId,
        model,
        ...(projectId ? { project: projectId } : {}),
        ...(effort ? { effort } : {}),
        ...(currentConversationId
          ? { conversation_id: currentConversationId }
          : {}),
        ...(submittedSkillName ? { skill_name: submittedSkillName } : {}),
      };
      let response: Response;
      if (files.length > 0) {
        const form = new FormData();
        for (const [key, value] of Object.entries(fields)) {
          form.append(key, value);
        }
        if (conceptSelection)
          form.append("concept_selection", JSON.stringify(conceptSelection));
        for (const attachment of files) {
          form.append("attachments", attachment.file, attachment.file.name);
        }
        response = await fetch("/api/v1/conversations/ask-with-attachments", {
          method: "POST",
          headers: { Authorization: `Bearer ${token}` },
          body: form,
          signal: controller.signal,
        });
      } else {
        response = await fetch("/api/v1/conversations/ask", {
          method: "POST",
          headers: {
            Authorization: `Bearer ${token}`,
            "Content-Type": "application/json",
          },
          body: JSON.stringify({
            ...fields,
            concept_selection: conceptSelection,
          }),
          signal: controller.signal,
        });
      }
      if (sequence !== askSequence.current) return requestAccepted;
      if (!response.ok) {
        const body = (await response.json().catch(() => null)) as {
          detail?: string;
        } | null;
        throw new Error(body?.detail || t.askError);
      }
      requestAccepted = true;
      if (files.length > 0) {
        setAttachments([]);
      }
      if (submittedSkillName) {
        clearSelectedSkill?.();
      }
      await readSse(response, (name, data) => {
        if (sequence !== askSequence.current) return;
        if (name === "conversation") {
          if (typeof data.conversation_id === "string") {
            const nextConversationId = data.conversation_id;
            const isNewConversation =
              Boolean(nextConversationId) &&
              nextConversationId !== conversationId;
            conversationId = nextConversationId;
            setCurrentConversationId(nextConversationId);
            if (isNewConversation) {
              onConversationCreated?.(nextConversationId);
            }
          }
          if (typeof data.turn_id === "number") {
            const turnId = data.turn_id;
            turnIdentified = true;
            updateLive((current) => ({ ...current, turnId }));
          }
          if (Array.isArray(data.attachments)) {
            const serverAttachments = data.attachments;
            updateLive((current) => ({
              ...current,
              attachments: mergeLiveAttachments(
                current.attachments,
                serverAttachments,
              ),
            }));
          }
        } else if (name === "text_delta" && typeof data.text === "string") {
          updateLive((current) => ({
            ...current,
            text: current.text + String(data.text),
          }));
        } else if (name === "tool_start") {
          updateLive((current) => ({
            ...current,
            tools: applyToolStart(current.tools, data),
          }));
        } else if (name === "tool_end") {
          updateLive((current) => {
            return { ...current, tools: applyToolEnd(current.tools, data) };
          });
        } else if (
          name === "clarification" ||
          name === "clarification_answered"
        ) {
          updateLive((current) => ({
            ...current,
            clarificationEvents: [
              ...current.clarificationEvents,
              { seq: current.clarificationEvents.length, type: name, data },
            ],
          }));
        } else if (name === "done") {
          updateLive((current) => ({
            ...current,
            text: typeof data.text === "string" ? data.text : current.text,
            sql: sqlBlocks(data.sql as unknown[] | undefined),
            citations: citationsOf(data.citations as unknown[] | undefined),
            status: "completed",
          }));
        } else if (name === "cancelled") {
          updateLive((current) => ({ ...current, status: "cancelled" }));
        } else if (name === "error") {
          updateLive((current) => ({
            ...current,
            status: "failed",
            error: String(data.message ?? t.answerFailed),
          }));
        }
      });
      if (sequence !== askSequence.current) return requestAccepted;
      await refreshConversations();
      if (sequence !== askSequence.current) return requestAccepted;
      if (conversationId) {
        await loadCompletedConversation(conversationId, sequence);
      }
      return true;
    } catch (caught) {
      if (sequence !== askSequence.current || controller.signal.aborted) {
        return requestAccepted;
      }
      if (requestAccepted && conversationId) {
        await loadCompletedConversation(conversationId, sequence);
        if (turnIdentified || conversationId === currentConversationId)
          return true;
      }
      const message = caught instanceof Error ? caught.message : t.askError;
      setError(message);
      updateLive((current) => ({
        ...current,
        status: "failed",
        error: message,
      }));
      return requestAccepted;
    } finally {
      if (
        clarification &&
        optimisticAnswers &&
        !clarificationSaved &&
        !requestAccepted
      ) {
        const { turnId } = clarification;
        setLocalClarificationAnswers((current) => {
          if (current.get(turnId) !== optimisticAnswers) return current;
          const next = new Map(current);
          const previous = localClarificationAnswers.get(turnId);
          if (previous) next.set(turnId, previous);
          else next.delete(turnId);
          return next;
        });
      }
      if (askAbort.current === controller) {
        askAbort.current = null;
      }
      if (sequence === askSequence.current) {
        setSending(false);
      }
    }
  }

  function ask(event: FormEvent) {
    event.preventDefault();
    const rawQuestion = question;
    const trimmedQuestion = question.trim();
    if (!trimmedQuestion) return;
    const choice = conceptSelection;
    const prompt = choice
      ? clarificationPrompt([
          { question: { question: trimmedQuestion }, option: choice.option },
        ])
      : trimmedQuestion;
    const files = attachments;
    setQuestion("");
    setAttachmentError("");
    void submitPrompt(
      prompt,
      files,
      undefined,
      choice ? { ...choice, question: trimmedQuestion } : undefined,
    ).then((accepted) => {
      if (accepted && choice) {
        setConceptQuestion((current) => (current === choice ? null : current));
      }
      if (!accepted) {
        setQuestion((current) => (current ? current : rawQuestion));
      }
    });
  }

  function chooseClarification(
    turnId: number | undefined,
    choices: ClarificationChoice[],
  ) {
    const prompt = clarificationPrompt(choices);
    if (!prompt) return;
    void submitPrompt(
      prompt,
      [],
      turnId === undefined ? undefined : { turnId, choices },
    );
  }

  const canAsk = Boolean(
    question.trim() &&
    providerId &&
    model &&
    !sending &&
    resumable &&
    !blockedByConversationState &&
    !skillBlocked &&
    !(attachments.some((item) => item.isImage) && !visionEnabled) &&
    !projectArchived &&
    !archivedConversations.some((row) => row.id === currentConversationId),
  );

  return {
    question,
    setQuestion,
    submitPrompt,
    ask,
    chooseClarification,
    localClarificationAnswers,
    conceptSelection,
    setConceptQuestion,
    canAsk,
    executePlan,
    executingTurnId,
    abortAsk,
    attachments,
    attachmentError,
    addAttachments,
    removeAttachment,
    clearAttachments,
  };
}
