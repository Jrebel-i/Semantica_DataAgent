"""Persist change impact runs and the pull's pre-commit recovery snapshot."""

import sqlalchemy as sa
from alembic import op

revision = "0061"
down_revision = "0060"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.add_column("pull_records", sa.Column("impact_snapshot", sa.JSON()))
    op.create_table(
        "change_impact_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("instance_id", sa.String(), nullable=False),
        sa.Column("base_commit", sa.String(), nullable=False),
        sa.Column("head_commit", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False, server_default="pending"),
        sa.Column("pre_change_snapshot_ref", sa.String()),
        sa.Column("pre_change_dependencies", sa.JSON()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime()),
        sa.UniqueConstraint(
            "project_id",
            "instance_id",
            "base_commit",
            "head_commit",
            name="uq_change_impact_run_commits",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'diffing', 'analyzing', 'proposing', 'completed', 'failed')",
            name="ck_change_impact_run_status",
        ),
    )
    op.create_index("ix_change_impact_runs_status", "change_impact_runs", ["status"])


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_table("change_impact_runs")
    with op.batch_alter_table("pull_records") as batch:
        batch.drop_column("impact_snapshot")
