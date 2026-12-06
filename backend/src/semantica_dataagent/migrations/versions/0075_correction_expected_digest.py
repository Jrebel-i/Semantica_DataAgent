"""Store the approval baseline for correction proposals."""

import sqlalchemy as sa
from alembic import op

revision = "0075"
down_revision = "0076"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.add_column("correction_proposals", sa.Column("expected_digest", sa.JSON()))


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_column("correction_proposals", "expected_digest")
