"""Caller-owned provenance uses the metric version recorded by planning."""

# ruff: noqa: I001 — app must initialize before importing test modules
import pytest
from semantica_dataagent.app import app  # noqa: F401 — initialize app import order
from test_plan_gate import _execute, _plan
from test_plan_gate import client as query_client
from test_plan_gate import published as published_metrics
from test_query_execution import ORDERS_METRIC, SEMANTIC_ORDERS_REF

client = query_client
published = published_metrics


@pytest.mark.parametrize("source", ["explicit", "inferred"])
def test_provenance_keeps_the_planned_binding(client, published, source):
    args = {"metric_refs": [SEMANTIC_ORDERS_REF]} if source == "explicit" else {}
    result = _plan(client, **args)
    assert result.status_code == 200, result.text
    query_id = result.json()["id"]
    c, auth = client
    response = c.get(f"/api/v1/queries/{query_id}/provenance", headers=auth)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["query"]["id"] == query_id
    (binding,) = payload["plan_bindings"]
    assert binding["binding_source"] == source
    snapshot = binding["metric_version_snapshot"]
    assert snapshot["version"] == ORDERS_METRIC["definition_version"]
    assert snapshot["expression"] == "SUM(total)"
    assert snapshot["origin_proposal"] is None
    assert snapshot["source_type"] == "unknown"


def test_uploaded_markdown_approval_reaches_query_provenance(tmp_path, monkeypatch):
    from hashlib import sha256

    import yaml
    from override_fixtures import seed_override_entries
    from test_auto_build import configure_upload_window, upload
    from test_entity_incremental_build import (
        _InMemoryGraph,
        _InMemoryVectors,
        _make_ossie_model,
        _run_build,
        _wire_stores,
    )
    from test_query_execution import ORDERS_TABLE, SEMANTIC_ORDERS_SQL
    from test_upload_extraction import _jobs, _start

    from semantica_dataagent import (
        knowledge,
        knowledge_synthesizer,
        query_api,
        revisions,
        semantic_overrides,
        upload_extraction,
    )
    from semantica_dataagent.db import (
        Build,
        CorrectionProposal,
        KnowledgeGeneration,
        QueryPlanBinding,
        generation_pointer,
        sessions,
    )
    from semantica_dataagent.semantic_overrides import (
        OVERRIDE_RELATIVE_PATH,
        load_overrides_file,
    )
    from semantica_dataagent.source_directory import git

    class ProvenanceGraph(_InMemoryGraph):
        """Serve the focused Cypher projections from rows produced by real stages."""

        def execute_query(self, query, params):
            q = " ".join(query.split())
            generation = params.get("generation")
            nodes = [
                node
                for node in self.nodes
                if node["props"].get("generation") == generation
            ]

            def entity(label):
                return [node["props"] for node in nodes if label in node["labels"]]

            for label in ("SDAConcept", "SDAMetricDefinition"):
                if f"CREATE (n:SDAEntity:{label})" in q:
                    for props in params["rows"]:
                        self.nodes.append(
                            {
                                "id": self._next_id,
                                "labels": {"SDAEntity", label},
                                "props": {**props, "generation": generation},
                            }
                        )
                        self._next_id += 1
                    return {"success": True, "records": []}
            if "CREATE (c)-[:HAS_METRIC]->(m)" in q:
                rows = []
            elif "RETURN properties(c) AS concept" in q:
                rows = [
                    {"concept": concept, "mappings": []}
                    for concept in entity("SDAConcept")
                ]
            elif "c.ref AS ref, c.name AS name" in q:
                rows = entity("SDAConcept")
            elif "source_file:$doc_path" in q:
                docs = {
                    doc["ref"]
                    for doc in entity("SDADocument")
                    if doc["source_file"] == params["doc_path"]
                }
                rows = [
                    {
                        "document_ref": chunk["doc_id"],
                        "chunk_ref": chunk["ref"],
                        "section": chunk["section"],
                        "content": chunk["content"],
                        "document_safe": True,
                    }
                    for chunk in entity("SDAChunk")
                    if chunk["doc_id"] in docs
                ][: params["limit"]]
            elif "m.definition_version AS version" in q:
                rows = [
                    {**metric, "version": metric["definition_version"]}
                    for metric in entity("SDAMetricDefinition")
                    if metric["ref"] in params["refs"]
                ]
            elif "AS metric" in q and "MATCH (m:SDAMetricDefinition" in q:
                rows = [{"metric": metric} for metric in entity("SDAMetricDefinition")]
            elif "AS physical_table" in q:
                rows = [
                    {"physical_table": {**table, "columns": ["id", "total"]}}
                    for table in entity("SDATable")
                    if table["name"] in params["names"]
                ]
            else:
                return super().execute_query(query, params)
            return {"success": True, "records": rows}

    root = tmp_path / "sources"
    override_head = revisions.head_path(
        semantic_overrides.override_entry_path("metrics", "order-total")
    ).as_posix()
    c, auth = _start(tmp_path, monkeypatch)
    graph = ProvenanceGraph()
    settings = _wire_stores(monkeypatch, root, graph, _InMemoryVectors())
    document = "# Revenue\n\nRevenue definitions."
    with c:
        configure_upload_window(c, tmp_path)
        (root / "ossie").mkdir(parents=True)
        model = _make_ossie_model("sales", [("shop", "orders", "Orders")])
        model["datasets"][0]["fields"][1].update(
            name="total", expression={"sql": "total"}
        )
        (root / "ossie" / "sales.yaml").write_text(yaml.safe_dump(model))
        seed_override_entries(root, {"concepts": {"order": {"name": "Order"}}})
        response = upload(c, auth, "default", "definitions.md", document)
        assert response.status_code == 200, response.text
        upload_commit = response.json()["commit"]
        (doc_path,) = _jobs(c)
        initial = _run_build(settings, "full")
        assert initial["status"] == "succeeded", initial
        assert upload_extraction.post_build_hook() == 1
        assert _jobs(c)[doc_path]["status"] == "queued"

        metric = {
            "name": "Order total",
            "concept_ref": "order",
            "expression": "SUM(total)",
            "dialect": "doris",
            "table": "shop.orders",
        }
        monkeypatch.setattr(knowledge, "describe", lambda **_: [ORDERS_TABLE])
        monkeypatch.setattr(
            knowledge_synthesizer, "resolve_llm_provider", lambda *_, **__: {}
        )
        monkeypatch.setattr(
            knowledge_synthesizer,
            "invoke_llm_json",
            lambda _provider, _prompt, payload: {
                "proposals": [
                    {
                        "chunk_index": payload["chunks"].index("Revenue definitions."),
                        "reason": "From document",
                        "structured_patch": {
                            "version": 1,
                            "metrics": {"order-total": metric},
                        },
                    }
                ]
            },
        )
        assert upload_extraction.work_once()
        assert _jobs(c)[doc_path]["status"] == "succeeded"
        with sessions()() as db:
            proposal_id = (
                db.query(CorrectionProposal)
                .filter_by(target=SEMANTIC_ORDERS_REF)
                .one()
                .id
            )

        approval = c.post(f"/api/v1/corrections/{proposal_id}/approve", headers=auth)
        assert approval.status_code == 200, approval.text
        approval_sha = approval.json()["commit_sha"]
        assert load_overrides_file(root)[0]["metrics"] == {
            "order-total": {**metric, "origin": "md", "verified_by_human": True}
        }
        # A later unrelated upload changes the build SHA, but retains the proposal.
        assert upload(c, auth, "default", "later.md", "# Later").status_code == 200
        publication = _run_build(settings, "incremental")
        assert publication["status"] == "succeeded", publication
        generation = publication["generation"]
        build_sha = git(root, "rev-parse", "HEAD").decode().strip()
        assert approval_sha != build_sha

        class Executor:
            def bind(self, *_):
                return self

            async def estimate(self, _sql):
                return {}

            async def submit(self, _sql, _limit):
                return "query-key"

            async def wait(self, _key):
                return {"columns": ["value"], "data": [[1]]}

        monkeypatch.setattr(query_api, "_config", lambda: (Executor(), {}))
        assert (
            c.put(
                "/api/v1/me/dtb-token",
                headers=auth,
                json={"token": "test-executor-key"},
            ).status_code
            == 200
        )
        plan = _plan(
            (c, auth), sql=SEMANTIC_ORDERS_SQL, metric_refs=[SEMANTIC_ORDERS_REF]
        )
        assert plan.status_code == 200, plan.text
        url = f"/api/v1/queries/{plan.json()['id']}/provenance"
        response = c.get(url, headers=auth)
        assert response.status_code == 200, response.text
        snapshot = response.json()["plan_bindings"][0]["metric_version_snapshot"]
        assert snapshot["source_type"] == "override"
        assert snapshot["paths"] == [OVERRIDE_RELATIVE_PATH, override_head]
        assert snapshot["origin_proposal"]["id"] == proposal_id
        approved = snapshot["origin_proposal"]["approval"]
        assert approved["origin"] == "human"
        assert approved["reviewed_at"].endswith("Z")
        assert approved["commit_sha"] == approval_sha
        build = approved["build"]
        assert build["generation"] == generation
        commit = build["git_commit"]
        assert commit["sha"] == build_sha
        assert commit["source_change_sha"] == approval_sha
        section = commit["md_section"]
        assert (section["doc_path"], section["section"], section["upload_commit"]) == (
            doc_path,
            "Revenue",
            upload_commit,
        )
        assert section["chunk_sha256"] == sha256(b"Revenue definitions.").hexdigest()
        assert section["content_version"]

        reverted = c.post(f"/api/v1/corrections/{proposal_id}/revert", headers=auth)
        assert reverted.status_code == 200, reverted.text
        historical = c.get(url, headers=auth).json()["plan_bindings"][0][
            "metric_version_snapshot"
        ]
        assert historical["origin_proposal"]["status"] == "reverted"
        assert (
            historical["origin_proposal"]["approval"]["revert_commit_sha"]
            == reverted.json()["revert_commit_sha"]
        )

        # Publish a new definition, then simulate legacy same-generation graph writes.
        changed_metric = {
            **metric,
            "expression": "MAX(total)",
            "filters": ["total > 0"],
            "grain": "全局指标",
        }
        overrides = load_overrides_file(root)[0]
        overrides["metrics"][SEMANTIC_ORDERS_REF.removeprefix("metric:")] = (
            changed_metric
        )
        seed_override_entries(root, overrides, commit=True, author="Test")
        updated = _run_build(settings, "incremental")
        assert updated["status"] == "succeeded", updated
        (new_metric,) = [
            node["props"]
            for node in graph.nodes
            if "SDAMetricDefinition" in node["labels"]
            and node["props"]["ref"] == SEMANTIC_ORDERS_REF
            and node["props"]["generation"] == updated["generation"]
        ]
        (old_metric,) = [
            node["props"]
            for node in graph.nodes
            if node["props"]["generation"] == generation
            and node["props"]["ref"] == SEMANTIC_ORDERS_REF
        ]
        assert old_metric["definition_version"] != new_metric["definition_version"]
        old_metric.update(new_metric, generation=generation)
        with sessions().begin() as db:
            generation_pointer(db, "default").generation = generation
            db.get(KnowledgeGeneration, generation).build_id = updated["id"]
            db.get(Build, updated["id"]).generation = generation

        rejected = _execute((c, auth), plan.json()["id"])
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["detail"]["code"] == "replan_required"
        retry = _plan(
            (c, auth),
            sql=SEMANTIC_ORDERS_SQL.replace("SUM", "MAX"),
            metric_refs=[SEMANTIC_ORDERS_REF],
        )
        assert retry.status_code == 200, retry.text
        retry_id = retry.json()["id"]
        assert _execute((c, auth), retry_id).status_code == 200

        # Remove all graph access during provenance to prove it uses the SQLite snapshot.
        def unavailable_graph(_values):
            raise AssertionError("provenance should use the bound snapshot")

        monkeypatch.setattr(knowledge, "read_graph", unavailable_graph)
        old = c.get(url, headers=auth).json()["plan_bindings"][0][
            "metric_version_snapshot"
        ]
        assert old["expression"] == "SUM(total)"
        assert old["origin_proposal"]["id"] == proposal_id
        assert old["version"] == snapshot["version"]
        response = c.get(f"/api/v1/queries/{retry_id}/provenance", headers=auth)
        assert response.status_code == 200, response.text
        current = response.json()["plan_bindings"][0]["metric_version_snapshot"]
        assert current["expression"] == "MAX(total)"
        assert current["filters"] == ["total > 0"]
        assert "全局指标" in current["grain_json"]
        assert current["paths"] == [OVERRIDE_RELATIVE_PATH, override_head]
        assert current["version"] != old["version"]
        with sessions()() as db:
            stored = db.get(QueryPlanBinding, (retry_id, SEMANTIC_ORDERS_REF))
            assert stored.metric_snapshot == {
                "expression": "MAX(total)",
                "filters": ["total > 0"],
                "grain_json": current["grain_json"],
                "source": "overrides",
                "paths": [OVERRIDE_RELATIVE_PATH],
            }


def test_ossie_and_manual_override_without_proposals(
    client, published, tmp_path, monkeypatch
):
    from override_fixtures import seed_override_entries_locked
    from test_upload_extraction import _publish

    from semantica_dataagent import knowledge, revisions, semantic_overrides
    from semantica_dataagent.db import QueryPlanBinding, sessions
    from semantica_dataagent.semantic_overrides import (
        OVERRIDE_RELATIVE_PATH,
    )
    from semantica_dataagent.source_directory import git, repository

    c, auth = client
    root = tmp_path / "sources"
    config = c.put(
        "/api/v1/settings",
        headers=auth,
        json={"values": {"source_directory": str(root)}},
    )
    assert config.status_code == 200, config.text
    with repository(root):
        ossie_path = "ossie/model.yaml"
        (root / ossie_path).parent.mkdir()
        (root / ossie_path).write_text("name: Sales\n")
        seed_override_entries_locked(
            root,
            {
                "metrics": {
                    "order-total": {
                        "expression": "SUM(total)",
                        "dialect": "doris",
                        "concept_ref": "orders",
                        "name": "Order total",
                    }
                }
            },
            commit_message="Import sources",
        )
        git(root, "add", ".")
        git(root, "commit", "-m", "Import sources", author="Test")
        revisions.complete_batch(root)
    _publish(root, 1)
    commit = git(root, "rev-parse", "HEAD").decode().strip()
    graph_rows = []
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(knowledge, "execute", lambda *_: graph_rows)
    override_head = revisions.head_path(
        semantic_overrides.override_entry_path("metrics", "order-total")
    ).as_posix()
    for source, source_type, path, expected_paths in [
        ("ossie", "ossie", ossie_path, [ossie_path]),
        (
            "overrides",
            "override",
            OVERRIDE_RELATIVE_PATH,
            [OVERRIDE_RELATIVE_PATH, override_head],
        ),
    ]:
        graph_rows[:] = [
            {
                "ref": SEMANTIC_ORDERS_REF,
                "version": ORDERS_METRIC["definition_version"],
                "expression": "SUM(total)",
                "filters": [],
                "grain_json": None,
                "source": source,
                "source_file": path,
                "source_files": [path],
            }
        ]
        result = _plan(client)
        assert result.status_code == 200, result.text
        with sessions().begin() as db:
            db.get(
                QueryPlanBinding, (result.json()["id"], SEMANTIC_ORDERS_REF)
            ).metric_snapshot = None
        url = f"/api/v1/queries/{result.json()['id']}/provenance"
        response = c.get(url, headers=auth)
        assert response.status_code == 200, response.text
        snapshot = response.json()["plan_bindings"][0]["metric_version_snapshot"]
        assert snapshot["source_type"] == source_type
        assert snapshot["expression"] == "SUM(total)"
        assert snapshot["origin_proposal"] is None
        assert snapshot["origin_note"] == "无提案来源"
        assert snapshot["build"]["git_commit"] == {
            "sha": commit,
            "paths": expected_paths,
            "source_change_sha": commit,
            "md_section": None,
        }
        graph_rows[0]["version"] = "mv1:bbbbbbbbbbbb"
        outdated = c.get(url, headers=auth).json()["plan_bindings"][0][
            "metric_version_snapshot"
        ]
        assert outdated["version"] == ORDERS_METRIC["definition_version"]
        assert outdated["expression"] is None
        assert outdated["source_type"] == "unknown"


def test_provenance_checks_owner_and_recorded_project(client, published):
    from semantica_dataagent.db import QueryExecution, sessions

    response = _plan(client)
    assert response.status_code == 200, response.text
    query_id = response.json()["id"]
    c, admin = client
    user = c.post(
        "/api/v1/admin/users",
        headers=admin,
        json={
            "name": "query-owner",
            "role": "user",
            "projects": [{"project_id": "default", "role": "member"}],
        },
    )
    assert user.status_code == 201, user.text
    owner = {"Authorization": f"Bearer {user.json()['token']}"}
    url = f"/api/v1/queries/{query_id}/provenance"
    assert c.get(url, headers=owner).status_code == 404
    assert c.get(url, headers=admin).status_code == 200
    private = c.post(
        "/api/v1/projects", headers=admin, json={"name": "Private", "type": "warehouse"}
    )
    assert private.status_code == 201, private.text
    with sessions().begin() as db:
        from json import dumps

        row = db.get(QueryExecution, query_id)
        row.owner_id = user.json()["id"]
        row.plan_data = dumps({"project_id": private.json()["id"]})
    denied = c.get(url, headers=owner, params={"project": "default"})
    assert denied.status_code in (403, 404), denied.text
