"""REST API time fields carry an explicit UTC offset.

The API contract is ISO 8601 with a timezone.  Values already stored without
one in SQLite are UTC, so serialization must not expose them as local/naive
timestamps.
"""

import base64
import json
import re
import subprocess
from datetime import datetime

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

TIME_NAME = re.compile(r"(^|_)(at|date|time|timestamp|deadline)$")
REVIEW_DATE_MODELS = {"AutoApplySummary", "AutoApplyReviewWindow"}
UTC_SUFFIX = re.compile(r"Z$")


def time_fields(payload, path=""):
    if isinstance(payload, dict):
        for key, value in payload.items():
            child = f"{path}.{key}" if path else key
            if TIME_NAME.search(key):
                yield child, value
            yield from time_fields(value, child)
    elif isinstance(payload, list):
        for index, value in enumerate(payload):
            yield from time_fields(value, f"{path}[{index}]")


def utc_failures(payload, path=""):
    failures = []
    for field, value in time_fields(payload, path):
        if value is None:
            continue
        if not isinstance(value, str) or not UTC_SUFFIX.search(value):
            failures.append(f"{field}={value!r}")
    return failures


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    token = initialize()
    with TestClient(app) as test_client:
        yield test_client, token


def test_openapi_declares_every_time_field_as_datetime():
    from semantica_dataagent.app import app

    failures = []
    for model, schema in app.openapi()["components"]["schemas"].items():
        for name, prop in schema.get("properties", {}).items():
            if not TIME_NAME.search(name):
                continue
            variants = prop.get("anyOf", [prop])
            concrete = [item for item in variants if item.get("type") != "null"]
            expected_format = (
                "date"
                if name == "date" and model in REVIEW_DATE_MODELS
                else "date-time"
            )
            if not concrete or any(
                item.get("format") != expected_format for item in concrete
            ):
                failures.append(f"{model}.{name}")
    assert not failures, f"time fields without date-time schema: {failures}"


def test_document_migration_time_fields_have_utc_offset(client, monkeypatch):
    from semantica_dataagent import document_api
    from semantica_dataagent.db import DiscoveryRun, DocumentMigrationRun, sessions

    doc_ref = "document:sales/orders.md"
    project_path = "/api/v1/projects/default"
    batch_path = f"{project_path}/migrate-documents"
    stamp = datetime(2026, 1, 1)
    with sessions().begin() as db:
        db.add(
            DiscoveryRun(
                id="time-batch",
                status="completed",
                trigger_type="document_migration",
                config_snapshot=json.dumps({"targets": [doc_ref]}),
                created_at=stamp,
                started_at=stamp,
                finished_at=stamp,
            )
        )
        db.add(
            DocumentMigrationRun(
                task_id="time-batch",
                project_id="default",
                status="completed",
                created_at_ns=1,
                updated_at_ns=1,
                roots_json=json.dumps([doc_ref]),
                closure_json=json.dumps([doc_ref]),
                total=1,
                processed=1,
                config_snapshot_json="{}",
            )
        )
    monkeypatch.setattr(
        document_api,
        "list_categories",
        lambda *_: [
            {
                "ref": "category:sales",
                "name": "sales",
                "description": "",
                "documents": [{"ref": doc_ref, "path": "orders.md"}],
            }
        ],
    )
    test_client, token = client
    headers = {"Authorization": f"Bearer {token}"}
    for path, params in (
        ("/api/v1/categories", {}),
        (batch_path, {}),
        (f"{batch_path}/time-batch", {}),
        (f"{project_path}/documents/migration-result", {"doc_ref": doc_ref}),
    ):
        response = test_client.get(path, headers=headers, params=params)
        assert response.status_code == 200, response.text
        fields = list(time_fields(response.json()))
        assert fields and all(
            value == "2026-01-01T00:00:00Z" for _, value in fields if value
        )


def test_rest_time_fields_have_utc_offset(client, monkeypatch):
    from semantica_dataagent import agent_runner, upload_extraction
    from semantica_dataagent.db import (
        AgentProfile,
        AgentRunnerRecord,
        Build,
        Conversation,
        ConversationShare,
        CorrectionProposal,
        DiscoveryCandidate,
        DiscoveryRun,
        EvolutionCheckpoint,
        EvolutionRound,
        EvolutionRun,
        GenerationPointer,
        KnowledgeAnswerCitation,
        KnowledgeGap,
        KnowledgeGeneration,
        PersonalDtbToken,
        ProjectAudit,
        ProjectEvolutionConfig,
        ProjectPullInstance,
        Provider,
        PullRecord,
        QueryExecution,
        QueryPlanBinding,
        SkillAudit,
        Turn,
        User,
        UserAgentDefault,
        digest,
        sessions,
    )

    class ReadyRunner:
        agent_id = "pi"

        def available(self):
            return True

    monkeypatch.setitem(agent_runner.RUNNERS, "pi", ReadyRunner())

    c, admin_token = client
    headers = {"Authorization": f"Bearer {admin_token}"}
    with sessions().begin() as db:
        owner = (
            db.query(User)
            .filter_by(credential_digest=digest(admin_token))
            .one_or_none()
        )
        upload_owner_id = owner.id
        build = Build(
            generation="naive",
            status="succeeded",
            started_at="2026-01-01T00:00:00",
            finished_at="2026-01-01T00:01:00",
            counts="{}",
            logs=json.dumps(
                [
                    {
                        "timestamp": "2026-01-01T00:00:00",
                        "stage": "build",
                        "level": "info",
                        "message": "started",
                    }
                ]
            ),
        )
        db.add(build)
        db.flush()
        db.add_all(
            [
                CorrectionProposal(
                    id="time-proposal",
                    owner_id=owner.id,
                    target="field:shop.orders.id",
                    patch="new",
                    original_patch="new",
                    original="old",
                    diff="diff",
                    reason="reason",
                    status="reverted",
                    reviewer_id=owner.id,
                    reviewed_at=datetime(2026, 1, 1),
                    reverted_at=datetime(2026, 1, 2),
                    revert_commit_sha="deadbeef",
                    created_at=datetime(2026, 1, 1),
                ),
                QueryExecution(
                    id="time-query",
                    owner_id=owner.id,
                    sql="SELECT 1",
                    status="planned",
                    created_at=datetime(2026, 1, 1),
                ),
                KnowledgeGap(
                    id="time-gap",
                    owner_id=owner.id,
                    question="question",
                    missing="missing",
                    created_at=datetime(2026, 1, 1),
                ),
                ProjectAudit(
                    project_id="default",
                    actor_id=owner.id,
                    actor_name="time",
                    action="project.create",
                    detail="{}",
                    created_at=datetime(2026, 1, 1),
                ),
                SkillAudit(
                    actor_id=owner.id,
                    action="upload",
                    skill_name="time-skill",
                    created_at=datetime(2026, 1, 1),
                ),
                KnowledgeGeneration(
                    name="naive", build_id=build.id, created_at="2026-01-01T00:00:00"
                ),
                GenerationPointer(id=1, generation="naive"),
                Provider(
                    id="provider",
                    name="Local",
                    type="openai-completions",
                    base_url="http://127.0.0.1:1",
                    models='["model"]',
                    catalog_models='["model"]',
                    catalog_fetched_at=datetime(2026, 1, 1),
                    catalog_status="ok",
                    created_at=datetime(2026, 1, 1),
                    updated_at=datetime(2026, 1, 1),
                ),
                AgentRunnerRecord(
                    id="time-runner",
                    display_name="Time Runner",
                    npm_package="@org/time",
                    package_version="1.0.0",
                    executable="time-runner",
                    adapter_id="pi",
                    builtin=False,
                    created_at=datetime(2026, 1, 1),
                    updated_at=datetime(2026, 1, 1),
                ),
                AgentProfile(
                    id="time-profile",
                    name="Time Profile",
                    runner_id="pi",
                    enabled=True,
                    is_system_default=False,
                    default_provider_id="provider",
                    default_model="model",
                    provider_models='{"provider": ["model"]}',
                    pending_verification_models="{}",
                    version=1,
                    created_at=datetime(2026, 1, 1),
                    updated_at=datetime(2026, 1, 1),
                ),
                UserAgentDefault(
                    owner_id=owner.id,
                    agent_profile_id="time-profile",
                    provider_id="provider",
                    model="model",
                    updated_at=datetime(2026, 1, 1),
                ),
                Conversation(
                    id="conversation",
                    owner_id=owner.id,
                    title="question",
                    agent="pi",
                    provider_id="provider",
                    model="model",
                    created_at=datetime(2026, 1, 1),
                    updated_at=datetime(2026, 1, 1),
                ),
                ConversationShare(
                    id="time-share-token-01",
                    conversation_id="conversation",
                    owner_id=owner.id,
                    created_at=datetime(2026, 1, 1),
                ),
                Turn(
                    conversation_id="conversation",
                    sequence=1,
                    question="question",
                    status="completed",
                    answer="answer",
                    sql=json.dumps(
                        [
                            {
                                "sql": "SELECT id FROM shop.orders",
                                "dialect": "hive",
                                "validated": True,
                            }
                        ]
                    ),
                    citations="[]",
                    started_at=datetime(2026, 1, 1),
                    finished_at=datetime(2026, 1, 1, 0, 1),
                ),
                PullRecord(
                    project_id="default",
                    status="succeeded",
                    started_at=datetime(2026, 1, 1),
                    finished_at=datetime(2026, 1, 1, 0, 1),
                    tables=1,
                    tasks=0,
                ),
                ProjectPullInstance(
                    project_id="default",
                    id="time-inst",
                    plugin_id="dtb",
                    display_name="Time Instance",
                    last_triggered_at=datetime(2026, 1, 1, 2, 0),
                    created_at=datetime(2026, 1, 1),
                    updated_at=datetime(2026, 1, 1, 1, 0),
                ),
                ProjectEvolutionConfig(
                    project_id="default",
                    enabled=True,
                    trace_source_plugin="langfuse",
                    schedule_cron="0 2 * * *",
                    timezone="Asia/Shanghai",
                    last_trace_timestamp=datetime(2026, 1, 1, 1, 0),
                    last_triggered_at=datetime(2026, 1, 1, 2, 0),
                    created_at=datetime(2026, 1, 1),
                    updated_at=datetime(2026, 1, 1),
                ),
                EvolutionCheckpoint(
                    project_id="default",
                    checkpoint_trajectory_id=1,
                    checkpoint_at=datetime(2026, 1, 1),
                    last_run_id="evo-time-1",
                    updated_at=datetime(2026, 1, 1),
                ),
                EvolutionRun(
                    id="evo-time-1",
                    project_id="default",
                    trigger_type="manual",
                    status="succeeded",
                    signal_summary=json.dumps(
                        {
                            "trace_source_plugin": "langfuse",
                            "traces_fetched": 2,
                            "proposals_created": 1,
                            "duplicates_skipped": 0,
                            "window_since": "2026-01-01T00:00:00",
                            "window_until": "2026-01-01T00:02:00",
                            "summary": "ok",
                        }
                    ),
                    started_at=datetime(2026, 1, 1),
                    finished_at=datetime(2026, 1, 1, 0, 2),
                    created_at=datetime(2026, 1, 1),
                ),
                EvolutionRound(
                    id="evo-round-1",
                    run_id="evo-time-1",
                    project_id="default",
                    round_number=1,
                    signal_kind="search_detour",
                    hypothesis="h",
                    decision="accept",
                    started_at=datetime(2026, 1, 1),
                    finished_at=datetime(2026, 1, 1, 0, 1),
                ),
                DiscoveryRun(
                    id="disc-time-1",
                    project_id="default",
                    status="completed",
                    mine_query_history=True,
                    probe_relationships=True,
                    seed_eval_drafts=False,
                    config_snapshot="{}",
                    created_by=owner.id,
                    started_at=datetime(2026, 1, 1),
                    finished_at=datetime(2026, 1, 1, 0, 2),
                    created_at=datetime(2026, 1, 1),
                ),
                DiscoveryCandidate(
                    id="disc-cand-1",
                    run_id="disc-time-1",
                    project_id="default",
                    candidate_kind="relationship",
                    target="relationship:shop.orders:shop.users:fk_orders_users",
                    evidence_json='{"overlap_ratio": 0.95, "join_matched": true}',
                    decision="proposed",
                    created_at=datetime(2026, 1, 1),
                ),
            ]
        )
        db.flush()
        build_id = build.id
        turn_id = (
            db.query(Turn.id)
            .filter(Turn.conversation_id == "conversation", Turn.sequence == 1)
            .scalar()
        )

    with sessions().begin() as db:
        db.add(
            KnowledgeAnswerCitation(
                project_id="default",
                generation="naive",
                conversation_id="conversation",
                turn_id=turn_id,
                entry_id="orders/policy",
                rev="a" * 32,
                ref=f"knowledge:orders/policy@{'a' * 32}",
                created_at=datetime(2026, 1, 1),
            )
        )

    from semantica_dataagent import (
        crypto,
        discovery_runner,
        evolution_runner,
        project_context,
        pull_service,
    )

    with sessions().begin() as db:
        owner = (
            db.query(User)
            .filter_by(credential_digest=digest(admin_token))
            .one_or_none()
        )
        db.add(
            PersonalDtbToken(
                owner_id=owner.id,
                encrypted_token=crypto.encrypt("time-dtb-token"),
            )
        )
        project_context.upsert_plugin_config(
            db,
            "executor",
            "dtb_ai_gateway",
            True,
            {"base_url": "http://dtb.local", "timeout_seconds": 30},
        )

    monkeypatch.setattr(
        discovery_runner,
        "execute_discovery_run",
        lambda run_id, **kwargs: None,
    )
    monkeypatch.setattr(
        evolution_runner, "execute_evolution_run", lambda run_id, **kwargs: None
    )
    monkeypatch.setattr(
        pull_service,
        "run_instance_pull",
        lambda project_id, instance_id, *, trigger_type="manual", force=False: (
            PullRecord(
                id=1000,
                project_id=project_id,
                instance_id=instance_id,
                plugin_id="dtb",
                trigger_type="forced" if force else trigger_type,
                status="succeeded",
                started_at=datetime(2026, 1, 1),
                finished_at=datetime(2026, 1, 1, 0, 1),
                tables=2,
                tasks=1,
                warnings='["dim_x carry-forward"]',
            )
        ),
    )
    issued = c.post(
        "/api/v1/tokens", headers=headers, json={"name": "time", "role": "user"}
    )
    switched = c.post("/api/v1/generations/naive/switch", headers=headers)
    assert switched.status_code == 200, switched.text
    feedback_resp = c.post(
        f"/api/v1/conversations/conversation/turns/{turn_id}/feedback",
        headers=headers,
        json={"rating": "accurate"},
    )
    assert feedback_resp.status_code == 201, feedback_resp.text
    eval_created = c.post(
        "/api/v1/eval-questions",
        headers=headers,
        json={
            "question": "时间测试评测题",
            "caliber": "测试口径",
            "reference_sql": "SELECT id FROM shop.orders",
            "dialect": "hive",
        },
    )
    assert eval_created.status_code == 201, eval_created.text
    eval_qid = eval_created.json()["id"]
    eval_patched = c.patch(
        f"/api/v1/eval-questions/{eval_qid}",
        headers=headers,
        json={"notes": "updated"},
    )
    assert eval_patched.status_code == 200, eval_patched.text
    evo_triggered = c.post("/api/v1/projects/default/evolution/runs", headers=headers)
    assert evo_triggered.status_code == 202, evo_triggered.text
    disc_triggered = c.post("/api/v1/discovery/runs", headers=headers)
    assert disc_triggered.status_code == 202, disc_triggered.text
    proj_disc_runs = c.get("/api/v1/projects/default/discovery/runs", headers=headers)
    assert proj_disc_runs.status_code == 200, proj_disc_runs.text
    proj_disc_run = c.get(
        "/api/v1/projects/default/discovery/runs/disc-time-1", headers=headers
    )
    assert proj_disc_run.status_code == 200, proj_disc_run.text
    gap_reviewed = c.post(
        "/api/v1/knowledge-gaps/time-gap/review",
        headers=headers,
        json={"status": "confirmed"},
    )
    assert gap_reviewed.status_code == 200, gap_reviewed.text
    me_default_get = c.get("/api/v1/me/agent-defaults/time-profile", headers=headers)
    assert me_default_get.status_code == 200, me_default_get.text
    me_default_put = c.put(
        "/api/v1/me/agent-defaults/time-profile",
        headers=headers,
        json={"provider_id": "provider", "model": "model"},
    )
    assert me_default_put.status_code == 200, me_default_put.text
    admin_user_created = c.post(
        "/api/v1/admin/users",
        headers=headers,
        json={"name": "Time User", "role": "user"},
    )
    assert admin_user_created.status_code == 201, admin_user_created.text
    admin_user_id = admin_user_created.json()["id"]
    admin_user_reset = c.post(
        f"/api/v1/admin/users/{admin_user_id}/reset-token",
        headers=headers,
        json={"expected_credential_version": 1},
    )
    assert admin_user_reset.status_code == 200, admin_user_reset.text
    admin_user_disabled = c.post(
        f"/api/v1/admin/users/{admin_user_id}/disable",
        headers=headers,
    )
    assert admin_user_disabled.status_code == 200, admin_user_disabled.text
    admin_user_restored = c.post(
        f"/api/v1/admin/users/{admin_user_id}/restore",
        headers=headers,
        json={"expected_credential_version": 2},
    )
    assert admin_user_restored.status_code == 200, admin_user_restored.text

    upload_extraction.record_upload(
        "default",
        "a" * 40,
        {"knowledge/time/reference.md": b"example"},
        upload_owner_id,
    )
    with sessions().begin() as db:
        db.add(
            QueryPlanBinding(
                query_id="time-query",
                metric_ref="metric:order-total",
                version="mv1:bbbbbbbbbbbb",
                binding_source="inferred",
                metric_snapshot={
                    "expression": "SUM(total)",
                    "filters": [],
                    "grain_json": None,
                    "source": "ossie",
                    "paths": ["ossie/model.yaml"],
                },
            )
        )
    provenance = c.get("/api/v1/queries/time-query/provenance", headers=headers)
    assert provenance.status_code == 200, provenance.text
    assert provenance.json()["query"]["created_at"] == "2026-01-01T00:00:00Z"
    assert (
        provenance.json()["plan_bindings"][0]["metric_version_snapshot"]["expression"]
        == "SUM(total)"
    )
    changed = c.put(
        "/api/v1/projects/default/retrieval",
        headers=headers,
        json={"knowledge_retrieval_mode": "rag"},
    )
    assert changed.status_code == 200, changed.text

    from semantica_dataagent.template_contract import load_default_template

    template_url = "/api/v1/settings/ontology-schema"
    template_fields = load_default_template("ontology_template")["fields"]
    template_updated = c.put(
        template_url,
        headers=headers,
        json={"ontology_template": {"fields": template_fields}},
    )
    assert template_updated.status_code == 200
    template_read = c.get(template_url, headers=headers)
    assert template_read.status_code == 200
    for response in (template_updated, template_read):
        assert response.json()["ontology_template"]["activated_at"]

    payloads = {
        "ontology_schema_put": template_updated.json(),
        "ontology_schema_get": template_read.json(),
        "query_provenance": provenance.json(),
        "admin_roles": c.get("/api/v1/admin/roles", headers=headers).json(),
        "admin_role": c.get(
            "/api/v1/admin/roles/platform_admin", headers=headers
        ).json(),
        "admin_users": c.get("/api/v1/admin/users", headers=headers).json(),
        "admin_user": c.get(
            f"/api/v1/admin/users/{admin_user_id}", headers=headers
        ).json(),
        "document_extraction_jobs": c.get(
            "/api/v1/documents/extraction-jobs", headers=headers
        ).json(),
        "admin_user_created": admin_user_created.json(),
        "admin_user_reset": admin_user_reset.json(),
        "admin_user_disabled": admin_user_disabled.json(),
        "admin_user_restored": admin_user_restored.json(),
        "token_issued": issued.json(),
        "tokens": c.get("/api/v1/tokens", headers=headers).json(),
        "auto_apply_summary": c.get(
            "/api/v1/corrections/auto-apply/summary", headers=headers
        ).json(),
        "corrections": c.get("/api/v1/corrections", headers=headers).json(),
        "correction": c.get(
            "/api/v1/corrections/time-proposal", headers=headers
        ).json(),
        "knowledge_gaps": c.get("/api/v1/knowledge-gaps", headers=headers).json(),
        "knowledge_citations": c.get(
            "/api/v1/knowledge-citations",
            headers=headers,
            params={"entry_id": "orders/policy", "generation": "naive"},
        ).json(),
        "knowledge_gap_review": gap_reviewed.json(),
        "build": c.get(f"/api/v1/builds/{build_id}", headers=headers).json(),
        "builds": c.get("/api/v1/builds", headers=headers).json(),
        "pull_instance_trigger": c.post(
            "/api/v1/projects/default/pull-instances/time-inst/pull", headers=headers
        ).json(),
        "pulls": c.get("/api/v1/pulls", headers=headers).json(),
        "pull_instances": c.get(
            "/api/v1/projects/default/pull-instances", headers=headers
        ).json(),
        "generations": c.get("/api/v1/generations", headers=headers).json(),
        "providers": c.get("/api/v1/providers", headers=headers).json(),
        "agent_profiles": c.get("/api/v1/agent-profiles", headers=headers).json(),
        "agent_profile": c.get(
            "/api/v1/agent-profiles/time-profile", headers=headers
        ).json(),
        "agent_runners": c.get("/api/v1/agent-runners", headers=headers).json(),
        "personal_agent_default_get": me_default_get.json(),
        "personal_agent_default_put": me_default_put.json(),
        "conversations": c.get("/api/v1/conversations", headers=headers).json(),
        "conversation": c.get(
            "/api/v1/conversations/conversation", headers=headers
        ).json(),
        "conversation_share_get": c.get(
            "/api/v1/conversations/conversation/share", headers=headers
        ).json(),
        "conversation_share_post": c.post(
            "/api/v1/conversations/conversation/share", headers=headers
        ).json(),
        "shared_conversation": c.get("/api/v1/shared/time-share-token-01").json(),
        "projects": c.get("/api/v1/projects", headers=headers).json(),
        "retrieval_history": c.get(
            "/api/v1/projects/default/retrieval/history", headers=headers
        ).json(),
        "project_audit": c.get(
            "/api/v1/projects/default/audit", headers=headers
        ).json(),
        "skill_audit": c.get("/api/v1/skills/audit", headers=headers).json(),
        "evolution_config": c.get(
            "/api/v1/projects/default/evolution/config", headers=headers
        ).json(),
        "discovery_config": c.get(
            "/api/v1/projects/default/discovery-config", headers=headers
        ).json(),
        "discovery_runs": c.get("/api/v1/discovery/runs", headers=headers).json(),
        "discovery_run": c.get(
            "/api/v1/discovery/runs/disc-time-1", headers=headers
        ).json(),
        "discovery_run_triggered": disc_triggered.json(),
        "project_discovery_runs": proj_disc_runs.json(),
        "project_discovery_run": proj_disc_run.json(),
        "evolution_runs": c.get(
            "/api/v1/projects/default/evolution/runs", headers=headers
        ).json(),
        "evolution_run": c.get(
            "/api/v1/projects/default/evolution/runs/evo-time-1", headers=headers
        ).json(),
        "evolution_run_triggered": evo_triggered.json(),
        "turn_feedback": feedback_resp.json(),
        "eval_question_created": eval_created.json(),
        "eval_questions": c.get("/api/v1/eval-questions", headers=headers).json(),
        "eval_question_patched": eval_patched.json(),
        "eval_token_issued": c.post(
            "/api/v1/eval-tokens",
            headers=headers,
            json={"project_id": "default"},
        ).json(),
    }
    failures = {
        name: problems
        for name, payload in payloads.items()
        if (problems := utc_failures(payload))
    }
    assert not failures, f"time fields without UTC offset: {failures}"
    assert payloads["providers"][0]["catalog_fetched_at"] == "2026-01-01T00:00:00Z"
    assert payloads["conversation_share_get"]["created_at"] == "2026-01-01T00:00:00Z"
    assert payloads["shared_conversation"]["shared_at"] == "2026-01-01T00:00:00Z"
    assert "fallback_reason" in payloads["build"]
    assert payloads["pull_instance_trigger"]["instance_id"] == "time-inst"
    assert payloads["pull_instance_trigger"]["warnings"] == ["dim_x carry-forward"]


def test_source_history_time_has_utc_offset(client, tmp_path):
    c, admin_token = client
    headers = {"Authorization": f"Bearer {admin_token}"}
    repo = tmp_path / "repository"
    repo.mkdir()
    (repo / "note.md").write_text("one\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "note.md"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "first",
        ],
        cwd=repo,
        check=True,
    )
    assert (
        c.put(
            "/api/v1/settings",
            headers=headers,
            json={"values": {"source_directory": str(repo)}},
        ).status_code
        == 200
    )
    history = c.get(
        "/api/v1/source/history", headers=headers, params={"path": "note.md"}
    )
    assert history.status_code == 200, history.text
    assert not utc_failures(history.json()), history.text


def test_category_freeze_time_fields_have_utc_offset(client, tmp_path, monkeypatch):
    from semantica_dataagent import migration_snapshots
    from semantica_dataagent.source_directory import consistent_read, git

    monkeypatch.setattr(migration_snapshots, "read_generation_units", lambda *_: [])
    c, admin_token = client
    headers = {"Authorization": f"Bearer {admin_token}"}
    repo = tmp_path / "freeze-repository"
    assert (
        c.put(
            "/api/v1/settings",
            headers=headers,
            json={"values": {"source_directory": str(repo)}},
        ).status_code
        == 200
    )

    def upload(name):
        response = c.post(
            "/api/v1/source/upload",
            headers=headers,
            json={
                "target": "knowledge/sales",
                "files": [
                    {
                        "path": name,
                        "content_base64": base64.b64encode(b"one\n").decode(),
                    }
                ],
            },
        )
        assert response.status_code == 200, response.text

    upload("a.md")
    with consistent_read(repo) as root:
        first = git(root, "rev-parse", "HEAD").decode().strip()
    upload("b.md")

    frozen = c.post(
        "/api/v1/projects/default/category-freezes/sales/freeze",
        headers=headers,
        json={"source_commit": first, "accepted_entries": []},
    )
    assert frozen.status_code == 200, frozen.text
    assert not utc_failures(frozen.json()), frozen.text
    assert frozen.json()["frozen_at"].endswith("Z")
    assert frozen.json()["increment"]["commits"][0]["date"].endswith("Z")

    matrix = c.get("/api/v1/projects/default/category-freezes", headers=headers)
    assert matrix.status_code == 200, matrix.text
    assert not utc_failures(matrix.json()), matrix.text


def test_provenance_approval_times_use_utc():
    from semantica_dataagent.query_api import ProvenanceApproval, ProvenanceBuild

    payload = ProvenanceApproval(
        origin="human",
        tier="manual",
        reviewed_at=datetime(2026, 1, 1),
        commit_sha="a" * 40,
        revert_commit_sha="b" * 40,
        reverted_at=datetime.fromisoformat("2026-01-02T08:00:00+08:00"),
        build=ProvenanceBuild(id=1, generation="published", git_commit=None),
    ).model_dump(mode="json")
    assert payload["reviewed_at"] == "2026-01-01T00:00:00Z"
    assert payload["reverted_at"] == "2026-01-02T00:00:00Z"


def test_mcp_sa_and_dingtalk_login_times_use_utc(client):
    c, admin_token = client
    headers = {"Authorization": f"Bearer {admin_token}"}
    created = c.post("/api/v1/me/mcp-sa", headers=headers, json={"name": "cli-sa"})
    assert created.status_code == 201, created.text
    assert not utc_failures(created.json()), created.text

    listed = c.get("/api/v1/me/mcp-sa", headers=headers)
    assert listed.status_code == 200, listed.text
    assert not utc_failures(listed.json()), listed.text
