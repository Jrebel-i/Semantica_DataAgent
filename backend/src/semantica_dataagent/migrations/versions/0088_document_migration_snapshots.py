"""Keep document migration snapshots outside the generation admission index."""

import sqlalchemy as sa
from alembic import op

revision = "0088"
down_revision = "0087"
branch_labels = None
depends_on = None

_INDEX = "uq_migration_active_generation"
_TABLE = "migration_manifests"
_ACTIVE = "state NOT IN ('superseded', 'abandoned')"


def _create_index(predicate):
    op.create_index(
        _INDEX,
        _TABLE,
        ["project_id", "generation"],
        unique=True,
        sqlite_where=sa.text(predicate),
    )


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.add_column(_TABLE, sa.Column("source_type", sa.String(), nullable=True))
    op.drop_index(_INDEX, table_name=_TABLE)
    _create_index(f"source_type IS NULL AND {_ACTIVE}")


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    if op.get_bind().scalar(
        sa.text(
            "SELECT 1 FROM migration_manifests WHERE source_type IS NOT NULL LIMIT 1"
        )
    ):
        raise RuntimeError(
            "Downgrade would lose document migration snapshot provenance"
        )
    op.drop_index(_INDEX, table_name=_TABLE)
    op.drop_column(_TABLE, "source_type")
    _create_index(_ACTIVE)
