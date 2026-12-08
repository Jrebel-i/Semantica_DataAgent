"""Add migration snapshot and independently retained obligation storage."""

import sqlalchemy as sa
from alembic import op

revision = "0083"
down_revision = "0085"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "migration_manifests",
        sa.Column("snapshot_id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("generation", sa.String(), nullable=False),
        sa.Column("snapshot_hash", sa.String(), nullable=False),
        sa.Column("parent_snapshot", sa.String()),
        sa.Column("snapshot_at_ns", sa.BigInteger(), nullable=False),
        sa.Column("categories", sa.JSON(), nullable=False),
        sa.Column("exclusions", sa.JSON(), nullable=False),
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("admitted_at", sa.DateTime()),
        sa.Column("superseded_at", sa.DateTime()),
    )
    op.create_index(
        "uq_migration_active_generation",
        "migration_manifests",
        ["project_id", "generation"],
        unique=True,
        sqlite_where=sa.text("state NOT IN ('superseded', 'abandoned')"),
    )
    op.create_table(
        "migration_units",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column(
            "snapshot_id",
            sa.String(),
            sa.ForeignKey("migration_manifests.snapshot_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("doc_ref", sa.String(), nullable=False),
        sa.Column("unit_ref", sa.String()),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("fingerprint", sa.String(), nullable=False),
        sa.Column("scan_state", sa.String(), nullable=False),
        sa.Column("observed_at_ns", sa.BigInteger()),
    )
    op.create_table(
        "migration_obligations",
        sa.Column("project_id", sa.String(), primary_key=True),
        sa.Column("snapshot_id", sa.String(), primary_key=True),
        sa.Column("doc_ref", sa.String(), primary_key=True),
        sa.Column("obligation_key", sa.String(), primary_key=True),
        sa.Column("origin_snapshot", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("resolved_by", sa.String()),
    )
    op.create_table(
        "migration_adjudications",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("snapshot_id", sa.String()),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("doc_ref", sa.String(), nullable=False),
        sa.Column("obligation_key", sa.String()),
        sa.Column("unit_ref", sa.String()),
        sa.Column("reviewer_id", sa.String(), nullable=False),
        sa.Column("reason", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "kind NOT IN ('revoked', 'merged', 'non_semantic') OR obligation_key IS NOT NULL",
            name="ck_migration_terminal_obligation_key",
        ),
    )
    op.create_index(
        "uq_migration_active_adjudication",
        "migration_adjudications",
        ["project_id", "doc_ref", "obligation_key"],
        unique=True,
        sqlite_where=sa.text(
            "active = 1 AND scope = 'project' AND kind IN ('revoked', 'merged', 'non_semantic')"
        ),
    )
    op.create_table(
        "migration_generation_state",
        sa.Column("project_id", sa.String(), primary_key=True),
        sa.Column("generation", sa.String(), primary_key=True),
        sa.Column("abandoned_at", sa.DateTime()),
        sa.Column("abandoned_by", sa.String()),
        sa.Column("abandon_reason", sa.String()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )


def downgrade():
    op.drop_table("migration_generation_state")
    op.drop_table("migration_adjudications")
    op.drop_table("migration_obligations")
    op.drop_table("migration_units")
    op.drop_table("migration_manifests")
