import logging

import pytest
from semantica_dataagent import document_migration


def test_partition_documents_skips_existing_structured_entries():
    docs = [
        {"ref": "document:a/x.md"},
        {"ref": "document:a/y.md", "coexistence": {"entries": ["knowledge:x"]}},
    ]
    assert document_migration.partition_documents(docs) == (
        ["document:a/x.md"],
        ["document:a/y.md"],
    )


def test_closure_depth_and_limit(monkeypatch):
    def read(ref, **kwargs):
        n = int(ref.split("/")[-1].split(".")[0])
        return {
            "ref": ref,
            "category": "a",
            "path": f"{n}.md",
            "content": f"[[{n + 1}.md]]",
        }

    monkeypatch.setattr(document_migration.document_api, "read_document", read)
    docs, truncated = document_migration.resolve_closure(["document:a/0.md"], "p")
    assert len(docs) == 6
    assert truncated


def test_associate_catalog_matches_table_and_field_names(monkeypatch):
    monkeypatch.setattr(
        document_migration.knowledge,
        "describe",
        lambda **kw: [
            {
                "ref": "table:db.orders",
                "name": "orders",
                "fields": [{"name": "customer_id"}],
            },
            {"ref": "table:db.other", "name": "other", "fields": []},
        ],
    )
    result = document_migration.associate_catalog([{"content": "customer_id"}], "p")
    assert [x["name"] for x in result] == ["orders"]


def test_model_observations_require_quotes_from_target(monkeypatch):
    monkeypatch.setattr(
        document_migration.knowledge_synthesizer,
        "invoke_llm_json",
        lambda *args: {"statements": ["Orders exclude test accounts."]},
    )
    target = {
        "ref": "document:a/x.md",
        "category": "a",
        "content": "Orders exclude test accounts.",
    }
    unit = document_migration.extract_observations(target, [], [], {})
    assert unit.observations[0]["evidence"]["statement"] == target["content"]
    assert unit.observations[0]["disposition"] == "deferred"


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("订单，金额：100（元）", "订单,金额:100(元)"),
        ("orders   exclude\ttest", "orders exclude test"),
        ("line one\nline two", "line one line two"),
        ("a、b。c", "a,b.c"),
        ("“超额”与‘折扣’", "\"超额\"与'折扣'"),
    ],
)
def test_normalize_quote_text_folds_representation_only_differences(left, right):
    normalize = document_migration.normalize_quote_text
    assert normalize(left) == normalize(right)


def test_normalize_quote_text_keeps_substantive_changes_distinct():
    normalize = document_migration.normalize_quote_text
    assert normalize("use net amount") != normalize("use paid amount")
    assert normalize("订单金额使用实付金额") not in normalize("订单金额使用应付金额")


def test_model_observations_accept_normalized_quote_and_keep_model_text(monkeypatch):
    rewritten = "订单金额使用实付金额,不包含运费."
    monkeypatch.setattr(
        document_migration.knowledge_synthesizer,
        "invoke_llm_json",
        lambda *args: {"statements": [rewritten]},
    )
    target = {
        "ref": "document:a/x.md",
        "category": "a",
        "content": "订单金额使用实付金额，不包含运费。",
    }
    unit = document_migration.extract_observations(target, [], [], {})
    assert unit.observations[0]["evidence"]["statement"] == rewritten


def test_extract_observations_retries_once_then_succeeds(monkeypatch):
    prompts = []
    results = iter(
        [
            {"statements": ["Use net amount for orders."]},
            {"statements": ["Use paid amount for orders."]},
        ]
    )

    def invoke(_provider, system_prompt, _payload):
        prompts.append(system_prompt)
        return next(results)

    monkeypatch.setattr(
        document_migration.knowledge_synthesizer, "invoke_llm_json", invoke
    )
    target = {
        "ref": "document:a/x.md",
        "category": "a",
        "content": "Use paid amount for orders.",
    }
    unit = document_migration.extract_observations(target, [], [], {})
    assert len(prompts) == 2
    assert "不要改写" in prompts[1]
    assert (
        unit.observations[0]["evidence"]["statement"] == "Use paid amount for orders."
    )


def test_extract_observations_retry_failure_logs_diagnostics(monkeypatch, caplog):
    prompts = []

    def invoke(_provider, system_prompt, _payload):
        prompts.append(system_prompt)
        return {"statements": ["Orders exclude sample accounts."]}

    monkeypatch.setattr(
        document_migration.knowledge_synthesizer, "invoke_llm_json", invoke
    )
    target = {
        "ref": "document:a/x.md",
        "category": "a",
        "content": "Orders exclude test accounts.",
    }
    with (
        caplog.at_level(
            logging.WARNING, logger="semantica_dataagent.document_migration"
        ),
        pytest.raises(document_migration.MigrationTaskError) as excinfo,
    ):
        document_migration.extract_observations(target, [], [], {})
    assert "invalid statements" in str(excinfo.value)
    assert len(prompts) == 2
    warnings = [record.getMessage() for record in caplog.records]
    assert any(
        "第 1 条" in message
        and "首处差异位置 15" in message
        and "Orders exclude sample accounts." in message
        for message in warnings
    )


def test_task_inserts_obligations_into_its_own_snapshot(tmp_path, monkeypatch):
    import json

    from semantica_dataagent import coverage
    from semantica_dataagent.db import (
        Base,
        DiscoveryRun,
        GenerationPointer,
        MigrationManifest,
        MigrationObligation,
        sessions,
    )
    from semantica_dataagent.migration_snapshots import freeze_snapshot
    from sqlalchemy import select, text

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "task.db"))
    Base.metadata.create_all(sessions().kw["bind"])

    def unexpected_coverage_write(*args, **kwargs):
        pytest.fail("A document migration task wrote to generation coverage")

    monkeypatch.setattr(coverage, "record_unit", unexpected_coverage_write)
    monkeypatch.setattr(
        document_migration, "authorize_background_initiator", lambda *a, **kw: None
    )
    doc = {
        "ref": "document:sales/orders.md",
        "category": "sales",
        "content": "Use paid amount.",
    }
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        generation_snapshot = freeze_snapshot(
            db, "default", "active", ["sales"], [], [], "u"
        )
        generation_snapshot_id = generation_snapshot.snapshot_id
        db.add(GenerationPointer(project_id="default", generation="active"))
        db.add(
            DiscoveryRun(
                id="task",
                trigger_type="document_migration",
                created_by="u",
                config_snapshot=json.dumps({"targets": [doc["ref"]]}),
            )
        )

    monkeypatch.setattr(document_migration.knowledge, "describe", lambda **kw: [])
    monkeypatch.setattr(
        document_migration.knowledge_synthesizer,
        "resolve_llm_provider",
        lambda *a, **kw: {},
    )
    monkeypatch.setattr(
        document_migration.knowledge_synthesizer,
        "invoke_llm_json",
        lambda *a: {"statements": [doc["content"]]},
    )
    document_migration.execute_task("task", [doc], "active")
    with sessions()() as db:
        snapshot = db.get(MigrationManifest, "task")
        assert (snapshot.source_type, snapshot.run_id, snapshot.state) == (
            "document_migration",
            "task",
            "scanned",
        )
        assert db.get(MigrationManifest, generation_snapshot_id).state == "frozen"
        obligation = db.scalars(select(MigrationObligation)).one()
        assert (
            obligation.snapshot_id,
            obligation.origin_snapshot,
            obligation.status,
        ) == ("task", "task", "unsettled")


def test_task_status_is_project_scoped(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from semantica_dataagent import migration_api
    from semantica_dataagent.db import Base, DiscoveryRun, sessions

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "status.db"))
    Base.metadata.create_all(sessions().kw["bind"])
    monkeypatch.setattr(
        migration_api,
        "_resolve_project_context",
        lambda project_id, *a, **kw: SimpleNamespace(project_id=project_id),
    )
    monkeypatch.setattr(
        migration_api, "require_project_permission", lambda *a, **kw: None
    )
    app = FastAPI()
    app.include_router(migration_api.router)
    app.dependency_overrides[migration_api.read_only_requester] = lambda: None
    with sessions().begin() as db:
        db.add(
            DiscoveryRun(
                id="test",
                project_id="p",
                trigger_type="document_migration",
                candidates_recalled=3,
                candidates_passed=1,
            )
        )
        db.add(DiscoveryRun(id="discovery", project_id="p"))
    client = TestClient(app)

    response = client.get("/api/v1/projects/p/migrate-documents/test")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "running"
    assert response.json()["progress"] == {"processed": 1, "total": 3}
    assert (
        client.get("/api/v1/projects/other/migrate-documents/test").status_code == 404
    )
    assert (
        client.get("/api/v1/projects/p/migrate-documents/discovery").status_code == 404
    )


ROOT = "/api/v1/projects/default/migrate-documents"
ORDERS = "document:sales/orders.md"
RETURNS = "document:sales/returns.md"
RULE = "Use paid amount for orders."
FIELD_BASED_RULE = "Keep customer_id for refunds."


@pytest.fixture
def migration_api_client(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient
    from semantica_dataagent import knowledge, knowledge_synthesizer
    from semantica_dataagent.app import app
    from semantica_dataagent.auth import digest
    from semantica_dataagent.cli import initialize
    from semantica_dataagent.db import (
        Build,
        GenerationPointer,
        KnowledgeGeneration,
        PlatformRoleBinding,
        ProjectRoleBinding,
        Role,
        User,
        sessions,
    )
    from sqlalchemy import select

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "migration.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    token = initialize()
    with sessions().begin() as db:
        reader = User(name="Reader", credential_digest=digest("reader-token"))
        build = Build(
            project_id="default",
            status="succeeded",
            generation="pointer",
            started_at="2026-12-09T00:00:00Z",
            counts="{}",
        )
        db.add_all([reader, build])
        db.flush()
        admin = db.scalar(select(User).where(User.role == "admin"))
        db.merge(PlatformRoleBinding(user_id=admin.id, role_id="platform_admin"))
        db.add_all(
            [
                Role(
                    id="read_only",
                    name="Read only",
                    scope="project",
                    permissions='["project.read"]',
                ),
                ProjectRoleBinding(
                    project_id="default", user_id=reader.id, role_id="read_only"
                ),
                KnowledgeGeneration(name="pointer", build_id=build.id),
            ]
        )
        pointer = db.get(GenerationPointer, 1)
        if pointer is None:
            db.add(GenerationPointer(project_id="default", generation="pointer"))
        else:
            pointer.generation = "pointer"

    docs = {}
    graph_calls = []
    model_calls = []

    class Graph:
        def execute_query(self, query, parameters):
            assert parameters["generation"] == "pointer"
            graph_calls.append(query)
            if "properties(d) AS doc" in query:
                doc = docs.get(parameters["ref"])
                records = [{"doc": doc, "sections": []}] if doc else []
            else:
                assert "t:SDATable" in query and "f:SDAField" in query
                records = [
                    {
                        "table": {
                            "name": "warehouse_fact",
                            "ref": "table:db.warehouse_fact",
                        },
                        "fields": [{"name": "customer_id"}],
                    },
                    {
                        "table": {"name": "unrelated", "ref": "table:db.unrelated"},
                        "fields": [{"name": "unused_field"}],
                    },
                ]
            return {"success": True, "records": records}

    def invoke(provider, prompt, payload):
        model_calls.append(payload)
        statement = payload["target"]["content"].splitlines()[0]
        return {"statements": [statement] if statement else []}

    monkeypatch.setattr(knowledge, "_read_graph", lambda _: Graph())
    monkeypatch.setattr(
        knowledge_synthesizer, "resolve_llm_provider", lambda *a, **kw: {}
    )
    monkeypatch.setattr(knowledge_synthesizer, "invoke_llm_json", invoke)
    return SimpleNamespace(
        client=TestClient(app),
        admin={"Authorization": f"Bearer {token}"},
        reader={"Authorization": "Bearer reader-token"},
        docs=docs,
        graph_calls=graph_calls,
        model_calls=model_calls,
    )


def _doc(ref, content, **properties):
    category, _, path = ref.removeprefix("document:").partition("/")
    return {
        "category": category,
        "path": path,
        "ref": ref,
        "content": content,
        **properties,
    }


def test_api_runs_batch_and_keeps_obligations_out_of_generation_snapshot(
    migration_api_client,
):
    from semantica_dataagent import coverage, discovery_doc_source
    from semantica_dataagent.db import (
        CoverageScan,
        MigrationManifest,
        MigrationObligation,
        sessions,
    )
    from semantica_dataagent.migration_snapshots import freeze_snapshot
    from sqlalchemy import select, text

    ctx = migration_api_client
    ctx.docs[ORDERS] = _doc(ORDERS, RULE + "\n[Refunds](returns.md#details)")
    ctx.docs[RETURNS] = _doc(RETURNS, FIELD_BASED_RULE)
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        active = freeze_snapshot(
            db, "default", "pointer", ["sales"], [], [], "reviewer"
        )
        active_id = active.snapshot_id
        db.add(
            CoverageScan(
                project_id="default",
                generation="pointer",
                doc_ref=ORDERS,
                unit_ref=ORDERS,
                complete=True,
                observed_at_ns=17,
            )
        )

    from unittest.mock import patch

    with (
        patch.object(
            coverage, "record_unit", side_effect=AssertionError("coverage write")
        ) as coverage_write,
        patch.object(
            discovery_doc_source,
            "run_document_source",
            side_effect=AssertionError("discovery write"),
        ) as discovery_run,
    ):
        response = ctx.client.post(
            ROOT, headers=ctx.admin, json={"document_refs": [ORDERS, RETURNS]}
        )
    coverage_write.assert_not_called()
    discovery_run.assert_not_called()
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]
    assert response.json() == {
        "task_id": task_id,
        "accepted": [ORDERS, RETURNS],
        "skipped": [],
    }
    status = ctx.client.get(f"{ROOT}/{task_id}", headers=ctx.admin)
    assert status.status_code == 200, status.text
    assert status.json()["status"] == "completed"
    assert status.json()["error"] is None
    assert status.json()["progress"] == {"processed": 2, "total": 2}
    assert status.json()["obligations_created"] == 2
    snapshot_id = status.json()["snapshot_id"]
    assert snapshot_id == task_id
    with sessions()() as db:
        active = db.get(MigrationManifest, active_id)
        snapshot = db.get(MigrationManifest, snapshot_id)
        assert (active.state, active.observation_watermarks) == (
            "frozen",
            {"sales": active.snapshot_at_ns},
        )
        assert (snapshot.source_type, snapshot.run_id, snapshot.state) == (
            "document_migration",
            task_id,
            "scanned",
        )
        rows = db.scalars(select(MigrationObligation)).all()
        assert {
            (row.snapshot_id, row.origin_snapshot, row.doc_ref) for row in rows
        } == {(snapshot_id, snapshot_id, ORDERS), (snapshot_id, snapshot_id, RETURNS)}
        assert db.scalars(select(CoverageScan.observed_at_ns)).all() == [17]

    assert ctx.model_calls[0]["tables"] == [
        {"ref": "table:db.warehouse_fact", "fields": ["customer_id"]}
    ]
    assert ctx.model_calls[0]["linked_context"] == [
        {"ref": RETURNS, "content": FIELD_BASED_RULE}
    ]
    assert ctx.client.get(
        "/api/v1/projects/default/migration-snapshot", headers=ctx.admin
    ).json() == {
        "snapshot_id": active_id,
    }
    assert (
        ctx.client.post(
            f"/api/v1/migrations/{snapshot_id}/scan",
            headers=ctx.admin,
            json={"run_id": task_id, "page": 0},
        ).status_code
        == 409
    )
    status_for_admission = ctx.client.get(
        f"/api/v1/migrations/{snapshot_id}/status", headers=ctx.admin
    )
    assert status_for_admission.status_code == 409
    obligations = ctx.client.get(
        f"/api/v1/migrations/{snapshot_id}/obligations", headers=ctx.admin
    )
    assert obligations.status_code == 200, obligations.text
    assert {row["statement"] for row in obligations.json()} == {RULE, FIELD_BASED_RULE}
    first = obligations.json()[0]
    review = ctx.client.post(
        f"/api/v1/migrations/{snapshot_id}/reviews",
        headers=ctx.admin,
        json={
            "doc_ref": first["doc_ref"],
            "obligation_key": first["obligation_key"],
            "conclusion": "rejected",
            "evidence": "Needs further review",
        },
    )
    assert review.status_code == 200, review.text


def test_api_skips_migrated_roots_but_uses_them_as_context(migration_api_client):
    ctx = migration_api_client
    ctx.docs[ORDERS] = _doc(ORDERS, RULE + "\n[[returns]]")
    ctx.docs[RETURNS] = _doc(
        RETURNS,
        FIELD_BASED_RULE,
        knowledge=[{"ref": "knowledge:returns"}],
        knowledge_ref="knowledge:returns",
    )
    response = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS, RETURNS]}
    )
    assert response.status_code == 200, response.text
    assert response.json()["accepted"] == [ORDERS]
    assert response.json()["skipped"] == [RETURNS]
    assert [payload["target"]["ref"] for payload in ctx.model_calls] == [ORDERS]
    assert ctx.model_calls[0]["linked_context"][0]["ref"] == RETURNS


def test_api_rejects_closure_over_fifty_without_creating_task(migration_api_client):
    from semantica_dataagent.db import DiscoveryRun, sessions
    from sqlalchemy import select

    ctx = migration_api_client
    ctx.docs[ORDERS] = _doc(ORDERS, "\n".join(f"[[link-{i}.md]]" for i in range(50)))
    for i in range(50):
        ref = f"document:sales/link-{i}.md"
        ctx.docs[ref] = _doc(ref, "")
    response = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS]}
    )
    assert response.status_code == 422, response.text
    assert response.json() == {
        "code": "closure_too_many",
        "detail": "Document closure exceeds 50 documents at document:sales/link-49.md",
        "counts": {"roots": 1, "closure": 50, "limit": 50},
    }
    assert ctx.model_calls == []
    with sessions()() as db:
        assert db.scalars(select(DiscoveryRun)).all() == []


def test_api_reports_depth_truncation(migration_api_client):
    ctx = migration_api_client
    for i in range(7):
        ref = f"document:sales/{i}.md"
        ctx.docs[ref] = _doc(ref, f"Rule {i}.\n[[{i + 1}]]")
    response = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": ["document:sales/0.md"]}
    )
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]
    status = ctx.client.get(f"{ROOT}/{task_id}", headers=ctx.admin).json()
    assert status["truncated"] is True
    assert status["status"] == "completed"
    assert status["progress"] == {"processed": 6, "total": 6}
    assert [payload["target"]["ref"] for payload in ctx.model_calls] == [
        f"document:sales/{i}.md" for i in range(6)
    ]


def test_api_denies_reader_and_handles_empty_storage(migration_api_client):
    ctx = migration_api_client
    forbidden = ctx.client.post(
        ROOT, headers=ctx.reader, json={"document_refs": [ORDERS]}
    )
    assert forbidden.status_code == 403, forbidden.text
    assert ctx.client.get(f"{ROOT}/missing", headers=ctx.reader).status_code == 403
    assert ctx.graph_calls == []
    empty = ctx.client.post(ROOT, headers=ctx.admin, json={"document_refs": [ORDERS]})
    assert empty.status_code == 422, empty.text
    assert empty.json()["detail"] == "Document not found"
    assert len(ctx.graph_calls) == 1
    assert ctx.model_calls == []


def test_invalid_model_output_preserves_successful_obligations(
    migration_api_client, monkeypatch
):
    from semantica_dataagent.db import MigrationManifest, MigrationObligation, sessions
    from sqlalchemy import select

    ctx = migration_api_client
    ctx.docs[ORDERS] = _doc(ORDERS, RULE)
    ctx.docs[RETURNS] = _doc(RETURNS, FIELD_BASED_RULE)
    model_results = iter(
        [
            {"statements": [RULE]},
            {"statements": ["fabricated quote"]},
            {"statements": ["fabricated quote"]},
        ]
    )
    monkeypatch.setattr(
        document_migration.knowledge_synthesizer,
        "invoke_llm_json",
        lambda *args: next(model_results),
    )
    response = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS, RETURNS]}
    )
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]
    status = ctx.client.get(f"{ROOT}/{task_id}", headers=ctx.admin).json()
    assert status["status"] == "completed_with_errors"
    assert status["progress"] == {"processed": 2, "total": 2}
    assert status["failed"] == [
        {
            "doc_ref": RETURNS,
            "code": "model_invalid",
            "detail": "Document migration model returned invalid statements",
        }
    ]
    assert (
        ctx.client.get(ROOT, headers=ctx.admin).json()["items"][0]["failed_count"] == 1
    )
    with sessions()() as db:
        assert db.get(MigrationManifest, task_id).state == "scanned"
        assert len(db.scalars(select(MigrationObligation)).all()) == 1


def test_structured_authority_document_is_only_context(
    migration_api_client, monkeypatch
):
    from semantica_dataagent import source_freeze

    ctx = migration_api_client
    retired = "document:billing/retired.md"
    ctx.docs[ORDERS] = _doc(ORDERS, f"{RULE}\n[[{retired}]]")
    ctx.docs[retired] = _doc(retired, "Old billing rule.")
    monkeypatch.setattr(
        source_freeze,
        "admission_freeze_states",
        lambda *_: {"billing": "structured_authority"},
    )
    response = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS, retired]}
    )
    assert response.status_code == 200, response.text
    assert response.json()["skipped"] == [retired]
    assert [payload["target"]["ref"] for payload in ctx.model_calls] == [ORDERS]
    assert ctx.model_calls[0]["linked_context"] == [
        {"ref": retired, "content": "Old billing rule."}
    ]


def test_restart_marks_task_incomplete_and_abandons_unfinished_snapshot(
    migration_api_client,
):
    import json

    from semantica_dataagent import discovery_runner
    from semantica_dataagent.db import DiscoveryRun, MigrationManifest, User, sessions
    from sqlalchemy import select

    ctx = migration_api_client
    doc = _doc(ORDERS, RULE)
    with sessions().begin() as db:
        owner = db.scalar(select(User).filter_by(role="admin"))
        db.add(
            DiscoveryRun(
                id="interrupted",
                project_id="default",
                trigger_type="document_migration",
                created_by=owner.id,
                config_snapshot=json.dumps({"targets": [ORDERS]}),
            )
        )
    assert document_migration._start_task("interrupted", [doc], "pointer") is not None
    assert discovery_runner.recover_interrupted_discovery_runs() == 1
    status = ctx.client.get(f"{ROOT}/interrupted", headers=ctx.admin).json()
    assert status["status"] == "incomplete"
    assert status["error"] == "Document migration interrupted by application restart"
    with sessions()() as db:
        assert db.get(MigrationManifest, "interrupted").state == "abandoned"


def test_skipped_root_does_not_start_its_own_reference_walk(migration_api_client):
    ctx = migration_api_client
    ctx.docs[ORDERS] = _doc(ORDERS, RULE)
    ctx.docs[RETURNS] = _doc(
        RETURNS,
        "[[missing.md]]",
        knowledge=[{"ref": "knowledge:returns"}],
    )
    response = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS, RETURNS]}
    )
    assert response.status_code == 200, response.text
    assert response.json()["skipped"] == [RETURNS]
    assert len(ctx.graph_calls) == 3  # two roots and one catalog query
    assert ctx.model_calls[0]["linked_context"] == []


@pytest.mark.parametrize(
    "kind", ["revoked", "merged", "non_semantic", "empty_category"]
)
def test_task_snapshot_can_create_project_wide_ruling(migration_api_client, kind):
    from semantica_dataagent.migration_obligations import obligation_key

    ctx = migration_api_client
    ctx.docs[ORDERS] = _doc(ORDERS, RULE)
    response = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS]}
    )
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]
    ruling = ctx.client.post(
        f"/api/v1/migrations/{task_id}/adjudications",
        headers=ctx.admin,
        json={
            "category": "sales",
            "kind": kind,
            **(
                {}
                if kind == "empty_category"
                else {"doc_ref": ORDERS, "obligation_key": obligation_key(ORDERS, RULE)}
            ),
            "reason": "Example ruling",
        },
    )
    assert ruling.status_code == 201, ruling.text
    assert ruling.json()["scope"] == "project"
    assert ruling.json()["effective"] is True


def test_target_suffix_and_matched_field_reach_model(migration_api_client):
    ctx = migration_api_client
    ctx.docs[ORDERS] = _doc(ORDERS, ("Example context.\n" * 800) + FIELD_BASED_RULE)
    response = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS]}
    )
    assert response.status_code == 200, response.text
    assert len(ctx.model_calls) == 2
    assert ctx.model_calls[-1]["target"]["content"].endswith(FIELD_BASED_RULE)
    assert ctx.model_calls[-1]["tables"][0]["fields"] == ["customer_id"]


def test_project_deletion_removes_task_snapshot_and_observations(migration_api_client):
    from semantica_dataagent import project_deletion
    from semantica_dataagent.db import (
        DiscoveryRun,
        MigrationManifest,
        MigrationObligation,
        MigrationUnit,
        sessions,
    )
    from sqlalchemy import select

    ctx = migration_api_client
    ctx.docs[ORDERS] = _doc(ORDERS, RULE)
    response = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS]}
    )
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]
    with sessions()() as db:
        assert db.get(MigrationManifest, task_id).state == "scanned"
        assert db.scalars(
            select(MigrationObligation).filter_by(snapshot_id=task_id)
        ).one()
    project_deletion._delete_database("default", {})
    with sessions()() as db:
        assert db.get(DiscoveryRun, task_id) is None
        assert db.get(MigrationManifest, task_id) is None
        assert (
            db.scalars(select(MigrationUnit).filter_by(snapshot_id=task_id)).all() == []
        )
        assert (
            db.scalars(select(MigrationObligation).filter_by(snapshot_id=task_id)).all()
            == []
        )


def test_markdown_reference_links_resolve_without_code_examples():
    doc = _doc(
        ORDERS,
        "[Refunds][refunds] [Annual](returns_(2025).md) `[[inline.md]]`\n\n"
        "[refunds]: returns.md\n\n```md\n[[fenced.md]]\n```",
    )
    assert list(document_migration._linked_refs(doc)) == [
        RETURNS,
        "document:sales/returns_%282025%29.md",
    ]


@pytest.mark.parametrize(("raw", "expected"), [(None, 50), ("1", 1), ("500", 500)])
def test_migration_limit_configuration(raw, expected):
    from semantica_dataagent import project_context

    assert project_context.parse_migration_max_documents(raw) == expected


@pytest.mark.parametrize("raw", ["0", "501", "1.5", "abc", ""])
def test_invalid_migration_limit_configuration(raw):
    from semantica_dataagent import project_context

    with pytest.raises(ValueError, match="migration_max_documents.*1 to 500"):
        project_context.parse_migration_max_documents(raw)


def test_submission_accepts_more_than_default_when_configured(migration_api_client):
    ctx = migration_api_client
    refs = [f"document:sales/root-{i}.md" for i in range(51)]
    response = ctx.client.post(ROOT, headers=ctx.admin, json={"document_refs": refs})
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "selection_too_many"
    assert response.json()["counts"] == {"roots": 51, "limit": 50}
    assert not ctx.graph_calls

    response = ctx.client.put(
        "/api/v1/settings?project=default",
        headers=ctx.admin,
        json={"values": {"migration_max_documents": "51"}},
    )
    assert response.status_code == 200, response.text
    for ref in refs:
        ctx.docs[ref] = _doc(ref, RULE, knowledge=[{"ref": "knowledge:existing"}])
    response = ctx.client.post(ROOT, headers=ctx.admin, json={"document_refs": refs})
    assert response.status_code == 200, response.text
    assert response.json()["skipped"] == refs


@pytest.mark.parametrize(
    ("url", "wrapped"),
    [
        ("/api/v1/settings?project=default", True),
        ("/api/v1/projects/default/retrieval", False),
    ],
)
def test_migration_limit_setting_put_and_read_back(migration_api_client, url, wrapped):
    ctx = migration_api_client
    key = "migration_max_documents"

    def put(value):
        values = {key: value}
        return ctx.client.put(
            url, headers=ctx.admin, json={"values": values} if wrapped else values
        )

    assert put("501").status_code == 422
    response = put("1")
    assert response.status_code == 200, response.text
    read = ctx.client.get("/api/v1/settings?project=default", headers=ctx.admin)
    assert read.json()[key] == "1"
    ctx.docs[ORDERS] = _doc(ORDERS, RULE)
    response = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS] * 51}
    )
    assert response.status_code == 200, response.text
    assert response.json()["accepted"] == [ORDERS]


@pytest.mark.parametrize(
    ("code", "status", "counts"),
    [
        ("selection_too_many", 422, {"roots": 2, "limit": 1}),
        ("closure_too_many", 422, {"roots": 2, "closure": 2, "limit": 3}),
        ("document_too_large", 422, {}),
        ("no_readable_generation", 422, {}),
        ("storage_unavailable", 503, {}),
        ("permission_denied", 403, {}),
    ],
)
def test_submission_error_contract(
    migration_api_client, monkeypatch, code, status, counts
):
    from semantica_dataagent import knowledge, project_context
    from semantica_dataagent.db import DiscoveryRun, GenerationPointer, sessions
    from semantica_dataagent.storage_errors import StorageUnavailable
    from sqlalchemy import delete, select

    ctx = migration_api_client
    headers = ctx.admin
    refs = [ORDERS]
    ctx.docs[ORDERS] = _doc(ORDERS, "[[returns]]")
    ctx.docs[RETURNS] = _doc(
        RETURNS, "x" * 120001 if code == "document_too_large" else RULE
    )
    if code in {"selection_too_many", "closure_too_many"}:
        refs = [ORDERS, RETURNS, ORDERS]
        ctx.docs[RETURNS]["knowledge"] = [{"ref": "knowledge:returns"}]
        with sessions().begin() as db:
            project_context.write_project_setting_value(
                db, "default", "migration_max_documents", str(counts["limit"])
            )
        if code == "closure_too_many":
            ctx.docs[ORDERS]["content"] += "\n[[one]] [[two]] [[three]]"
            for name in ("one", "two", "three"):
                ref = f"document:sales/{name}.md"
                ctx.docs[ref] = _doc(ref, RULE)
    elif code == "no_readable_generation":
        with sessions().begin() as db:
            db.execute(delete(GenerationPointer))
    elif code == "storage_unavailable":

        def unavailable(_):
            raise StorageUnavailable("graph disconnected")

        monkeypatch.setattr(knowledge, "_read_graph", unavailable)
    elif code == "permission_denied":
        headers = ctx.reader

    response = ctx.client.post(ROOT, headers=headers, json={"document_refs": refs})
    assert response.status_code == status, response.text
    payload = response.json()
    assert payload.keys() == {"code", "detail", "counts"}
    assert payload["code"] == code
    assert payload["counts"] == counts
    assert payload["detail"]
    if code == "closure_too_many":
        assert "document:sales/two.md" in payload["detail"]
    if code == "document_too_large":
        assert payload["detail"] == RETURNS
    if code in {"selection_too_many", "permission_denied"}:
        assert not ctx.graph_calls
    assert not ctx.model_calls
    with sessions()() as db:
        assert db.scalars(select(DiscoveryRun)).all() == []


@pytest.mark.parametrize(
    ("limit", "missing", "allowed"),
    [(1, 3, True), (1, 4, False), (51, 203, True), (51, 204, False)],
)
def test_reference_lookup_budget_scales_with_limit(
    monkeypatch, limit, missing, allowed
):
    from semantica_dataagent.document_api import DocumentNotFound

    root = _doc(ORDERS, " ".join(f"[[missing-{i}]]" for i in range(missing)))

    def read(ref, project_id):
        raise DocumentNotFound(ref)

    monkeypatch.setattr(document_migration, "_read_document", read)
    if allowed:
        assert document_migration.resolve_closure(
            [ORDERS], "p", roots={ORDERS: root}, limit=limit
        ) == ([root], False)
    else:
        with pytest.raises(ValueError, match="reference lookup limit"):
            document_migration.resolve_closure(
                [ORDERS], "p", roots={ORDERS: root}, limit=limit
            )


def test_closure_deduplicates_root_also_referenced(monkeypatch):
    docs = {ORDERS: _doc(ORDERS, "[[returns]]"), RETURNS: _doc(RETURNS, "")}
    monkeypatch.setattr(
        document_migration, "_read_document", lambda ref, project_id: docs[ref]
    )
    result, _ = document_migration.resolve_closure([ORDERS, RETURNS], "p", limit=2)
    assert [doc["ref"] for doc in result] == [ORDERS, RETURNS]


def test_migration_ledger_lists_completed_task_and_empty_project(migration_api_client):
    ctx = migration_api_client
    assert ctx.client.get(ROOT, headers=ctx.admin).json()["items"] == []
    ctx.docs[ORDERS] = _doc(ORDERS, RULE)
    response = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS]}
    )
    assert response.status_code == 200
    task_id = response.json()["task_id"]
    items = ctx.client.get(ROOT, headers=ctx.admin).json()["items"]
    assert len(items) == 1
    assert (
        items[0]["task_id"],
        items[0]["status"],
        items[0]["processed"],
        items[0]["total"],
    ) == (task_id, "completed", 1, 1)
    detail = ctx.client.get(f"{ROOT}/{task_id}", headers=ctx.admin).json()
    assert detail["counts"]["roots"] == 1
    assert detail["counts"]["closure"] == 0
    assert detail["failed"] == []


def test_migration_ledger_paginates_equal_timestamps_and_recovers(
    migration_api_client, monkeypatch
):
    from datetime import datetime

    from semantica_dataagent import document_migration_results
    from semantica_dataagent.db import DiscoveryRun, DocumentMigrationRun, sessions
    from semantica_dataagent.discovery_runner import recover_interrupted_discovery_runs

    ctx = migration_api_client
    with sessions().begin() as db:
        for task_id in ("a", "b", "c"):
            db.add(
                DiscoveryRun(
                    id=task_id,
                    project_id="default",
                    trigger_type="document_migration",
                    status="running" if task_id == "a" else "completed",
                    created_by="first" if task_id == "a" else "second",
                    created_at=datetime(2026, 1, 1 if task_id == "a" else 2),
                )
            )
            db.add(
                DocumentMigrationRun(
                    task_id=task_id,
                    project_id="default",
                    generation="pointer",
                    status="queued" if task_id == "a" else "completed",
                    created_at_ns=1,
                    updated_at_ns=1,
                    roots_json='["document:sales/a.md"]',
                    closure_json="[]",
                    total=0,
                    processed=0,
                    failed_json="[]",
                    config_snapshot_json="{}",
                )
            )
    first = ctx.client.get(ROOT, params={"limit": 2}, headers=ctx.admin).json()
    assert [item["task_id"] for item in first["items"]] == ["c", "b"]
    second = ctx.client.get(
        ROOT, params={"limit": 2, "cursor": first["next_cursor"]}, headers=ctx.admin
    ).json()
    assert [item["task_id"] for item in second["items"]] == ["a"]
    assert second["next_cursor"] is None
    for filters, expected in (
        ({"status": "queued"}, ["a"]),
        ({"requester": "first"}, ["a"]),
        ({"since": "2026-01-02T08:00:00+08:00"}, ["c", "b"]),
        ({"until": "2026-01-01T00:00:00Z"}, ["a"]),
    ):
        actual = []
        params = {**filters, "limit": 1}
        while True:
            response = ctx.client.get(ROOT, params=params, headers=ctx.admin)
            assert response.status_code == 200, response.text
            page = response.json()
            actual.extend(item["task_id"] for item in page["items"])
            if page["next_cursor"] is None:
                break
            params["cursor"] = page["next_cursor"]
        assert actual == expected

    monkeypatch.setattr(
        document_migration_results, "DOCUMENT_BATCH_HISTORY_LIMIT", 2, raising=False
    )
    with sessions()() as db:
        batches = document_migration_results.document_batches(
            db, "default", {"document:sales/a.md"}
        )
        assert [run.task_id for _, run, _, _ in batches] == ["c", "b"]
    recover_interrupted_discovery_runs()
    assert (
        ctx.client.get(f"{ROOT}/a", headers=ctx.admin).json()["status"] == "incomplete"
    )


def test_isolates_failed_document_and_keeps_success(migration_api_client, monkeypatch):
    ctx = migration_api_client
    ctx.docs[ORDERS] = _doc(ORDERS, RULE)
    ctx.docs[RETURNS] = _doc(RETURNS, FIELD_BASED_RULE)
    original = document_migration.extract_observations

    def extract(target, *args):
        if target["ref"] == ORDERS:
            raise document_migration.MigrationTaskError("invalid statements")
        return original(target, *args)

    monkeypatch.setattr(document_migration, "extract_observations", extract)
    task_id = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS, RETURNS]}
    ).json()["task_id"]
    task = ctx.client.get(f"{ROOT}/{task_id}", headers=ctx.admin).json()
    assert task["status"] == "completed_with_errors"
    assert task["progress"] == {"processed": 2, "total": 2}
    assert task["failed"] == [
        {"doc_ref": ORDERS, "code": "model_invalid", "detail": "invalid statements"}
    ]


def test_all_documents_fail_and_retry_creates_new_run(
    migration_api_client, monkeypatch
):
    ctx = migration_api_client
    ctx.docs[ORDERS] = _doc(ORDERS, RULE)
    original = document_migration.extract_observations

    def fail(*args):
        raise document_migration.MigrationTaskError("invalid statements")

    monkeypatch.setattr(document_migration, "extract_observations", fail)
    old_id = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS]}
    ).json()["task_id"]
    old = ctx.client.get(f"{ROOT}/{old_id}", headers=ctx.admin).json()
    assert old["status"] == "failed"
    assert old["progress"]["processed"] == 1
    assert old["failed"][0]["code"] == "model_invalid"
    assert (
        ctx.client.get(ROOT, headers=ctx.admin).json()["items"][0]["failed_count"] == 1
    )
    monkeypatch.setattr(document_migration, "extract_observations", original)
    response = ctx.client.post(f"{ROOT}/{old_id}/retry", headers=ctx.admin)
    assert response.status_code == 200
    new_id = response.json()["task_id"]
    assert new_id != old_id
    assert (
        ctx.client.get(f"{ROOT}/{new_id}", headers=ctx.admin).json()["status"]
        == "completed"
    )
    assert ctx.client.get(f"{ROOT}/{old_id}", headers=ctx.admin).json() == old
    assert (
        ctx.client.post(f"{ROOT}/{new_id}/retry", headers=ctx.admin).status_code == 409
    )


def test_retry_closure_limit_returns_structured_error(
    migration_api_client, monkeypatch
):
    from semantica_dataagent.db import DocumentMigrationRun, sessions

    ctx = migration_api_client
    ctx.docs[ORDERS] = _doc(ORDERS, RULE)
    monkeypatch.setattr(
        document_migration,
        "extract_observations",
        lambda *a: (_ for _ in ()).throw(
            document_migration.MigrationTaskError("invalid statements")
        ),
    )
    task_id = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS]}
    ).json()["task_id"]
    with sessions().begin() as db:
        db.get(DocumentMigrationRun, task_id).config_snapshot_json = '{"limit": 1}'
    ctx.docs[ORDERS] = _doc(ORDERS, "[[returns]]")
    ctx.docs[RETURNS] = _doc(RETURNS, FIELD_BASED_RULE)
    response = ctx.client.post(f"{ROOT}/{task_id}/retry", headers=ctx.admin)
    assert response.status_code == 409
    assert response.json()["code"] == "closure_too_many"
    assert response.json()["counts"] == {"roots": 1, "closure": 1, "limit": 1}


def test_retry_resolves_changed_references_but_only_processes_failed_roots(
    migration_api_client, monkeypatch
):
    ctx = migration_api_client
    ctx.docs[ORDERS] = _doc(ORDERS, RULE)
    ctx.docs[RETURNS] = _doc(RETURNS, FIELD_BASED_RULE)
    original = document_migration.extract_observations

    def extract(target, *args):
        if target["ref"] == ORDERS:
            raise document_migration.MigrationTaskError("invalid statements")
        return original(target, *args)

    monkeypatch.setattr(document_migration, "extract_observations", extract)
    old_id = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS, RETURNS]}
    ).json()["task_id"]
    ctx.docs[ORDERS] = _doc(ORDERS, RULE + "\n[[returns]]")
    monkeypatch.setattr(document_migration, "extract_observations", original)
    ctx.model_calls.clear()
    response = ctx.client.post(f"{ROOT}/{old_id}/retry", headers=ctx.admin)
    assert response.status_code == 200
    task = ctx.client.get(
        f"{ROOT}/{response.json()['task_id']}", headers=ctx.admin
    ).json()
    assert task["status"] == "completed"
    assert task["counts"]["closure"] == 1
    assert [call["target"]["ref"] for call in ctx.model_calls] == [ORDERS]


def test_document_ruling_settles_obligation_in_next_generation(migration_api_client):
    from semantica_dataagent.db import MigrationObligation, sessions
    from semantica_dataagent.migration_snapshots import freeze_snapshot
    from sqlalchemy import select, text

    ctx = migration_api_client
    ctx.docs[ORDERS] = _doc(ORDERS, RULE)
    response = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS]}
    )
    assert response.status_code == 200, response.text
    snapshot = response.json()["task_id"]
    path = f"/api/v1/migrations/{snapshot}"
    obligation = ctx.client.get(path + "/obligations", headers=ctx.admin).json()[0]
    ruling = ctx.client.post(
        path + "/adjudications",
        headers=ctx.admin,
        json={
            "kind": "revoked",
            "category": obligation["category"],
            "doc_ref": obligation["doc_ref"],
            "obligation_key": obligation["obligation_key"],
            "reason": "撤回",
        },
    )
    assert ruling.status_code == 201, ruling.text
    assert ruling.json()["scope"] == "project"
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        newer = freeze_snapshot(db, "default", "next", ["sales"], [], [], "reviewer")
        newer_id = newer.snapshot_id
    with sessions()() as db:
        row = db.scalar(
            select(MigrationObligation).filter_by(
                snapshot_id=newer_id, obligation_key=obligation["obligation_key"]
            )
        )
        assert row is not None
        assert (row.status, row.resolved_by) == ("adjudicated", ruling.json()["id"])
        from semantica_dataagent.migration_api import _category_status
        from semantica_dataagent.retrieval_gate import _admission_for_category

        detail = _admission_for_category(
            "sales", [], [row], [], {}, "frozen", None, None, [], None, [], []
        )
        counts = _category_status("sales", detail)
        assert (counts.obligations.settled, counts.obligations.unsettled) == (1, 0)
        assert counts.effective.expressed == 0


def test_document_migration_states_use_obligations_and_admission(tmp_path, monkeypatch):
    from semantica_dataagent import (
        document_api,
        migration_category_state,
        project_context,
    )
    from semantica_dataagent.db import Base, MigrationObligation, sessions
    from semantica_dataagent.migration_snapshots import freeze_snapshot

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "states.db"))
    Base.metadata.create_all(sessions().kw["bind"])
    project = project_context.from_values(
        project_context.normalize_values({}), "default"
    )
    refs = {"document:sales/a.md", "document:sales/b.md", "document:sales/new.md"}
    assert document_api.document_migration_states(project, refs) == {}
    with sessions().begin() as db:
        snapshot = freeze_snapshot(
            db, "default", project.generation, ["sales"], [], [], "u"
        )
        for ref in ("document:sales/a.md", "document:sales/b.md"):
            db.add(
                MigrationObligation(
                    project_id="default",
                    snapshot_id=snapshot.snapshot_id,
                    doc_ref=ref,
                    obligation_key=ref,
                    origin_snapshot=snapshot.snapshot_id,
                    category="sales",
                    status="unsettled",
                )
            )
        migration_category_state.update_category(
            db,
            "default",
            {},
            "sales",
            state="adopted",
            generation=project.generation,
            reason="test",
            actor="u",
        )
    monkeypatch.setattr(
        migration_category_state, "admitted_categories", lambda *a, **k: frozenset()
    )
    assert document_api.document_migration_states(project, refs) == {
        "document:sales/a.md": "scanned",
        "document:sales/b.md": "scanned",
    }
    monkeypatch.setattr(
        migration_category_state,
        "admitted_categories",
        lambda *a, **k: frozenset({"sales"}),
    )
    with sessions().begin() as db:
        migration_category_state.update_category(
            db,
            "default",
            {},
            "sales",
            state="pending",
            generation=project.generation,
            reason="test",
            actor="u",
        )
    assert document_api.document_migration_states(project, refs) == {
        "document:sales/a.md": "scanned",
        "document:sales/b.md": "scanned",
    }
    with sessions().begin() as db:
        migration_category_state.update_category(
            db,
            "default",
            {},
            "sales",
            state="adopted",
            generation=project.generation,
            reason="test",
            actor="u",
        )
    assert document_api.document_migration_states(project, refs) == {
        "document:sales/a.md": "settled",
        "document:sales/b.md": "settled",
    }


def test_document_migration_state_reaches_browsing_endpoints(
    migration_api_client, monkeypatch
):
    from semantica_dataagent import document_api
    from semantica_dataagent.db import MigrationObligation, sessions
    from semantica_dataagent.migration_snapshots import freeze_snapshot

    ctx = migration_api_client
    ref = "document:sales/a.md"
    monkeypatch.setattr(
        document_api,
        "list_categories",
        lambda *a, **k: [
            {
                "ref": "category:sales",
                "name": "sales",
                "description": "",
                "documents": [
                    {"ref": ref, "path": "a.md"},
                    {"ref": "document:sales/new.md", "path": "new.md"},
                ],
            }
        ],
    )
    monkeypatch.setattr(
        document_api,
        "read_document",
        lambda *a, **k: {
            "ref": ref,
            "category": "sales",
            "path": "a.md",
            "content": "a",
            "content_sha256": "hash",
            "start_line": 1,
            "end_line": 1,
            "generated": False,
        },
    )

    def states():
        response = ctx.client.get("/api/v1/categories", headers=ctx.admin)
        assert response.status_code == 200, response.text
        return [
            (doc["migration_state"], doc["migration_status"])
            for doc in response.json()[0]["documents"]
        ]

    assert states() == [("pending", "pending"), ("pending", "pending")]
    with sessions().begin() as db:
        snapshot = freeze_snapshot(db, "default", "pointer", ["sales"], [], [], "u")
        db.add(
            MigrationObligation(
                project_id="default",
                snapshot_id=snapshot.snapshot_id,
                doc_ref=ref,
                obligation_key="key",
                origin_snapshot=snapshot.snapshot_id,
                category="sales",
                status="unsettled",
            )
        )
    assert states() == [("scanned", "pending"), ("pending", "pending")]
    response = ctx.client.get(
        "/api/v1/document", params={"doc_id": ref}, headers=ctx.admin
    )
    assert response.status_code == 200, response.text
    assert response.json()["migration_state"] == "scanned"


@pytest.mark.parametrize(
    ("outcome", "obligations", "retired", "expected"),
    [
        (None, [], False, "pending"),
        ("skipped", [], False, "pending"),
        ("queued", [], False, "running"),
        ("running", ["expressed"], False, "running"),
        ("succeeded", ["expressed", "unsettled"], False, "scanned"),
        ("succeeded", ["expressed", "adjudicated"], False, "settled"),
        ("succeeded", [], False, "empty"),
        ("failed", ["expressed"], False, "failed"),
        ("running", [], True, "retired"),
    ],
)
def test_document_migration_seven_states(outcome, obligations, retired, expected):
    from semantica_dataagent.document_migration_results import derive_migration_state

    assert derive_migration_state(outcome, obligations, retired=retired) == expected


@pytest.mark.parametrize(
    ("statements", "outcome", "status"),
    [
        ([RULE], "succeeded", "scanned"),
        ([], "succeeded", "empty"),
        (["fabricated quote"], "failed", "failed"),
    ],
)
def test_document_result_and_category_summary(
    migration_api_client, monkeypatch, statements, outcome, status
):
    from semantica_dataagent import document_api

    ctx = migration_api_client
    ctx.docs[ORDERS] = _doc(ORDERS, RULE)
    retired_ref = "document:sales/retired.md"
    monkeypatch.setattr(
        document_api,
        "list_categories",
        lambda *_: [
            {
                "ref": "category:sales",
                "name": "sales",
                "description": "",
                "documents": [
                    {"ref": ORDERS, "path": "orders.md"},
                    {
                        "ref": retired_ref,
                        "path": "retired.md",
                        "state": {"lifecycle": "retired"},
                    },
                ],
            }
        ],
    )
    monkeypatch.setattr(
        document_migration.knowledge_synthesizer,
        "invoke_llm_json",
        lambda *args: {"statements": statements},
    )
    submitted = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS]}
    )
    assert submitted.status_code == 200, submitted.text
    task_id = submitted.json()["task_id"]
    response = ctx.client.get(
        "/api/v1/projects/default/documents/migration-result",
        headers=ctx.admin,
        params={"doc_ref": ORDERS},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert (result["task_id"], result["status"]) == (task_id, outcome)
    assert result["concept_refs"] == []
    assert len(result["obligations"]) == int(status == "scanned")
    if status == "scanned":
        [obligation] = result["obligations"]
        assert obligation["key"]
        assert (obligation["category"], obligation["status"]) == ("sales", "unsettled")
    assert bool(result["failure_reason"]) == (outcome == "failed")
    assert result["finished_at"].endswith("Z")
    categories = ctx.client.get("/api/v1/categories", headers=ctx.admin)
    assert categories.status_code == 200, categories.text
    migrated, retired = categories.json()[0]["documents"]
    assert (migrated["migration_status"], migrated["last_migrated_at"]) == (
        status,
        result["finished_at"],
    )
    assert migrated["migration_task_id"] == task_id
    assert retired["state"] == {"lifecycle": "retired"}
    assert retired["migration_status"] == "retired"
    assert retired["last_migrated_at"] is None

    page = ctx.client.get(ROOT, headers=ctx.admin, params={"limit": 1}).json()
    [item] = page["items"]
    assert page["next_cursor"] is None
    assert item["created_at"].endswith("Z")
    assert item["requester"] and item["requester_name"]
    assert (item["root_count"], item["closure_count"], item["skipped_count"]) == (
        1,
        0,
        0,
    )
    assert item["succeeded_count"] == int(outcome == "succeeded")
    assert item["failed_count"] == int(outcome == "failed")
    assert item["obligations_created"] == len(result["obligations"])
    detail = ctx.client.get(f"{ROOT}/{task_id}", headers=ctx.admin).json()
    for key in (
        "requester",
        "created_at",
        "snapshot_id",
        "root_count",
        "closure_count",
        "succeeded_count",
        "failed_count",
        "skipped_count",
        "obligations_created",
    ):
        assert detail[key] == item[key]


def test_preview_groups_and_excludes_frozen_documents(
    migration_api_client, monkeypatch
):
    from semantica_dataagent import source_freeze

    ctx = migration_api_client
    frozen = "document:billing/frozen.md"
    ctx.docs[ORDERS] = _doc(ORDERS, f"{RULE}\n[[{RETURNS}]]\n[[{frozen}]]")
    ctx.docs[RETURNS] = _doc(RETURNS, FIELD_BASED_RULE)
    ctx.docs[frozen] = _doc(frozen, "Frozen.")
    monkeypatch.setattr(
        source_freeze, "admission_freeze_states", lambda *_: {"billing": "frozen"}
    )
    response = ctx.client.post(
        f"{ROOT}/preview", headers=ctx.admin, json={"document_refs": [ORDERS]}
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "selected": [ORDERS],
        "closure": [RETURNS],
        "excluded_frozen": [frozen],
        "skipped": [],
        "estimated_obligations": None,
        "truncated": False,
    }
    assert ctx.client.get(ROOT, headers=ctx.admin).json()["items"] == []
    submitted = ctx.client.post(
        ROOT, headers=ctx.admin, json={"document_refs": [ORDERS]}
    )
    assert submitted.status_code == 200, submitted.text
    [item] = ctx.client.get(ROOT, headers=ctx.admin).json()["items"]
    assert (item["root_count"], item["closure_count"], item["skipped_count"]) == (
        1,
        2,
        1,
    )
