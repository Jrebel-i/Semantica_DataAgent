"""Record immutable retrieval configuration versions for rollback."""

import sqlalchemy as sa
from alembic import op

revision = "0076"
down_revision = "0074"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "retrieval_setting_versions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("actor_id", sa.String(), nullable=False),
        sa.Column("actor_name", sa.String(), nullable=False, server_default=""),
        sa.Column("fingerprint", sa.String(), nullable=False),
        sa.Column("settings", sa.JSON(), nullable=False),
        sa.Column("previous_settings", sa.JSON(), nullable=False),
        sa.Column("effective_mode", sa.String(), nullable=False),
        sa.Column("verified", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("assessment", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_retrieval_setting_versions_project_id_id",
        "retrieval_setting_versions",
        ["project_id", "id"],
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_index(
        "ix_retrieval_setting_versions_project_id_id",
        table_name="retrieval_setting_versions",
    )
    op.drop_table("retrieval_setting_versions")
