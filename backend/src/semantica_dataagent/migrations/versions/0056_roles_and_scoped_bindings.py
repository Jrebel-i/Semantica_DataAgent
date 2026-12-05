"""Add roles, platform/project role bindings, and legacy-role compat triggers."""

import json

import sqlalchemy as sa
from alembic import op

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None

_PRESETS = [
    (
        "platform_admin",
        "平台管理员",
        "platform",
        0,
        [
            "build.run",
            "conversation.share",
            "correction.review",
            "correction.submit",
            "datasource.manage",
            "discovery.manage",
            "evolution.manage",
            "executor.manage",
            "history.read_own",
            "impact.acknowledge",
            "knowledge.edit",
            "knowledge.publish",
            "knowledge.query",
            "knowledge.read",
            "member.manage",
            "platform.settings",
            "project.create",
            "project.lifecycle",
            "project.read",
            "project.rename",
            "project.settings",
            "result.download",
            "role.manage",
            "sql.execute",
            "user.manage",
        ],
    ),
    (
        "knowledge_maintainer",
        "知识库维护者",
        "platform",
        0,
        [
            "build.run",
            "correction.review",
            "correction.submit",
            "history.read_own",
            "impact.acknowledge",
            "knowledge.edit",
            "knowledge.publish",
            "knowledge.query",
            "knowledge.read",
            "project.create",
            "project.read",
        ],
    ),
    (
        "project_manager",
        "项目管理者",
        "project",
        1,
        [
            "correction.submit",
            "history.read_own",
            "impact.acknowledge",
            "knowledge.query",
            "knowledge.read",
            "member.manage",
            "project.read",
            "project.rename",
            "project.settings",
        ],
    ),
    (
        "platform_user",
        "平台用户",
        "project",
        1,
        [
            "correction.submit",
            "history.read_own",
            "knowledge.query",
            "knowledge.read",
            "project.read",
        ],
    ),
]

_TRIGGERS = [
    "trg_pm_binding_insert",
    "trg_pm_binding_update",
    "trg_pm_binding_delete",
    "trg_user_binding_insert",
    "trg_user_binding_update",
    "trg_user_binding_delete",
]


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "roles",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False, unique=True),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("preset", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("delegatable", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("permissions", sa.String(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("scope IN ('platform', 'project')", name="ck_roles_scope"),
    )
    op.create_table(
        "platform_role_bindings",
        sa.Column("user_id", sa.String(), primary_key=True),
        sa.Column("role_id", sa.String(), primary_key=True),
        sa.Column("granted_by", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "project_role_bindings",
        sa.Column("project_id", sa.String(), primary_key=True, nullable=False),
        sa.Column("user_id", sa.String(), primary_key=True),
        sa.Column("role_id", sa.String(), primary_key=True),
        sa.Column("granted_by", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_project_role_bindings_user", "project_role_bindings", ["user_id"]
    )
    op.create_index(
        "ix_project_role_bindings_role", "project_role_bindings", ["role_id"]
    )
    op.create_index(
        "ix_platform_role_bindings_role", "platform_role_bindings", ["role_id"]
    )
    bind = op.get_bind()
    for role_id, name, scope, delegatable, perms in _PRESETS:
        bind.execute(
            sa.text(
                "INSERT INTO roles (id, name, scope, preset, delegatable, permissions, "
                "created_at, updated_at) SELECT :id, :name, :scope, 1, :delegatable, "
                ":perms, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP "
                "WHERE NOT EXISTS (SELECT 1 FROM roles WHERE id = :id)"
            ),
            {
                "id": role_id,
                "name": name,
                "scope": scope,
                "delegatable": delegatable,
                "perms": json.dumps(perms),
            },
        )
    op.execute(
        "INSERT OR IGNORE INTO platform_role_bindings "
        "(user_id, role_id, granted_by, created_at) "
        "SELECT id, 'platform_admin', NULL, CURRENT_TIMESTAMP FROM users "
        "WHERE role = 'admin'"
    )
    op.execute(
        "INSERT OR IGNORE INTO project_role_bindings "
        "(project_id, user_id, role_id, granted_by, created_at) "
        "SELECT project_id, token_id, "
        "CASE role WHEN 'admin' THEN 'project_manager' ELSE 'platform_user' END, "
        "NULL, CURRENT_TIMESTAMP FROM project_members"
    )
    # Legacy writers still maintain users.role and project_members.role; triggers
    # derive the compatible grants so bulk SQL paths cannot drift from them.
    op.execute(
        """
        CREATE TRIGGER trg_pm_binding_insert AFTER INSERT ON project_members
        BEGIN
          INSERT OR IGNORE INTO project_role_bindings
            (project_id, user_id, role_id, granted_by, created_at)
          VALUES (NEW.project_id, NEW.token_id,
            CASE NEW.role WHEN 'admin' THEN 'project_manager' ELSE 'platform_user' END,
            NULL, CURRENT_TIMESTAMP);
        END
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_pm_binding_update AFTER UPDATE OF role ON project_members
        BEGIN
          DELETE FROM project_role_bindings
            WHERE project_id = OLD.project_id AND user_id = OLD.token_id
              AND role_id IN ('project_manager', 'platform_user');
          INSERT OR IGNORE INTO project_role_bindings
            (project_id, user_id, role_id, granted_by, created_at)
          VALUES (NEW.project_id, NEW.token_id,
            CASE NEW.role WHEN 'admin' THEN 'project_manager' ELSE 'platform_user' END,
            NULL, CURRENT_TIMESTAMP);
        END
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_pm_binding_delete AFTER DELETE ON project_members
        BEGIN
          DELETE FROM project_role_bindings
            WHERE project_id = OLD.project_id AND user_id = OLD.token_id
              AND role_id IN ('project_manager', 'platform_user');
        END
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_user_binding_insert AFTER INSERT ON users
        WHEN NEW.role = 'admin'
        BEGIN
          INSERT OR IGNORE INTO platform_role_bindings
            (user_id, role_id, granted_by, created_at)
          VALUES (NEW.id, 'platform_admin', NULL, CURRENT_TIMESTAMP);
        END
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_user_binding_update AFTER UPDATE OF role ON users
        BEGIN
          DELETE FROM platform_role_bindings
            WHERE user_id = NEW.id AND role_id = 'platform_admin';
          INSERT OR IGNORE INTO platform_role_bindings
            (user_id, role_id, granted_by, created_at)
          SELECT NEW.id, 'platform_admin', NULL, CURRENT_TIMESTAMP
            WHERE NEW.role = 'admin';
        END
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_user_binding_delete AFTER DELETE ON users
        BEGIN
          DELETE FROM platform_role_bindings WHERE user_id = OLD.id;
          DELETE FROM project_role_bindings WHERE user_id = OLD.id;
        END
        """
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    for name in _TRIGGERS:
        op.execute(f"DROP TRIGGER IF EXISTS {name}")
    op.drop_index("ix_platform_role_bindings_role", table_name="platform_role_bindings")
    op.drop_index("ix_project_role_bindings_role", table_name="project_role_bindings")
    op.drop_index("ix_project_role_bindings_user", table_name="project_role_bindings")
    op.drop_table("project_role_bindings")
    op.drop_table("platform_role_bindings")
    op.drop_table("roles")
