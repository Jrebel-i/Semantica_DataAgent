"""Persist dispositions of individual uploaded Markdown chunks."""

import sqlalchemy as sa
from alembic import op

revision = "0070"
down_revision = "0069"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "document_extraction_watermarks",
        sa.Column("project_id", sa.String(), primary_key=True),
        sa.Column("generation", sa.String(), primary_key=True),
        sa.Column("doc_path", sa.String(), primary_key=True),
        sa.Column("chunk_ref", sa.String(), primary_key=True),
        sa.Column("section", sa.String(), nullable=False),
        sa.Column("chunk_sha256", sa.String(), nullable=False),
        sa.Column("content_version", sa.String(), nullable=False),
        sa.Column("disposition", sa.JSON(), nullable=False),
    )
    op.execute("""
        CREATE TRIGGER delete_generation_document_extraction_watermarks
        AFTER DELETE ON knowledge_generations
        BEGIN
            DELETE FROM document_extraction_watermarks
            WHERE generation = OLD.name AND project_id = OLD.project_id;
        END
    """)
    op.execute("""
        CREATE TRIGGER delete_project_document_extraction_watermarks AFTER DELETE ON projects
        BEGIN
            DELETE FROM document_extraction_watermarks WHERE project_id = OLD.id;
        END
    """)


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.execute("DROP TRIGGER delete_project_document_extraction_watermarks")
    op.execute("DROP TRIGGER delete_generation_document_extraction_watermarks")
    op.drop_table("document_extraction_watermarks")
