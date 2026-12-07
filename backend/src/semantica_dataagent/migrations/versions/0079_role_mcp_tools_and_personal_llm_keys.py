"""Add role mcp_tools column and personal_llm_keys table."""

import json

import sqlalchemy as sa
from alembic import op

revision = "0079"
down_revision = "0078"
branch_labels = None
depends_on = None

_KNOWN_MCP_TOOL_PERMISSIONS = {
    "describe_tables": "knowledge.read",
    "search_knowledge": "knowledge.query",
    "lookup_dim_values": "knowledge.read",
    "list_categories": "knowledge.read",
    "read_category_index": "knowledge.read",
    "read_document": "knowledge.read",
    "read_concept": "knowledge.read",
    "read_metric": "knowledge.read",
    "get_lineage": "knowledge.read",
    "read_task_sql": "knowledge.read",
    "validate_sql": "knowledge.query",
    "find_join_path": "knowledge.query",
    "request_clarification": "knowledge.query",
    "report_knowledge_gap": "correction.submit",
    "propose_correction": "correction.submit",
    "ask_dataagent": "knowledge.query",
    "sample_table_data": "sql.execute",
    "propose_query": "sql.execute",
    "execute_query": "sql.execute",
    "get_capabilities": "project.read",
}


def upgrade():
    op.execute("BEGIN IMMEDIATE")
    op.add_column("roles", sa.Column("mcp_tools", sa.Text(), nullable=True))

    conn = op.get_bind()
    rows = conn.execute(
        sa.text("SELECT id, permissions FROM roles WHERE mcp_tools IS NULL")
    ).fetchall()
    for role_id, raw_perms in rows:
        try:
            perms = set(json.loads(raw_perms or "[]"))
        except (TypeError, ValueError):
            perms = set()
        if role_id == "platform_admin":
            tools = sorted(_KNOWN_MCP_TOOL_PERMISSIONS)
        else:
            tools = sorted(
                tool
                for tool, perm in _KNOWN_MCP_TOOL_PERMISSIONS.items()
                if perm in perms
            )
        conn.execute(
            sa.text("UPDATE roles SET mcp_tools = :tools WHERE id = :id"),
            {"tools": json.dumps(tools), "id": role_id},
        )

    op.create_table(
        "personal_llm_keys",
        sa.Column("owner_id", sa.String(), primary_key=True),
        sa.Column("encrypted_key", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def downgrade():
    op.execute("BEGIN IMMEDIATE")
    op.drop_table("personal_llm_keys")
    op.drop_column("roles", "mcp_tools")
