"""Persist generated document provenance on the build that published it."""

import sqlalchemy as sa
from alembic import op

revision = "0077"
down_revision = "0075"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("builds", sa.Column("generated_origin_manifest", sa.String()))


def downgrade():
    op.drop_column("builds", "generated_origin_manifest")
