"""Ticket #518: Full-surface REST/MCP permission matrix guard, and Spec #510 E2E acceptance."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from alembic import command
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

# Authoritative permission manifest for EVERY registered FastAPI route (method, path).
# Adding a new route without declaring its access policy here fails CI immediately.
REST_PERMISSION_MANIFEST: dict[tuple[str, str], str] = {
    # Public / self-authenticated / signed / anonymous links
    ("GET", "/healthz"): "public",
    ("GET", "/api/v1/auth/status"): "public",
    ("GET", "/api/v1/auth/dingtalk/start"): "public",
    ("POST", "/api/v1/auth/dingtalk/callback"): "public",
    ("POST", "/api/v1/auth/admin/login"): "public",
    ("PUT", "/api/v1/auth/admin/password"): "authenticated_self",
    ("POST", "/api/v1/auth/logout"): "authenticated_self",
    ("GET", "/api/v1/shared/{share_id}"): "anonymous_share",
    (
        "GET",
        "/api/v1/queries/{query_id}/download-link/{format}/{expires}/{signature}",
    ): "signed_download",
    ("GET", "/mcp"): "mcp_redirect",
    ("POST", "/mcp"): "mcp_redirect",
    ("DELETE", "/mcp"): "mcp_redirect",
    ("GET", "/api/v1/me"): "authenticated_self",
    ("GET", "/api/v1/me/sa"): "authenticated_self",
    ("POST", "/api/v1/me/sa"): "authenticated_self",
    ("DELETE", "/api/v1/me/sa"): "authenticated_self",
    ("GET", "/api/v1/me/mcp-sa"): "authenticated_self",
    ("POST", "/api/v1/me/mcp-sa"): "authenticated_self",
    ("DELETE", "/api/v1/me/mcp-sa/{sa_id}"): "authenticated_self",
    ("GET", "/api/v1/me/dtb-token"): "authenticated_self",
    ("PUT", "/api/v1/me/dtb-token"): "authenticated_self",
    ("GET", "/api/v1/me/llm-key"): "authenticated_self",
    ("PUT", "/api/v1/me/llm-key"): "authenticated_self",
    ("GET", "/api/v1/me/env-vars"): "authenticated_self",
    ("PUT", "/api/v1/me/env-vars/{name}"): "authenticated_self",
    ("DELETE", "/api/v1/me/env-vars/{name}"): "authenticated_self",
    ("GET", "/api/v1/me/agent-defaults/{agent_profile_id}"): "authenticated_self",
    ("PUT", "/api/v1/me/agent-defaults/{agent_profile_id}"): "authenticated_self",
    ("DELETE", "/api/v1/me/agent-defaults/{agent_profile_id}"): "authenticated_self",
    ("GET", "/api/v1/agents"): "authenticated_self",
    ("GET", "/api/v1/assistant-catalog"): "authenticated_self",
    ("GET", "/api/v1/assistant-defaults"): "authenticated_self",
    ("GET", "/api/v1/puller-plugins"): "authenticated_self",
    ("GET", "/api/v1/trace-source-plugins"): "authenticated_self",
    ("GET", "/api/v1/users"): "candidate_users",
    # Platform user & role management (Admin only)
    ("GET", "/api/v1/admin/users"): "platform:user.manage",
    ("GET", "/api/v1/admin/users/{user_id}"): "platform:user.manage",
    ("POST", "/api/v1/admin/users"): "platform:user.manage",
    ("POST", "/api/v1/admin/users/{user_id}/disable"): "platform:user.manage",
    ("POST", "/api/v1/admin/users/{user_id}/restore"): "platform:user.manage",
    ("POST", "/api/v1/admin/users/{user_id}/reset-token"): "platform:user.manage",
    ("PUT", "/api/v1/admin/users/{user_id}/roles"): "platform:role.manage",
    ("GET", "/api/v1/admin/roles"): "platform:role.manage",
    ("GET", "/api/v1/admin/roles/{role_id}"): "platform:role.manage",
    ("POST", "/api/v1/admin/roles"): "platform:role.manage",
    ("PATCH", "/api/v1/admin/roles/{role_id}"): "platform:role.manage",
    ("DELETE", "/api/v1/admin/roles/{role_id}"): "platform:role.manage",
    # Legacy compat token endpoints (Admin only)
    ("GET", "/api/v1/tokens"): "platform:user.manage",
    ("POST", "/api/v1/tokens"): "platform:user.manage",
    ("DELETE", "/api/v1/tokens/{token_id}"): "platform:user.manage",
    # Platform settings, providers, agent profiles/runners, plugins, filters, skills, eval tokens, query audit
    ("GET", "/api/v1/settings"): "platform:platform.settings",
    ("PUT", "/api/v1/settings"): "platform:platform.settings",
    ("GET", "/api/v1/filters"): "platform:platform.settings",
    ("PUT", "/api/v1/filters"): "platform:platform.settings",
    ("GET", "/api/v1/plugins"): "platform:platform.settings",
    ("PUT", "/api/v1/plugins/{category}/{plugin_id}"): "platform:platform.settings",
    ("POST", "/api/v1/eval-tokens"): "platform:platform.settings",
    ("POST", "/api/v1/eval-tokens/revoke"): "platform:platform.settings",
    ("GET", "/api/v1/query-audit"): "platform:platform.settings",
    ("GET", "/api/v1/providers"): "platform:platform.settings",
    ("POST", "/api/v1/providers"): "platform:platform.settings",
    ("PUT", "/api/v1/providers/{provider_id}"): "platform:platform.settings",
    ("DELETE", "/api/v1/providers/{provider_id}"): "platform:platform.settings",
    ("POST", "/api/v1/providers/{provider_id}/probe"): "platform:platform.settings",
    (
        "POST",
        "/api/v1/providers/{provider_id}/refresh-models",
    ): "platform:platform.settings",
    ("GET", "/api/v1/agent-profiles"): "platform:platform.settings",
    ("GET", "/api/v1/agent-profiles/{profile_id}"): "platform:platform.settings",
    ("POST", "/api/v1/agent-profiles"): "platform:platform.settings",
    ("PUT", "/api/v1/agent-profiles/{profile_id}"): "platform:platform.settings",
    ("DELETE", "/api/v1/agent-profiles/{profile_id}"): "platform:platform.settings",
    ("GET", "/api/v1/agent-runners"): "platform:platform.settings",
    ("POST", "/api/v1/agent-runners"): "platform:platform.settings",
    ("PUT", "/api/v1/agent-runners/{runner_id}"): "platform:platform.settings",
    ("GET", "/api/v1/skills"): "platform:platform.settings",
    ("POST", "/api/v1/skills"): "platform:platform.settings",
    ("POST", "/api/v1/skills/preview"): "platform:platform.settings",
    ("DELETE", "/api/v1/skills/{name}"): "platform:platform.settings",
    ("PUT", "/api/v1/skills/{name}/enabled"): "platform:platform.settings",
    ("GET", "/api/v1/skills/audit"): "platform:platform.settings",
    ("GET", "/api/v1/skills/available"): "project:project.read",
    ("GET", "/api/v1/skills/{name}/secrets"): "project:project.read",
    ("PUT", "/api/v1/skills/{name}/secrets/{secret_name}"): "project:project.read",
    ("DELETE", "/api/v1/skills/{name}/secrets/{secret_name}"): "project:project.read",
    # Project lifecycle, settings, members, audit
    ("GET", "/api/v1/projects"): "project:project.read",
    ("POST", "/api/v1/projects"): "platform:project.create",
    ("PATCH", "/api/v1/projects/{project_id}"): "project:project.rename",
    ("POST", "/api/v1/projects/{project_id}/archive"): "platform:project.lifecycle",
    ("POST", "/api/v1/projects/{project_id}/restore"): "platform:project.lifecycle",
    ("POST", "/api/v1/projects/{project_id}/delete"): "platform:project.lifecycle",
    ("GET", "/api/v1/projects/{project_id}/members"): "project:member.manage",
    (
        "GET",
        "/api/v1/projects/{project_id}/delegatable-roles",
    ): "project:member.manage",
    (
        "PUT",
        "/api/v1/projects/{project_id}/members/{token_id}",
    ): "project:member.manage",
    (
        "DELETE",
        "/api/v1/projects/{project_id}/members/{token_id}",
    ): "project:member.manage",
    ("GET", "/api/v1/projects/{project_id}/audit"): "project:member.manage",
    ("GET", "/api/v1/projects/{project_id}/retrieval"): "project:project.settings",
    ("PUT", "/api/v1/projects/{project_id}/retrieval"): "project:project.settings",
    (
        "GET",
        "/api/v1/projects/{project_id}/retrieval/history",
    ): "project:project.settings",
    ("GET", "/api/v1/projects/{project_id}/schedule"): "project:project.settings",
    ("PUT", "/api/v1/projects/{project_id}/schedule"): "project:project.settings",
    ("GET", "/api/v1/projects/{project_id}/auto-build"): "project:project.settings",
    ("PUT", "/api/v1/projects/{project_id}/auto-build"): "project:project.settings",
    ("GET", "/api/v1/projects/{project_id}/adapters"): "project:project.read",
    ("PUT", "/api/v1/projects/{project_id}/adapters"): "project:project.settings",
    ("GET", "/api/v1/projects/{project_id}/source-status"): "project:project.read",
    (
        "GET",
        "/api/v1/projects/{project_id}/category-freezes",
    ): "project:knowledge.read",
    (
        "POST",
        "/api/v1/projects/{project_id}/category-freezes/{category}/freeze",
    ): "project:knowledge.publish",
    (
        "POST",
        "/api/v1/projects/{project_id}/category-freezes/{category}/unfreeze",
    ): "project:knowledge.publish",
    ("GET", "/api/v1/projects/{project_id}/rerank"): "project:project.read",
    ("PUT", "/api/v1/projects/{project_id}/rerank"): "project:project.settings",
    ("GET", "/api/v1/projects/{project_id}/export/ossie"): "project:knowledge.read",
    # Datasource / pull instances & query executors
    ("GET", "/api/v1/datasource-graph"): "project:knowledge.read",
    ("GET", "/api/v1/pulls"): "project:project.read",
    ("GET", "/api/v1/projects/{project_id}/pull-instances"): "project:project.read",
    (
        "POST",
        "/api/v1/projects/{project_id}/pull-instances",
    ): "project:datasource.manage",
    (
        "PUT",
        "/api/v1/projects/{project_id}/pull-instances/{instance_id}",
    ): "project:datasource.manage",
    (
        "DELETE",
        "/api/v1/projects/{project_id}/pull-instances/{instance_id}",
    ): "project:datasource.manage",
    (
        "POST",
        "/api/v1/projects/{project_id}/pull-instances/{instance_id}/pull",
    ): "project:datasource.manage",
    ("GET", "/api/v1/projects/{project_id}/executors"): "project:project.read",
    ("PUT", "/api/v1/projects/{project_id}/executors"): "project:executor.manage",
    # Discovery & Evolution
    (
        "GET",
        "/api/v1/projects/{project_id}/discovery-config",
    ): "project:discovery.manage",
    (
        "PUT",
        "/api/v1/projects/{project_id}/discovery-config",
    ): "project:discovery.manage",
    (
        "POST",
        "/api/v1/projects/{project_id}/discovery-config/check",
    ): "project:discovery.manage",
    ("GET", "/api/v1/coverage"): "project:discovery.manage",
    ("GET", "/api/v1/settings/ontology-schema"): "project:project.settings",
    ("PUT", "/api/v1/settings/ontology-schema"): "project:project.settings",
    (
        "GET",
        "/api/v1/projects/{project_id}/migrate-documents",
    ): "project:discovery.manage",
    (
        "GET",
        "/api/v1/projects/{project_id}/migration-snapshot",
    ): "project:discovery.manage",
    (
        "POST",
        "/api/v1/projects/{project_id}/migrate-documents",
    ): "project:discovery.manage",
    (
        "POST",
        "/api/v1/projects/{project_id}/migrate-documents/preview",
    ): "project:discovery.manage",
    (
        "GET",
        "/api/v1/projects/{project_id}/documents/migration-result",
    ): "project:discovery.manage",
    (
        "GET",
        "/api/v1/projects/{project_id}/migrate-documents/{task_id}",
    ): "project:discovery.manage",
    (
        "POST",
        "/api/v1/projects/{project_id}/migrate-documents/{task_id}/retry",
    ): "project:discovery.manage",
    ("GET", "/api/v1/migrations/{snapshot_id}/status"): "project:discovery.manage",
    ("GET", "/api/v1/migrations/{snapshot_id}/obligations"): "project:discovery.manage",
    ("POST", "/api/v1/migrations/{snapshot_id}/reviews"): "project:discovery.manage",
    ("POST", "/api/v1/migrations/{snapshot_id}/scan"): "project:discovery.manage",
    ("POST", "/api/v1/migrations/{snapshot_id}/adopt"): "project:knowledge.publish",
    (
        "GET",
        "/api/v1/migrations/{snapshot_id}/preview-adopt",
    ): "project:discovery.manage",
    (
        "POST",
        "/api/v1/migrations/categories/{category}/release",
    ): "project:knowledge.publish",
    (
        "GET",
        "/api/v1/migrations/{snapshot_id}/adjudications",
    ): "project:discovery.manage",
    (
        "POST",
        "/api/v1/migrations/{snapshot_id}/adjudications",
    ): "project:discovery.manage",
    (
        "POST",
        "/api/v1/migrations/{snapshot_id}/adjudications/{adjudication_id}/reopen",
    ): "project:discovery.manage",
    ("GET", "/api/v1/discovery/context"): "project:discovery.manage",
    ("POST", "/api/v1/discovery/context/backfill"): "project:discovery.manage",
    ("GET", "/api/v1/discovery/runs"): "project:discovery.manage",
    ("POST", "/api/v1/discovery/runs"): "project:discovery.manage",
    ("GET", "/api/v1/discovery/runs/{run_id}"): "project:discovery.manage",
    ("GET", "/api/v1/projects/{project_id}/discovery/runs"): "project:discovery.manage",
    (
        "POST",
        "/api/v1/projects/{project_id}/discovery/runs",
    ): "project:discovery.manage",
    (
        "GET",
        "/api/v1/projects/{project_id}/discovery/runs/{run_id}",
    ): "project:discovery.manage",
    (
        "GET",
        "/api/v1/projects/{project_id}/evolution-policy",
    ): "project:evolution.manage",
    (
        "PUT",
        "/api/v1/projects/{project_id}/evolution-policy",
    ): "project:evolution.manage",
    (
        "GET",
        "/api/v1/projects/{project_id}/evolution/config",
    ): "project:evolution.manage",
    (
        "PUT",
        "/api/v1/projects/{project_id}/evolution/config",
    ): "project:evolution.manage",
    ("GET", "/api/v1/projects/{project_id}/evolution/runs"): "project:evolution.manage",
    (
        "POST",
        "/api/v1/projects/{project_id}/evolution/runs",
    ): "project:evolution.manage",
    (
        "GET",
        "/api/v1/projects/{project_id}/evolution/runs/{run_id}",
    ): "project:evolution.manage",
    # Knowledge read, browse, search, builds, source uploads, corrections, gaps, historical tickets, eval questions
    ("GET", "/api/v1/adjudications"): "project:knowledge.read",
    ("GET", "/api/v1/tables"): "project:knowledge.read",
    ("GET", "/api/v1/tables/{database}/{table}"): "project:knowledge.read",
    ("GET", "/api/v1/table-lineage"): "project:knowledge.read",
    ("GET", "/api/v1/column-lineage"): "project:knowledge.read",
    ("GET", "/api/v1/ontology-graph"): "project:knowledge.read",
    ("GET", "/api/v1/concepts"): "project:knowledge.read",
    ("GET", "/api/v1/metrics"): "project:knowledge.read",
    ("GET", "/api/v1/metrics/{ref}"): "project:knowledge.read",
    ("GET", "/api/v1/overrides"): "project:knowledge.read",
    ("GET", "/api/v1/concepts/{ref}"): "project:knowledge.read",
    ("GET", "/api/v1/categories"): "project:knowledge.read",
    ("GET", "/api/v1/category-index"): "project:knowledge.read",
    ("GET", "/api/v1/document"): "project:knowledge.read",
    ("GET", "/api/v1/search"): "project:knowledge.query",
    ("GET", "/api/v1/skill"): "project:knowledge.read",
    ("GET", "/api/v1/relationships/cardinality"): "project:knowledge.publish",
    ("POST", "/api/v1/relationships/cardinality"): "project:knowledge.publish",
    ("GET", "/api/v1/generations"): "project:knowledge.read",
    ("POST", "/api/v1/generations/{name}/switch"): "project:knowledge.publish",
    ("POST", "/api/v1/generations/{name}/abandon"): "project:knowledge.publish",
    ("GET", "/api/v1/builds"): "project:knowledge.read",
    ("GET", "/api/v1/builds/{build_id}"): "project:knowledge.read",
    ("POST", "/api/v1/builds"): "project:build.run",
    (
        "POST",
        "/api/v1/impact/entities/{entity_ref}/acknowledge",
    ): "project:impact.acknowledge",
    ("GET", "/api/v1/source/files"): "project:knowledge.edit",
    ("GET", "/api/v1/source/file"): "project:knowledge.edit",
    ("GET", "/api/v1/source/history"): "project:knowledge.edit",
    ("GET", "/api/v1/source/diff"): "project:knowledge.edit",
    ("GET", "/api/v1/documents/extraction-jobs"): "project:knowledge.read",
    ("POST", "/api/v1/documents/extraction-jobs/recover"): "project:knowledge.publish",
    ("POST", "/api/v1/source/upload"): "project:knowledge.edit",
    ("POST", "/api/v1/source/upload/preview"): "project:knowledge.edit",
    ("GET", "/api/v1/discovery/plans/{plan_id}"): "project:correction.review",
    ("POST", "/api/v1/discovery/plans/{plan_id}/approve"): "project:correction.review",
    ("GET", "/api/v1/corrections"): "project:correction.review",
    ("GET", "/api/v1/corrections/{proposal_id}"): "project:correction.review",
    ("GET", "/api/v1/corrections/auto-apply/summary"): "project:correction.review",
    ("GET", "/api/v1/corrections/auto-apply/statistics"): "project:correction.review",
    (
        "POST",
        "/api/v1/corrections/auto-apply/{proposal_id}/review",
    ): "project:correction.review",
    ("POST", "/api/v1/corrections"): "project:correction.submit",
    ("POST", "/api/v1/corrections/draft"): "project:correction.submit",
    ("POST", "/api/v1/corrections/{proposal_id}/approve"): "project:correction.review",
    ("POST", "/api/v1/corrections/{proposal_id}/reject"): "project:correction.review",
    ("POST", "/api/v1/corrections/{proposal_id}/revert"): "project:correction.review",
    ("GET", "/api/v1/knowledge-citations"): "project:knowledge.read",
    ("GET", "/api/v1/knowledge-gaps"): "project:knowledge.read",
    ("POST", "/api/v1/knowledge-gaps/{gap_id}/review"): "project:correction.review",
    ("GET", "/api/v1/historical-tickets"): "project:knowledge.read",
    ("POST", "/api/v1/historical-tickets"): "project:knowledge.edit",
    ("PATCH", "/api/v1/historical-tickets/{slug}"): "project:knowledge.edit",
    ("DELETE", "/api/v1/historical-tickets/{slug}"): "project:knowledge.edit",
    ("GET", "/api/v1/eval-questions"): "project:knowledge.read",
    ("POST", "/api/v1/eval-questions"): "project:knowledge.edit",
    ("PATCH", "/api/v1/eval-questions/{question_id}"): "project:knowledge.edit",
    ("DELETE", "/api/v1/eval-questions/{question_id}"): "project:knowledge.edit",
    # Conversations, history, SQL execution, download, and sharing
    ("GET", "/api/v1/conversations"): "project:history.read_own",
    ("GET", "/api/v1/conversations/{conversation_id}"): "project:history.read_own",
    ("PATCH", "/api/v1/conversations/{conversation_id}"): "project:history.read_own",
    ("DELETE", "/api/v1/conversations/{conversation_id}"): "project:history.read_own",
    ("POST", "/api/v1/conversations/{conversation_id}/end"): "project:history.read_own",
    ("POST", "/api/v1/conversations/ask"): "project:knowledge.query",
    ("POST", "/api/v1/conversations/ask-with-attachments"): "project:knowledge.query",
    ("GET", "/api/v1/conversations/{conversation_id}/turns/{turn_id}/events"): (
        "project:history.read_own"
    ),
    ("POST", "/api/v1/conversations/{conversation_id}/turns/{turn_id}/cancel"): (
        "project:history.read_own"
    ),
    (
        "POST",
        "/api/v1/conversations/{conversation_id}/turns/{turn_id}/feedback",
    ): "project:history.read_own",
    (
        "DELETE",
        "/api/v1/conversations/{conversation_id}/turns/{turn_id}/feedback",
    ): "project:history.read_own",
    (
        "GET",
        "/api/v1/conversations/{conversation_id}/share",
    ): "project:history.read_own",
    (
        "POST",
        "/api/v1/conversations/{conversation_id}/share",
    ): "project:conversation.share",
    (
        "DELETE",
        "/api/v1/conversations/{conversation_id}/share",
    ): "project:history.read_own",
    (
        "POST",
        "/api/v1/conversations/{conversation_id}/turns/{turn_id}/queries/{query_id}/execute",
    ): "project:sql.execute",
    (
        "POST",
        "/api/v1/conversations/{conversation_id}/turns/{turn_id}/clarifications/answer",
    ): "project:history.read_own",
    ("POST", "/api/v1/queries/plan"): "project:sql.execute",
    ("POST", "/api/v1/queries/{query_id}/execute"): "project:sql.execute",
    ("GET", "/api/v1/queries/{query_id}"): "project:history.read_own",
    ("GET", "/api/v1/queries/{query_id}/provenance"): "project:history.read_own",
    ("GET", "/api/v1/queries/{query_id}/download"): "project:result.download",
    ("POST", "/api/v1/queries/{query_id}/download-links"): "project:result.download",
}


def test_every_rest_route_is_declared_in_permission_manifest():
    from semantica_dataagent.app import app
    from semantica_dataagent.permissions import ALL_PERMISSIONS

    openapi = app.openapi()
    discovered: set[tuple[str, str]] = {
        (method.upper(), path)
        for path, ops in openapi["paths"].items()
        for method in ops
        if method.lower() in {"get", "post", "put", "patch", "delete"}
    }
    for route in app.routes:
        methods = getattr(route, "methods", None) or ()
        path = getattr(route, "path", None)
        if path == "/mcp":
            for method in methods:
                if method not in {"HEAD", "OPTIONS"}:
                    discovered.add((method, path))

    manifest_keys = set(REST_PERMISSION_MANIFEST)
    missing = sorted(discovered - manifest_keys)
    stale = sorted(manifest_keys - discovered)
    assert not missing, (
        f"Undeclared REST routes (add to permission manifest): {missing}"
    )
    assert not stale, f"Stale routes in permission manifest: {stale}"

    for (method, path), policy in REST_PERMISSION_MANIFEST.items():
        if policy.startswith(("platform:", "project:")):
            perm = policy.split(":", 1)[1]
            assert perm in ALL_PERMISSIONS, (
                f"Unknown permission {perm!r} on {method} {path}"
            )


def test_protected_rest_manifest_rejects_anonymous_requests(tmp_path, monkeypatch):
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "anonymous-matrix.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    initialize()
    failures = []
    with TestClient(app, raise_server_exceptions=False) as client:
        for (method, path), policy in REST_PERMISSION_MANIFEST.items():
            if policy in {"public", "anonymous_share", "signed_download"}:
                continue
            url = re.sub(r"\{[^}]+\}", "1", path)
            response = client.request(method, url, json={})
            if response.status_code != 401:
                failures.append((method, path, response.status_code))
    assert not failures


def test_every_mcp_tool_is_declared_in_mcp_tool_permissions():
    from semantica_dataagent.app import create_mcp
    from semantica_dataagent.permissions import ALL_PERMISSIONS, MCP_TOOL_PERMISSIONS
    from semantica_dataagent.project_types import TOOL_PROJECT_TYPES

    registered = {tool.name for tool in create_mcp()._tool_manager.list_tools()}
    assert registered == set(TOOL_PROJECT_TYPES)
    assert registered == set(MCP_TOOL_PERMISSIONS), (
        f"MCP_TOOL_PERMISSIONS drift: missing={registered - set(MCP_TOOL_PERMISSIONS)}, "
        f"extra={set(MCP_TOOL_PERMISSIONS) - registered}"
    )
    for name, perm in MCP_TOOL_PERMISSIONS.items():
        assert perm in ALL_PERMISSIONS, f"Unknown MCP permission {perm!r} for {name}"


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _assert_mcp_role_matrix(client, tokens_by_role, project_id, monkeypatch):
    from mcp.types import (
        CallToolRequest,
        CallToolRequestParams,
        ListToolsRequest,
        TextContent,
    )
    from semantica_dataagent.app import create_mcp
    from semantica_dataagent.auth import Requester
    from semantica_dataagent.mcp_context import bind_mcp_context

    valid_arguments = {
        "describe_tables": {"names": ["demo.orders"]},
        "search_knowledge": {"query": "orders", "scope": "tables"},
        "lookup_dim_values": {"table": "demo.orders", "keyword": "test"},
        "list_categories": {},
        "list_documents": {},
        "read_category_index": {"category": "metrics"},
        "read_document": {"doc_id": "document:metrics/orders.md"},
        "read_concept": {"ref": "concept:orders"},
        "read_metric": {"ref": "metric:order-count"},
        "get_lineage": {"table": "demo.orders"},
        "read_task_sql": {"task_id": "test"},
        "validate_sql": {"sql": "SELECT 1"},
        "find_join_path": {"tables": ["demo.orders", "demo.items"]},
        "request_clarification": {
            "questions": [
                {
                    "question": "Which measure?",
                    "options": [{"label": "A", "ref": "a"}, {"label": "B", "ref": "b"}],
                }
            ],
        },
        "report_knowledge_gap": {"question": "Missing?", "missing": "definition"},
        "propose_correction": {
            "target": "document:metrics/orders.md",
            "patch": "fix",
            "reason": "test",
        },
        "ask_dataagent": {"question": "What is an order?"},
        "sample_table_data": {"table": "demo.orders"},
        "propose_query": {"sql": "SELECT 1"},
        "execute_query": {},
        "get_capabilities": {},
    }
    sql_tools = {"sample_table_data", "propose_query", "execute_query"}
    dispatched = []

    async def record_dispatch(name, arguments):
        dispatched.append(name)
        return [TextContent(type="text", text="{}")], {"result": {}}

    server = create_mcp()
    handlers = server._mcp_server.request_handlers
    monkeypatch.setattr(server, "call_tool", record_dispatch)
    assert set(valid_arguments) == {
        tool.name for tool in server._tool_manager.list_tools()
    }

    async def check_calls(allowed):
        listing = await handlers[ListToolsRequest](
            ListToolsRequest(method="tools/list")
        )
        assert {tool.name for tool in listing.root.tools} == allowed
        for name, arguments in valid_arguments.items():
            dispatched.clear()
            result = await handlers[CallToolRequest](
                CallToolRequest(
                    method="tools/call",
                    params=CallToolRequestParams(name=name, arguments=arguments),
                )
            )
            assert bool(result.root.isError) is (name not in allowed), (
                name,
                result.root.structuredContent,
            )
            assert dispatched == ([name] if name in allowed else [])
            if name not in allowed:
                assert result.root.structuredContent["message"] == "Permission required"

    for role, token in tokens_by_role.items():
        me = client.get("/api/v1/me", headers=_h(token)).json()
        requester = Requester(id=me["user_id"], role=me["role"], token=token)
        allowed = set(valid_arguments)
        if role != "platform_admin":
            allowed -= sql_tools
        with bind_mcp_context(
            requester, project_id=project_id, suppress_trajectory=True
        ):
            asyncio.run(check_calls(allowed))


def test_four_preset_roles_and_legacy_compat_paths_matrix(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "matrix.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    admin_token = initialize()
    with TestClient(app) as c:
        proj = c.post(
            "/api/v1/projects",
            headers=_h(admin_token),
            json={"name": "MatrixProj", "type": "warehouse"},
        ).json()
        pid = proj["id"]

        km = c.post(
            "/api/v1/admin/users",
            headers=_h(admin_token),
            json={"name": "KM", "role": "user", "projects": []},
        ).json()
        assert (
            c.put(
                f"/api/v1/admin/users/{km['id']}/roles",
                headers=_h(admin_token),
                json={"role_ids": ["knowledge_maintainer"]},
            ).status_code
            == 200
        )
        pm = c.post(
            "/api/v1/admin/users",
            headers=_h(admin_token),
            json={
                "name": "PM",
                "role": "user",
                "projects": [{"project_id": pid, "role": "admin"}],
            },
        ).json()
        pu = c.post(
            "/api/v1/admin/users",
            headers=_h(admin_token),
            json={
                "name": "PU",
                "role": "user",
                "projects": [{"project_id": pid, "role": "member"}],
            },
        ).json()

        tokens_by_role = {
            "platform_admin": admin_token,
            "knowledge_maintainer": km["token"],
            "project_manager": pm["token"],
            "platform_user": pu["token"],
        }

        retrieval = f"/api/v1/projects/{pid}/retrieval"
        for role in ("knowledge_maintainer", "platform_user"):
            denied = c.put(
                retrieval,
                headers=_h(tokens_by_role[role]),
                json={"knowledge_retrieval_mode": "structured"},
            )
            assert denied.status_code in {403, 404}
        changed = c.put(
            retrieval,
            headers=_h(pm["token"]),
            json={"knowledge_retrieval_mode": "hybrid"},
        )
        assert changed.status_code == 200, changed.text
        history = c.get(f"{retrieval}/history", headers=_h(pm["token"])).json()
        assert history[0]["actor_id"] == pm["id"]
        assert history[0]["verified"]

        _assert_mcp_role_matrix(c, tokens_by_role, pid, monkeypatch)

        # A manual request must still satisfy the plan route's project permission.
        rejected = c.post(
            "/api/v1/queries/plan",
            params={"project": pid},
            headers=_h(km["token"]),
            json={"sql": "SELECT 1", "semantic_mode": "manual", "source": "rest"},
        )
        assert rejected.status_code in {403, 404}

        # /api/v1/me accessible to all 4 roles
        for rname, tok in tokens_by_role.items():
            me = c.get("/api/v1/me", headers=_h(tok))
            assert me.status_code == 200, (rname, me.text)
            assert "user_id" in me.json() and "permissions" in me.json()

        # Legacy & new Admin-only paths: only platform_admin allowed (200), others 403
        admin_only_gets = [
            "/api/v1/admin/users",
            "/api/v1/admin/roles",
            "/api/v1/tokens",
            "/api/v1/plugins",
            "/api/v1/filters",
            "/api/v1/settings",
        ]
        for path in admin_only_gets:
            assert c.get(path, headers=_h(admin_token)).status_code == 200, path
            for non_admin in (
                "knowledge_maintainer",
                "project_manager",
                "platform_user",
            ):
                assert (
                    c.get(path, headers=_h(tokens_by_role[non_admin])).status_code
                    == 403
                ), (path, non_admin)

        cardinality_path = "/api/v1/relationships/cardinality"
        for role, token in tokens_by_role.items():
            authorized = role in {"platform_admin", "knowledge_maintainer"}
            listing = c.get(
                cardinality_path, params={"project": pid}, headers=_h(token)
            )
            assert listing.status_code == (200 if authorized else 403), listing.text
            declaration = c.post(
                cardinality_path,
                params={"project": pid},
                headers=_h(token),
                json={
                    "declarations": [
                        {"ref": "relationship:missing", "cardinality": "one_to_one"}
                    ]
                },
            )
            assert declaration.status_code == (404 if authorized else 403), (
                declaration.text
            )

        # /api/v1/eval-tokens: platform_admin only
        assert (
            c.post(
                "/api/v1/eval-tokens",
                headers=_h(admin_token),
                json={"project_id": pid},
            ).status_code
            == 201
        )
        for non_admin in ("knowledge_maintainer", "project_manager", "platform_user"):
            assert (
                c.post(
                    "/api/v1/eval-tokens",
                    headers=_h(tokens_by_role[non_admin]),
                    json={"project_id": pid},
                ).status_code
                == 403
            )

        # /api/v1/users?project=<pid> & /api/v1/projects/<pid>/members: platform_admin & project_manager
        for allowed_role in ("platform_admin", "project_manager"):
            assert (
                c.get(
                    "/api/v1/users",
                    params={"project": pid},
                    headers=_h(tokens_by_role[allowed_role]),
                ).status_code
                == 200
            )
            assert (
                c.get(
                    f"/api/v1/projects/{pid}/members",
                    headers=_h(tokens_by_role[allowed_role]),
                ).status_code
                == 200
            )
        for denied_role in ("knowledge_maintainer", "platform_user"):
            assert (
                c.get(
                    "/api/v1/users",
                    params={"project": pid},
                    headers=_h(tokens_by_role[denied_role]),
                ).status_code
                == 403
            )
            assert (
                c.get(
                    f"/api/v1/projects/{pid}/members",
                    headers=_h(tokens_by_role[denied_role]),
                ).status_code
                == 403
            )

        # /api/v1/projects/<pid>/discovery-config: platform_admin allowed; plain KM/PM/PU denied (403)
        assert (
            c.get(
                f"/api/v1/projects/{pid}/discovery-config", headers=_h(admin_token)
            ).status_code
            == 200
        )
        for denied_role in ("knowledge_maintainer", "project_manager", "platform_user"):
            assert (
                c.get(
                    f"/api/v1/projects/{pid}/discovery-config",
                    headers=_h(tokens_by_role[denied_role]),
                ).status_code
                == 403
            )


def test_spec_510_end_to_end_legacy_upgrade_rollback_and_auth_enforcement(
    tmp_path: Path, monkeypatch
):
    db_path = tmp_path / "prod-legacy.db"
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(db_path))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())

    from semantica_dataagent.app import app
    from semantica_dataagent.auth import issue_agent_credential
    from semantica_dataagent.cli import _migration_config
    from semantica_dataagent.db import Conversation, QueryAudit, Turn, digest, sessions
    from semantica_dataagent.legacy_migration import (
        restore_database_backup,
        run_offline_migration,
        verify_migrated_database,
        write_triage_manifest,
    )
    from semantica_dataagent.permissions import (
        BackgroundAuthorizationError,
        authorize_background_initiator,
    )

    cfg = _migration_config()
    command.upgrade(cfg, "0054")

    admin_tok = "legacy-admin-secret-01"
    human1_tok = "legacy-human-same-name-1"
    human2_tok = "legacy-human-same-name-2"
    revoked_tok = "legacy-revoked-secret"
    eval_orphan_tok = "legacy-eval-orphan-secret"

    with sqlite3.connect(db_path) as conn:
        for tok, name, role, tid, revoked in [
            (admin_tok, "RootAdmin", "admin", "u-admin", 0),
            (human1_tok, "SameName", "user", "u-h1", 0),
            (human2_tok, "SameName", "user", "u-h2", 0),
            (revoked_tok, "LeftEmployee", "user", "u-rev", 1),
            (eval_orphan_tok, "eval-temp-runner", "user", "u-eval", 0),
        ]:
            conn.execute(
                "INSERT INTO tokens (digest, name, role, id, created_at, last_used_at, revoked) "
                "VALUES (?, ?, ?, ?, '2026-01-01 00:00:00', NULL, ?)",
                (digest(tok), name, role, tid, revoked),
            )
        conn.execute("INSERT INTO project_members VALUES ('default', 'u-h1', 'admin')")
        conn.execute("INSERT INTO project_members VALUES ('default', 'u-h2', 'member')")
        conn.execute(
            "INSERT INTO project_members VALUES ('default', 'u-eval', 'member')"
        )
        conn.execute(
            "INSERT INTO conversations (id, owner_id, project_id, title, agent, provider_id, "
            "model, resumable, created_at, updated_at) VALUES "
            "('c-h1', 'u-h1', 'default', 'H1 Conv', 'pi', 'p1', 'm1', 1, '2026-01-01', '2026-01-01'), "
            "('c-h2', 'u-h2', 'default', 'H2 Conv', 'pi', 'p1', 'm1', 1, '2026-01-01', '2026-01-01')"
        )
        conn.commit()

    command.upgrade(cfg, "0058")

    # 1. Triage detects eval orphan & flags same-name humans (never auto-merged)
    manifest = write_triage_manifest(db_path, tmp_path / "triage.json")
    assert any(c["token_id"] == "u-eval" for c in manifest["candidates"])
    assert any(g["name"] == "SameName" for g in manifest["same_name_groups"])

    # 2. Offline migration with backup + decisions (confirm eval orphan) + read-only verification
    triage_decisions = {"u-eval": "eval", "u-h1": "human", "u-h2": "human"}
    mig = run_offline_migration(db_path, triage_decisions=triage_decisions)
    assert mig.backup is not None and mig.backup.exists()
    report = verify_migrated_database(db_path)
    assert report.ok, report.errors

    # 3. Rollback drill restores 0058 cleanly, then re-run offline migration for live REST/MCP checks
    restore_database_backup(mig.backup, db_path)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0058",
        )
    run_offline_migration(db_path, triage_decisions=triage_decisions)

    # 4. Live REST/MCP/runner verification on upgraded DB
    with TestClient(app) as c:
        # Same-name humans remain independent and isolated; eval orphan and revoked cannot log in
        assert c.get("/api/v1/me", headers=_h(eval_orphan_tok)).status_code == 401
        assert c.get("/api/v1/me", headers=_h(revoked_tok)).status_code == 401
        h1_convs = c.get("/api/v1/conversations", headers=_h(human1_tok)).json()
        h2_convs = c.get("/api/v1/conversations", headers=_h(human2_tok)).json()
        assert [x["id"] for x in h1_convs] == ["c-h1"]
        assert [x["id"] for x in h2_convs] == ["c-h2"]

        # Eval credential cannot log in to workbench/REST
        eval_issued = c.post(
            "/api/v1/eval-tokens",
            headers=_h(admin_tok),
            json={"project_id": "default"},
        ).json()
        assert c.get("/api/v1/me", headers=_h(eval_issued["token"])).status_code == 401

        # AgentCredential bound to version 1; cannot log in to REST; invalidated on concurrent reset
        with sessions().begin() as db:
            conv = db.get(Conversation, "c-h1")
            turn = Turn(
                conversation_id=conv.id,
                sequence=1,
                question="q",
                status="running",
                answer="",
                sql="[]",
                citations="[]",
            )
            db.add(turn)
            db.flush()
            turn_id = turn.id
        agent_tok = issue_agent_credential("u-h1", "c-h1", turn_id, "default")
        assert c.get("/api/v1/me", headers=_h(agent_tok)).status_code == 401

        # Concurrent reset: one 200, one 409; old login token & stale AgentCredential 401 + attributed
        barrier = Barrier(2)

        def _reset():
            barrier.wait(timeout=5)
            return c.post(
                "/api/v1/admin/users/u-h1/reset-token",
                headers=_h(admin_tok),
                json={"expected_credential_version": 1},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            r1, r2 = pool.submit(_reset), pool.submit(_reset)
            res = [r1.result(), r2.result()]
        assert sorted(r.status_code for r in res) == [200, 409]

        mcp_stale = c.post(
            "/mcp/",
            headers={
                "Authorization": f"Bearer {agent_tok}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Host": "127.0.0.1:8000",
                "X-Dataagent-Conversation-Id": "c-h1",
                "X-Dataagent-Turn-Id": str(turn_id),
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_capabilities", "arguments": {}},
            },
        )
        assert mcp_stale.status_code == 401
        with sessions()() as db:
            audits = (
                db.query(QueryAudit)
                .filter_by(owner_id="u-h1", status="rejected_401")
                .all()
            )
            assert len(audits) >= 1

        # Last active platform admin & last explicit project manager both protected (409)
        assert (
            c.post(
                "/api/v1/admin/users/u-admin/disable", headers=_h(admin_tok)
            ).status_code
            == 409
        )
        assert (
            c.post(
                "/api/v1/admin/users/u-h1/disable", headers=_h(admin_tok)
            ).status_code
            == 409
        )

        # Disabled/missing initiator halts manual background run
        with sessions()() as db:
            with pytest.raises(BackgroundAuthorizationError):
                authorize_background_initiator(
                    db,
                    user_id="u-rev",
                    permission="discovery.manage",
                    project_id="default",
                )
            with pytest.raises(BackgroundAuthorizationError):
                authorize_background_initiator(
                    db,
                    user_id="u-missing",
                    permission="discovery.manage",
                    project_id="default",
                )


def test_impact_acknowledge_requires_project_permission_and_rejects_cross_project_run(
    tmp_path: Path, monkeypatch
):
    from urllib.parse import quote

    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize
    from semantica_dataagent.db import ChangeImpactRun, sessions

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "impact-matrix.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    admin_token = initialize()
    with TestClient(app) as c:
        first = c.post(
            "/api/v1/projects",
            headers=_h(admin_token),
            json={"name": "Impact A", "type": "warehouse"},
        ).json()["id"]
        second = c.post(
            "/api/v1/projects",
            headers=_h(admin_token),
            json={"name": "Impact B", "type": "warehouse"},
        ).json()["id"]
        manager = c.post(
            "/api/v1/admin/users",
            headers=_h(admin_token),
            json={
                "name": "Impact Manager",
                "role": "user",
                "projects": [{"project_id": first, "role": "admin"}],
            },
        ).json()
        member = c.post(
            "/api/v1/admin/users",
            headers=_h(admin_token),
            json={
                "name": "Impact Member",
                "role": "user",
                "projects": [{"project_id": first, "role": "member"}],
            },
        ).json()
        with sessions().begin() as db:
            first_run = ChangeImpactRun(
                project_id=first,
                instance_id="orders",
                base_commit="a" * 40,
                head_commit="b" * 40,
                status="completed",
                analysis_result={},
            )
            second_run = ChangeImpactRun(
                project_id=second,
                instance_id="orders",
                base_commit="c" * 40,
                head_commit="d" * 40,
                status="completed",
                analysis_result={},
            )
            db.add_all([first_run, second_run])
            db.flush()
            first_run_id, second_run_id = first_run.id, second_run.id

        entity = quote("table:lake.sales.orders", safe="")
        body = {"impact_run_id": first_run_id, "reason_type": "schema_drift"}
        assert (
            c.post(
                f"/api/v1/impact/entities/{entity}/acknowledge",
                params={"project": first},
                headers=_h(member["token"]),
                json=body,
            ).status_code
            == 403
        )
        assert (
            c.post(
                f"/api/v1/impact/entities/{entity}/acknowledge",
                params={"project": first},
                headers=_h(manager["token"]),
                json={"impact_run_id": second_run_id, "reason_type": "schema_drift"},
            ).status_code
            == 404
        )
        assert (
            c.post(
                f"/api/v1/impact/entities/{entity}/acknowledge",
                params={"project": second},
                headers=_h(manager["token"]),
                json={"impact_run_id": second_run_id, "reason_type": "schema_drift"},
            ).status_code
            == 404
        )
