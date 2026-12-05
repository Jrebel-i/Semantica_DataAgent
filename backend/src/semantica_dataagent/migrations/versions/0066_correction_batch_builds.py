"""Associate each closed correction batch with the build that covers it."""

import sqlalchemy as sa
from alembic import op

revision = "0066"
down_revision = "0065"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "correction_batch_builds",
        sa.Column("batch_id", sa.String(), primary_key=True),
        sa.Column(
            "build_id",
            sa.Integer(),
            sa.ForeignKey("builds.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("proposal_ids", sa.JSON(), nullable=False),
    )
    op.create_index(
        "ix_correction_batch_builds_build_id", "correction_batch_builds", ["build_id"]
    )
    # Project deletion removes builds even on SQLite connections without foreign keys.
    op.execute("""
        CREATE TRIGGER delete_correction_batches AFTER DELETE ON builds
        BEGIN
            DELETE FROM correction_batch_builds WHERE build_id = OLD.id;
        END
    """)


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.execute("DROP TRIGGER delete_correction_batches")
    op.drop_table("correction_batch_builds")
