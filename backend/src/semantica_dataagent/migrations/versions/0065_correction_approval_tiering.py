"""Track correction approval routing and persist open correction batches."""

import sqlalchemy as sa
from alembic import op

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    proposals = "correction_proposals"
    op.add_column(
        proposals,
        sa.Column(
            "approval_tier", sa.String(), nullable=False, server_default="manual"
        ),
    )
    op.add_column(
        proposals,
        sa.Column("auto_applied", sa.Boolean(), nullable=False, server_default="0"),
    )
    op.add_column(proposals, sa.Column("approval_origin", sa.String()))
    op.add_column(proposals, sa.Column("batch_id", sa.String()))
    op.create_index("ix_correction_proposals_batch_id", proposals, ["batch_id"])
    op.execute(
        "UPDATE correction_proposals SET approval_tier = 'auto', auto_applied = 1 "
        "WHERE status = 'auto_applied'"
    )

    pending = "project_pending_builds"
    op.add_column(pending, sa.Column("correction_batch_id", sa.String()))
    op.add_column(
        pending,
        sa.Column("upload_requested", sa.Boolean(), nullable=False, server_default="1"),
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.execute("DELETE FROM project_pending_builds WHERE NOT upload_requested")
    op.drop_column("project_pending_builds", "upload_requested")
    op.drop_column("project_pending_builds", "correction_batch_id")
    op.drop_index("ix_correction_proposals_batch_id", table_name="correction_proposals")
    for column in ("batch_id", "approval_origin", "auto_applied", "approval_tier"):
        op.drop_column("correction_proposals", column)
