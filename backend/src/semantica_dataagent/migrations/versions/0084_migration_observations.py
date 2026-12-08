"""Persist snapshot observations and obligation categories."""

import sqlalchemy as sa
from alembic import op

revision = "0084"
down_revision = "0083"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.add_column("migration_manifests", sa.Column("observation_watermarks", sa.JSON()))
    op.add_column("migration_units", sa.Column("observations", sa.JSON()))
    op.add_column("migration_obligations", sa.Column("category", sa.String()))


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_column("migration_obligations", "category")
    op.drop_column("migration_units", "observations")
    op.drop_column("migration_manifests", "observation_watermarks")
