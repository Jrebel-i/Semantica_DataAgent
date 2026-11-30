"""Associate cold-start query audits with their project, run and trigger."""

import sqlalchemy as sa
from alembic import op

revision = "0052"
down_revision = "0051"
branch_labels = None
depends_on = None


def upgrade():
    # SQLite's legacy transaction mode needs an explicit BEGIN before DDL.
    op.execute("BEGIN IMMEDIATE")
    op.add_column("query_audit", sa.Column("project_id", sa.String(), nullable=True))
    op.add_column("query_audit", sa.Column("run_id", sa.String(), nullable=True))
    op.add_column("query_audit", sa.Column("trigger_type", sa.String(), nullable=True))
    op.add_column(
        "discovery_runs",
        sa.Column("trigger_type", sa.String(), nullable=False, server_default="manual"),
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    with op.batch_alter_table("discovery_runs") as batch:
        batch.drop_column("trigger_type")
    with op.batch_alter_table("query_audit") as batch:
        batch.drop_column("trigger_type")
        batch.drop_column("run_id")
        batch.drop_column("project_id")
