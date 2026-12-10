"""Persist document migration runs."""

import sqlalchemy as sa
from alembic import op

revision = "0089"
down_revision = "0088"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "document_migration_runs",
        sa.Column("task_id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("generation", sa.String()),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("created_at_ns", sa.BigInteger(), nullable=False),
        sa.Column("updated_at_ns", sa.BigInteger(), nullable=False),
        sa.Column("roots_json", sa.Text(), nullable=False),
        sa.Column("closure_json", sa.Text(), nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("processed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("config_snapshot_json", sa.Text(), nullable=False),
    )
    op.execute(
        "CREATE INDEX ix_document_migration_runs_project_created ON document_migration_runs (project_id, created_at_ns DESC)"
    )


def downgrade():
    op.drop_index(
        "ix_document_migration_runs_project_created",
        table_name="document_migration_runs",
    )
    op.drop_table("document_migration_runs")
