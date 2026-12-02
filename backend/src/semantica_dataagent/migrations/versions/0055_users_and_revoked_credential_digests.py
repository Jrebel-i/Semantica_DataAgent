"""Add users, revoked credential digests, and agent credential versioning."""

import sqlalchemy as sa
from alembic import op

revision = "0055"
down_revision = "0054"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "users",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("credential_digest", sa.String(), nullable=False, unique=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("role", sa.String(), nullable=False, server_default="user"),
        sa.Column("status", sa.String(), nullable=False, server_default="active"),
        sa.Column(
            "credential_version", sa.Integer(), nullable=False, server_default="1"
        ),
        sa.Column("issued_at", sa.DateTime(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("status IN ('active', 'disabled')", name="ck_users_status"),
    )
    op.create_table(
        "revoked_credential_digests",
        sa.Column("digest", sa.String(), primary_key=True),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("credential_version", sa.Integer(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_revoked_credential_digests_user_id",
        "revoked_credential_digests",
        ["user_id"],
    )
    op.create_index(
        "ix_revoked_credential_digests_revoked_at",
        "revoked_credential_digests",
        ["revoked_at"],
    )
    op.add_column(
        "agent_credentials",
        sa.Column(
            "credential_version", sa.Integer(), nullable=False, server_default="1"
        ),
    )
    op.execute(
        """
        INSERT INTO users (
            id,
            credential_digest,
            name,
            role,
            status,
            credential_version,
            issued_at,
            last_used_at,
            created_at
        )
        SELECT
            t.id,
            t.digest,
            t.name,
            t.role,
            CASE WHEN t.revoked THEN 'disabled' ELSE 'active' END,
            1,
            t.created_at,
            t.last_used_at,
            t.created_at
        FROM tokens t
        WHERE NOT EXISTS (
            SELECT 1 FROM users u
            WHERE u.id = t.id OR u.credential_digest = t.digest
        )
        """
    )
    op.execute(
        """
        INSERT INTO settings (key, value)
        SELECT 'legacy_migration.requires_offline_verification', '1'
        WHERE EXISTS (SELECT 1 FROM tokens)
          AND NOT EXISTS (
              SELECT 1 FROM settings
              WHERE key = 'legacy_migration.requires_offline_verification'
          )
        """
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.execute(
        """
        DELETE FROM settings
        WHERE key IN (
            'legacy_migration.requires_offline_verification',
            'legacy_migration.offline_verified_at'
        )
        """
    )
    with op.batch_alter_table("agent_credentials") as batch:
        batch.drop_column("credential_version")
    op.drop_index(
        "ix_revoked_credential_digests_revoked_at",
        table_name="revoked_credential_digests",
    )
    op.drop_index(
        "ix_revoked_credential_digests_user_id",
        table_name="revoked_credential_digests",
    )
    op.drop_table("revoked_credential_digests")
    op.drop_table("users")
