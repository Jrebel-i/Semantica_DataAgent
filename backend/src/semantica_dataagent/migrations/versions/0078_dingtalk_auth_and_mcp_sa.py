"""Add DingTalk OAuth fields, web sessions, OAuth states, and MCP service accounts."""

import sqlalchemy as sa
from alembic import op

revision = "0078"
down_revision = "0077"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.add_column("users", sa.Column("dingtalk_union_id", sa.String(), nullable=True))
    op.add_column("users", sa.Column("dingtalk_open_id", sa.String(), nullable=True))
    op.add_column("users", sa.Column("dingtalk_corp_id", sa.String(), nullable=True))
    op.add_column("users", sa.Column("email", sa.String(), nullable=True))
    op.add_column("users", sa.Column("avatar_url", sa.String(), nullable=True))
    op.create_index(
        "uq_users_dingtalk_union_id",
        "users",
        ["dingtalk_union_id"],
        unique=True,
    )

    op.create_table(
        "user_sessions",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("token_digest", sa.String(), nullable=False, unique=True),
        sa.Column(
            "credential_version", sa.Integer(), nullable=False, server_default="1"
        ),
        sa.Column(
            "auth_method", sa.String(), nullable=False, server_default="dingtalk"
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_user_sessions_user_id", "user_sessions", ["user_id"])
    op.create_index("ix_user_sessions_expires_at", "user_sessions", ["expires_at"])

    op.create_table(
        "oauth_states",
        sa.Column("state", sa.String(), primary_key=True),
        sa.Column("provider", sa.String(), nullable=False, server_default="dingtalk"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_oauth_states_expires_at", "oauth_states", ["expires_at"])

    op.create_table(
        "mcp_service_accounts",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("token_digest", sa.String(), nullable=False, unique=True),
        sa.Column("token_prefix", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False, server_default="active"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_mcp_service_accounts_user_id", "mcp_service_accounts", ["user_id"]
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_index("ix_mcp_service_accounts_user_id", table_name="mcp_service_accounts")
    op.drop_table("mcp_service_accounts")
    op.drop_index("ix_oauth_states_expires_at", table_name="oauth_states")
    op.drop_table("oauth_states")
    op.drop_index("ix_user_sessions_expires_at", table_name="user_sessions")
    op.drop_index("ix_user_sessions_user_id", table_name="user_sessions")
    op.drop_table("user_sessions")
    op.drop_index("uq_users_dingtalk_union_id", table_name="users")
    op.drop_column("users", "avatar_url")
    op.drop_column("users", "email")
    op.drop_column("users", "dingtalk_corp_id")
    op.drop_column("users", "dingtalk_open_id")
    op.drop_column("users", "dingtalk_union_id")
