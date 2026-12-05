"""Persist published metric bindings on query plans."""

import sqlalchemy as sa
from alembic import op

revision = "0068"
down_revision = "0067"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "query_plan_bindings",
        sa.Column(
            "query_id",
            sa.String(),
            sa.ForeignKey("query_executions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("metric_ref", sa.String(), primary_key=True),
        sa.Column("version", sa.String(), nullable=False),
        sa.Column("binding_source", sa.String(), nullable=False),
    )
    op.create_index(
        "ix_query_plan_bindings_metric_version",
        "query_plan_bindings",
        ["metric_ref", "version"],
    )

    # The application uses SQLite connections without foreign key enforcement.
    op.execute("""
        CREATE TRIGGER delete_query_plan_bindings AFTER DELETE ON query_executions
        BEGIN
            DELETE FROM query_plan_bindings WHERE query_id = OLD.id;
        END
    """)


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.execute("DROP TRIGGER delete_query_plan_bindings")
    op.drop_index(
        "ix_query_plan_bindings_metric_version", table_name="query_plan_bindings"
    )
    op.drop_table("query_plan_bindings")
