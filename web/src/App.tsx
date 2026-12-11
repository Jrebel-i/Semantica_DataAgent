import { useCallback, useEffect, useState } from "react";
import { Alert, Button, Space, Typography } from "antd";
import type { DestinationFilter } from "./CorrectionsPage";
import { getMessages, type Language, type Messages } from "./i18n";
import { ChatPage } from "./ChatPage";
import { LanguageSwitcher } from "./LanguageSwitcher";
import { Login } from "./Login";
import type { Health } from "./StatusPage";
import { SharedConversationPage } from "./chat/SharedConversationPage";
import { isKnowledgeDetailRef } from "./paths";
import { ThemeProvider } from "./theme";
import {
  PROJECT_CHANGE_EVENT,
  ProjectSelector,
  loadProjects,
  storedProject,
  type Project,
} from "./ProjectSelector";
import type { components } from "./api";
import type { ConceptQuestionDraft } from "./chat/types";
import { AppContent } from "./app/AppContent";
import {
  conversationIdFromPath,
  formatGenerationTime,
  pathMatches,
  shareIdFromPath,
  useMediaMatches,
} from "./app/helpers";
import {
  focusFromRoute,
  isFillRoute,
  refFromRoute,
  routeForPath,
} from "./app/routes";
import { SideNavigation } from "./app/SideNavigation";
import type {
  PrimaryGroupId,
  RailItem,
  SubNavItem,
  SubNavGroup,
  ThemeMode,
} from "./app/types";
import {
  ApartmentOutlined,
  CommentOutlined,
  DatabaseOutlined,
  FileTextOutlined,
  FolderOpenOutlined,
  InboxOutlined,
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  SettingOutlined,
} from "@ant-design/icons";

export function App() {
  const [lang, setLang] = useState<Language>(() =>
    localStorage.getItem("language") === "en" ? "en" : "zh",
  );
  const [themeMode, setThemeMode] = useState<ThemeMode>(() => {
    try {
      const saved = localStorage.getItem("theme");
      if (saved === "light" || saved === "dark") return saved;
    } catch {
      /* Storage may be unavailable. */
    }
    return "system";
  });
  const systemDark = useMediaMatches("(prefers-color-scheme: dark)");
  const isDark = themeMode === "dark" || (themeMode === "system" && systemDark);
  useEffect(() => {
    if (themeMode === "system") {
      document.documentElement.removeAttribute("data-theme");
    } else {
      document.documentElement.setAttribute("data-theme", themeMode);
    }
  }, [themeMode]);

  const [token, setToken] = useState(() => localStorage.getItem("token") || "");
  const [loggedIn, setLoggedIn] = useState(false);
  const [role, setRole] = useState("");
  const [userName, setUserName] = useState("");
  const [platformPermissions, setPlatformPermissions] = useState<
    string[] | null
  >(null);
  const [projects, setProjects] = useState<Project[]>([]);
  const [refreshKey, setRefreshKey] = useState(0);
  const [expanded, setExpanded] = useState(() => {
    try {
      return localStorage.getItem("navigationExpanded") !== "false";
    } catch {
      return true;
    }
  });
  const [mediumExpanded, setMediumExpanded] = useState(false);
  const narrow = useMediaMatches("(max-width: 768px)");
  const medium = useMediaMatches("(min-width: 769px) and (max-width: 1024px)");
  const [drawerOpen, setDrawerOpen] = useState(false);

  useEffect(() => {
    if (!narrow) setDrawerOpen(false);
  }, [narrow]);

  const middleExpanded = narrow
    ? drawerOpen
    : medium
      ? mediumExpanded
      : expanded;
  const navigationExpanded = narrow ? drawerOpen : middleExpanded;
  const toggleNavigation = () => {
    if (narrow) {
      setDrawerOpen((value) => !value);
      return;
    }
    if (medium) {
      setMediumExpanded((value) => !value);
      return;
    }
    setExpanded((value) => {
      try {
        localStorage.setItem("navigationExpanded", String(!value));
      } catch {
        /* Storage may be unavailable. */
      }
      return !value;
    });
  };

  const [sessionTarget, setSessionTarget] = useState<HTMLDivElement | null>(
    null,
  );
  const [newTarget, setNewTarget] = useState<HTMLDivElement | null>(null);
  const [personalOpen, setPersonalOpen] = useState(false);
  const [path, setPath] = useState(window.location.pathname);
  const [chatHash, setChatHash] = useState(window.location.hash);
  const [routeQuery, setRouteQuery] = useState(() => window.location.search);
  const shareId = shareIdFromPath(path);
  const [pendingConceptQuestion, setPendingConceptQuestion] =
    useState<ConceptQuestionDraft | null>(null);
  const [globalProject, setGlobalProject] = useState(storedProject);
  const activeProject =
    new URLSearchParams(routeQuery).get("project") || globalProject;
  const [correctionProposalId, setCorrectionProposalId] = useState<
    string | null
  >(null);
  const [correctionDestination, setCorrectionDestination] =
    useState<DestinationFilter | null>(null);
  const [error, setError] = useState("");
  const [health, setHealth] = useState<Health | null>(null);
  const [generation, setGeneration] = useState<{
    project: string;
    name: string;
    createdAt: string | null;
  } | null>(null);
  const [dtbConfigured, setDtbConfigured] = useState<boolean | null>(null);
  const [projectAdmin, setProjectAdmin] = useState(false);
  const [projectMember, setProjectMember] = useState(false);
  const [authMethod, setAuthMethod] = useState<"token" | "session">("token");
  const [dingtalkCallbackLoading, setDingtalkCallbackLoading] = useState(false);
  const [dingtalkCallbackError, setDingtalkCallbackError] = useState("");
  const t = getMessages(lang);

  const authenticate = useCallback(async (value: string) => {
    try {
      const response = await fetch("/api/v1/me", {
        headers: { Authorization: `Bearer ${value}` },
      });
      if (!response.ok) {
        if (response.status === 401) {
          localStorage.removeItem("token");
          setToken("");
          setLoggedIn(false);
        }
        setError("invalid");
        return;
      }
      localStorage.setItem("token", value);
      const user = (await response.json()) as {
        role: string;
        username?: string;
        name?: string;
        user_id?: string;
        permissions?: string[];
        auth_method?: "token" | "session";
      };
      setUserName(user.username || user.name || user.role);
      setRole(user.role);
      setAuthMethod(user.auth_method === "session" ? "session" : "token");
      setPlatformPermissions(
        Array.isArray(user.permissions) ? user.permissions : null,
      );
      setToken(value);
      setLoggedIn(true);
      setError("");
    } catch {
      setError("error");
    }
  }, []);

  useEffect(() => {
    if (window.location.pathname !== "/login/callback") return;
    const params = new URLSearchParams(window.location.search);
    const authCode = params.get("authCode") || params.get("code") || "";
    const state = params.get("state") || "";
    if (!authCode || !state) {
      setDingtalkCallbackError(t.dingtalkLoginFailed);
      return;
    }
    let active = true;
    setDingtalkCallbackLoading(true);
    setDingtalkCallbackError("");
    void fetch("/api/v1/auth/dingtalk/callback", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auth_code: authCode, state }),
    })
      .then(async (response) => {
        if (!response.ok) {
          const body = (await response.json().catch(() => null)) as {
            detail?: string;
          } | null;
          throw new Error(body?.detail || t.dingtalkLoginFailed);
        }
        return (await response.json()) as { token: string };
      })
      .then((data) => {
        if (!active) return;
        history.replaceState(null, "", "/");
        setPath("/");
        void authenticate(data.token);
      })
      .catch((caught: unknown) => {
        if (!active) return;
        history.replaceState(null, "", "/");
        setPath("/");
        setDingtalkCallbackError(
          caught instanceof Error ? caught.message : t.dingtalkLoginFailed,
        );
      })
      .finally(() => {
        if (active) setDingtalkCallbackLoading(false);
      });
    return () => {
      active = false;
    };
  }, [authenticate, t.dingtalkLoginFailed]);

  useEffect(() => {
    if (token) void authenticate(token);
  }, [authenticate, token]);

  useEffect(() => {
    if (!loggedIn || !token || shareId) return;
    let active = true;
    void loadProjects(token).then((loadedProjects) => {
      if (!active) return;
      setProjects(loadedProjects);
      setProjectAdmin(
        loadedProjects.some((project) => project.my_role === "admin"),
      );
      setProjectMember(
        loadedProjects.some((project) => project.my_role === "member"),
      );
    });
    return () => {
      active = false;
    };
  }, [loggedIn, refreshKey, token, shareId]);

  useEffect(() => {
    const onProjectChange = (event: Event) => {
      const next = (event as CustomEvent<string>).detail;
      if (next) setGlobalProject(next);
    };
    window.addEventListener(PROJECT_CHANGE_EVENT, onProjectChange);
    return () => {
      window.removeEventListener(PROJECT_CHANGE_EVENT, onProjectChange);
    };
  }, []);

  useEffect(() => {
    const onPop = () => {
      const { pathname, search, hash } = window.location;
      setPath(pathname);
      setChatHash(hash);
      setRouteQuery(search);
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  useEffect(() => {
    if (path !== "/model/tables") return;
    history.replaceState(
      null,
      "",
      `/model${window.location.search}${window.location.hash}`,
    );
    setPath("/model");
  }, [path]);

  useEffect(() => {
    if (path !== "/" || window.location.pathname !== "/") return;
    history.replaceState(
      null,
      "",
      `/documents${window.location.search}${window.location.hash}`,
    );
    setPath("/documents");
  }, [path]);

  useEffect(() => {
    const linkedProject = new URLSearchParams(routeQuery).get("project");
    if (linkedProject && linkedProject !== globalProject)
      setGlobalProject(linkedProject);
  }, [globalProject, routeQuery]);

  const refresh = useCallback(async () => {
    try {
      const response = await fetch("/healthz");
      if (!response.ok) throw new Error();
      setHealth((await response.json()) as Health);
      setError("");
    } catch {
      setError("error");
    }
  }, []);

  useEffect(() => {
    if (loggedIn && !shareId) {
      void refresh();
      const headers = { Authorization: `Bearer ${token}` };
      const controller = new AbortController();
      const generationUrl =
        activeProject === "default"
          ? "/api/v1/generations"
          : `/api/v1/generations?${new URLSearchParams({ project: activeProject })}`;
      void fetch(generationUrl, { headers, signal: controller.signal })
        .then((r) => (r.ok ? r.json() : Promise.reject()))
        .then(
          (data: {
            generations: {
              name: string;
              current: boolean;
              created_at?: string | null;
            }[];
          }) => {
            if (controller.signal.aborted) return;
            const current = data.generations.find((row) => row.current);
            setGeneration(
              current
                ? {
                    project: activeProject,
                    name: current.name,
                    createdAt: current.created_at ?? null,
                  }
                : null,
            );
          },
        )
        .catch(() => {
          if (!controller.signal.aborted) setGeneration(null);
        });
      void fetch("/api/v1/me/dtb-token", { headers })
        .then((r) => (r.ok ? r.json() : Promise.reject()))
        .then((data: { configured: boolean }) =>
          setDtbConfigured(data.configured),
        )
        .catch(() => setDtbConfigured(null));
      return () => controller.abort();
    }
  }, [activeProject, loggedIn, refresh, token, path, shareId]);

  const changeLanguage = () => {
    const next = lang === "zh" ? "en" : "zh";
    localStorage.setItem("language", next);
    setLang(next);
  };

  const toggleTheme = () => {
    const next: ThemeMode = isDark ? "light" : "dark";
    try {
      localStorage.setItem("theme", next);
    } catch {
      /* Storage may be unavailable. */
    }
    setThemeMode(next);
  };

  const logout = () => {
    const activeToken = token;
    if (activeToken) {
      void fetch("/api/v1/auth/logout", {
        method: "POST",
        headers: { Authorization: `Bearer ${activeToken}` },
      }).catch(() => {
        /* Best-effort session revocation. */
      });
    }
    localStorage.removeItem("token");
    setToken("");
    setAuthMethod("token");
    setLoggedIn(false);
  };

  const navigate = (next: string) => {
    const [nextPath, nextQuery] = next.split("?");
    if (nextPath === "/corrections" && nextQuery) {
      const params = new URLSearchParams(nextQuery);
      setCorrectionProposalId(params.get("proposal_id"));
      const destParam = params.get("destination");
      setCorrectionDestination(
        destParam === "historical_ticket" ||
          destParam === "knowledge_doc" ||
          destParam === "semantic_override" ||
          destParam === "ossie_model"
          ? destParam
          : null,
      );
    } else {
      setCorrectionProposalId(null);
      setCorrectionDestination(null);
    }
    history.pushState(null, "", next);
    setPath(nextPath || "/");
    setChatHash("");
    setRouteQuery(nextQuery ?? "");
    setDrawerOpen(false);
    setPersonalOpen(false);
  };

  const changeGlobalProject = (next: string) => {
    setGlobalProject(next);
    const params = new URLSearchParams(routeQuery);
    const zone = routeForPath(path).zone;
    const details =
      zone === "model" || zone === "documents" || zone === "datasource";
    const nextPath =
      details && path.startsWith(`/${zone}/`) ? `/${zone}` : path;
    for (const key of ["project", "ref", "rev", "catalog", "field", "focus"]) {
      params.delete(key);
    }
    if (zone === "model") params.delete("from");
    const query = params.toString();
    const destination = query ? `${nextPath}?${query}` : nextPath;
    history.replaceState(null, "", destination);
    setPath(nextPath);
    setRouteQuery(query ? `?${query}` : "");
  };

  useEffect(() => {
    let chordAt = 0;
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (
        target?.tagName === "INPUT" ||
        target?.tagName === "TEXTAREA" ||
        target?.isContentEditable
      )
        return;
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      if (event.key === "/") {
        const search =
          document.querySelector<HTMLInputElement>("[data-zone-search]");
        if (search) {
          event.preventDefault();
          search.focus();
        }
        return;
      }
      if (event.key.toLowerCase() === "g") {
        chordAt = Date.now();
        return;
      }
      if (Date.now() - chordAt > 900) return;
      const isDocumentProject =
        projects.find((row) => row.id === globalProject)?.type === "document";
      const zones: Record<string, [string, boolean]> = {
        "1": ["/model", isDocumentProject],
        "2": ["/documents", false],
        "3": ["/datasource", isDocumentProject],
      };
      const destination = zones[event.key];
      if (!destination || destination[1]) return;
      event.preventDefault();
      chordAt = 0;
      navigate(destination[0]);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [globalProject, path, projects]);

  const navigateToKnowledge = (
    ref?: string,
    project?: string,
    origin?: { conversationId: string; turnId: number },
  ) => {
    const params = new URLSearchParams();
    if (ref) params.set("ref", ref);
    if (project) params.set("project", project);
    if (origin) {
      params.set("conversation_id", origin.conversationId);
      params.set("turn_id", String(origin.turnId));
    }
    navigate(params.size ? `/model/effective?${params}` : "/model/effective");
  };
  const knowledgeParams = new URLSearchParams(routeQuery);
  const routeRef = refFromRoute(path, routeQuery);
  const knowledgeFocus = focusFromRoute(path, routeQuery);
  const knowledgeRef = routeRef?.id ?? knowledgeParams.get("ref") ?? "";
  const knowledgeProject =
    routeRef?.project ??
    knowledgeParams.get("project") ??
    globalProject ??
    undefined;

  const originConversation = knowledgeParams.get("conversation_id");
  const originTurn = knowledgeParams.get("turn_id");
  const originHref =
    knowledgeProject &&
    isKnowledgeDetailRef(knowledgeRef) &&
    originConversation &&
    originTurn &&
    /^[1-9]\d*$/.test(originTurn)
      ? `/chat/${encodeURIComponent(originConversation)}#turn-${originTurn}`
      : undefined;

  const navigateChat = useCallback(
    (nextConversationId?: string, replace = false, hash = "") => {
      const target = nextConversationId
        ? `/chat/${encodeURIComponent(nextConversationId)}`
        : "/chat";
      const destination = target + hash;
      if (window.location.pathname + window.location.hash !== destination) {
        if (replace) {
          history.replaceState(null, "", destination);
        } else {
          history.pushState(null, "", destination);
        }
      }
      setPath(target);
      setChatHash(hash);
      setDrawerOpen(false);
      setPersonalOpen(false);
    },
    [],
  );

  const currentProject =
    projects.find((project) => project.id === activeProject) ??
    projects[0] ??
    null;

  const hasPlatformPerm = (permission: string) =>
    platformPermissions !== null
      ? platformPermissions.includes(permission)
      : role === "admin";

  const hasProjectPerm = (permission: string) => {
    if (currentProject && Array.isArray(currentProject.permissions)) {
      return currentProject.permissions.includes(permission);
    }
    if (platformPermissions !== null) {
      return platformPermissions.includes(permission);
    }
    return (
      role === "admin" ||
      (currentProject ? currentProject.my_role === "admin" : projectAdmin)
    );
  };

  const canManageUsers = hasPlatformPerm("user.manage");
  const canManagePlatform = hasPlatformPerm("platform.settings");
  const canCreateProject = hasPlatformPerm("project.create");
  const canProjectLifecycle = hasPlatformPerm("project.lifecycle");
  const canBuild = hasProjectPerm("build.run");
  const canEditKnowledge = hasProjectPerm("knowledge.edit");
  const canReviewCorrections = hasProjectPerm("correction.review");
  const canManageDiscovery = hasProjectPerm("discovery.manage");
  const canManageEvolution = hasProjectPerm("evolution.manage");
  const canManageMembers = hasProjectPerm("member.manage");
  const canManageProject =
    canBuild ||
    canEditKnowledge ||
    canReviewCorrections ||
    canManageDiscovery ||
    canManageEvolution ||
    canManageMembers;
  const canViewProjects =
    role === "admin" ||
    projectAdmin ||
    projectMember ||
    projects.length > 0 ||
    canCreateProject;

  const route = routeForPath(path);
  const isChat = route.id === "chat";
  const documentProject = currentProject?.type === "document";
  const unavailableReason = documentProject
    ? t.zoneDocumentProjectUnavailable
    : undefined;
  const activeGroup: PrimaryGroupId = (() => {
    if (route.id === "chat") return "chat";
    if (route.id === "model") return "model";
    if (route.id === "documents") return "documents";
    if (route.id === "datasource") return "datasource";
    if (route.id === "projects") return "projects";
    if (
      [
        "inbox",
        "migration",
        "builds",
        "evaluations",
        "historical-tickets",
        "evolution",
        "discovery",
        "search",
      ].includes(route.id)
    ) {
      return "inbox";
    }
    return "settings";
  })();

  const topRailItems: RailItem[] = [
    {
      id: "chat",
      path: "/chat",
      label: t.sidebarChat,
      icon: <CommentOutlined />,
      tone: "utility",
    },
    {
      id: "documents",
      path: "/documents",
      label: t.zoneDocuments,
      icon: <FileTextOutlined />,
      tone: "layer",
    },
    {
      id: "datasource",
      path: "/datasource",
      label: t.zoneDatasource,
      icon: <DatabaseOutlined />,
      disabledReason: unavailableReason,
      tone: "layer",
    },
    {
      id: "model",
      path: "/model",
      label: t.zoneModel,
      icon: <ApartmentOutlined />,
      disabledReason: unavailableReason,
      tone: "layer",
    },
  ];

  const settingsItem: RailItem = {
    id: "settings",
    path: canManagePlatform
      ? "/agents"
      : canManageUsers
        ? "/users"
        : "/personal-settings",
    label: t.sidebarSettings,
    icon: <SettingOutlined />,
    tone: "utility",
  };
  const bottomRailItems: RailItem[] = [
    {
      id: "inbox",
      path: "/inbox",
      label: t.governanceInbox,
      icon: <InboxOutlined />,
      tone: "utility",
    },
    ...(canViewProjects
      ? [
          {
            id: "projects" as const,
            path: "/projects",
            label: t.sidebarProjectsNav,
            icon: <FolderOpenOutlined />,
            tone: "utility" as const,
          },
        ]
      : []),
    settingsItem,
  ];

  const middleGroups: SubNavGroup[] = (() => {
    if (activeGroup === "model") {
      return [
        {
          title: t.zoneModel,
          items: [
            {
              path: "/model",
              label: "概念映射图",
              exactPaths: ["/model/tables"],
            },
          ],
        },
        {
          title: "更多",
          collapsible: true,
          items: [
            {
              path: "/model/concepts",
              label: t.modelConcepts,
              matchPaths: ["/model/concept"],
            },
            { path: "/model/metrics", label: t.modelMetrics },
            { path: "/model/overrides", label: t.modelOverrides },
            // 知识列表页后续接线。
          ],
        },
        {
          items: [
            {
              path: "/model/effective",
              label: t.navigationEffective,
              exactPaths: ["/effective"],
            },
            { path: "/model/schema", label: t.navigationOntologySchema },
          ],
        },
      ];
    }
    if (activeGroup === "documents") {
      return [
        {
          title: t.zoneDocuments,
          items: [
            {
              path: "/documents",
              label: t.navigationDocuments,
              matchPaths: ["/knowledge"],
            },
            {
              path: "/migration-records",
              label: t.navigationMigrationRecords,
            },
          ],
        },
      ];
    }
    if (activeGroup === "datasource") {
      return [
        {
          title: t.zoneDatasource,
          items: [
            { path: "/datasource", label: t.navigationDatasource },
            { path: "/source", label: t.source },
          ],
        },
      ];
    }
    if (activeGroup === "inbox") {
      const governanceItems: SubNavItem[] = [
        {
          path: "/inbox",
          label: t.governanceInbox,
          matchPaths: ["/corrections", "/knowledge-gaps"],
        },
        { path: "/migration", label: t.navigationMigration },
        ...(canBuild ? [{ path: "/builds", label: t.builds }] : []),
        { path: "/search", label: t.searchDebug },
        { path: "/historical-tickets", label: t.historicalTicketsTab },
        ...(canEditKnowledge || canReviewCorrections
          ? [{ path: "/evaluations", label: t.evalQuestionsTab }]
          : []),
        ...(canManageEvolution
          ? [{ path: "/evolution", label: t.evolutionTitle }]
          : []),
        ...(canManageDiscovery
          ? [{ path: "/discovery", label: t.discoveryTitle }]
          : []),
      ];
      return [
        {
          title: t.sidebarGovernance,
          items: governanceItems,
        },
      ];
    }
    if (activeGroup === "projects") {
      return [
        {
          title: t.projectManagement,
          items: [{ path: "/projects", label: t.sidebarProjects }],
        },
      ];
    }
    if (activeGroup === "settings") {
      const platformItems: SubNavItem[] = [
        ...(canManagePlatform
          ? [
              { path: "/platform", label: t.platformSettings },
              { path: "/plugins", label: t.plugins },
              { path: "/skills", label: t.skills },
            ]
          : []),
        ...(canManageUsers
          ? [{ path: "/users", label: t.usersManagement }]
          : []),
        ...(canManagePlatform
          ? [{ path: "/status", label: t.statusPage }]
          : []),
      ];
      return [
        ...(canManagePlatform
          ? [
              {
                title: t.settingsGroupAgents,
                items: [
                  {
                    path: "/agents",
                    label: t.agentSettings,
                    matchPaths: ["/agents", "/agent-settings", "/config"],
                  },
                  { path: "/providers", label: t.providersSettingsNav },
                  { path: "/agent-runners", label: t.agentRunnersNav },
                ],
              },
            ]
          : []),
        ...(platformItems.length > 0
          ? [{ title: t.settingsGroupPlatform, items: platformItems }]
          : []),
        {
          title: t.settingsGroupPersonal,
          items: [
            { path: "/personal-settings", label: t.personalSettings },
            { path: "/mcp-access", label: t.mcpAccess },
          ],
        },
      ];
    }
    return [];
  })();

  const activeGroupLabel =
    [...topRailItems, ...bottomRailItems].find(
      (item) => item.id === activeGroup,
    )?.label ?? settingsItem.label;
  const activePageLabel = (() => {
    if (isChat) return t.chat;
    if (activeGroup === "datasource" && path !== "/source")
      return t.navigationDatasource;
    for (const group of middleGroups) {
      for (const item of group.items) {
        if (
          (item.path === "/model"
            ? path === "/model"
            : pathMatches(path, item.path)) ||
          item.exactPaths?.includes(path) ||
          item.matchPaths?.some((match) => pathMatches(path, match))
        ) {
          return item.label;
        }
      }
    }
    return (
      [...topRailItems, ...bottomRailItems].find(
        (item) => item.id === activeGroup,
      )?.label ?? t.statusPage
    );
  })();

  const scopedGeneration =
    generation?.project === activeProject ? generation : null;
  const generationName = scopedGeneration?.name ?? "";
  const shortGeneration = generationName
    ? generationName.length > 8
      ? `…${generationName.slice(-8)}`
      : generationName
    : "—";
  const generationTime = formatGenerationTime(scopedGeneration?.createdAt);
  const generationLabel = generationTime
    ? `${shortGeneration} · ${generationTime}`
    : shortGeneration;
  const conversationId = conversationIdFromPath(path);
  const isFill = isFillRoute(route);

  /*
   * Keep the remaining derived values below in sync with the route table.
   * The old nested activeGroup/middleGroups branches were intentionally
   * replaced here so new deep links cannot silently fall through to status.
   */
  void projectMember;
  void canManageProject;

  const content = (
    <AppContent
      path={path}
      token={token}
      messages={t}
      lang={lang}
      role={role}
      health={health}
      refresh={refresh}
      correctionProposalId={correctionProposalId}
      correctionDestination={correctionDestination}
      navigate={navigate}
      navigateToKnowledge={navigateToKnowledge}
      navigateChat={navigateChat}
      project={globalProject}
      onProjectChange={changeGlobalProject}
      generation={generationName}
      projectType={currentProject?.type}
      knowledgeProject={knowledgeProject}
      knowledgeRef={knowledgeRef}
      knowledgeFocus={knowledgeFocus}
      knowledgeField={routeRef?.field}
      knowledgeFrom={knowledgeParams.get("from") ?? undefined}
      originHref={originHref}
      originConversation={originConversation}
      originTurn={originTurn}
      setPendingConceptQuestion={setPendingConceptQuestion}
      changeLanguage={changeLanguage}
      setDtbConfigured={setDtbConfigured}
      authMethod={authMethod}
      canViewProjects={canViewProjects}
      canManageProject={canManageProject}
      canReviewCorrections={canReviewCorrections}
      canEditKnowledge={canEditKnowledge}
      canManageEvolution={canManageEvolution}
      canManageDiscovery={canManageDiscovery}
      canManagePlatform={canManagePlatform}
      canBuild={canBuild}
      canManageUsers={canManageUsers}
      canCreateProject={canCreateProject}
      canProjectLifecycle={canProjectLifecycle}
      projectAdmin={projectAdmin}
      canManageDatasource={
        hasProjectPerm("datasource.manage") &&
        currentProject?.status !== "archived"
      }
    />
  );

  return (
    <ThemeProvider dark={isDark}>
      <main className="app-shell">
        {!shareId && error && (
          <Alert
            type="error"
            title={error === "invalid" ? t.invalid : t.error}
          />
        )}
        {shareId ? (
          <SharedConversationPage
            shareId={shareId}
            messages={t}
            language={lang}
            isDark={isDark}
            loggedIn={loggedIn}
            onChangeLanguage={changeLanguage}
            onToggleTheme={toggleTheme}
            onBackToWorkbench={() => navigate("/chat")}
          />
        ) : !loggedIn ? (
          <div className="login">
            <div className="side-brand">
              semantica<span className="brand-slash">/</span>workbench
            </div>
            <Typography.Title level={2}>{t.title}</Typography.Title>
            <Space wrap>
              <LanguageSwitcher language={lang} onChange={changeLanguage} />
            </Space>
            <Login
              messages={t}
              onLogin={(value) => void authenticate(value)}
              callbackLoading={dingtalkCallbackLoading}
              callbackError={dingtalkCallbackError}
            />
          </div>
        ) : (
          <div className="workspace">
            {narrow && !drawerOpen && (
              <div className="mobile-topbar">
                <Button
                  type="text"
                  className="mobile-nav-toggle"
                  aria-label={t.openNavigation}
                  title={t.openNavigation}
                  icon={<MenuUnfoldOutlined />}
                  onClick={() => setDrawerOpen(true)}
                />
                <span className="mobile-brand">Semantica</span>
                <span className="mobile-crumb">{activePageLabel}</span>
              </div>
            )}
            {narrow && drawerOpen && (
              <button
                type="button"
                className="sidebar-scrim"
                aria-label={t.closeNavigation}
                onClick={() => setDrawerOpen(false)}
              />
            )}
            <SideNavigation
              messages={t}
              narrow={narrow}
              drawerOpen={drawerOpen}
              navigationExpanded={navigationExpanded}
              middleExpanded={middleExpanded}
              activeGroup={activeGroup}
              activeGroupLabel={activeGroupLabel}
              railItems={topRailItems}
              bottomRailItems={bottomRailItems}
              isChat={isChat}
              setNewTarget={setNewTarget}
              setSessionTarget={setSessionTarget}
              path={path}
              middleGroups={middleGroups}
              onNavigate={navigate}
              onCloseDrawer={() => setDrawerOpen(false)}
              personalOpen={personalOpen}
              setPersonalOpen={setPersonalOpen}
              userName={userName}
              role={role}
              isDark={isDark}
              language={lang}
              onToggleTheme={toggleTheme}
              onChangeLanguage={changeLanguage}
              onRefresh={() => {
                void refresh();
                setRefreshKey((value) => value + 1);
              }}
              onLogout={logout}
            />

            <div className="workspace-content">
              <header className="workbench-topbar">
                <div className="workbench-topbar-left">
                  {!narrow && (
                    <Button
                      type="text"
                      size="small"
                      className="nav-toggle"
                      aria-label={
                        middleExpanded
                          ? t.collapseNavigation
                          : t.expandNavigation
                      }
                      title={
                        middleExpanded
                          ? t.collapseNavigation
                          : t.expandNavigation
                      }
                      onClick={toggleNavigation}
                    >
                      {middleExpanded ? (
                        <MenuFoldOutlined />
                      ) : (
                        <MenuUnfoldOutlined />
                      )}
                    </Button>
                  )}
                  <nav className="workbench-crumb" aria-label={t.breadcrumb}>
                    <span>{activeGroupLabel}</span>
                    <span className="workbench-crumb-sep" aria-hidden="true">
                      {" / "}
                    </span>
                    <strong>{activePageLabel}</strong>
                  </nav>
                </div>
                <div className="workbench-topbar-right">
                  {canViewProjects && (
                    <ProjectSelector
                      token={token}
                      value={globalProject}
                      onChange={setGlobalProject}
                      messages={t}
                      ariaLabel={t.currentProject}
                      includeMemberProjects
                      includeArchived={
                        path === "/evolution" || path === "/discovery"
                      }
                      compact
                    />
                  )}
                </div>
              </header>

              <div
                className={`page-content${isChat ? " page-content--chat" : ""}${
                  isFill ? " page-content--fill" : ""
                }`}
              >
                <div className="chat-page-host" hidden={!isChat}>
                  <ChatPage
                    token={token}
                    role={role}
                    messages={t}
                    language={lang}
                    onChangeLanguage={changeLanguage}
                    refreshKey={refreshKey}
                    active={isChat}
                    sessionTarget={sessionTarget}
                    newTarget={newTarget}
                    initialConversationId={conversationId}
                    initialTurnAnchor={chatHash.slice(1)}
                    onNavigateChat={navigateChat}
                    pendingConceptQuestion={pendingConceptQuestion}
                    onConsumeConceptQuestion={() =>
                      setPendingConceptQuestion(null)
                    }
                    onNavigateKnowledge={navigateToKnowledge}
                    onNavigatePersonalSettings={() =>
                      navigate("/personal-settings")
                    }
                  />
                </div>
                {!isChat &&
                  (isFill ? (
                    <div className="page-fill">{content}</div>
                  ) : (
                    content
                  ))}
              </div>

              {role === "admin" && (
                <footer className="status-bar">
                  {Object.entries(health || {}).map(([name, value]) => (
                    <span className="status-item" key={name}>
                      <span
                        className={`status-dot ${value.status === "up" ? "" : "down"}`}
                      />
                      <span>
                        {name}: {t[value.status]} · {value.elapsed_ms} ms
                      </span>
                    </span>
                  ))}
                  <span
                    className="status-item"
                    title={generationName || undefined}
                  >
                    <span
                      className={`status-dot ${generationName ? "" : "unknown"}`}
                    />
                    <span>
                      {t.generationCurrent}:{" "}
                      <span className="mono">{generationLabel}</span>
                    </span>
                  </span>
                  <span className="status-item is-muted">
                    <span
                      className={`status-dot ${
                        dtbConfigured === null
                          ? "unknown"
                          : dtbConfigured
                            ? ""
                            : "down"
                      }`}
                    />
                    <span>
                      {t.dtbToken}:{" "}
                      {dtbConfigured === null
                        ? "—"
                        : dtbConfigured
                          ? t.providerConfigured
                          : t.providerNotConfigured}
                    </span>
                  </span>
                </footer>
              )}
            </div>
          </div>
        )}
      </main>
    </ThemeProvider>
  );
}
