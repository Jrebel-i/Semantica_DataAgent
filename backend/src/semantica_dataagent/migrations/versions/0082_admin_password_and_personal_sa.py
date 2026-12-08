"""Add admin username/password_hash and 1:1 personal SA unique constraint."""

import sqlalchemy as sa
from alembic import op

revision = "0082"
down_revision = "0081"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("BEGIN IMMEDIATE")
    op.add_column("users", sa.Column("username", sa.String(), nullable=True))
    op.add_column("users", sa.Column("password_hash", sa.String(), nullable=True))
    op.create_index("uq_users_username", "users", ["username"], unique=True)

    op.add_column(
        "mcp_service_accounts",
        sa.Column("masked_preview", sa.String(), nullable=True),
    )
    # Enforce 1:1 active SA per user: revoke any older active SAs before adding unique index.
    op.execute(
        """
        UPDATE mcp_service_accounts
        SET status = 'revoked',
            revoked_at = COALESCE(revoked_at, CURRENT_TIMESTAMP)
        WHERE status = 'active'
          AND id NOT IN (
              SELECT id FROM (
                  SELECT id,
                         ROW_NUMBER() OVER (
                             PARTITION BY user_id
                             ORDER BY created_at DESC, id DESC
                         ) AS rn
                  FROM mcp_service_accounts
                  WHERE status = 'active'
              )
              WHERE rn = 1
          )
        """
    )
    op.create_index(
        "uq_mcp_sa_active_user",
        "mcp_service_accounts",
        ["user_id"],
        unique=True,
        sqlite_where=sa.text("status = 'active'"),
    )


def downgrade() -> None:
    op.execute("BEGIN IMMEDIATE")
    op.drop_index("uq_mcp_sa_active_user", table_name="mcp_service_accounts")
    op.drop_column("mcp_service_accounts", "masked_preview")
    op.drop_index("uq_users_username", table_name="users")
    op.drop_column("users", "password_hash")
    op.drop_column("users", "username")
