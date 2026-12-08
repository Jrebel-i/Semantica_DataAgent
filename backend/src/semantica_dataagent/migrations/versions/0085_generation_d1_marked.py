"""Record whether a generation's document chunks and vectors carry D1 metadata."""

import sqlalchemy as sa
from alembic import op

revision = "0085"
down_revision = "0082"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("BEGIN IMMEDIATE")
    op.add_column(
        "knowledge_generations",
        sa.Column("d1_marked", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.execute("BEGIN IMMEDIATE")
    op.drop_column("knowledge_generations", "d1_marked")
