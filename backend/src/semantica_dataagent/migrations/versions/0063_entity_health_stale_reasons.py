"""Allow multiple stale reasons per project entity and impact run."""

import sqlalchemy as sa
from alembic import op

revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "entity_health_stale_reasons",
        sa.Column("project_id", sa.String(), primary_key=True),
        sa.Column("entity_ref", sa.String(), primary_key=True),
        sa.Column(
            "impact_run_id",
            sa.Integer(),
            sa.ForeignKey("change_impact_runs.id"),
            primary_key=True,
        ),
        sa.Column("reason_type", sa.String(), primary_key=True),
        sa.Column("broken_ref", sa.String(), primary_key=True),
        sa.ForeignKeyConstraint(
            ["project_id", "entity_ref"],
            ["entity_health_status.project_id", "entity_health_status.entity_ref"],
        ),
    )
    # Project IDs can be reused after deletion. Clean up in the deletion transaction
    # even on the application's SQLite connections with foreign keys disabled.
    op.execute("""
        CREATE TRIGGER delete_project_change_impact AFTER DELETE ON projects
        BEGIN
            DELETE FROM entity_health_stale_reasons WHERE project_id = OLD.id;
            DELETE FROM entity_health_status WHERE project_id = OLD.id;
            DELETE FROM change_impact_runs WHERE project_id = OLD.id;
        END
    """)


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.execute("DROP TRIGGER delete_project_change_impact")
    op.drop_table("entity_health_stale_reasons")
