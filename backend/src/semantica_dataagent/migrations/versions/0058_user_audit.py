"""Add transactional user_audit table for user lifecycle and role changes."""

import sqlalchemy as sa
from alembic import op

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "user_audit",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("actor_id", sa.String(), nullable=False),
        sa.Column("target_user_id", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("detail", sa.String(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_user_audit_target_user_id", "user_audit", ["target_user_id"])
    op.create_index("ix_user_audit_created_at", "user_audit", ["created_at"])


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_index("ix_user_audit_created_at", table_name="user_audit")
    op.drop_index("ix_user_audit_target_user_id", table_name="user_audit")
    op.drop_table("user_audit")
