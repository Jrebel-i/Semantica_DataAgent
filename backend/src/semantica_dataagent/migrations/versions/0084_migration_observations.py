"""Persist versioned coverage and snapshot observations."""

import sqlalchemy as sa
from alembic import op

revision = "0084"
down_revision = "0083"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.add_column("migration_manifests", sa.Column("observation_watermarks", sa.JSON()))
    op.add_column("coverage_scans", sa.Column("manifest_version", sa.Integer()))
    op.add_column("migration_units", sa.Column("observations", sa.JSON()))
    op.add_column("migration_obligations", sa.Column("category", sa.String()))
    op.execute("""
        WITH categories AS (
            SELECT project_id, snapshot_id, doc_ref, min(category) AS category
            FROM migration_units
            GROUP BY project_id, snapshot_id, doc_ref
            HAVING count(DISTINCT category) = 1
        )
        UPDATE migration_obligations AS obligation
        SET category = categories.category
        FROM categories
        WHERE obligation.project_id = categories.project_id
          AND obligation.snapshot_id = categories.snapshot_id
          AND obligation.doc_ref = categories.doc_ref
    """)


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_column("migration_obligations", "category")
    op.drop_column("coverage_scans", "manifest_version")
    op.drop_column("migration_units", "observations")
    op.drop_column("migration_manifests", "observation_watermarks")
