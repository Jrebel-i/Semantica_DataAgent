"""Add the document-source proposal identity and unique key (#962).

Proposal ids were bound to ``chunk_ref`` so the same concept re-extracted from a
different chunk produced a second row.  The document-source identity is
``(project_id, doc_ref, section_ref, target_key)``; the partial unique index only
covers live proposals (pending/applying/reverting) so re-proposing after a
rejection or approval stays possible.  Rows created by other sources keep NULL
identity columns and are unaffected.
"""

import sqlalchemy as sa
from alembic import op

revision = "0090"
down_revision = "0089"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.add_column("correction_proposals", sa.Column("doc_ref", sa.String()))
    op.add_column("correction_proposals", sa.Column("section_ref", sa.String()))
    op.add_column("correction_proposals", sa.Column("target_key", sa.String()))
    op.create_index(
        "uq_correction_proposals_doc_target",
        "correction_proposals",
        ["project_id", "doc_ref", "section_ref", "target_key"],
        unique=True,
        sqlite_where=sa.text(
            "doc_ref IS NOT NULL AND section_ref IS NOT NULL "
            "AND status IN ('pending','applying','reverting')"
        ),
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_index(
        "uq_correction_proposals_doc_target",
        table_name="correction_proposals",
    )
    op.drop_column("correction_proposals", "target_key")
    op.drop_column("correction_proposals", "section_ref")
    op.drop_column("correction_proposals", "doc_ref")
