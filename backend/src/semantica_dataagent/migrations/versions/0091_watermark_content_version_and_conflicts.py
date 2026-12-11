"""Key extraction watermarks by document content and persist conflicts (#965).

Watermarks used to be scoped to one published generation, so pruning a
generation forced the same document bytes through extraction again.  The new
identity is ``(project_id, doc_path, chunk_ref)`` with ``content_version`` kept
as the value to compare; unchanged chunks survive generation cleanup while a
changed chunk no longer matches its old row.  Old rows are intentionally not
migrated: the table is rebuilt and the next pass extracts from scratch.
"""

import sqlalchemy as sa
from alembic import op

revision = "0091"
down_revision = "0090"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.execute(
        "DROP TRIGGER IF EXISTS delete_generation_document_extraction_watermarks"
    )
    op.execute("DROP TRIGGER IF EXISTS delete_project_document_extraction_watermarks")
    op.drop_table("document_extraction_watermarks")
    op.create_table(
        "document_extraction_watermarks",
        sa.Column("project_id", sa.String(), primary_key=True),
        sa.Column("doc_path", sa.String(), primary_key=True),
        sa.Column("chunk_ref", sa.String(), primary_key=True),
        sa.Column("section", sa.String(), nullable=False),
        sa.Column("chunk_sha256", sa.String(), nullable=False),
        sa.Column("content_version", sa.String(), nullable=False),
        sa.Column("disposition", sa.JSON(), nullable=False),
    )
    op.execute("""
        CREATE TRIGGER delete_project_document_extraction_watermarks AFTER DELETE ON projects
        BEGIN
            DELETE FROM document_extraction_watermarks WHERE project_id = OLD.id;
        END
    """)
    op.create_table(
        "conflict_records",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("fingerprint", sa.String(), nullable=False),
        sa.Column("target_key", sa.String(), nullable=False),
        sa.Column("category", sa.String()),
        sa.Column("doc_ref", sa.String(), nullable=False),
        sa.Column("section_ref", sa.String()),
        sa.Column("content_version", sa.String()),
        sa.Column("statement", sa.Text(), nullable=False),
        sa.Column("source_quote", sa.Text(), nullable=False),
        sa.Column("status", sa.String(), nullable=False, server_default="open"),
        sa.Column("adjudicated_by", sa.String()),
        sa.Column("adjudication_note", sa.Text()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("status IN ('open','adjudicated','superseded')"),
        sa.UniqueConstraint("project_id", "fingerprint"),
    )
    op.create_index(
        "ix_conflict_records_project_status",
        "conflict_records",
        ["project_id", "status"],
    )
    op.create_index(
        "ix_conflict_records_project_target",
        "conflict_records",
        ["project_id", "target_key"],
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_index("ix_conflict_records_project_target", table_name="conflict_records")
    op.drop_index("ix_conflict_records_project_status", table_name="conflict_records")
    op.drop_table("conflict_records")
    op.execute("DROP TRIGGER IF EXISTS delete_project_document_extraction_watermarks")
    op.drop_table("document_extraction_watermarks")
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
