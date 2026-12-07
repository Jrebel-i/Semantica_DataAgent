import { useCallback, useEffect, useState } from "react";
import {
  Alert,
  Button,
  Checkbox,
  Input,
  Modal,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
  Typography,
} from "antd";
import type { components } from "./api";
import type { Messages } from "./i18n";
import { TableScroll } from "./TableScroll";
import { copyText } from "./chat/sse";

type UserRow = components["schemas"]["AdminUserView"];
type UserIssued = components["schemas"]["AdminUserIssued"];
type ProjectRow = components["schemas"]["ProjectView"];
type RoleRow = components["schemas"]["RoleView"];
type PermissionPointRow = components["schemas"]["PermissionPointView"];
type McpToolRow = components["schemas"]["McpToolView"];
type Membership = { project_id: string; role: "admin" | "member" };

function localTime(value: string | null) {
  return value ? new Date(value).toLocaleString() : "";
}

async function readErrorDetail(
  response: Response,
  fallback: string,
): Promise<string> {
  try {
    const body = (await response.json()) as {
      detail?: string | { message?: string };
    };
    if (typeof body.detail === "string" && body.detail) return body.detail;
    if (
      body.detail &&
      typeof body.detail === "object" &&
      typeof body.detail.message === "string"
    ) {
      return body.detail.message;
    }
  } catch {
    // ignore
  }
  return fallback;
}

export function UsersPage({
  token,
  messages: t,
}: {
  token: string;
  messages: Messages;
}) {
  const [rows, setRows] = useState<UserRow[]>([]);
  const [projects, setProjects] = useState<ProjectRow[]>([]);
  const [platformRoles, setPlatformRoles] = useState<RoleRow[]>([]);
  const [projectRoles, setProjectRoles] = useState<RoleRow[]>([]);
  const [allRoles, setAllRoles] = useState<RoleRow[]>([]);
  const [permissionCatalog, setPermissionCatalog] = useState<
    PermissionPointRow[]
  >([]);
  const [mcpToolCatalog, setMcpToolCatalog] = useState<McpToolRow[]>([]);
  const [roleManageError, setRoleManageError] = useState("");
  const [roleEditorOpen, setRoleEditorOpen] = useState(false);
  const [editingRole, setEditingRole] = useState<RoleRow | null>(null);
  const [roleFormName, setRoleFormName] = useState("");
  const [roleFormScope, setRoleFormScope] = useState<"platform" | "project">(
    "project",
  );
  const [roleFormDelegatable, setRoleFormDelegatable] = useState(false);
  const [roleFormPermissions, setRoleFormPermissions] = useState<string[]>([]);
  const [roleFormMcpTools, setRoleFormMcpTools] = useState<string[]>([]);
  const [roleFormBusy, setRoleFormBusy] = useState(false);
  const [roleFormError, setRoleFormError] = useState("");
  const [bindingProjectId, setBindingProjectId] = useState<string>();
  const [bindingRoleIds, setBindingRoleIds] = useState<string[]>([]);
  const [bindingBusy, setBindingBusy] = useState(false);
  const [error, setError] = useState("");

  // Create user modal
  const [createOpen, setCreateOpen] = useState(false);
  const [name, setName] = useState("");
  const [role, setRole] = useState<UserRow["role"]>("user");
  const [memberships, setMemberships] = useState<Membership[]>([]);

  // One-time plaintext display modal (shared by create, reset, restore)
  const [issuedToken, setIssuedToken] = useState("");
  const [issuedTitle, setIssuedTitle] = useState("");
  const [issuedCopyNotice, setIssuedCopyNotice] = useState("");
  const [issuedCopyError, setIssuedCopyError] = useState("");

  // Disable modal
  const [disableTarget, setDisableTarget] = useState<UserRow | null>(null);

  // Reset token modal (optimistic version)
  const [resetTarget, setResetTarget] = useState<UserRow | null>(null);
  const [resetVersion, setResetVersion] = useState(1);
  const [resetConflict, setResetConflict] = useState(false);
  const [resetError, setResetError] = useState("");

  // Restore modal (optimistic version)
  const [restoreTarget, setRestoreTarget] = useState<UserRow | null>(null);
  const [restoreVersion, setRestoreVersion] = useState(1);
  const [restoreError, setRestoreError] = useState("");

  // Platform roles modal
  const [rolesTarget, setRolesTarget] = useState<UserRow | null>(null);
  const [selectedRoleIds, setSelectedRoleIds] = useState<string[]>([]);
  const [rolesError, setRolesError] = useState("");

  const authHeaders = { Authorization: `Bearer ${token}` };

  useEffect(() => {
    setIssuedCopyNotice("");
    setIssuedCopyError("");
  }, [issuedToken]);

  const refresh = useCallback(async () => {
    try {
      const response = await fetch("/api/v1/admin/users", {
        headers: authHeaders,
      });
      if (!response.ok) throw new Error();
      setRows((await response.json()) as UserRow[]);
      setError("");
    } catch {
      setError(t.userError);
    }
  }, [token, t.userError]);

  const loadAux = useCallback(async () => {
    try {
      const [projRes, roleRes] = await Promise.all([
        fetch("/api/v1/projects", { headers: authHeaders }),
        fetch("/api/v1/admin/roles", { headers: authHeaders }),
      ]);
      if (projRes.ok) {
        setProjects((await projRes.json()) as ProjectRow[]);
      }
      if (roleRes.ok) {
        const catalog = (await roleRes.json()) as {
          roles?: RoleRow[];
          permissions?: PermissionPointRow[];
          mcp_tools?: McpToolRow[];
        };
        const rolesList = catalog.roles ?? [];
        setAllRoles(rolesList);
        setPermissionCatalog(catalog.permissions ?? []);
        setMcpToolCatalog(catalog.mcp_tools ?? []);
        setProjectRoles(
          rolesList.filter((item) => item.scope === "project"),
        );
        setPlatformRoles(
          rolesList.filter((item) => item.scope === "platform"),
        );
      }
    } catch {
      // ignore aux fetch errors
    }
  }, [token]);

  useEffect(() => {
    void refresh();
    void loadAux();
  }, [refresh, loadAux]);

  const projectName = (projectId: string) =>
    projects.find((project) => project.id === projectId)?.name ?? projectId;

  const selectProjects = (ids: string[]) =>
    setMemberships((current) =>
      ids.map(
        (id) =>
          current.find((item) => item.project_id === id) ?? {
            project_id: id,
            role: "member",
          },
      ),
    );

  const setProjectRole = (projectId: string, value: Membership["role"]) =>
    setMemberships((current) =>
      current.map((item) =>
        item.project_id === projectId ? { ...item, role: value } : item,
      ),
    );

  async function handleCreate() {
    try {
      const response = await fetch("/api/v1/admin/users", {
        method: "POST",
        headers: { ...authHeaders, "Content-Type": "application/json" },
        body: JSON.stringify({
          name,
          role,
          ...(role === "user" && memberships.length > 0
            ? { projects: memberships }
            : {}),
        }),
      });
      if (!response.ok) {
        setError(await readErrorDetail(response, t.userError));
        return;
      }
      const result = (await response.json()) as UserIssued;
      setCreateOpen(false);
      setIssuedTitle(t.createUser);
      setIssuedToken(result.token);
      setError("");
      void refresh();
    } catch {
      setError(t.userError);
    }
  }

  async function handleCopyIssuedToken() {
    setIssuedCopyNotice("");
    setIssuedCopyError("");
    try {
      const { verified } = await copyText(issuedToken);
      if (verified) setIssuedCopyNotice(t.agentProfileCopied);
      else setIssuedCopyError(t.copyUnverified);
    } catch {
      setIssuedCopyError(t.copyError);
    }
  }

  async function handleDisable() {
    if (!disableTarget) return;
    try {
      const response = await fetch(
        `/api/v1/admin/users/${disableTarget.id}/disable`,
        {
          method: "POST",
          headers: authHeaders,
        },
      );
      if (!response.ok) {
        setError(
          response.status === 409
            ? await readErrorDetail(response, t.lastAdmin)
            : await readErrorDetail(response, t.userError),
        );
        setDisableTarget(null);
        return;
      }
      setDisableTarget(null);
      setError("");
      void refresh();
    } catch {
      setError(t.userError);
    }
  }

  async function handleReset() {
    if (!resetTarget) return;
    try {
      const response = await fetch(
        `/api/v1/admin/users/${resetTarget.id}/reset-token`,
        {
          method: "POST",
          headers: { ...authHeaders, "Content-Type": "application/json" },
          body: JSON.stringify({ expected_credential_version: resetVersion }),
        },
      );
      if (response.status === 409) {
        setResetConflict(true);
        setResetError(t.versionConflictHint);
        return;
      }
      if (!response.ok) {
        setResetError(await readErrorDetail(response, t.userError));
        return;
      }
      const result = (await response.json()) as UserIssued;
      setResetTarget(null);
      setResetConflict(false);
      setResetError("");
      setIssuedTitle(t.resetToken);
      setIssuedToken(result.token);
      void refresh();
    } catch {
      setResetError(t.userError);
    }
  }

  async function refreshResetTargetVersion() {
    if (!resetTarget) return;
    try {
      const response = await fetch(`/api/v1/admin/users/${resetTarget.id}`, {
        headers: authHeaders,
      });
      if (!response.ok) throw new Error();
      const latest = (await response.json()) as UserRow;
      setResetTarget(latest);
      setResetVersion(latest.credential_version);
      setResetConflict(false);
      setResetError("");
      void refresh();
    } catch {
      setResetError(t.userError);
    }
  }

  async function handleRestore() {
    if (!restoreTarget) return;
    try {
      const response = await fetch(
        `/api/v1/admin/users/${restoreTarget.id}/restore`,
        {
          method: "POST",
          headers: { ...authHeaders, "Content-Type": "application/json" },
          body: JSON.stringify({
            expected_credential_version: restoreVersion,
          }),
        },
      );
      if (!response.ok) {
        setRestoreError(
          response.status === 409
            ? t.versionConflictHint
            : await readErrorDetail(response, t.userError),
        );
        return;
      }
      const result = (await response.json()) as UserIssued;
      setRestoreTarget(null);
      setRestoreError("");
      setIssuedTitle(t.restoreUser);
      setIssuedToken(result.token);
      void refresh();
    } catch {
      setRestoreError(t.userError);
    }
  }

  async function saveProjectBinding() {
    if (!rolesTarget || !bindingProjectId || bindingBusy) return;
    const target = rolesTarget;
    const url = `/api/v1/projects/${encodeURIComponent(bindingProjectId)}/members/${encodeURIComponent(target.id)}`;
    setBindingBusy(true);
    setRolesError("");
    try {
      const response = await fetch(url, {
        method: bindingRoleIds.length ? "PUT" : "DELETE",
        headers: { ...authHeaders, "Content-Type": "application/json" },
        body: bindingRoleIds.length
          ? JSON.stringify({ role_ids: bindingRoleIds })
          : undefined,
      });
      if (!response.ok) {
        setRolesError(await readErrorDetail(response, t.userError));
        return;
      }
      setRolesTarget(null);
      void refresh();
    } catch {
      setRolesError(t.userError);
    } finally {
      setBindingBusy(false);
    }
  }

  async function handleSavePlatformRoles() {
    if (!rolesTarget) return;
    try {
      const response = await fetch(
        `/api/v1/admin/users/${rolesTarget.id}/roles`,
        {
          method: "PUT",
          headers: { ...authHeaders, "Content-Type": "application/json" },
          body: JSON.stringify({ role_ids: selectedRoleIds }),
        },
      );
      if (!response.ok) {
        setRolesError(await readErrorDetail(response, t.userError));
        return;
      }
      setRolesTarget(null);
      setRolesError("");
      void refresh();
    } catch {
      setRolesError(t.userError);
    }
  }

  function openCreateRoleModal() {
    setEditingRole(null);
    setRoleFormName("");
    setRoleFormScope("project");
    setRoleFormDelegatable(false);
    setRoleFormPermissions([]);
    setRoleFormMcpTools([]);
    setRoleFormError("");
    setRoleEditorOpen(true);
  }

  function openEditRoleModal(targetRole: RoleRow) {
    setEditingRole(targetRole);
    setRoleFormName(targetRole.name);
    setRoleFormScope(targetRole.scope);
    setRoleFormDelegatable(targetRole.delegatable);
    setRoleFormPermissions(targetRole.permissions ?? []);
    setRoleFormMcpTools(targetRole.mcp_tools ?? []);
    setRoleFormError("");
    setRoleEditorOpen(true);
  }

  async function handleSaveRole() {
    if (!roleFormName.trim() || roleFormBusy) return;
    setRoleFormBusy(true);
    setRoleFormError("");
    try {
      const url = editingRole
        ? `/api/v1/admin/roles/${editingRole.id}`
        : "/api/v1/admin/roles";
      const method = editingRole ? "PATCH" : "POST";
      const payload = editingRole
        ? {
            name: roleFormName.trim(),
            delegatable:
              roleFormScope === "project" ? roleFormDelegatable : undefined,
            permissions: roleFormPermissions,
            mcp_tools: roleFormMcpTools,
          }
        : {
            name: roleFormName.trim(),
            scope: roleFormScope,
            delegatable:
              roleFormScope === "project" ? roleFormDelegatable : false,
            permissions: roleFormPermissions,
            mcp_tools: roleFormMcpTools,
          };
      const response = await fetch(url, {
        method,
        headers: { ...authHeaders, "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!response.ok) {
        setRoleFormError(await readErrorDetail(response, t.userError));
        return;
      }
      setRoleEditorOpen(false);
      await loadAux();
    } catch {
      setRoleFormError(t.userError);
    } finally {
      setRoleFormBusy(false);
    }
  }

  async function handleDeleteRole(roleId: string) {
    setRoleManageError("");
    try {
      const response = await fetch(`/api/v1/admin/roles/${roleId}`, {
        method: "DELETE",
        headers: authHeaders,
      });
      if (!response.ok) {
        setRoleManageError(await readErrorDetail(response, t.userError));
        return;
      }
      await loadAux();
    } catch {
      setRoleManageError(t.userError);
    }
  }

  return (
    <section className="stack admin-page">
      <div className="page-header">
        <div>
          <h1 className="page-title">{t.usersManagement}</h1>
          <p className="page-subtitle">{t.usersHint}</p>
        </div>
        <div className="page-actions">
          <Button
            autoInsertSpace={false}
            type="primary"
            onClick={() => {
              setCreateOpen(true);
              setName("");
              setRole("user");
              setMemberships([]);
              setError("");
            }}
          >
            {t.createUser}
          </Button>
        </div>
      </div>

      {error && <Alert type="error" title={error} />}

      <div className="card section-card">
        <TableScroll label={t.usersManagement}>
          <Table
            rowKey="id"
            dataSource={rows}
            pagination={false}
            columns={[
              { title: t.name, dataIndex: "name" },
              {
                title: t.role,
                render: (_, row) =>
                  row.role === "admin" ? t.roleAdmin : t.roleUser,
              },
              {
                title: t.status,
                render: (_, row) =>
                  row.status === "disabled" ? (
                    <Tag color="red">{t.disabledStatus}</Tag>
                  ) : (
                    <Tag color="green">{t.active}</Tag>
                  ),
              },
              {
                title: t.credentialVersion,
                render: (_, row) => `v${row.credential_version}`,
              },
              {
                title: t.tokenProjects,
                render: (_, row) =>
                  row.projects && row.projects.length > 0 ? (
                    <Space wrap>
                      {row.projects.map((item) => (
                        <Tag key={item.project_id}>
                          {projectName(item.project_id)} ·{" "}
                          {item.role === "admin"
                            ? t.projectAdminRole
                            : t.projectMemberRole}
                        </Tag>
                      ))}
                    </Space>
                  ) : (
                    t.noProjectMembership
                  ),
              },
              {
                title: t.lastUsed,
                render: (_, row) =>
                  row.last_used_at ? localTime(row.last_used_at) : t.never,
              },
              {
                title: t.actions,
                render: (_, row) => (
                  <Space wrap>
                    {row.status === "active" ? (
                      <>
                        <Button
                          autoInsertSpace={false}
                          onClick={() => {
                            setResetTarget(row);
                            setResetVersion(row.credential_version);
                            setResetConflict(false);
                            setResetError("");
                          }}
                        >
                          {t.resetToken}
                        </Button>
                        <Button
                          autoInsertSpace={false}
                          danger
                          onClick={() => setDisableTarget(row)}
                        >
                          {t.disableUser}
                        </Button>
                      </>
                    ) : (
                      <Button
                        autoInsertSpace={false}
                        type="primary"
                        onClick={() => {
                          setRestoreTarget(row);
                          setRestoreVersion(row.credential_version);
                          setRestoreError("");
                        }}
                      >
                        {t.restoreUser}
                      </Button>
                    )}
                    <Button
                      autoInsertSpace={false}
                      onClick={() => {
                        setRolesTarget(row);
                        setBindingProjectId(undefined);
                        setBindingRoleIds([]);
                        setSelectedRoleIds(
                          row.platform_role_ids ??
                            (row.role === "admin" ? ["platform_admin"] : []),
                        );
                        setRolesError("");
                      }}
                    >
                      {t.platformRoles}
                    </Button>
                  </Space>
                ),
              },
            ]}
          />
        </TableScroll>
      </div>

      {createOpen && (
        <Modal
          destroyOnHidden
          open
          title={t.createUser}
          onCancel={() => setCreateOpen(false)}
          footer={null}
        >
          <Space orientation="vertical" style={{ width: "100%" }}>
            <Typography.Text>{t.name}</Typography.Text>
            <Input
              aria-label={t.name}
              required
              maxLength={200}
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
            <Typography.Text>{t.role}</Typography.Text>
            <Select
              aria-label={t.role}
              style={{ width: "100%" }}
              value={role}
              onChange={setRole}
              options={[
                { value: "user", label: t.roleUser },
                { value: "admin", label: t.roleAdmin },
              ]}
            />
            {role === "user" && (
              <>
                <Typography.Text>{t.tokenProjects}</Typography.Text>
                <Select
                  mode="multiple"
                  aria-label={t.selectProjects}
                  placeholder={t.selectProjects}
                  style={{ width: "100%" }}
                  value={memberships.map((item) => item.project_id)}
                  onChange={selectProjects}
                  optionFilterProp="label"
                  options={projects.map((project) => ({
                    value: project.id,
                    label: project.name,
                  }))}
                />
                {memberships.map((item) => (
                  <Space key={item.project_id} wrap>
                    <span>{projectName(item.project_id)}</span>
                    <Select
                      aria-label={`${t.selectProjectRole}: ${projectName(item.project_id)}`}
                      value={item.role}
                      onChange={(value) =>
                        setProjectRole(item.project_id, value)
                      }
                      options={[
                        { value: "member", label: t.projectMemberRole },
                        { value: "admin", label: t.projectAdminRole },
                      ]}
                    />
                  </Space>
                ))}
              </>
            )}
            <Space>
              <Button
                autoInsertSpace={false}
                type="primary"
                onClick={() => void handleCreate()}
              >
                {t.create}
              </Button>
              <Button
                autoInsertSpace={false}
                onClick={() => setCreateOpen(false)}
              >
                {t.close}
              </Button>
            </Space>
          </Space>
        </Modal>
      )}

      {issuedToken && (
        <Modal
          destroyOnHidden
          open
          title={issuedTitle}
          onCancel={() => setIssuedToken("")}
          footer={null}
        >
          <Space orientation="vertical">
            <Typography.Text>{t.once}</Typography.Text>
            <Typography.Text code>{issuedToken}</Typography.Text>
            {issuedCopyNotice && (
              <Typography.Text type="success" role="status">
                {issuedCopyNotice}
              </Typography.Text>
            )}
            {issuedCopyError && (
              <Typography.Text
                type={
                  issuedCopyError === t.copyUnverified ? "warning" : "danger"
                }
                role="status"
              >
                {issuedCopyError}
              </Typography.Text>
            )}
            <Space>
              <Button
                autoInsertSpace={false}
                onClick={() => void handleCopyIssuedToken()}
              >
                {t.copy}
              </Button>
              <Button
                autoInsertSpace={false}
                onClick={() => setIssuedToken("")}
              >
                {t.close}
              </Button>
            </Space>
          </Space>
        </Modal>
      )}

      {disableTarget !== null && (
        <Modal
          destroyOnHidden
          open
          title={t.confirmDisableUser}
          onCancel={() => setDisableTarget(null)}
          footer={[
            <Button
              autoInsertSpace={false}
              key="cancel"
              onClick={() => setDisableTarget(null)}
            >
              {t.cancel}
            </Button>,
            <Button
              autoInsertSpace={false}
              key="confirm"
              danger
              type="primary"
              onClick={() => void handleDisable()}
            >
              {t.confirmDisableUser}
            </Button>,
          ]}
        >
          <p>{`${t.confirmDisableUser}: ${disableTarget.name}`}</p>
        </Modal>
      )}

      {resetTarget !== null && (
        <Modal
          destroyOnHidden
          open
          title={t.confirmResetToken}
          onCancel={() => setResetTarget(null)}
          footer={[
            <Button
              autoInsertSpace={false}
              key="cancel"
              onClick={() => setResetTarget(null)}
            >
              {t.cancel}
            </Button>,
            ...(resetConflict
              ? [
                  <Button
                    autoInsertSpace={false}
                    key="refresh"
                    onClick={() => void refreshResetTargetVersion()}
                  >
                    {t.refreshLatestVersion}
                  </Button>,
                ]
              : []),
            <Button
              autoInsertSpace={false}
              key="confirm"
              type="primary"
              onClick={() => void handleReset()}
            >
              {t.confirmResetToken}
            </Button>,
          ]}
        >
          <Space orientation="vertical" style={{ width: "100%" }}>
            <p>{`${resetTarget.name} (${t.credentialVersion}: v${resetVersion})`}</p>
            <p className="field-hint">{t.confirmResetTokenHint}</p>
            {resetError && <Alert type="error" title={resetError} />}
          </Space>
        </Modal>
      )}

      {restoreTarget !== null && (
        <Modal
          destroyOnHidden
          open
          title={t.confirmRestoreUser}
          onCancel={() => setRestoreTarget(null)}
          footer={[
            <Button
              autoInsertSpace={false}
              key="cancel"
              onClick={() => setRestoreTarget(null)}
            >
              {t.cancel}
            </Button>,
            <Button
              autoInsertSpace={false}
              key="confirm"
              type="primary"
              onClick={() => void handleRestore()}
            >
              {t.confirmRestoreUser}
            </Button>,
          ]}
        >
          <Space orientation="vertical" style={{ width: "100%" }}>
            <p>{`${restoreTarget.name} (${t.credentialVersion}: v${restoreVersion})`}</p>
            {restoreError && <Alert type="error" title={restoreError} />}
          </Space>
        </Modal>
      )}

      {rolesTarget !== null && (
        <Modal
          destroyOnHidden
          open
          title={`${t.platformRoles}: ${rolesTarget.name}`}
          onCancel={() => setRolesTarget(null)}
          footer={[
            <Button
              autoInsertSpace={false}
              key="cancel"
              onClick={() => setRolesTarget(null)}
            >
              {t.cancel}
            </Button>,
            <Button
              autoInsertSpace={false}
              key="save"
              disabled={bindingBusy}
              type="primary"
              onClick={() => void handleSavePlatformRoles()}
            >
              {t.save}
            </Button>,
          ]}
        >
          <Space orientation="vertical" style={{ width: "100%" }}>
            {rolesError && <Alert type="error" title={rolesError} />}
            <Select
              mode="multiple"
              aria-label={t.platformRoles}
              style={{ width: "100%" }}
              value={selectedRoleIds}
              onChange={setSelectedRoleIds}
              options={platformRoles.map((item) => ({
                value: item.id,
                label: `${item.name} (${item.id})`,
              }))}
            />
            {rolesTarget.role !== "admin" &&
              Array.isArray(rolesTarget.project_bindings) && (
                <>
                  <Typography.Text>{t.tokenProjects}</Typography.Text>
                  <Select
                    aria-label={t.selectProjects}
                    placeholder={t.selectProjects}
                    style={{ width: "100%" }}
                    value={bindingProjectId}
                    disabled={bindingBusy}
                    options={projects
                      .filter((project) => project.status === "active")
                      .map((project) => ({
                        value: project.id,
                        label: project.name,
                      }))}
                    onChange={(id) => {
                      setBindingProjectId(id);
                      setBindingRoleIds(
                        rolesTarget.project_bindings.find(
                          (item) => item.project_id === id,
                        )?.role_ids ?? [],
                      );
                    }}
                  />
                  {bindingProjectId && (
                    <>
                      <Select
                        mode="multiple"
                        aria-label={t.selectProjectRole}
                        value={bindingRoleIds}
                        disabled={bindingBusy}
                        style={{ width: "100%" }}
                        options={projectRoles.map((item) => ({
                          value: item.id,
                          label: item.name,
                        }))}
                        onChange={setBindingRoleIds}
                      />
                      <Button
                        loading={bindingBusy}
                        disabled={
                          !bindingRoleIds.length &&
                          !rolesTarget.project_bindings.some(
                            (item) => item.project_id === bindingProjectId,
                          )
                        }
                        onClick={() => void saveProjectBinding()}
                      >
                        {bindingRoleIds.length ? t.save : t.removeMember}
                      </Button>
                    </>
                  )}
                </>
              )}
          </Space>
        </Modal>
      )}

      <section className="card section-card" style={{ marginTop: 24 }}>
        <div className="card-title-row">
          <div>
            <h2 className="card-title">{t.rolesManagement}</h2>
            <p className="field-hint">{t.rolesManagementHint}</p>
          </div>
          <Button type="primary" onClick={openCreateRoleModal}>
            {t.createRole}
          </Button>
        </div>
        {roleManageError && (
          <Alert
            type="error"
            title={roleManageError}
            style={{ marginBottom: 12 }}
          />
        )}
        <TableScroll label={t.rolesManagement}>
          <Table<RoleRow>
            rowKey="id"
            size="small"
            pagination={false}
            dataSource={allRoles}
            columns={[
              {
                title: t.roleName,
                dataIndex: "name",
                render: (name: string, row: RoleRow) => (
                  <Space size={6}>
                    <span>{name}</span>
                    <Tag color={row.preset ? "blue" : "default"}>
                      {row.preset ? t.rolePreset : t.roleCustom}
                    </Tag>
                  </Space>
                ),
              },
              {
                title: t.roleScope,
                dataIndex: "scope",
                render: (scope: RoleRow["scope"]) =>
                  scope === "platform"
                    ? t.roleScopePlatform
                    : t.roleScopeProject,
              },
              {
                title: t.roleModulePermissions,
                dataIndex: "permissions",
                render: (perms: string[] | undefined) => (perms ?? []).length,
              },
              {
                title: t.roleMcpTools,
                dataIndex: "mcp_tools",
                render: (tools: string[] | undefined) => (tools ?? []).length,
              },
              {
                title: "",
                key: "actions",
                render: (_: unknown, row: RoleRow) =>
                  row.preset ? (
                    <Typography.Text type="secondary">
                      {t.rolePreset}
                    </Typography.Text>
                  ) : (
                    <Space size={8}>
                      <Button
                        size="small"
                        onClick={() => openEditRoleModal(row)}
                      >
                        {t.editRole}
                      </Button>
                      <Popconfirm
                        title={t.deleteRoleConfirm}
                        okText={t.deleteRole}
                        cancelText={t.cancel}
                        onConfirm={() => void handleDeleteRole(row.id)}
                      >
                        <Button size="small" danger>
                          {t.deleteRole}
                        </Button>
                      </Popconfirm>
                    </Space>
                  ),
              },
            ]}
          />
        </TableScroll>
      </section>

      <Modal
        open={roleEditorOpen}
        title={editingRole ? t.editRole : t.createRole}
        okText={t.save}
        cancelText={t.cancel}
        confirmLoading={roleFormBusy}
        okButtonProps={{ disabled: !roleFormName.trim() }}
        onCancel={() => setRoleEditorOpen(false)}
        onOk={() => void handleSaveRole()}
      >
        <Space orientation="vertical" size={12} style={{ width: "100%" }}>
          {roleFormError && <Alert type="error" title={roleFormError} />}
          <div className="field">
            <label className="field-label" htmlFor="role-form-name">
              {t.roleName}
            </label>
            <Input
              id="role-form-name"
              aria-label={t.roleName}
              value={roleFormName}
              onChange={(e) => setRoleFormName(e.target.value)}
            />
          </div>
          <div className="field">
            <label className="field-label" htmlFor="role-form-scope">
              {t.roleScope}
            </label>
            <Select
              id="role-form-scope"
              aria-label={t.roleScope}
              value={roleFormScope}
              disabled={Boolean(editingRole)}
              style={{ width: "100%" }}
              options={[
                { value: "project", label: t.roleScopeProject },
                { value: "platform", label: t.roleScopePlatform },
              ]}
              onChange={(nextScope) => {
                setRoleFormScope(nextScope);
                if (nextScope === "project") {
                  const allowed = new Set(
                    permissionCatalog
                      .filter((p) => p.scope === "project")
                      .map((p) => p.id),
                  );
                  setRoleFormPermissions((prev) =>
                    prev.filter((id) => allowed.has(id)),
                  );
                }
              }}
            />
          </div>
          {roleFormScope === "project" && (
            <Checkbox
              checked={roleFormDelegatable}
              onChange={(e) => setRoleFormDelegatable(e.target.checked)}
            >
              {t.roleDelegatable}
            </Checkbox>
          )}
          <div className="field">
            <div className="field-label">{t.roleModulePermissions}</div>
            <div
              style={{
                display: "grid",
                gridTemplateColumns: "1fr 1fr",
                gap: 6,
                maxHeight: 180,
                overflowY: "auto",
              }}
            >
              {permissionCatalog
                .filter(
                  (point) =>
                    roleFormScope === "platform" || point.scope === "project",
                )
                .map((point) => (
                  <Checkbox
                    key={point.id}
                    checked={roleFormPermissions.includes(point.id)}
                    onChange={(e) => {
                      const checked = e.target.checked;
                      setRoleFormPermissions((prev) =>
                        checked
                          ? [...prev, point.id]
                          : prev.filter((id) => id !== point.id),
                      );
                    }}
                  >
                    {point.label}
                  </Checkbox>
                ))}
            </div>
          </div>
          <div className="field">
            <div className="field-label">{t.roleMcpTools}</div>
            <div
              style={{
                display: "grid",
                gridTemplateColumns: "1fr 1fr",
                gap: 6,
                maxHeight: 200,
                overflowY: "auto",
              }}
            >
              {mcpToolCatalog.map((tool) => (
                <Checkbox
                  key={tool.name}
                  checked={roleFormMcpTools.includes(tool.name)}
                  onChange={(e) => {
                    const checked = e.target.checked;
                    setRoleFormMcpTools((prev) =>
                      checked
                        ? [...prev, tool.name]
                        : prev.filter((name) => name !== tool.name),
                    );
                  }}
                >
                  <span title={tool.description}>{tool.name}</span>
                </Checkbox>
              ))}
              {roleFormMcpTools
                .filter(
                  (name) => !mcpToolCatalog.some((tool) => tool.name === name),
                )
                .map((offlineName) => (
                  <Checkbox
                    key={offlineName}
                    checked
                    onChange={() =>
                      setRoleFormMcpTools((prev) =>
                        prev.filter((name) => name !== offlineName),
                      )
                    }
                  >
                    <Space size={4}>
                      <span>{offlineName}</span>
                      <Tag>{t.roleOfflineTool}</Tag>
                    </Space>
                  </Checkbox>
                ))}
            </div>
          </div>
        </Space>
      </Modal>
    </section>
  );
}
