import { Alert } from "antd";
import { AgentProfilesPage } from "../AgentSettings";
import { AgentRunnersPage } from "../AgentRunnersPage";
import { BuildPage } from "../BuildPage";
import { CorrectionsPage, type DestinationFilter } from "../CorrectionsPage";
import { DiscoveryPage } from "../DiscoveryPage";
import { EvaluationsPage } from "../EvaluationsPage";
import { EvolutionPage } from "../EvolutionPage";
import { HistoricalTicketsPage } from "../HistoricalTicketsPage";
import { KnowledgePage } from "../KnowledgePage";
import { McpAccessPage } from "../McpAccessPage";
import { PersonalSettingsPage } from "../PersonalSettingsPage";
import { PlatformSettings } from "../PlatformSettings";
import { PluginsPage } from "../PluginsPage";
import { ProjectsPage } from "../ProjectsPage";
import { SearchPage } from "../SearchPage";
import { SkillsPage } from "../SkillsPage";
import { SourcePage } from "../SourcePage";
import { StatusPage, type Health } from "../StatusPage";
import { UsersPage } from "../UsersPage";
import { ProviderSettingsPage } from "../chat/ProviderSettings";
import type { ConceptQuestionDraft } from "../chat/types";
import type { Language, Messages } from "../i18n";
import { isKnowledgeDetailRef } from "../paths";

export function AppContent({
  path,
  token,
  messages: t,
  lang,
  role,
  health,
  refresh,
  correctionProposalId,
  correctionDestination,
  navigate,
  navigateToKnowledge,
  navigateChat,
  knowledgeProject,
  knowledgeRef,
  originHref,
  originConversation,
  originTurn,
  setPendingConceptQuestion,
  changeLanguage,
  setDtbConfigured,
  authMethod,
  canViewProjects,
  canManageProject,
  canReviewCorrections,
  canEditKnowledge,
  canManageEvolution,
  canManageDiscovery,
  canManagePlatform,
  canBuild,
  canManageUsers,
  canCreateProject,
  canProjectLifecycle,
  projectAdmin,
}: {
  path: string;
  token: string;
  messages: Messages;
  lang: Language;
  role: string;
  health: Health | null;
  refresh: () => Promise<void>;
  correctionProposalId: string | null;
  correctionDestination: DestinationFilter | null;
  navigate: (path: string) => void;
  navigateToKnowledge: (
    ref?: string,
    project?: string,
    origin?: { conversationId: string; turnId: number },
  ) => void;
  navigateChat: (
    conversationId?: string,
    replace?: boolean,
    hash?: string,
  ) => void;
  knowledgeProject?: string;
  knowledgeRef: string;
  originHref?: string;
  originConversation?: string | null;
  originTurn?: string | null;
  setPendingConceptQuestion: (draft: ConceptQuestionDraft | null) => void;
  changeLanguage: () => void;
  setDtbConfigured: (configured: boolean | null) => void;
  authMethod: "token" | "session";
  canViewProjects: boolean;
  canManageProject: boolean;
  canReviewCorrections: boolean;
  canEditKnowledge: boolean;
  canManageEvolution: boolean;
  canManageDiscovery: boolean;
  canManagePlatform: boolean;
  canBuild: boolean;
  canManageUsers: boolean;
  canCreateProject: boolean;
  canProjectLifecycle: boolean;
  projectAdmin: boolean;
}) {
  return path === "/knowledge-gaps" ? (
    <CorrectionsPage token={token} gaps messages={t} />
  ) : path === "/historical-tickets" ? (
    canViewProjects ? (
      <HistoricalTicketsPage
        token={token}
        messages={t}
        onNavigateCorrections={
          canManageProject
            ? () => navigate("/corrections?destination=historical_ticket")
            : undefined
        }
      />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/corrections" || path === "/inbox" ? (
    canReviewCorrections ? (
      <CorrectionsPage
        token={token}
        messages={t}
        initialProposalId={correctionProposalId}
        initialDestinationFilter={correctionDestination}
        onNavigateGaps={() => navigate("/knowledge-gaps")}
      />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/evaluations" ? (
    canEditKnowledge || canReviewCorrections ? (
      <EvaluationsPage
        token={token}
        messages={t}
        onNavigateDiscovery={() => navigate("/discovery")}
      />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/evolution" ? (
    canManageEvolution ? (
      <EvolutionPage
        token={token}
        messages={t}
        isSystemAdmin={canManagePlatform}
        onNavigateCorrections={(proposalId) =>
          navigate(
            proposalId
              ? `/corrections?proposal_id=${encodeURIComponent(proposalId)}`
              : "/corrections",
          )
        }
        onNavigatePersonalSettings={() => navigate("/personal-settings")}
      />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/discovery" ? (
    canManageDiscovery ? (
      <DiscoveryPage
        token={token}
        messages={t}
        onNavigateCorrections={(proposalId) =>
          navigate(
            proposalId
              ? `/corrections?proposal_id=${encodeURIComponent(proposalId)}`
              : "/corrections",
          )
        }
        onNavigateEvaluations={() => navigate("/historical-tickets")}
        onNavigatePersonalSettings={() => navigate("/personal-settings")}
      />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/builds" ? (
    canBuild ? (
      <BuildPage token={token} messages={t} />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/source" ? (
    canEditKnowledge ? (
      <SourcePage
        token={token}
        messages={t}
        onNavigateBuilds={() => navigate("/builds")}
      />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/config" || path === "/agent-settings" || path === "/agents" ? (
    canManagePlatform ? (
      <AgentProfilesPage token={token} messages={t} />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/providers" ? (
    canManagePlatform ? (
      <ProviderSettingsPage token={token} role={role} messages={t} />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/agent-runners" ? (
    canManagePlatform ? (
      <AgentRunnersPage
        token={token}
        messages={t}
        onNavigateAgentConfig={() => navigate("/agents")}
      />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/platform" ? (
    canManagePlatform ? (
      <PlatformSettings token={token} messages={t} />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/plugins" ? (
    canManagePlatform ? (
      <PluginsPage token={token} messages={t} />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/skills" ? (
    canManagePlatform ? (
      <SkillsPage token={token} messages={t} />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/users" ? (
    canManageUsers ? (
      <UsersPage token={token} messages={t} />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/projects" ? (
    canViewProjects ? (
      <ProjectsPage
        token={token}
        messages={t}
        canCreate={canCreateProject}
        canLifecycle={canProjectLifecycle}
        includeMemberProjects={!projectAdmin}
      />
    ) : (
      <Alert title={t.forbidden} type="warning" />
    )
  ) : path === "/personal-settings" ? (
    <PersonalSettingsPage
      token={token}
      messages={t}
      language={lang}
      onChangeLanguage={changeLanguage}
      onChanged={setDtbConfigured}
    />
  ) : path === "/search" ? (
    <SearchPage
      token={token}
      messages={t}
      onNavigateKnowledge={navigateToKnowledge}
      onAskConcept={(draft) => {
        setPendingConceptQuestion(draft);
        navigateChat();
      }}
    />
  ) : path === "/mcp-access" ? (
    <McpAccessPage token={token} messages={t} authMethod={authMethod} />
  ) : path === "/knowledge" || path === "/effective" ? (
    <KnowledgePage
      key={JSON.stringify([knowledgeProject, knowledgeRef])}
      token={token}
      messages={t}
      initialProject={knowledgeProject}
      initialRef={isKnowledgeDetailRef(knowledgeRef) ? knowledgeRef : undefined}
      originHref={originHref}
      onReturnToOrigin={() => {
        if (originHref && originConversation && originTurn) {
          navigateChat(originConversation, false, `#turn-${originTurn}`);
        }
      }}
    />
  ) : (
    <StatusPage messages={t} health={health} onRefresh={() => void refresh()} />
  );
}
