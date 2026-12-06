"""Store complete document reconciliation observations and their statements."""

import sqlalchemy as sa
from alembic import op

revision = "0074"
down_revision = "0073"
branch_labels = None
depends_on = None


def _scope():
    return [
        sa.Column(name, sa.String(), primary_key=True)
        for name in ("project_id", "generation", "doc_ref", "unit_ref")
    ]


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "coverage_scans",
        *_scope(),
        sa.Column("observed_at_ns", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("complete", sa.Boolean(), nullable=False, server_default="1"),
    )
    op.create_table(
        "coverage_statements",
        *_scope(),
        sa.Column("statement_key", sa.String(), primary_key=True),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("disposition", sa.String(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_table("coverage_statements")
    op.drop_table("coverage_scans")
