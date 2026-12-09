import { Button } from "antd";
import {
  LogoutOutlined,
  MenuFoldOutlined,
  UserOutlined,
} from "@ant-design/icons";
import type { Messages } from "../i18n";
import { pathMatches } from "./helpers";
import type { PrimaryGroupId, RailItem, SubNavGroup } from "./types";

export function SideNavigation({
  messages: t,
  narrow,
  drawerOpen,
  navigationExpanded,
  middleExpanded,
  activeGroup,
  activeGroupLabel,
  railItems,
  bottomRailItems,
  isChat,
  setNewTarget,
  setSessionTarget,
  path,
  middleGroups,
  onNavigate,
  onCloseDrawer,
  personalOpen,
  setPersonalOpen,
  userName,
  role,
  isDark,
  language,
  onToggleTheme,
  onChangeLanguage,
  onRefresh,
  onLogout,
}: {
  messages: Messages;
  narrow: boolean;
  drawerOpen: boolean;
  navigationExpanded: boolean;
  middleExpanded: boolean;
  activeGroup: PrimaryGroupId;
  activeGroupLabel: string;
  railItems: RailItem[];
  bottomRailItems: RailItem[];
  isChat: boolean;
  setNewTarget: (node: HTMLDivElement | null) => void;
  setSessionTarget: (node: HTMLDivElement | null) => void;
  path: string;
  middleGroups: SubNavGroup[];
  onNavigate: (path: string) => void;
  onCloseDrawer: () => void;
  personalOpen: boolean;
  setPersonalOpen: (open: boolean | ((current: boolean) => boolean)) => void;
  userName: string;
  role: string;
  isDark: boolean;
  language: "zh" | "en";
  onToggleTheme: () => void;
  onChangeLanguage: () => void;
  onRefresh: () => void;
  onLogout: () => void;
}) {
  return (
    <div
      className={`side-nav ${navigationExpanded ? "expanded" : ""}${
        narrow
          ? ` side-nav--drawer${drawerOpen ? " side-nav--drawer-open" : ""}`
          : ""
      }`}
      aria-hidden={narrow && !drawerOpen ? true : undefined}
    >
      <aside className="primary-rail" aria-label={t.primaryNavigation}>
        <div className="rail-logo" title="Semantica">
          S
        </div>
        <div className="rail-items">
          {railItems.map((item) => (
            <a
              key={item.id}
              className={`nav-item rail-item${
                item.tone ? ` rail-item--${item.tone}` : ""
              }`}
              href={item.path}
              aria-current={activeGroup === item.id ? "page" : undefined}
              aria-disabled={item.disabledReason ? true : undefined}
              title={item.disabledReason ?? item.label}
              onClick={(event) => {
                event.preventDefault();
                if (item.disabledReason) return;
                onNavigate(item.path);
              }}
            >
              <span className="rail-icon" aria-hidden="true">
                {item.icon}
              </span>
              <span className="rail-label">{item.label}</span>
            </a>
          ))}
        </div>
        <div className="rail-bottom">
          {bottomRailItems.map((item) => (
            <a
              key={item.id}
              className={`nav-item rail-item${
                item.tone ? ` rail-item--${item.tone}` : ""
              }`}
              href={item.path}
              aria-current={activeGroup === item.id ? "page" : undefined}
              aria-disabled={item.disabledReason ? true : undefined}
              title={item.disabledReason ?? item.label}
              onClick={(event) => {
                event.preventDefault();
                if (item.disabledReason) return;
                onNavigate(item.path);
              }}
            >
              <span className="rail-icon" aria-hidden="true">
                {item.icon}
              </span>
              <span className="rail-label">{item.label}</span>
            </a>
          ))}
          <div className="personal-menu">
            {personalOpen && (
              <div className="account-popover">
                <div className="account-popover-head">
                  <span className="account-name">
                    {userName}
                    <small>{role}</small>
                  </span>
                </div>
                <a
                  className="nav-item"
                  href="/personal-settings"
                  aria-current={
                    path === "/personal-settings" ? "page" : undefined
                  }
                  title={t.personalSettings}
                  onClick={(event) => {
                    event.preventDefault();
                    onNavigate("/personal-settings");
                  }}
                >
                  <span aria-hidden="true">
                    <UserOutlined />
                  </span>
                  <span>{t.personalSettings}</span>
                </a>
                <Button
                  type="text"
                  className="nav-item"
                  onClick={onToggleTheme}
                >
                  {isDark ? t.themeSwitchLight : t.themeSwitchDark}
                </Button>
                <Button
                  type="text"
                  className="nav-item"
                  onClick={onChangeLanguage}
                >
                  {language === "zh" ? "English" : "中文"}
                </Button>
                <Button type="text" className="nav-item" onClick={onRefresh}>
                  {t.refresh}
                </Button>
                <Button
                  type="text"
                  className="nav-item"
                  aria-label={t.logout}
                  title={t.logout}
                  icon={<LogoutOutlined />}
                  onClick={onLogout}
                >
                  {t.logout}
                </Button>
              </div>
            )}
            <Button
              type="text"
              className="nav-item account-toggle"
              icon={<UserOutlined />}
              title={t.accountMenu}
              aria-label={t.accountMenu}
              aria-expanded={personalOpen}
              onClick={() => setPersonalOpen((value) => !value)}
            />
          </div>
        </div>
      </aside>

      <aside
        className={`context-pane${
          !narrow && !middleExpanded ? " context-pane--collapsed" : ""
        }`}
        aria-label={t.contextNavigation}
      >
        <div className="context-pane-head">
          <div className="context-pane-heading">
            <h2 className="context-pane-title">{activeGroupLabel}</h2>
            <span className="context-pane-subtitle">{t.workspaceSubtitle}</span>
          </div>
          {narrow && (
            <Button
              type="text"
              size="small"
              className="nav-toggle"
              aria-label={t.collapseNavigation}
              title={t.collapseNavigation}
              onClick={onCloseDrawer}
            >
              <MenuFoldOutlined />
            </Button>
          )}
        </div>
        <div className="context-pane-body">
          <div
            ref={setNewTarget}
            className="context-new-chat"
            hidden={!isChat}
          />
          <div
            ref={setSessionTarget}
            className="sidebar-sessions"
            hidden={!isChat}
          />
          {!isChat && (
            <nav className="context-subnav" aria-label={t.navigation}>
              {middleGroups.map((group, groupIndex) => {
                const Wrapper = group.collapsible ? "details" : "div";
                return (
                  <div
                    key={group.title ?? groupIndex}
                    className="context-nav-group"
                  >
                    <Wrapper>
                      {group.collapsible ? (
                        <summary className="context-group-label">
                          {group.title}
                        </summary>
                      ) : (
                        group.title && (
                          <div className="context-group-label">
                            {group.title}
                          </div>
                        )
                      )}
                      {group.items.map((item) => {
                        const active =
                          (item.path === "/model"
                            ? path === "/model"
                            : pathMatches(path, item.path)) ||
                          Boolean(item.exactPaths?.includes(path)) ||
                          Boolean(
                            item.matchPaths?.some((match) =>
                              pathMatches(path, match),
                            ),
                          );
                        return (
                          <a
                            key={item.path}
                            href={item.path}
                            className="context-nav-link"
                            aria-current={active ? "page" : undefined}
                            onClick={(event) => {
                              event.preventDefault();
                              onNavigate(item.path);
                            }}
                          >
                            {item.label}
                          </a>
                        );
                      })}
                    </Wrapper>
                  </div>
                );
              })}
            </nav>
          )}
        </div>
      </aside>
    </div>
  );
}
