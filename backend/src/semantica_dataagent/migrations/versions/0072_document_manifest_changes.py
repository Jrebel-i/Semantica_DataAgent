"""Persist published Markdown manifests and document change events."""

import sqlalchemy as sa
from alembic import op

revision = "0072"
down_revision = "0071"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.add_column("builds", sa.Column("source_manifest", sa.String()))
    op.add_column("builds", sa.Column("document_changes", sa.String()))
    op.execute("DROP TRIGGER delete_project_document_extraction_jobs")
    op.create_table(
        "document_extraction_jobs_0072",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("source_commit", sa.String()),
        sa.Column("build_id", sa.Integer()),
        sa.Column("event_key", sa.String(), nullable=False),
        sa.Column("doc_path", sa.String(), nullable=False),
        sa.Column("change_type", sa.String(), nullable=False, server_default="A"),
        sa.Column("old_doc_path", sa.String()),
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
        sa.UniqueConstraint("project_id", "event_key", "doc_path"),
        sa.CheckConstraint(
            "status IN ('pending','queued','running','succeeded','failed','skipped')"
        ),
        sa.CheckConstraint("change_type IN ('A','M','R','D')"),
    )
    op.execute(
        """
        INSERT INTO document_extraction_jobs_0072
          (id, project_id, source_commit, build_id, event_key, doc_path,
           change_type, old_doc_path, document_sha256, status, requester_id,
           build_requested, batch_id, generation, cursor, model_batches,
           created_at, updated_at, message)
        SELECT id, project_id, source_commit, NULL, 'commit:' || source_commit,
               doc_path, 'A', NULL, document_sha256, status, requester_id,
               build_requested, batch_id, generation, cursor, model_batches,
               created_at, updated_at, message
        FROM document_extraction_jobs
        """
    )
    op.drop_table("document_extraction_jobs")
    op.rename_table("document_extraction_jobs_0072", "document_extraction_jobs")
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
    op.create_table(
        "document_extraction_jobs_0071",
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
    op.execute(
        """
        INSERT INTO document_extraction_jobs_0071
          (id, project_id, source_commit, doc_path, document_sha256, status,
           requester_id, build_requested, batch_id, generation, cursor,
           model_batches, created_at, updated_at, message)
        SELECT id, project_id, coalesce(source_commit, event_key), doc_path,
               document_sha256, status, requester_id, build_requested, batch_id,
               generation, cursor, model_batches, created_at, updated_at, message
        FROM document_extraction_jobs
        """
    )
    op.drop_table("document_extraction_jobs")
    op.rename_table("document_extraction_jobs_0071", "document_extraction_jobs")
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
    op.drop_column("builds", "document_changes")
    op.drop_column("builds", "source_manifest")
