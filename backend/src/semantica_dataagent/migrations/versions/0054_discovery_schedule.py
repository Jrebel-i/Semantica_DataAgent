"""Add per-project cold-start discovery schedules."""

import sqlalchemy as sa
from alembic import op

revision = "0054"
down_revision = "0053"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "project_discovery_configs",
        sa.Column("project_id", sa.String(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("schedule_cron", sa.String(), nullable=True),
        sa.Column(
            "timezone", sa.String(), nullable=False, server_default="Asia/Shanghai"
        ),
        sa.Column("last_triggered_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_table("project_discovery_configs")
