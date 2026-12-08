"""Category migration routing for generated correction proposals."""

import json

import pytest
from test_knowledge_synthesizer import _mock_warehouse_graph, _seed_project, _setup_env


@pytest.mark.parametrize(
    ("stored", "category", "structured", "expected"),
    [
        (None, "metrics", True, "document"),
        ("{", "metrics", True, "document"),
        (json.dumps({"metrics": {"state": "pending"}}), "metrics", True, "document"),
        (json.dumps({"metrics": {"state": "adopted"}}), "metrics", True, "override"),
        (json.dumps({"metrics": {"state": "degraded"}}), "metrics", True, "override"),
        (json.dumps({"metrics": {"state": "adopted"}}), "metrics", False, "document"),
        (json.dumps({"faq": {"state": "adopted"}}), "faq", True, "document"),
        (json.dumps({"metrics": []}), "metrics", True, "document"),
    ],
)
def test_generated_document_routing(
    tmp_path, monkeypatch, stored, category, structured, expected
):
    from semantica_dataagent import knowledge_synthesizer as synth
    from semantica_dataagent.db import ProjectSetting, sessions

    _setup_env(tmp_path, monkeypatch)
    _seed_project("routing", source_dir=tmp_path / "source")
    doc = {
        "ref": f"document:{category}/example.md",
        "category": category,
        "path": "example.md",
        "source_file": f"knowledge/{category}/example.md",
        "title": "口径",
        "content": "# 原口径\n",
    }
    _mock_warehouse_graph(monkeypatch, [doc], [])
    if stored is not None:
        with sessions().begin() as db:
            db.add(
                ProjectSetting(
                    project_id="routing", key="migration_category_state", value=stored
                )
            )
    item = {
        "route": "existing_document",
        "target": doc["ref"],
        "patch": "# 新口径\n\n金额合计。\n",
        "reason": "修正口径",
    }
    if structured:
        item["structured_patch"] = {
            "version": 1,
            "concepts": {"gmv": {"name": "GMV", "description": "金额合计"}},
        }
    proposal = synth.synthesize_knowledge(
        project_id="routing",
        source_type="manual",
        description="修正口径",
        target=doc["ref"],
        llm_fn=lambda _: item,
    )
    assert proposal.target_kind == expected
    if expected == "override":
        assert proposal.target == "concept:gmv"
        assert proposal.resolved_path == "model/overrides"
    else:
        assert proposal.target == doc["ref"]
        assert proposal.patch == item["patch"]


pytest_plugins = ["test_clarification"]


def test_routed_candidate_is_submitted_and_approved(client, tmp_path, monkeypatch):
    from semantica_dataagent import knowledge_synthesizer as synth
    from semantica_dataagent.db import ProjectSetting, sessions
    from semantica_dataagent.semantic_overrides import load_overrides_file

    api, token = client
    headers = {"Authorization": f"Bearer {token}"}
    root = tmp_path / "source"
    configured = api.put(
        "/api/v1/settings",
        headers=headers,
        json={
            "values": {
                "source_directory": str(root),
                "ontology_auto_apply_enabled": "false",
            }
        },
    )
    assert configured.status_code == 200, configured.text
    with sessions().begin() as db:
        db.add(
            ProjectSetting(
                project_id="default",
                key="migration_category_state",
                value=json.dumps({"metrics": {"state": "adopted"}}),
            )
        )
    doc = {
        "ref": "document:metrics/gmv.md",
        "category": "metrics",
        "path": "gmv.md",
        "source_file": "knowledge/metrics/gmv.md",
        "title": "GMV",
        "content": "# 原口径\n",
    }
    _mock_warehouse_graph(monkeypatch, [doc], [])
    candidate = synth.synthesize_knowledge(
        project_id="default",
        source_type="manual",
        description="修正口径",
        target=doc["ref"],
        llm_fn=lambda _: {
            "route": "existing_document",
            "patch": "# 新口径\n",
            "reason": "修正口径",
            "structured_patch": {
                "version": 1,
                "concepts": {"gmv": {"name": "GMV", "description": "金额合计"}},
            },
        },
    )
    created = api.post(
        "/api/v1/corrections",
        headers=headers,
        json={
            "target": candidate.target,
            "target_kind": candidate.target_kind,
            "patch": candidate.patch,
            "reason": candidate.reason,
            "structured_patch": candidate.structured_patch,
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["target_kind"] == "override"
    approved = api.post(
        f"/api/v1/corrections/{created.json()['id']}/approve", headers=headers
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    overrides, _ = load_overrides_file(root)
    assert overrides["concepts"]["gmv"]["description"] == "金额合计"


@pytest.mark.parametrize(
    "state,model_target,model_path,expected",
    [
        ("pending", None, None, "document"),
        ("adopted", None, None, "override"),
        ("pending", "document:knowledge/rules/gmv.md", None, "document"),
        ("pending", None, "knowledge/rules/gmv.md", "document"),
        ("adopted", "document:knowledge/rules/gmv.md", None, "override"),
        ("adopted", None, "knowledge/rules/gmv.md", "override"),
    ],
)
def test_new_document_target_uses_its_path_category(
    tmp_path, monkeypatch, state, model_target, model_path, expected
):
    from semantica_dataagent import knowledge_synthesizer as synth
    from semantica_dataagent.db import ProjectSetting, sessions

    _setup_env(tmp_path, monkeypatch)
    _seed_project("routing", source_dir=tmp_path / "source")
    _mock_warehouse_graph(monkeypatch, [], [])
    with sessions().begin() as db:
        db.add(
            ProjectSetting(
                project_id="routing",
                key="migration_category_state",
                value=json.dumps(
                    {
                        "metrics": {"state": state},
                        "rules": {
                            "state": "pending" if state == "adopted" else "degraded"
                        },
                    }
                ),
            )
        )
    candidate = synth.synthesize_knowledge(
        project_id="routing",
        source_type="manual",
        description="新口径",
        target="document:knowledge/metrics/gmv.md",
        llm_fn=lambda _: {
            "route": "override",
            "target": model_target,
            "new_doc_path": model_path,
            "patch": "# GMV\n金额合计\n",
            "reason": "新增口径",
            "structured_patch": {"version": 1, "concepts": {"gmv": {"name": "GMV"}}},
        },
    )
    assert candidate.target_kind == expected
    if expected == "document":
        assert candidate.resolved_path == "knowledge/metrics/gmv.md"
    else:
        assert candidate.target == "concept:gmv"


def test_full_markdown_in_description_does_not_become_a_concept(tmp_path, monkeypatch):
    from semantica_dataagent import knowledge_synthesizer as synth
    from semantica_dataagent.db import ProjectSetting, sessions

    _setup_env(tmp_path, monkeypatch)
    _seed_project("routing", source_dir=tmp_path / "source")
    doc = {
        "ref": "document:metrics/guide.md",
        "category": "metrics",
        "path": "guide.md",
        "source_file": "knowledge/metrics/guide.md",
        "title": "指南",
        "content": "# 指南\n",
    }
    _mock_warehouse_graph(monkeypatch, [doc], [])
    with sessions().begin() as db:
        db.add(
            ProjectSetting(
                project_id="routing",
                key="migration_category_state",
                value=json.dumps({"metrics": {"state": "adopted"}}),
            )
        )
    markdown = "# 常见问题\n\n## 如何排查？\n\n先检查过滤条件。\n"
    proposal = synth.synthesize_knowledge(
        project_id="routing",
        source_type="manual",
        description="补充排障指南",
        target=doc["ref"],
        llm_fn=lambda _: {
            "route": "existing_document",
            "patch": markdown,
            "structured_patch": {
                "version": 1,
                "concepts": {"guide": {"name": "指南", "description": markdown}},
            },
        },
    )
    assert proposal.target_kind == "document"
    assert proposal.patch == markdown
