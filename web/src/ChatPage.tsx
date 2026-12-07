import { createPortal } from "react-dom";
import { useCallback, useEffect, useRef, useState } from "react";
import { Alert, Button } from "antd";
import type { Language, Messages } from "./i18n";
import {
  CopyOutlined,
  PlusOutlined,
  ShareAltOutlined,
} from "@ant-design/icons";
import { Markdown } from "./Markdown";
import {
  citationLabel,
  citationsFromRefs,
  stripCitationRefs,
} from "./chat/citations";
import type {
  AvailableSkill,
  ConceptQuestionDraft,
  ConversationDetail,
  LiveTurn,
  Project,
  PublishedAgentView,
  Turn,
} from "./chat/types";
import { copyText, readSse } from "./chat/sse";
import { ResultTable } from "./chat/ResultTable";
import { ToolList } from "./chat/ToolList";
import { SqlList } from "./chat/SqlList";
import { CitationList } from "./chat/CitationList";
import { ClarificationList } from "./chat/ClarificationList";
import { QuestionText } from "./chat/QuestionText";
import { ShareModal } from "./chat/ShareModal";
import { TurnAttachments } from "./chat/TurnAttachments";
import {
  clarificationAnswersOf,
  clarificationsOfTurn,
} from "./chat/turnEvents";
import { TurnBlock } from "./chat/TurnBlock";
import { ConversationSidebar } from "./chat/ConversationSidebar";
import { Composer } from "./chat/Composer";
import { ContextDrawer } from "./chat/ContextDrawer";
import { CorrectionDraftDrawer } from "./chat/CorrectionDraftDrawer";
import { ProviderSettingsPage } from "./chat/ProviderSettings";
import { isPublishedPair, useProviders } from "./chat/useProviders";
import { useConversations } from "./chat/useConversations";
import {
  PROJECT_CHANGE_EVENT,
  rememberProject,
  storedProject,
} from "./ProjectSelector";
import { useCitations } from "./chat/useCitations";
import { useAsk } from "./chat/useAsk";
import { turnFailed } from "./chat/turnEvents";
import { readErrorDetail } from "./httpErrors";
import { isKnowledgeDetailRef } from "./paths";
import { tablePartsFromRef } from "./tableDetail";

const CONVERSATION_LOAD_TIMEOUT_MS = 30_000;

function shortConversationId(id: string) {
  return id.length > 12 ? `${id.slice(0, 8)}…` : id;
}

export {
  citationKey,
  citationDisplayName,
  citationLabel,
  mergeCitations,
  stripCitationRefs,
} from "./chat/citations";
export type { CitationGroup, CitationLabel } from "./chat/types";

export function ChatPage({
  token,
  role,
  messages: t,
  settingsOnly = false,
  sessionTarget,
  newTarget,
  initialConversationId = "",
  initialTurnAnchor = "",
  pendingConceptQuestion,
  onConsumeConceptQuestion,
  onNavigateChat,
  onNavigateKnowledge,
  onNavigatePersonalSettings,
  refreshKey = 0,
  active = true,
}: {
  token: string;
  role: string;
  messages: Messages;
  settingsOnly?: boolean;
  sessionTarget?: HTMLElement | null;
  newTarget?: HTMLElement | null;
  initialConversationId?: string;
  initialTurnAnchor?: string;
  pendingConceptQuestion?: ConceptQuestionDraft | null;
  onConsumeConceptQuestion?: () => void;
  onNavigateChat?: (conversationId?: string, replace?: boolean) => void;
  onNavigateKnowledge?: (
    ref?: string,
    project?: string,
    origin?: { conversationId: string; turnId: number },
  ) => void;
  onNavigatePersonalSettings?: () => void;
  language?: Language;
  onChangeLanguage?: () => void;
  refreshKey?: number;
  active?: boolean;
}) {
  const askSequence = useRef(0);
  const deepLinkLoaded = useRef("");
  const deepLinkTarget = useRef(initialConversationId);
  const conversationLoad = useRef({ sequence: 0, id: "" });
  const conversationAbort = useRef<AbortController | null>(null);
  useEffect(
    () => () => {
      conversationAbort.current?.abort();
    },
    [],
  );
  const [boundConversation, setBoundConversation] =
    useState<ConversationDetail | null>(null);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [live, setLive] = useState<LiveTurn | null>(null);
  const [expiredPlans, setExpiredPlans] = useState<string[]>([]);
  const [currentConversationId, setCurrentConversationId] = useState("");
  const [projects, setProjects] = useState<Project[]>([]);
  const [projectId, setProjectId] = useState(storedProject);
  const [projectFilter, setProjectFilter] = useState("");
  const [resumable, setResumable] = useState(true);
  const [sending, setSending] = useState(false);
  const [loadingConversation, setLoadingConversation] = useState(false);
  const [error, setError] = useState("");
  const [feedbackNotice, setFeedbackNotice] = useState("");
  const [markingTurnId, setMarkingTurnId] = useState<number | null>(null);
  const [correctionTurn, setCorrectionTurn] = useState<Turn | null>(null);
  const [shareConversationId, setShareConversationId] = useState("");
  const [availableSkills, setAvailableSkills] = useState<AvailableSkill[]>([]);
  const [selectedSkill, setSelectedSkill] = useState<AvailableSkill | null>(
    null,
  );

  useEffect(() => {
    let active = true;
    void fetch("/api/v1/projects", {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then((response) => (response.ok ? response.json() : []))
      .then((rows: Project[]) => {
        if (active && Array.isArray(rows)) setProjects(rows);
      })
      .catch(() => undefined);
    return () => {
      active = false;
    };
  }, [token]);

  useEffect(() => {
    if (!projects.length) return;
    const current = projects.find((project) => project.id === projectId);
    if (current?.status === "active") return;
    if (currentConversationId && current?.status === "archived") return;
    const fallback =
      projects.find(
        (project) => project.id === "default" && project.status === "active",
      ) ?? projects.find((project) => project.status === "active");
    if (!fallback) return;
    setProjectId(fallback.id);
    rememberProject(fallback.id);
  }, [projects, projectId, currentConversationId]);

  function selectProject(value: string) {
    setProjectId(value);
    rememberProject(value);
  }

  useEffect(() => {
    const onProjectChange = (event: Event) => {
      if (currentConversationId || live) return;
      const next = (event as CustomEvent<string>).detail;
      if (!next || next === projectId) return;
      if (
        projects.length > 0 &&
        !projects.some((p) => p.id === next && p.status === "active")
      ) {
        return;
      }
      setProjectId(next);
    };
    window.addEventListener(PROJECT_CHANGE_EVENT, onProjectChange);
    return () => {
      window.removeEventListener(PROJECT_CHANGE_EVENT, onProjectChange);
    };
  }, [currentConversationId, live, projectId, projects]);

  const {
    conversations,
    archivedConversations,
    showArchived,
    menuId,
    editingId,
    draftTitle,
    hoveredConversationId,
    focusedConversationId,
    confirmingDeleteId,
    deletingConversationId,
    sessionError,
    setShowArchived,
    setMenuId,
    setEditingId,
    setDraftTitle,
    setHoveredConversationId,
    setFocusedConversationId,
    setConfirmingDeleteId,
    refreshConversations,
    deleteConversation,
    patchConversation,
    saveTitle,
  } = useConversations({
    token,
    messages: t,
    settingsOnly,
    refreshKey,
    currentConversationId,
    onNewConversation: () => {
      newConversation();
      onNavigateChat?.();
    },
    onError: setError,
  });

  const currentConversation = [...conversations, ...archivedConversations].find(
    (conversation) => conversation.id === currentConversationId,
  );
  const citationProject = currentConversation?.project_id || projectId;

  const {
    catalogMode,
    catalogLoaded,
    catalogAgents,
    personalDefaults,
    activeCatalogAgent,
    noPublishedAgents,
    missingDefaultPrompt,
    personalDefaultNotice,
    personalDefaultError,
    savingPersonalDefault,
    agents,
    profiles,
    providers,
    agentId,
    providerId,
    model,
    effort,
    effortLevels,
    allowedEfforts,
    selectionTouched,
    activeProvider,
    setAgentId,
    setProviderId,
    setModel,
    selectAgent,
    selectProvider,
    selectModel,
    selectEffort,
    resetToNewConversationDefaults,
    savePersonalDefault,
    resetPersonalDefault,
  } = useProviders({
    token,
    messages: t,
    onError: setError,
    refreshKey,
    active,
    hasBoundConversation: Boolean(currentConversationId),
  });

  const visionEnabled =
    activeProvider?.model_capabilities?.[model]?.vision ?? false;

  const {
    copied,
    citationRef,
    citationDetail,
    citationError,
    citationCandidates,
    citationLoading,
    resetCitation,
    openCitation,
    copySql,
    closeCitation,
  } = useCitations({
    token,
    project: citationProject === "default" ? undefined : citationProject,
    messages: t,
    setError,
  });

  const [citationOrigin, setCitationOrigin] = useState<{
    conversationId: string;
    turnId: number;
  }>();

  function openTurnCitation(ref: string, turnId?: number) {
    setCitationOrigin(
      currentConversationId && turnId !== undefined
        ? { conversationId: currentConversationId, turnId }
        : undefined,
    );
    void openCitation(ref);
  }

  const targetTurn = turns.find(
    (turn) => `turn-${turn.id}` === initialTurnAnchor,
  );
  useEffect(() => {
    if (
      !active ||
      initialConversationId !== currentConversationId ||
      !targetTurn
    )
      return;
    const element = document.getElementById(initialTurnAnchor);
    element?.scrollIntoView?.({ block: "start" });
    element?.focus({ preventScroll: true });
  }, [
    active,
    currentConversationId,
    initialConversationId,
    initialTurnAnchor,
    targetTurn,
  ]);

  const selectedProject = projects.find((project) => project.id === projectId);
  const projectArchived = selectedProject?.status === "archived";

  useEffect(() => {
    if (settingsOnly || !token || projectArchived) {
      setAvailableSkills([]);
      setSelectedSkill(null);
      return;
    }
    let active = true;
    const query = projectId ? `?project=${encodeURIComponent(projectId)}` : "";
    void fetch(`/api/v1/skills/available${query}`, {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then((response) => (response.ok ? response.json() : []))
      .then((rows: AvailableSkill[]) => {
        if (!active) return;
        const list = Array.isArray(rows) ? rows : [];
        setAvailableSkills(list);
        setSelectedSkill((current) => {
          if (!current) return null;
          return list.find((item) => item.name === current.name) ?? null;
        });
      })
      .catch(() => {
        if (active) setAvailableSkills([]);
      });
    return () => {
      active = false;
    };
  }, [token, projectId, refreshKey, settingsOnly, projectArchived]);

  const currentAgent = agents.find((item) => item.id === agentId);
  const agentSupportsSkills = currentAgent?.supports_skills ?? true;

  async function markTurnAccurate(turn: Turn) {
    if (!currentConversationId || projectArchived) return;
    setMarkingTurnId(turn.id);
    setError("");
    setFeedbackNotice("");
    const url = `/api/v1/conversations/${encodeURIComponent(currentConversationId)}/turns/${turn.id}/feedback`;
    try {
      if (turn.feedback_accurate) {
        const response = await fetch(url, {
          method: "DELETE",
          headers: { Authorization: `Bearer ${token}` },
        });
        if (!response.ok) {
          throw new Error(await readErrorDetail(response, t.operationFailed));
        }
        setTurns((prev) =>
          prev.map((row) =>
            row.id === turn.id
              ? {
                  ...row,
                  feedback_accurate: false,
                  ticket_proposal_id: null,
                  ticket_proposal_status: null,
                  eval_question_id: null,
                  eval_answer_confirmed: null,
                }
              : row,
          ),
        );
        setFeedbackNotice(t.turnAccurateCancelled);
        return;
      }
      const response = await fetch(url, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ rating: "accurate" }),
      });
      if (!response.ok) {
        throw new Error(await readErrorDetail(response, t.operationFailed));
      }
      const saved = (await response.json()) as {
        proposal_id: string;
        proposal_status: string;
        target: string;
      };
      setTurns((prev) =>
        prev.map((row) =>
          row.id === turn.id
            ? {
                ...row,
                feedback_accurate: true,
                ticket_proposal_id: saved.proposal_id,
                ticket_proposal_status: saved.proposal_status,
                eval_question_id: null,
                eval_answer_confirmed: null,
              }
            : row,
        ),
      );
      setFeedbackNotice(t.turnAccurateSavedDraft);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : t.operationFailed);
    } finally {
      setMarkingTurnId(null);
    }
  }

  const boundProfile =
    catalogMode && currentConversationId && boundConversation
      ? boundConversation.agent_profile_id
        ? catalogAgents.find((a) => a.id === boundConversation.agent_profile_id)
        : (catalogAgents.find((a) => a.id === boundConversation.agent) ??
          catalogAgents.find((a) => a.runner_id === boundConversation.agent))
      : undefined;
  const conversationAgentDisabled = Boolean(
    catalogMode &&
    catalogLoaded &&
    currentConversationId &&
    boundConversation &&
    !boundProfile,
  );
  const conversationModelInvalid = Boolean(
    catalogMode &&
    catalogLoaded &&
    currentConversationId &&
    boundConversation &&
    boundProfile &&
    !isPublishedPair(boundProfile, providerId, model),
  );

  const {
    question,
    setQuestion,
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
  } = useAsk({
    token,
    messages: t,
    agentId: catalogMode
      ? (activeCatalogAgent?.runner_id ?? boundConversation?.agent ?? agentId)
      : agentId,
    agentProfileId: catalogMode ? activeCatalogAgent?.id : undefined,
    providerId,
    model,
    effort,
    projectId,
    visionEnabled,
    projectArchived,
    blockedByConversationState:
      noPublishedAgents ||
      conversationAgentDisabled ||
      conversationModelInvalid ||
      loadingConversation ||
      live?.status === "running" ||
      turns.some((turn) => turn.status === "running"),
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
    selectedSkill,
    clearSelectedSkill: () => setSelectedSkill(null),
    agentSupportsSkills,
    onConversationCreated: (id) => {
      deepLinkLoaded.current = id;
      onNavigateChat?.(id, true);
      void refreshConversations();
    },
  });

  async function downloadLinks(id: string): Promise<Record<string, string>> {
    const response = await fetch(
      `/api/v1/queries/${encodeURIComponent(id)}/download-links`,
      { method: "POST", headers: { Authorization: `Bearer ${token}` } },
    );
    if (!response.ok) throw new Error(t.askError);
    const paths = (await response.json()) as Record<string, string>;
    return Object.fromEntries(
      Object.entries(paths).map(([format, path]) => [
        format,
        new URL(path, window.location.origin).href,
      ]),
    );
  }
  async function downloadQuery(id: string, format: string) {
    try {
      const links = await downloadLinks(id);
      const anchor = document.createElement("a");
      anchor.href = links[format];
      anchor.rel = "noreferrer";
      anchor.click();
    } catch {
      setError(t.askError);
    }
  }
  async function copyDownloadLink(id: string) {
    setError("");
    try {
      const links = await downloadLinks(id);
      const { verified } = await copyText(links.csv);
      if (!verified) setError(t.copyUnverified);
    } catch {
      setError(t.copyError);
    }
  }

  async function openConversation(id: string, fromDeepLink = false) {
    setConceptQuestion(null);
    if (!fromDeepLink) {
      deepLinkTarget.current = id;
      deepLinkLoaded.current = id;
    }
    abortAsk();
    conversationAbort.current?.abort();
    const controller = new AbortController();
    conversationAbort.current = controller;
    let timedOut = false;
    const timeoutId = window.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, CONVERSATION_LOAD_TIMEOUT_MS);
    const sequence = conversationLoad.current.sequence + 1;
    conversationLoad.current = { sequence, id };
    setLoadingConversation(true);
    setError("");
    try {
      const response = await fetch(
        `/api/v1/conversations/${encodeURIComponent(id)}`,
        {
          headers: { Authorization: `Bearer ${token}` },
          signal: controller.signal,
        },
      );
      if (!response.ok) throw new Error();
      const detail = (await response.json()) as ConversationDetail;
      if (conversationLoad.current.sequence !== sequence) return;
      if (fromDeepLink && deepLinkTarget.current !== id) return;
      applyConversation(detail);
    } catch {
      if (conversationLoad.current.sequence !== sequence) return;
      if (timedOut) {
        setError(t.conversationLoadTimeout);
      } else if (!controller.signal.aborted) {
        setError(t.askError);
      }
    } finally {
      window.clearTimeout(timeoutId);
      if (conversationAbort.current === controller) {
        conversationAbort.current = null;
      }
      if (conversationLoad.current.sequence === sequence) {
        setLoadingConversation(false);
      }
    }
  }

  const reconciledConversationRef = useRef("");

  const reconcileBoundConversation = useCallback(
    (detail: ConversationDetail, agentsList: PublishedAgentView[]) => {
      const matched = detail.agent_profile_id
        ? agentsList.find((a) => a.id === detail.agent_profile_id)
        : (agentsList.find((a) => a.id === detail.agent) ??
          agentsList.find((a) => a.runner_id === detail.agent));
      if (!matched) {
        setAgentId(detail.agent_profile_id || detail.agent);
        setProviderId(detail.provider_id);
        setModel(detail.model);
        return;
      }
      setAgentId(matched.id);
      if (isPublishedPair(matched, detail.provider_id, detail.model)) {
        setProviderId(detail.provider_id);
        setModel(detail.model);
      } else {
        setProviderId(matched.providers[0]?.id ?? "");
        setModel("");
      }
    },
    [setAgentId, setProviderId, setModel],
  );

  useEffect(() => {
    if (!catalogMode || !catalogLoaded || !boundConversation) return;
    if (reconciledConversationRef.current === boundConversation.id) return;
    reconciledConversationRef.current = boundConversation.id;
    reconcileBoundConversation(boundConversation, catalogAgents);
  }, [
    catalogMode,
    catalogLoaded,
    catalogAgents,
    boundConversation,
    reconcileBoundConversation,
  ]);

  function applyConversation(detail: ConversationDetail) {
    selectionTouched.current = true;
    if (detail.project_id) {
      setProjectId(detail.project_id);
      rememberProject(detail.project_id);
    }
    setBoundConversation(detail);
    setCurrentConversationId(detail.id);
    setResumable(detail.resumable !== false);
    setTurns(detail.turns);
    resetCitation();
    setLive(null);

    if (catalogMode && catalogLoaded) {
      reconciledConversationRef.current = detail.id;
      reconcileBoundConversation(detail, catalogAgents);
      return;
    }

    reconciledConversationRef.current = "";
    setAgentId(detail.agent);
    setProviderId(detail.provider_id);
    setModel(detail.model);
  }

  async function loadCompletedConversation(id: string, sequence: number) {
    try {
      const response = await fetch(
        `/api/v1/conversations/${encodeURIComponent(id)}`,
        {
          headers: { Authorization: `Bearer ${token}` },
          signal: AbortSignal.timeout(CONVERSATION_LOAD_TIMEOUT_MS),
        },
      );
      if (!response.ok) return;
      const detail = (await response.json()) as ConversationDetail;
      if (sequence !== askSequence.current) return;
      if (deepLinkTarget.current && deepLinkTarget.current !== id) return;
      if (conversationLoad.current.id && conversationLoad.current.id !== id)
        return;
      applyConversation(detail);
    } catch {
      // The live reader can retry using the known turn id.
    }
  }

  const activeTurn = turns.find((turn) => turn.status === "running");
  const activeTurnId = activeTurn?.id;
  const liveTurnId = live?.status === "running" ? live.turnId : undefined;
  const watchingTurnId = executingTurnId ?? activeTurnId ?? liveTurnId;
  const lastTurnSeq = useRef(-1);
  lastTurnSeq.current = activeTurn?.events?.at(-1)?.seq ?? -1;

  useEffect(() => {
    if (
      loadingConversation ||
      sending ||
      !currentConversationId ||
      watchingTurnId === undefined
    )
      return;
    const controller = new AbortController();
    const { signal } = controller;
    const detailUrl = `/api/v1/conversations/${encodeURIComponent(currentConversationId)}`;
    const headers = { Authorization: `Bearer ${token}` };
    let afterSeq = lastTurnSeq.current;
    let retry: number | undefined;

    async function watch() {
      try {
        const response = await fetch(
          `${detailUrl}/turns/${watchingTurnId}/events?after_seq=${afterSeq}`,
          { headers, signal },
        );
        if (!response.ok) throw new Error();
        await readSse(response, (type, data) => {
          const seq = data.seq;
          if (signal.aborted || typeof seq !== "number" || seq <= afterSeq)
            return;
          afterSeq = seq;
          setTurns((current) =>
            current.map((turn) =>
              turn.id === watchingTurnId &&
              (turn.events?.at(-1)?.seq ?? -1) < seq
                ? {
                    ...turn,
                    events: [...(turn.events ?? []), { seq, type, data }],
                  }
                : turn,
            ),
          );
        });
        if (signal.aborted) return;
        const snapshot = await fetch(detailUrl, { headers, signal });
        if (!snapshot.ok) throw new Error();
        const detail = (await snapshot.json()) as ConversationDetail;
        if (signal.aborted) return;
        setTurns(detail.turns);
        setLive(null);
        if (
          !detail.turns.some(
            (turn) => turn.id === watchingTurnId && turn.status === "running",
          )
        )
          return;
      } catch {
        // Reopen only the subscription and resume after the last rendered event.
      }
      if (!signal.aborted) retry = window.setTimeout(() => void watch(), 1000);
    }

    void watch();
    return () => {
      controller.abort();
      window.clearTimeout(retry);
    };
  }, [
    currentConversationId,
    loadingConversation,
    sending,
    token,
    watchingTurnId,
  ]);

  const [stopping, setStopping] = useState<number>();
  async function stopTurn() {
    if (
      watchingTurnId === undefined ||
      !currentConversationId ||
      stopping === watchingTurnId
    )
      return;
    const turnId = watchingTurnId;
    const loadSequence = conversationLoad.current.sequence;
    const sequence = askSequence.current;
    setStopping(turnId);
    try {
      const response = await fetch(
        `/api/v1/conversations/${encodeURIComponent(currentConversationId)}/turns/${turnId}/cancel`,
        {
          method: "POST",
          headers: { Authorization: `Bearer ${token}` },
          signal: AbortSignal.timeout(CONVERSATION_LOAD_TIMEOUT_MS),
        },
      );
      if (!response.ok)
        throw new Error(await readErrorDetail(response, t.operationFailed));
      if (loadSequence !== conversationLoad.current.sequence) return;
      await loadCompletedConversation(currentConversationId, sequence);
    } catch (caught) {
      if (loadSequence === conversationLoad.current.sequence)
        setError(caught instanceof Error ? caught.message : t.operationFailed);
    } finally {
      setStopping((current) => (current === turnId ? undefined : current));
    }
  }

  useEffect(() => {
    deepLinkTarget.current = initialConversationId;
    if (!initialConversationId) {
      deepLinkLoaded.current = "";
      return;
    }
    if (!token) return;
    if (initialConversationId === currentConversationId) {
      deepLinkLoaded.current = initialConversationId;
      if (conversationLoad.current.id !== initialConversationId) {
        conversationAbort.current?.abort();
        conversationAbort.current = null;
        conversationLoad.current = {
          sequence: conversationLoad.current.sequence + 1,
          id: "",
        };
        setLoadingConversation(false);
      }
      return;
    }
    if (deepLinkLoaded.current === initialConversationId) return;
    deepLinkLoaded.current = initialConversationId;
    void openConversation(initialConversationId, true);
  }, [initialConversationId, token, currentConversationId]);

  function newConversation(nextProject?: string) {
    setConceptQuestion(null);
    abortAsk();
    conversationAbort.current?.abort();
    conversationAbort.current = null;
    conversationLoad.current = {
      sequence: conversationLoad.current.sequence + 1,
      id: "",
    };
    setLoadingConversation(false);
    reconciledConversationRef.current = "";
    setBoundConversation(null);
    setCurrentConversationId("");
    resetToNewConversationDefaults();
    setResumable(true);
    setTurns([]);
    resetCitation();
    setLive(null);
    setError("");
    setShareConversationId("");
    clearAttachments();
    setSelectedSkill(null);
    if (nextProject) {
      selectProject(nextProject);
    } else if (projectArchived) {
      const fallback =
        projects.find(
          (project) => project.id === "default" && project.status === "active",
        ) ?? projects.find((project) => project.status === "active");
      if (fallback) {
        setProjectId(fallback.id);
        rememberProject(fallback.id);
      }
    }
  }

  useEffect(() => {
    if (!active || !pendingConceptQuestion) return;
    newConversation(pendingConceptQuestion.project);
    setQuestion(pendingConceptQuestion.question);
    setConceptQuestion(pendingConceptQuestion);
    onConsumeConceptQuestion?.();
  }, [active, pendingConceptQuestion]);

  const conversationSelectionChanged = Boolean(
    currentConversationId &&
    currentConversation &&
    (providerId !== currentConversation.provider_id ||
      model !== currentConversation.model),
  );
  const selectedTable =
    citationDetail?.kind === "table" ? citationDetail.table : null;
  let knowledgeRef = citationRef;
  const citationTable = tablePartsFromRef(citationRef);
  if (citationTable && !citationTable.catalog && selectedTable?.catalog) {
    const separator = citationRef.indexOf(":") + 1;
    knowledgeRef = `${citationRef.slice(0, separator)}${selectedTable.catalog}.${citationRef.slice(separator)}`;
  }
  const canOpenKnowledge =
    isKnowledgeDetailRef(knowledgeRef) && (!citationTable || selectedTable);
  const citationHeading = citationRef
    ? citationLabel(citationDetail?.ref ?? citationRef)
    : null;
  const emptyConversation = !loadingConversation && turns.length === 0 && !live;
  const projectLocked = Boolean(currentConversationId) || Boolean(live);
  const activeChatProject = projects.find(
    (project) => project.id === (currentConversation?.project_id || projectId),
  );
  const headerProjectName =
    currentConversation?.project_name || activeChatProject?.name || "";
  const showHeaderProjectBadge =
    Boolean(headerProjectName) &&
    (projects.length > 1 || Boolean(currentConversation?.project_id));
  const liveAnswer = live
    ? stripCitationRefs(live.text)
    : { text: "", refs: [] };
  const liveCitations = live
    ? [...live.citations, ...citationsFromRefs(liveAnswer.refs)]
    : [];
  const isCurrentShared = Boolean(
    currentConversation?.shared ?? boundConversation?.shared,
  );
  const shareTargetConversation = [
    ...conversations,
    ...archivedConversations,
  ].find((conversation) => conversation.id === shareConversationId);
  const shareConversationTitle =
    shareTargetConversation?.title ||
    (shareConversationId === currentConversationId
      ? boundConversation?.title
      : undefined) ||
    "";

  function startNewConversation() {
    newConversation();
    onNavigateChat?.();
  }

  async function copyConversationId(id: string) {
    setError("");
    setFeedbackNotice("");
    try {
      const { verified } = await copyText(id);
      if (verified) setFeedbackNotice(t.conversationIdCopied);
      else setError(t.copyUnverified);
    } catch {
      setError(t.copyError);
    }
  }

  const sidebarProps = {
    messages: t,
    conversations,
    archivedConversations,
    projects,
    projectFilter,
    onProjectFilterChange: setProjectFilter,
    showArchived,
    currentConversationId,
    sessionTarget,
    sessionError,
    sending,
    menuId,
    setMenuId,
    editingId,
    setEditingId,
    draftTitle,
    setDraftTitle,
    hoveredConversationId,
    setHoveredConversationId,
    focusedConversationId,
    setFocusedConversationId,
    confirmingDeleteId,
    setConfirmingDeleteId,
    deletingConversationId,
    onNewConversation: startNewConversation,
    onOpenConversation: (id: string) => {
      onNavigateChat?.(id);
      if (id === currentConversationId && sending) return;
      void openConversation(id);
    },
    onPatchConversation: (
      id: string,
      patch: { title?: string; pinned?: boolean; archived?: boolean },
    ) => void patchConversation(id, patch),
    onSaveTitle: saveTitle,
    onDeleteConversation: (id: string) => void deleteConversation(id),
    onShareConversation: (id: string) => setShareConversationId(id),
    onToggleArchived: () => setShowArchived(!showArchived),
  };

  return (
    <section style={{ height: "100%", minHeight: 0 }}>
      {!settingsOnly && (
        <div
          className={`chat-layout${!citationRef ? " context-hidden" : ""}${emptyConversation ? " chat-layout--empty" : ""}`}
        >
          {newTarget &&
            createPortal(
              <Button
                type="text"
                className="nav-item new-conversation"
                icon={<PlusOutlined />}
                aria-label={t.newConversation}
                title={t.newConversation}
                onClick={startNewConversation}
              >
                {t.newConversation}
              </Button>,
              newTarget,
            )}
          {sessionTarget ? (
            createPortal(
              <ConversationSidebar {...sidebarProps} />,
              sessionTarget,
            )
          ) : (
            <ConversationSidebar {...sidebarProps} />
          )}
          <div className="chat-conversation">
            <header className="chat-header">
              <div className="chat-header-title">
                <strong>
                  {currentConversation?.title || t.newConversation}
                </strong>
                <div className="chat-header-meta">
                  {showHeaderProjectBadge && (
                    <span className="chat-header-project">
                      {headerProjectName}
                    </span>
                  )}
                  <span>
                    {activeCatalogAgent?.name || currentAgent?.name || agentId}{" "}
                    · {activeProvider?.name || providerId || "—"} ·{" "}
                    {model || "—"}
                  </span>
                </div>
              </div>
              {currentConversationId && (
                <div className="chat-header-actions">
                  <button
                    type="button"
                    className="chat-header-id mono"
                    title={currentConversationId}
                    aria-label={`${t.copyConversationId}: ${currentConversationId}`}
                    onClick={() =>
                      void copyConversationId(currentConversationId)
                    }
                  >
                    <CopyOutlined aria-hidden="true" />
                    <span>
                      ID: {shortConversationId(currentConversationId)}
                    </span>
                  </button>
                  {isCurrentShared && (
                    <span className="chat-header-shared-badge">
                      {t.sharedBadge}
                    </span>
                  )}
                  <Button
                    size="small"
                    autoInsertSpace={false}
                    icon={<ShareAltOutlined aria-hidden="true" />}
                    className={`chat-header-share${isCurrentShared ? " is-shared" : ""}`}
                    onClick={() =>
                      setShareConversationId(currentConversationId)
                    }
                  >
                    {t.shareConversation}
                  </Button>
                </div>
              )}
            </header>
            {currentConversation?.archived && (
              <div className="archive-banner">
                {t.archived} ·{" "}
                <button
                  type="button"
                  onClick={() =>
                    void patchConversation(currentConversation.id, {
                      archived: false,
                    })
                  }
                >
                  {t.restore}
                </button>
              </div>
            )}
            <div className="chat-scroll">
              {error && (
                <Alert
                  type={error === t.copyUnverified ? "warning" : "error"}
                  title={error}
                />
              )}
              {feedbackNotice && (
                <Alert
                  type="success"
                  title={feedbackNotice}
                  closable
                  onClose={() => setFeedbackNotice("")}
                />
              )}
              {!resumable && <Alert type="info" title={t.sessionExpired} />}
              {conversationAgentDisabled && (
                <Alert
                  className="chat-resumption-banner"
                  type="warning"
                  showIcon
                  title={t.chatDisabledAgentBanner}
                  action={
                    <Button
                      size="small"
                      type="primary"
                      onClick={startNewConversation}
                    >
                      {t.chatStartNewConversation}
                    </Button>
                  }
                />
              )}
              {!conversationAgentDisabled && conversationModelInvalid && (
                <Alert
                  className="chat-resumption-banner"
                  type="warning"
                  showIcon
                  title={t.chatInvalidModelBanner.replace(
                    "{model}",
                    boundConversation?.model ||
                      currentConversation?.model ||
                      "",
                  )}
                />
              )}
              {loadingConversation && (
                <p className="muted">{t.loadingConversation}</p>
              )}

              {turns.map((turn) => (
                <TurnBlock
                  key={turn.id}
                  turn={turn}
                  anchorId={`turn-${turn.id}`}
                  messages={t}
                  copied={copied}
                  onCopy={(sql) => void copySql(sql)}
                  onOpen={(ref) => openTurnCitation(ref, turn.id)}
                  onClarify={(choices) => chooseClarification(turn.id, choices)}
                  localClarificationAnswers={localClarificationAnswers.get(
                    turn.id,
                  )}
                  onExecute={(turn, plan) => void executePlan(turn, plan)}
                  onDownload={(id, format) => void downloadQuery(id, format)}
                  onCopyLink={(id) => void copyDownloadLink(id)}
                  executing={sending}
                  expiredPlans={expiredPlans}
                  onMarkAccurate={(item) => void markTurnAccurate(item)}
                  onOpenCorrection={(item) => setCorrectionTurn(item)}
                  markingAccurate={markingTurnId === turn.id}
                  actionsDisabled={projectArchived || !currentConversationId}
                />
              ))}
              {live && (
                <article className="turn">
                  <div className="message" data-role="user">
                    <span className="avatar user" aria-hidden="true">
                      我
                    </span>
                    <div className="message-body">
                      <TurnAttachments
                        attachments={live.attachments}
                        messages={t}
                      />
                      <QuestionText text={live.question} messages={t} />
                    </div>
                  </div>
                  <div className="message" data-role="ai">
                    <span className="avatar ai" aria-hidden="true">
                      AI
                    </span>
                    <div className="message-body">
                      <ToolList
                        tools={live.tools}
                        messages={t}
                        failed={turnFailed(live)}
                      />
                      <div className="answer">
                        {liveAnswer.text ? (
                          <Markdown text={liveAnswer.text} messages={t} />
                        ) : live.status === "running" ? (
                          <div className="thinking-block" role="status">
                            <div className="dots-row">
                              <span className="dot"></span>
                              <span className="dot"></span>
                              <span className="dot"></span>
                              <span className="thinking-phase">
                                {live.tools?.length > 0
                                  ? `正在处理（${live.tools.length} 步）…`
                                  : t.asking}
                              </span>
                            </div>
                          </div>
                        ) : null}
                      </div>
                      <SqlList
                        blocks={live.sql}
                        messages={t}
                        copied={copied}
                        onCopy={(sql) => void copySql(sql)}
                      />
                      <CitationList
                        citations={liveCitations}
                        messages={t}
                        onOpen={(ref) => openTurnCitation(ref, live.turnId)}
                      />
                      <ClarificationList
                        groups={clarificationsOfTurn(live.clarificationEvents)}
                        answered={clarificationAnswersOf(
                          live.clarificationEvents,
                          live.turnId === undefined
                            ? undefined
                            : localClarificationAnswers.get(live.turnId),
                        )}
                        messages={t}
                        disabled={sending}
                        onSelect={(choices) =>
                          chooseClarification(live.turnId, choices)
                        }
                      />
                      {live.status === "cancelled" && (
                        <Alert type="info" title={t.turnCancelled} />
                      )}
                      {live.error && <Alert type="error" title={live.error} />}
                    </div>
                  </div>
                </article>
              )}
            </div>
            <Composer
              sending={sending}
              messages={t}
              question={question}
              conceptSelection={conceptSelection?.option.label}
              setQuestion={setQuestion}
              onAsk={ask}
              onStop={
                watchingTurnId === undefined || loadingConversation
                  ? undefined
                  : stopTurn
              }
              stopping={
                watchingTurnId !== undefined && stopping === watchingTurnId
              }
              currentConversation={currentConversation}
              currentConversationId={currentConversationId}
              resumable={resumable}
              emptyConversation={emptyConversation}
              projects={projects}
              projectId={projectId}
              projectArchived={projectArchived}
              selectProject={selectProject}
              projectLocked={projectLocked}
              agents={agents}
              agentId={agentId}
              selectAgent={selectAgent}
              profiles={profiles}
              providers={providers}
              providerId={providerId}
              selectProvider={selectProvider}
              model={model}
              activeProvider={activeProvider}
              onModelChange={selectModel}
              effort={effort}
              effortLevels={effortLevels}
              allowedEfforts={allowedEfforts}
              onEffortChange={selectEffort}
              canAsk={canAsk}
              conversationSelectionChanged={conversationSelectionChanged}
              attachments={attachments}
              attachmentError={attachmentError}
              addAttachments={addAttachments}
              removeAttachment={removeAttachment}
              visionEnabled={visionEnabled}
              onNavigateKnowledge={onNavigateKnowledge}
              availableSkills={availableSkills}
              selectedSkill={selectedSkill}
              onSelectSkill={setSelectedSkill}
              agentSupportsSkills={agentSupportsSkills}
              onNavigatePersonalSettings={onNavigatePersonalSettings}
              hasError={Boolean(error)}
              catalogMode={catalogMode}
              noPublishedAgents={noPublishedAgents}
              missingDefaultPrompt={missingDefaultPrompt}
              conversationAgentDisabled={conversationAgentDisabled}
              personalDefault={agentId ? personalDefaults[agentId] : undefined}
              personalDefaultNotice={personalDefaultNotice}
              personalDefaultError={personalDefaultError}
              savingPersonalDefault={savingPersonalDefault}
              onSavePersonalDefault={() => void savePersonalDefault()}
              onResetPersonalDefault={() =>
                void resetPersonalDefault(Boolean(currentConversationId))
              }
            />
          </div>
          {citationRef && (
            <ContextDrawer
              messages={t}
              citationRef={citationRef}
              citationHeading={citationHeading}
              citationDetail={citationDetail}
              selectedTable={selectedTable}
              citationLoading={citationLoading}
              citationError={citationError}
              citationCandidates={citationCandidates}
              onChooseCandidate={(candidate) => {
                void openCitation(citationRef, candidate.catalog);
              }}
              token={token}
              project={
                citationProject === "default" ? undefined : citationProject
              }
              onOpenKnowledge={
                canOpenKnowledge && onNavigateKnowledge
                  ? () => {
                      onNavigateKnowledge(
                        knowledgeRef,
                        citationProject,
                        citationOrigin,
                      );
                      closeCitation();
                    }
                  : undefined
              }
              onClose={closeCitation}
            />
          )}
          <CorrectionDraftDrawer
            open={correctionTurn !== null}
            token={token}
            project={projectId}
            messages={t}
            conversationId={currentConversationId || undefined}
            turnId={correctionTurn?.id}
            targetLabel={
              correctionTurn
                ? `${t.turnCount} #${correctionTurn.sequence}`
                : undefined
            }
            onClose={() => setCorrectionTurn(null)}
            onSubmitted={() => setFeedbackNotice(t.correctionSubmitted)}
          />
          <ShareModal
            open={Boolean(shareConversationId)}
            conversationId={shareConversationId}
            conversationTitle={shareConversationTitle}
            token={token}
            messages={t}
            onClose={() => setShareConversationId("")}
            onShareChanged={() => void refreshConversations()}
          />
        </div>
      )}
      {settingsOnly && (
        <ProviderSettingsPage token={token} role={role} messages={t} />
      )}
    </section>
  );
}
