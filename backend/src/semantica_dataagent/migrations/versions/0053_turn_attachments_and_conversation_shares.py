"""Persist turn attachment metadata and add conversation_shares table."""

import sqlalchemy as sa
from alembic import op

revision = "0053"
down_revision = "0052"
branch_labels = None
depends_on = None


def upgrade():
    # SQLite's legacy transaction mode needs an explicit BEGIN before DDL.
    op.execute("BEGIN IMMEDIATE")
    op.add_column(
        "turns",
        sa.Column("attachments", sa.Text(), nullable=False, server_default="[]"),
    )
    op.create_table(
        "conversation_shares",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("conversation_id", sa.String(), nullable=False),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_conversation_shares_conversation_id",
        "conversation_shares",
        ["conversation_id"],
        unique=True,
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_index(
        "ix_conversation_shares_conversation_id",
        table_name="conversation_shares",
    )
    op.drop_table("conversation_shares")
    with op.batch_alter_table("turns") as batch:
        batch.drop_column("attachments")
