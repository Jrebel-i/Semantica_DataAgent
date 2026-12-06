"""Persist document reconciliation plans and their decisions."""

import sqlalchemy as sa
from alembic import op

revision = "0073"
down_revision = "0072"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "discovery_plans",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("event_id", sa.String(), nullable=False),
        sa.Column("generation", sa.String(), nullable=False),
        sa.Column("document_ref", sa.String(), nullable=False),
    )
    op.create_index(
        "ix_discovery_plans_project_document",
        "discovery_plans",
        ["project_id", "document_ref", "generation"],
    )
    op.create_table(
        "discovery_plan_decisions",
        sa.Column(
            "plan_id",
            sa.String(),
            sa.ForeignKey("discovery_plans.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("gate_report", sa.JSON(), nullable=False),
    )
    op.add_column("correction_proposals", sa.Column("plan_id", sa.String()))
    op.create_index(
        "ix_correction_proposals_project_plan",
        "correction_proposals",
        ["project_id", "plan_id"],
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_index(
        "ix_correction_proposals_project_plan", table_name="correction_proposals"
    )
    op.drop_column("correction_proposals", "plan_id")
    op.drop_table("discovery_plan_decisions")
    op.drop_table("discovery_plans")
