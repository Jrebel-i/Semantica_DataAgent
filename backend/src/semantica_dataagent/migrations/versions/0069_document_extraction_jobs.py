"""Persist Markdown upload extraction jobs."""

import sqlalchemy as sa
from alembic import op

revision = "0069"
down_revision = "0068"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.create_table(
        "document_extraction_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("source_commit", sa.String(), nullable=False),
        sa.Column("doc_path", sa.String(), nullable=False),
        sa.Column("document_sha256", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("requester_id", sa.String(), nullable=False),
        sa.Column("build_requested", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("batch_id", sa.String()),
        sa.Column("generation", sa.String()),
        sa.Column("cursor", sa.String()),
        sa.Column("model_batches", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("message", sa.String()),
        sa.UniqueConstraint("project_id", "source_commit", "doc_path"),
        sa.CheckConstraint(
            "status IN ('pending','queued','running','succeeded','failed','skipped')"
        ),
    )
    op.create_index(
        "ix_document_extraction_jobs_status_project",
        "document_extraction_jobs",
        ["status", "project_id"],
    )
    op.execute("""
        CREATE TRIGGER delete_project_document_extraction_jobs AFTER DELETE ON projects
        BEGIN
            DELETE FROM document_extraction_jobs WHERE project_id = OLD.id;
        END
    """)


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.execute("DROP TRIGGER delete_project_document_extraction_jobs")
    op.drop_table("document_extraction_jobs")
