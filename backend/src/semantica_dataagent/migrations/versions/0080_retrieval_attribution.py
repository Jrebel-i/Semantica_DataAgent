"""Persist retrieval hits and answer citations for reverse navigation."""

import sqlalchemy as sa
from alembic import op

revision = "0080"
down_revision = "0079"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "knowledge_retrieval_hits",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("search_id", sa.String(), nullable=False),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("generation", sa.String(), nullable=False),
        sa.Column("conversation_id", sa.String(), nullable=False),
        sa.Column("turn_id", sa.Integer(), nullable=False),
        sa.Column("query_sha256", sa.String(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("hit_ref", sa.String(), nullable=False),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column("sources", sa.Text(), nullable=False),
        sa.Column("knowledge_refs", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_knowledge_retrieval_hits_turn",
        "knowledge_retrieval_hits",
        ["project_id", "conversation_id", "turn_id"],
    )
    op.create_index(
        "ix_knowledge_retrieval_hits_entry",
        "knowledge_retrieval_hits",
        ["project_id", "generation", "hit_ref"],
    )

    op.create_table(
        "knowledge_answer_citations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("generation", sa.String(), nullable=False),
        sa.Column("conversation_id", sa.String(), nullable=False),
        sa.Column("turn_id", sa.Integer(), nullable=False),
        sa.Column("entry_id", sa.String(), nullable=False),
        sa.Column("rev", sa.String(), nullable=False),
        sa.Column("ref", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "project_id",
            "generation",
            "conversation_id",
            "turn_id",
            "ref",
            name="uq_knowledge_answer_citations_turn_ref",
        ),
    )
    op.create_index(
        "ix_knowledge_answer_citations_entry",
        "knowledge_answer_citations",
        ["project_id", "generation", "entry_id", "rev"],
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_index(
        "ix_knowledge_answer_citations_entry",
        table_name="knowledge_answer_citations",
    )
    op.drop_table("knowledge_answer_citations")
    op.drop_index(
        "ix_knowledge_retrieval_hits_entry", table_name="knowledge_retrieval_hits"
    )
    op.drop_index(
        "ix_knowledge_retrieval_hits_turn", table_name="knowledge_retrieval_hits"
    )
    op.drop_table("knowledge_retrieval_hits")
