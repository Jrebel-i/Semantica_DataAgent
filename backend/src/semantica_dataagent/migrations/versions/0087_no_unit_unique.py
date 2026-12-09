"""Deduplicate and enforce unique no-unit inventory entries."""

import logging

import sqlalchemy as sa
from alembic import op

revision = "0087"
down_revision = "0086"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    result = op.get_bind().execute(
        sa.text("""
        DELETE FROM migration_units
        WHERE kind = 'no_unit' AND unit_ref IS NULL
          AND id NOT IN (
              SELECT MIN(id) FROM migration_units
              WHERE kind = 'no_unit' AND unit_ref IS NULL
              GROUP BY project_id, snapshot_id, category, doc_ref
          )
    """)
    )
    logging.getLogger(__name__).info(
        "Removed %d duplicate no_unit rows", result.rowcount
    )
    op.create_index(
        "uq_migration_no_unit",
        "migration_units",
        ["project_id", "snapshot_id", "category", "doc_ref"],
        unique=True,
        sqlite_where=sa.text("kind = 'no_unit' AND unit_ref IS NULL"),
    )


def downgrade():
    op.drop_index("uq_migration_no_unit", table_name="migration_units")
