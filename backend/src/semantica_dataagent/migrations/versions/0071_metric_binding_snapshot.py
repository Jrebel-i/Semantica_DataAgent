"""Store immutable metric definitions with query plan bindings."""

import sqlalchemy as sa
from alembic import op

revision = "0071"
down_revision = "0070"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.add_column("query_plan_bindings", sa.Column("metric_snapshot", sa.JSON()))


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_column("query_plan_bindings", "metric_snapshot")
