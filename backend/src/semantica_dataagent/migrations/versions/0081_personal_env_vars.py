"""Add personal_env_vars table for user-defined agent environment variables."""

import sqlalchemy as sa
from alembic import op

revision = "0081"
down_revision = "0080"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "personal_env_vars",
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("var_name", sa.String(), nullable=False),
        sa.Column("encrypted_value", sa.String(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("owner_id", "var_name"),
    )


def downgrade() -> None:
    op.drop_table("personal_env_vars")
