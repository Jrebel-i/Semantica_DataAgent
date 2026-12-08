"""Track candidate review revisions and go-live settlement on builds."""

import sqlalchemy as sa
from alembic import op

revision = "0086"
down_revision = "0084"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("BEGIN IMMEDIATE")
    op.add_column("builds", sa.Column("pending_auto_reviews", sa.JSON(), nullable=True))
    op.add_column(
        "builds",
        sa.Column(
            "go_live_settled", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
    )


def downgrade() -> None:
    op.execute("BEGIN IMMEDIATE")
    op.drop_column("builds", "go_live_settled")
    op.drop_column("builds", "pending_auto_reviews")
