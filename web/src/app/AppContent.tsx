import { Alert } from "antd";
import { AgentProfilesPage } from "../AgentSettings";
import { AgentRunnersPage } from "../AgentRunnersPage";
import { BuildPage } from "../BuildPage";
import { CorrectionsPage, type DestinationFilter } from "../CorrectionsPage";
import { DiscoveryPage } from "../DiscoveryPage";
import { EvaluationsPage } from "../EvaluationsPage";
import { EvolutionPage } from "../EvolutionPage";
import { HistoricalTicketsPage } from "../HistoricalTicketsPage";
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
import { isKnowledgeDetailRef, safeDecodePath } from "../paths";
import { MigrationPage } from "./MigrationPage";
import { MigrationRecordsPage } from "../documents/migration-records/MigrationRecordsPage";
import { modelSectionForPath, routeForPath } from "./routes";
import { ZonePage } from "./ZonePage";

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
  project,
  onProjectChange,
  generation,
  projectType,
  knowledgeProject,
  knowledgeRef,
  knowledgeFocus,
  knowledgeField,
  knowledgeFrom,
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
  canManageDatasource,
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
  project: string;
  onProjectChange: (project: string) => void;
  generation: string;
  projectType?: string;
  knowledgeProject?: string;
  knowledgeRef: string;
  knowledgeFocus?: string;
  knowledgeField?: string;
  knowledgeFrom?: string;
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
  canManageDatasource: boolean;
}) {
  const route = routeForPath(path);
  const modelSection =
    route.id === "model" ? modelSectionForPath(path) : undefined;
  const initialRef = isKnowledgeDetailRef(knowledgeRef)
    ? knowledgeRef
    : undefined;

  switch (route.id) {
    case "model":
    case "documents":
    case "datasource":
      if (path === "/migration-records") {
        return (
          <MigrationRecordsPage
            key={project}
            token={token}
            messages={t}
            project={project}
            onProjectChange={onProjectChange}
            navigate={navigate}
          />
        );
      }
      if (route.id === "datasource" && path === "/source") {
        return canEditKnowledge && projectType !== "document" ? (
          <SourcePage
            token={token}
            messages={t}
            onNavigateBuilds={() => navigate("/builds")}
          />
        ) : (
          <Alert
            type="warning"
            title={
              projectType === "document"
                ? t.zoneDocumentProjectUnavailable
                : t.forbidden
            }
          />
        );
      }
      return (
        <ZonePage
          key={JSON.stringify([
            route.id,
            knowledgeProject ?? project,
            generation,
            path,
            initialRef,
            knowledgeFocus,
          ])}
          zone={route.id}
          modelSection={modelSection}
          token={token}
          messages={t}
          project={knowledgeProject ?? project}
          onProjectChange={onProjectChange}
          initialRef={initialRef}
          focus={knowledgeFocus}
          initialField={knowledgeField}
          initialFrom={knowledgeFrom}
          initialCategory={
            path.match(/^\/documents\/([^/]+)$/)?.[1]
              ? safeDecodePath(path.slice("/documents/".length))
              : undefined
          }
          instanceId={
            path.match(/^\/datasource\/([^/]+)$/)?.[1]
              ? safeDecodePath(path.slice("/datasource/".length))
              : undefined
          }
          canTriggerPull={canManageDatasource}
          generation={generation}
          originHref={originHref}
          onReturnToOrigin={() => {
            if (originHref && originConversation && originTurn) {
              navigateChat(originConversation, false, `#turn-${originTurn}`);
            }
          }}
          navigate={navigate}
        />
      );
    case "migration":
      return (
        <MigrationPage
          token={token}
          messages={t}
          project={project}
          onProjectChange={onProjectChange}
          canManageDiscovery={canManageDiscovery}
          onNavigateInbox={() => navigate("/inbox")}
        />
      );
    case "inbox":
      if (path === "/knowledge-gaps") {
        return <CorrectionsPage token={token} messages={t} gaps />;
      }
      if (canReviewCorrections) {
        return (
          <CorrectionsPage
            token={token}
            messages={t}
            initialProposalId={correctionProposalId}
            initialDestinationFilter={correctionDestination}
            onNavigateGaps={() => navigate("/knowledge-gaps")}
          />
        );
      }
      return path === "/corrections" ? (
        <Alert type="warning" title={t.forbidden} />
      ) : (
        <CorrectionsPage token={token} messages={t} gaps />
      );
    case "historical-tickets":
      return canViewProjects ? (
        <HistoricalTicketsPage
          token={token}
          messages={t}
          onNavigateCorrections={
            canManageProject
              ? () => navigate("/inbox?destination=historical_ticket")
              : undefined
          }
        />
      ) : (
        <Alert type="warning" title={t.forbidden} />
      );
    case "evaluations":
      return canEditKnowledge || canReviewCorrections ? (
        <EvaluationsPage
          token={token}
          messages={t}
          onNavigateDiscovery={() => navigate("/discovery")}
        />
      ) : (
        <Alert type="warning" title={t.forbidden} />
      );
    case "evolution":
      return canManageEvolution ? (
        <EvolutionPage
          token={token}
          messages={t}
          isSystemAdmin={canManagePlatform}
          onNavigateCorrections={(proposalId) =>
            navigate(
              proposalId
                ? `/inbox?proposal_id=${encodeURIComponent(proposalId)}`
                : "/inbox",
            )
          }
          onNavigatePersonalSettings={() => navigate("/personal-settings")}
        />
      ) : (
        <Alert type="warning" title={t.forbidden} />
      );
    case "discovery":
      return canManageDiscovery ? (
        <DiscoveryPage
          token={token}
          messages={t}
          onNavigateCorrections={(proposalId) =>
            navigate(
              proposalId
                ? `/inbox?proposal_id=${encodeURIComponent(proposalId)}`
                : "/inbox",
            )
          }
          onNavigateEvaluations={() => navigate("/historical-tickets")}
          onNavigatePersonalSettings={() => navigate("/personal-settings")}
        />
      ) : (
        <Alert type="warning" title={t.forbidden} />
      );
    case "builds":
      return canBuild ? (
        <BuildPage token={token} messages={t} />
      ) : (
        <Alert type="warning" title={t.forbidden} />
      );
    case "agents":
      return canManagePlatform ? (
        <AgentProfilesPage token={token} messages={t} />
      ) : (
        <Alert type="warning" title={t.forbidden} />
      );
    case "providers":
      return canManagePlatform ? (
        <ProviderSettingsPage token={token} role={role} messages={t} />
      ) : (
        <Alert type="warning" title={t.forbidden} />
      );
    case "agent-runners":
      return canManagePlatform ? (
        <AgentRunnersPage
          token={token}
          messages={t}
          onNavigateAgentConfig={() => navigate("/agents")}
        />
      ) : (
        <Alert type="warning" title={t.forbidden} />
      );
    case "platform":
      return canManagePlatform ? (
        <PlatformSettings token={token} messages={t} />
      ) : (
        <Alert type="warning" title={t.forbidden} />
      );
    case "plugins":
      return canManagePlatform ? (
        <PluginsPage token={token} messages={t} />
      ) : (
        <Alert type="warning" title={t.forbidden} />
      );
    case "skills":
      return canManagePlatform ? (
        <SkillsPage token={token} messages={t} />
      ) : (
        <Alert type="warning" title={t.forbidden} />
      );
    case "users":
      return canManageUsers ? (
        <UsersPage token={token} messages={t} />
      ) : (
        <Alert type="warning" title={t.forbidden} />
      );
    case "projects":
      return canViewProjects ? (
        <ProjectsPage
          token={token}
          messages={t}
          canCreate={canCreateProject}
          canLifecycle={canProjectLifecycle}
          includeMemberProjects={!projectAdmin}
        />
      ) : (
        <Alert type="warning" title={t.forbidden} />
      );
    case "personal-settings":
      return (
        <PersonalSettingsPage
          token={token}
          messages={t}
          language={lang}
          role={role}
          onChangeLanguage={changeLanguage}
          onChanged={setDtbConfigured}
        />
      );
    case "search":
      return (
        <SearchPage
          token={token}
          messages={t}
          onNavigateKnowledge={navigateToKnowledge}
          onAskConcept={(draft) => {
            setPendingConceptQuestion(draft);
            navigateChat();
          }}
        />
      );
    case "mcp-access":
      return (
        <McpAccessPage token={token} messages={t} authMethod={authMethod} />
      );
    case "status":
      return (
        <StatusPage
          messages={t}
          health={health}
          onRefresh={() => void refresh()}
        />
      );
    case "chat":
    default:
      if (path === "/knowledge-gaps")
        return <CorrectionsPage token={token} gaps messages={t} />;
      return (
        <StatusPage
          messages={t}
          health={health}
          onRefresh={() => void refresh()}
        />
      );
  }
}
