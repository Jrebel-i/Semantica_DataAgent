"""Persist analysis results independently of the pre-change snapshot."""

import sqlalchemy as sa
from alembic import op

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.add_column("change_impact_runs", sa.Column("analysis_result", sa.JSON()))


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_column("change_impact_runs", "analysis_result")
