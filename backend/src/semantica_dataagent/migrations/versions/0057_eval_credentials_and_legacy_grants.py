"""Add dedicated eval_credentials table and preserve legacy project permissions."""

import json

import sqlalchemy as sa
from alembic import op

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None

LEGACY_MEMBER_ROLE_ID = "legacy_member_capabilities"
LEGACY_ADMIN_ROLE_ID = "legacy_project_admin_capabilities"

_LEGACY_COMPAT_ROLES = [
    (
        LEGACY_MEMBER_ROLE_ID,
        "旧版项目成员既有权限",
        "member",
        [
            "conversation.share",
            "result.download",
            "sql.execute",
        ],
    ),
    (
        LEGACY_ADMIN_ROLE_ID,
        "旧版项目管理员既有权限",
        "admin",
        [
            "build.run",
            "conversation.share",
            "correction.review",
            "datasource.manage",
            "discovery.manage",
            "evolution.manage",
            "executor.manage",
            "impact.acknowledge",
            "knowledge.edit",
            "knowledge.publish",
            "result.download",
            "sql.execute",
        ],
    ),
]


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "eval_credentials",
        sa.Column("digest", sa.String(), primary_key=True),
        sa.Column("id", sa.String(), nullable=False, unique=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("generation", sa.String(), nullable=True),
        sa.Column("allowed_tools", sa.String(), nullable=False),
        sa.Column("created_by", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_eval_credentials_project_id",
        "eval_credentials",
        ["project_id"],
    )
    op.create_index(
        "ix_eval_credentials_expires_at",
        "eval_credentials",
        ["expires_at"],
    )

    bind = op.get_bind()
    for role_id, name, legacy_member_role, perms in _LEGACY_COMPAT_ROLES:
        bind.execute(
            sa.text(
                "INSERT INTO roles (id, name, scope, preset, delegatable, permissions, "
                "created_at, updated_at) "
                "SELECT :id, :name, 'project', 0, 0, :perms, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP "
                "WHERE EXISTS (SELECT 1 FROM project_members pm "
                "  JOIN users u ON u.id = pm.token_id "
                "  WHERE pm.role = :legacy_role) "
                "AND NOT EXISTS (SELECT 1 FROM roles WHERE id = :id)"
            ),
            {
                "id": role_id,
                "name": name,
                "perms": json.dumps(perms),
                "legacy_role": legacy_member_role,
            },
        )
        bind.execute(
            sa.text(
                "INSERT OR IGNORE INTO project_role_bindings "
                "(project_id, user_id, role_id, granted_by, created_at) "
                "SELECT pm.project_id, pm.token_id, :role_id, NULL, CURRENT_TIMESTAMP "
                "FROM project_members pm "
                "JOIN users u ON u.id = pm.token_id "
                "WHERE pm.role = :legacy_role"
            ),
            {
                "role_id": role_id,
                "legacy_role": legacy_member_role,
            },
        )

    op.execute("DROP TRIGGER IF EXISTS trg_pm_binding_update")
    op.execute("DROP TRIGGER IF EXISTS trg_pm_binding_delete")
    op.execute(
        f"""
        CREATE TRIGGER trg_pm_binding_update AFTER UPDATE OF role ON project_members
        BEGIN
          DELETE FROM project_role_bindings
            WHERE project_id = OLD.project_id AND user_id = OLD.token_id
              AND role_id IN (
                'project_manager',
                'platform_user',
                '{LEGACY_MEMBER_ROLE_ID}',
                '{LEGACY_ADMIN_ROLE_ID}'
              );
          INSERT OR IGNORE INTO project_role_bindings
            (project_id, user_id, role_id, granted_by, created_at)
          VALUES (NEW.project_id, NEW.token_id,
            CASE NEW.role WHEN 'admin' THEN 'project_manager' ELSE 'platform_user' END,
            NULL, CURRENT_TIMESTAMP);
        END
        """
    )
    op.execute(
        f"""
        CREATE TRIGGER trg_pm_binding_delete AFTER DELETE ON project_members
        BEGIN
          DELETE FROM project_role_bindings
            WHERE project_id = OLD.project_id AND user_id = OLD.token_id
              AND role_id IN (
                'project_manager',
                'platform_user',
                '{LEGACY_MEMBER_ROLE_ID}',
                '{LEGACY_ADMIN_ROLE_ID}'
              );
        END
        """
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.execute("DROP TRIGGER IF EXISTS trg_pm_binding_update")
    op.execute("DROP TRIGGER IF EXISTS trg_pm_binding_delete")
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
        f"DELETE FROM project_role_bindings WHERE role_id IN ('{LEGACY_MEMBER_ROLE_ID}', '{LEGACY_ADMIN_ROLE_ID}')"
    )
    op.execute(
        f"DELETE FROM roles WHERE id IN ('{LEGACY_MEMBER_ROLE_ID}', '{LEGACY_ADMIN_ROLE_ID}')"
    )
    op.drop_index("ix_eval_credentials_expires_at", table_name="eval_credentials")
    op.drop_index("ix_eval_credentials_project_id", table_name="eval_credentials")
    op.drop_table("eval_credentials")
