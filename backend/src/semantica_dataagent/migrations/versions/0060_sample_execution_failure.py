"""Store safe execution failure diagnostics on sample audit records."""

import sqlalchemy as sa
from alembic import op

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.add_column(
        "query_audit", sa.Column("execution_failure", sa.JSON(), nullable=True)
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    with op.batch_alter_table("query_audit") as batch:
        batch.drop_column("execution_failure")
