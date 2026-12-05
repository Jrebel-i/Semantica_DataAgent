"""Persist the project-scoped entity health barrier."""

import sqlalchemy as sa
from alembic import op

revision = "0062"
down_revision = "0061"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "entity_health_status",
        sa.Column("project_id", sa.String(), primary_key=True),
        sa.Column("entity_ref", sa.String(), primary_key=True),
        sa.Column("status", sa.String(), nullable=False, server_default="active"),
        sa.Column("severity", sa.String()),
        sa.Column("stale_reason", sa.String()),
        sa.Column(
            "impact_run_id", sa.Integer(), sa.ForeignKey("change_impact_runs.id")
        ),
        sa.Column("repair_proposal_id", sa.String()),
        sa.CheckConstraint(
            "status IN ('active', 'stale', 'pending_analysis')",
            name="ck_entity_health_status",
        ),
        sa.CheckConstraint(
            "severity IN ('breaking', 'semantic_drift')",
            name="ck_entity_health_severity",
        ),
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_table("entity_health_status")
