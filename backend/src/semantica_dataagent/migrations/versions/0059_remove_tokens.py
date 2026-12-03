"""Remove the legacy tokens mirror.

Downgrade rebuilds the mirror from users. Historical revoked rows with no
corresponding user cannot be restored.
"""

import sqlalchemy as sa
from alembic import op

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.execute("DROP TABLE tokens")


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "tokens",
        sa.Column("digest", sa.String(), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("role", sa.String(), nullable=False),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("revoked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.UniqueConstraint("id", name="uq_tokens_id"),
    )
    op.execute(
        "INSERT INTO tokens (id, digest, name, role, created_at, last_used_at, revoked) "
        "SELECT id, credential_digest, name, role, created_at, last_used_at, "
        "status != 'active' FROM users"
    )
