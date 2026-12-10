import json
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

import pytest
from semantica_dataagent.db import (
    Base,
    Build,
    GenerationPointer,
    KnowledgeGeneration,
    sessions,
)
from semantica_dataagent.markdown import section_instances


def _publish_fixture_generation(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "document.db"))
    Base.metadata.create_all(sessions().kw["bind"])
    with sessions().begin() as db:
        build = Build(
            status="succeeded",
            counts="{}",
            started_at="2026-12-09T00:00:00Z",
            generation="test",
        )
        db.add(build)
        db.flush()
        db.add(KnowledgeGeneration(name="test", build_id=build.id))
        db.add(GenerationPointer(generation="test"))


@pytest.fixture(autouse=True)
def published_fixture_generation(tmp_path, monkeypatch):
    _publish_fixture_generation(tmp_path, monkeypatch)


def _sha(content):
    return sha256(content.encode("utf-8")).hexdigest()


def _seed_retired_rule(tmp_path):
    from semantica_dataagent import revisions

    root = tmp_path / "source"
    root.mkdir()
    entry = Path("model/knowledge/business/orders.yaml")
    first = revisions.append(
        root,
        entry,
        {
            "id": "orders",
            "rules": [{"id": "policy", "kind": "rule", "content": "旧版"}],
        },
        expected_rev=None,
        owner="approval",
    )
    revisions.append(
        root,
        entry,
        {
            "id": "orders",
            "rules": [{"id": "policy", "kind": "rule", "content": "新版"}],
        },
        expected_rev=first.rev,
        owner="approval",
    )
    return root, f"knowledge:orders/policy@{first.rev}"


def _admit_structured_category(monkeypatch, category):
    from semantica_dataagent import coverage, project_context

    monkeypatch.setattr(project_context, "generation_is_readable", lambda *_: True)
    monkeypatch.setattr(
        coverage,
        "read_report",
        lambda project, _: coverage.CoverageReport(
            project_id=project.project_id,
            generation=project.generation,
            categories={
                category: coverage.CategoryCoverage(
                    denominator=1, counts=coverage.Counts(expressed=1)
                )
            },
        ),
    )


def _structured_values(root, category):
    return {
        "knowledge_generation": "test",
        "source_directory": str(root),
        "knowledge_retrieval_mode": "structured",
        "structured_categories": json.dumps([category]),
    }


def test_read_section_instance_uses_parser_ranges_and_original_table(monkeypatch):
    from semantica_dataagent import app, document_api

    assert app.document_router is document_api.router
    ref = "document:test/table.md"
    table = "| 字段 | 描述 |\n| --- | --- |\n" + "\n".join(
        f"| 字段{i} | {'说明' * 40}\u2028备注 |" for i in range(35)
    )
    content = (
        f"# 指标 / A\r\n{table.replace(chr(10), chr(13) + chr(10))}\r\n# 指标 / A\r\n尾"
    )
    instances = section_instances(ref, content)
    rows = [
        {"ref": s.ref, **asdict(s), "section_path": list(s.section_path)}
        for s in instances
    ]

    def execute(_graph, _query, params):
        assert params["ref"] == ref
        return [
            {
                "doc": {
                    "ref": ref,
                    "category": "test",
                    "path": "table.md",
                    "content": content,
                },
                "sections": [
                    row
                    for row in rows
                    if params.get("section_ref") in (None, row["ref"])
                ],
            }
        ]

    monkeypatch.setattr(
        document_api.knowledge, "settings", lambda: {"knowledge_generation": "test"}
    )
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(document_api.knowledge, "execute", execute)
    full = document_api.read_document(ref)
    assert full.get("sections") == rows
    assert full["content_sha256"] == _sha(full["content"])
    assert (full["content"], full["start_line"], full["end_line"]) == (
        content.replace("\r\n", "\n"),
        1,
        instances[-1].line_end,
    )
    for instance, row, body in zip(
        instances, rows, [f"# 指标 / A\n{table}", "# 指标 / A\n尾"], strict=True
    ):
        assert document_api.read_document(ref, section_ref=instance.ref) == {
            "ref": ref,
            "category": "test",
            "path": "table.md",
            "generated": False,
            "content": body,
            "start_line": instance.line_start,
            "end_line": instance.line_end,
            "content_sha256": _sha(body),
            "sections": [row],
        }
    with pytest.raises(ValueError, match="Section instance not found"):
        document_api.read_document(ref, section_ref="section:absent")
    legacy = document_api.read_document(ref, "指标 / A")
    assert legacy["content"] == f"# 指标 / A\n{table}".replace("\u2028", "\n")


def test_read_document_returns_structured_reference_for_current_entry(
    tmp_path, monkeypatch
):
    from semantica_dataagent import document_api, revisions

    root = tmp_path / "source"
    root.mkdir()
    entry = Path("model/knowledge/business/orders.yaml")
    revision = revisions.append(
        root,
        entry,
        {
            "id": "orders",
            "rules": [{"id": "policy", "kind": "rule", "content": "原文"}],
        },
        expected_rev=None,
        owner="approval",
    )
    document = "document:model/orders/policy.md"
    knowledge_ref = f"knowledge:orders/policy@{revision.rev}"
    item = {
        "id": "orders/policy",
        "rev": revision.rev,
        "ref": knowledge_ref,
        "state": {
            "lifecycle": "active",
            "credibility": "verified",
            "review": {"status": "none"},
        },
        "document_ref": document,
    }
    row = {
        "doc": {
            "ref": document,
            "category": "model",
            "path": "orders/policy.md",
            "content": "# rule: policy\n\n原文",
            "knowledge": json.dumps([item], ensure_ascii=False),
        },
        "sections": [],
    }

    def execute(_graph, _query, params):
        assert params["ref"] == knowledge_ref
        assert params["knowledge_ref"] == knowledge_ref
        return [row]

    monkeypatch.setattr(
        document_api.knowledge,
        "settings",
        lambda: {
            "knowledge_generation": "test",
            "source_directory": str(root),
        },
    )
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(document_api.knowledge, "execute", execute)
    assert document_api.read_document(knowledge_ref) == {
        "ref": knowledge_ref,
        "category": "model",
        "path": "orders/policy.md",
        "content": "# rule: policy\n\n原文",
        "start_line": 1,
        "end_line": 3,
        "content_sha256": _sha("# rule: policy\n\n原文"),
        "generated": False,
        "doc_ref": document,
        "knowledge": [item],
        "knowledge_refs": [knowledge_ref],
        "knowledge_ref": knowledge_ref,
        "coexistence": {"entries": [knowledge_ref], "divergent": False},
        "state": item["state"],
        "sections": [],
    }


def test_read_document_restores_retired_entry_from_source_with_status(
    tmp_path, monkeypatch
):
    from semantica_dataagent import document_api, revisions
    from semantica_dataagent.markdown import section_instances

    root = tmp_path / "source"
    root.mkdir()
    entry = Path("model/knowledge/business/orders.yaml")
    first = revisions.append(
        root,
        entry,
        {
            "id": "orders",
            "rules": [{"id": "policy", "kind": "rule", "content": "旧版"}],
        },
        expected_rev=None,
        owner="approval",
    )
    revisions.append(
        root,
        entry,
        {
            "id": "orders",
            "rules": [{"id": "policy", "kind": "rule", "content": "新版"}],
        },
        expected_rev=first.rev,
        owner="approval",
    )
    old_ref = f"knowledge:orders/policy@{first.rev}"
    monkeypatch.setattr(
        document_api.knowledge,
        "settings",
        lambda: {
            "knowledge_generation": "test",
            "source_directory": str(root),
        },
    )
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(document_api.knowledge, "execute", lambda *_: [])
    result = document_api.read_document(old_ref)
    assert result["ref"] == old_ref
    assert result["doc_ref"] == "document:model/orders/policy.md"
    assert (result["category"], result["path"]) == ("model", "orders/policy.md")
    assert result["content"] == "# rule: policy\n\n旧版"
    assert result["content_sha256"] == _sha(result["content"])
    assert result["knowledge_ref"] == old_ref
    assert result["knowledge_refs"] == [old_ref]
    assert result["state"]["lifecycle"] == "retired"
    assert result["knowledge"] == [
        {
            "ref": old_ref,
            "id": "orders/policy",
            "rev": first.rev,
            "content": "# rule: policy\n\n旧版",
            "document_ref": "document:model/orders/policy.md",
            "state": {
                "lifecycle": "retired",
                "credibility": "verified",
                "review": {"status": "none"},
            },
            "retired": True,
            "source": entry.as_posix(),
        }
    ]
    [section] = section_instances(
        "document:model/orders/policy.md", "# rule: policy\n\n旧版"
    )
    assert result["sections"] == [
        {
            **asdict(section),
            "ref": section.ref,
            "section_path": list(section.section_path),
        }
    ]
    document_api.DocumentView.model_validate(result)


def test_read_document_renders_a_requested_revision_with_a_stable_hash(
    tmp_path, monkeypatch
):
    from semantica_dataagent import document_api, revisions

    root = tmp_path / "source"
    root.mkdir()
    entry = Path("model/knowledge/business/orders.yaml")
    first = revisions.append(
        root,
        entry,
        {
            "id": "orders",
            "rules": [{"id": "policy", "kind": "rule", "content": "旧版正文"}],
        },
        expected_rev=None,
        owner="approval",
    )
    second = revisions.append(
        root,
        entry,
        {
            "id": "orders",
            "rules": [{"id": "policy", "kind": "rule", "content": "新版正文"}],
        },
        expected_rev=first.rev,
        owner="approval",
    )
    assert first.rev != second.rev
    monkeypatch.setattr(
        document_api.knowledge,
        "settings",
        lambda: {
            "knowledge_generation": "test",
            "source_directory": str(root),
        },
    )
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(document_api.knowledge, "execute", lambda *_: [])

    first_render = document_api.read_document("knowledge:orders/policy", rev=first.rev)
    repeated_render = document_api.read_document(
        "knowledge:orders/policy", rev=first.rev
    )
    current_render = document_api.read_document("knowledge:orders/policy")
    by_versioned_ref = document_api.read_document(
        f"knowledge:orders/policy@{first.rev}"
    )
    current_by_versioned_ref = document_api.read_document(
        f"knowledge:orders/policy@{second.rev}"
    )
    by_document_ref = document_api.read_document(
        "document:model/orders/policy.md", rev=first.rev
    )

    assert first_render == repeated_render
    assert first_render["content"] == "# rule: policy\n\n旧版正文"
    assert first_render["content_sha256"] == _sha(first_render["content"])
    assert first_render["state"]["lifecycle"] == "retired"
    assert first_render["content_sha256"] != current_render["content_sha256"]
    assert by_versioned_ref["content"] == first_render["content"]
    assert by_versioned_ref["content_sha256"] == first_render["content_sha256"]
    assert (
        current_by_versioned_ref["content_sha256"] == current_render["content_sha256"]
    )
    assert by_document_ref["ref"] == "document:model/orders/policy.md"
    assert by_document_ref["knowledge_ref"] == first_render["knowledge_ref"]
    assert by_document_ref["content"] == first_render["content"]
    assert by_document_ref["content_sha256"] == first_render["content_sha256"]
    document_api.DocumentView.model_validate(by_document_ref)

    with pytest.raises(ValueError, match="revision"):
        document_api.read_document(
            f"knowledge:orders/policy@{first.rev}", rev=second.rev
        )


def test_read_document_restores_deleted_override_without_a_document_anchor(
    tmp_path, monkeypatch
):
    from override_fixtures import seed_override_entries_locked
    from semantica_dataagent import document_api, revisions

    root = tmp_path / "source"
    seed_override_entries_locked(
        root,
        {
            "version": 1,
            "tables": {
                "shop.orders": {
                    "database": "shop",
                    "name": "orders",
                    "comment": "已审",
                }
            },
        },
    )
    [(path, first)] = list(revisions.active_entries(root, kind="overrides"))
    revisions.append(
        root,
        path,
        {**first.data, "deleted": True},
        expected_rev=first.rev,
        owner="overrides_adapter",
    )
    reference = f"knowledge:{path.stem}"
    monkeypatch.setattr(
        document_api.knowledge,
        "settings",
        lambda: {
            "knowledge_generation": "test",
            "source_directory": str(root),
        },
    )
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(document_api.knowledge, "execute", lambda *_: [])
    result = document_api.read_document(reference)
    assert result["ref"] == reference
    assert "doc_ref" not in result
    assert (result["category"], result["path"]) == ("model", path.as_posix()[6:])
    assert result["state"]["lifecycle"] == "retired"
    assert result["knowledge"][0]["retired"] is True
    assert result["knowledge"][0]["source"] == path.as_posix()


def test_structured_source_fallback_requires_a_signed_section(tmp_path, monkeypatch):
    from semantica_dataagent import document_api, project_context

    root, old_ref = _seed_retired_rule(tmp_path)
    values = _structured_values(root, "model")
    values["knowledge_mode_policy"] = "manual"
    monkeypatch.setattr(document_api.knowledge, "settings", lambda: values)
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(document_api.knowledge, "execute", lambda *_: [])
    _admit_structured_category(monkeypatch, "model")

    with pytest.raises(project_context.RetrievalForbidden):
        document_api.read_document(old_ref)

    project = project_context.from_values(values)
    assert project.retrieval_mode == "structured"
    [section] = section_instances(
        "document:model/orders/policy.md", "# rule: policy\n\n旧版"
    )
    token = project_context.evidence_token(project, "user:alice", old_ref, section.ref)
    result = document_api.read_document(
        old_ref,
        section_ref=section.ref,
        evidence_token=token,
        subject="user:alice",
    )
    assert result["ref"] == old_ref
    assert result["state"]["lifecycle"] == "retired"
    assert result["knowledge_ref"] == old_ref


def test_structured_source_fallback_rejects_other_categories_without_evidence(
    tmp_path, monkeypatch
):
    from semantica_dataagent import document_api, project_context

    root, old_ref = _seed_retired_rule(tmp_path)
    values = _structured_values(root, "语义覆盖指标")
    values["knowledge_mode_policy"] = "manual"
    monkeypatch.setattr(document_api.knowledge, "settings", lambda: values)
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(document_api.knowledge, "execute", lambda *_: [])
    _admit_structured_category(monkeypatch, "语义覆盖指标")

    with pytest.raises(project_context.RetrievalForbidden):
        document_api.read_document(old_ref)


@pytest.mark.parametrize("category", ["exclusive", "other"])
@pytest.mark.parametrize("mode", ["structured", "hybrid", "rag"])
def test_document_read_requires_evidence_only_in_structured(
    tmp_path, monkeypatch, category, mode
):
    from semantica_dataagent import (
        document_api,
        migration_category_state,
        project_context,
    )

    values = _structured_values(tmp_path, "exclusive")
    values["knowledge_retrieval_mode"] = mode
    if mode == "structured":
        # R3 起默认 follow_migration 会把无已采纳分类的 mock 项目退化为 rag；
        # 本用例验证 structured 门禁本身，显式锁定 manual（#909）。
        values["knowledge_mode_policy"] = "manual"
    _admit_structured_category(monkeypatch, "exclusive")
    monkeypatch.setattr(document_api.knowledge, "settings", lambda *args: values)
    monkeypatch.setattr(
        migration_category_state,
        "read_policy",
        lambda *args, **kwargs: migration_category_state.ReadDecision(
            "test", mode, True, "test", None
        ),
    )
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    doc = {
        "ref": f"document:{category}/a.md",
        "category": category,
        "path": "a.md",
        "content": "正文",
    }

    def execute(_graph, _query, params):
        if (
            params["structured"]
            and not params["allowed_evidence"]
            and category in params["rollout"]
        ):
            return []
        return [{"doc": doc, "sections": []}]

    monkeypatch.setattr(document_api.knowledge, "execute", execute)
    if mode == "structured":
        with pytest.raises(project_context.RetrievalForbidden):
            document_api.read_document(doc["ref"])
    else:
        assert document_api.read_document(doc["ref"])["content"] == "正文"


def test_read_document_by_legacy_anchor_returns_its_structured_identity(
    tmp_path, monkeypatch
):
    from semantica_dataagent import document_api

    document = "document:model/orders/policy.md"
    item = {
        "id": "orders/policy",
        "rev": "a" * 32,
        "ref": "knowledge:orders/policy@" + "a" * 32,
        "state": {
            "lifecycle": "active",
            "credibility": "verified",
            "review": {"status": "none"},
        },
        "document_ref": document,
    }

    def execute(_graph, _query, params):
        assert params["ref"] == document
        assert params["knowledge_ref"] == ""
        return [
            {
                "doc": {
                    "ref": document,
                    "category": "model",
                    "path": "orders/policy.md",
                    "content": "# rule: policy\n\n原文",
                    "knowledge": json.dumps([item], ensure_ascii=False),
                },
                "sections": [],
            }
        ]

    monkeypatch.setattr(
        document_api.knowledge,
        "settings",
        lambda: {"knowledge_generation": "test", "source_directory": str(tmp_path)},
    )
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(document_api.knowledge, "execute", execute)
    assert document_api.read_document(document) == {
        "ref": document,
        "category": "model",
        "path": "orders/policy.md",
        "content": "# rule: policy\n\n原文",
        "start_line": 1,
        "end_line": 3,
        "content_sha256": _sha("# rule: policy\n\n原文"),
        "generated": False,
        "doc_ref": document,
        "knowledge": [item],
        "knowledge_refs": [item["ref"]],
        "knowledge_ref": item["ref"],
        "coexistence": {"entries": [item["ref"]], "divergent": None},
        "state": item["state"],
        "sections": [],
    }


@pytest.mark.parametrize("markdown, divergent", [("旧版", True), ("新版", False)])
def test_mapped_markdown_has_consistent_list_and_detail_status(
    tmp_path, monkeypatch, markdown, divergent
):
    from semantica_dataagent import document_api

    root, _ = _seed_retired_rule(tmp_path)
    ref = "document:model/orders/policy.md"
    lossless = {
        "ref": ref,
        "path": "orders/policy.md",
        "category": "model",
        "content": f"# rule: policy\n\n{markdown}\n",
    }
    legacy = {
        "ref": "document:model/legacy.md",
        "path": "legacy.md",
        "category": "model",
        "content": "# 还未迁移",
    }
    values = {"knowledge_generation": "test", "source_directory": str(root)}
    monkeypatch.setattr(document_api.knowledge, "settings", lambda: values)
    monkeypatch.setattr(document_api.knowledge, "_project_settings", lambda _: values)
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)

    def execute(_graph, _query, params):
        if "ref" in params:
            return [{"doc": lossless if params["ref"] == ref else legacy}]
        return [{"name": "model", "ref": "category:model", "docs": [lossless, legacy]}]

    monkeypatch.setattr(document_api.knowledge, "execute", execute)
    rows = {row["ref"]: row for row in document_api.list_categories()[0]["documents"]}
    detail = document_api.read_document(ref)
    assert rows[ref].get("coexistence") == detail.get("coexistence")
    assert detail.get("coexistence") is not None
    assert detail["coexistence"]["divergent"] is divergent
    assert detail["coexistence"]["entries"][0].startswith("knowledge:orders/policy@")
    assert not rows[legacy["ref"]].get("coexistence")
    assert not document_api.read_document(legacy["ref"]).get("coexistence")


def test_list_categories_includes_source_metadata_and_section_count(
    tmp_path, monkeypatch
):
    from semantica_dataagent import document_api

    root = tmp_path / "source"
    document_file = root / "knowledge" / "policy" / "guide.md"
    document_file.parent.mkdir(parents=True)
    document_file.write_text("# Guide\n\n" + "x" * 1024, encoding="utf-8")
    document_file.touch()
    document_file.chmod(0o644)

    values = {"knowledge_generation": "test", "source_directory": str(root)}
    monkeypatch.setattr(document_api.knowledge, "_project_settings", lambda _: values)
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    recorded = {}

    def execute(_graph, query, params):
        recorded["query"] = query
        return [
            {
                "name": "policy",
                "ref": "category:policy",
                "docs": [
                    {
                        "ref": "document:policy/guide.md",
                        "path": "guide.md",
                        "category": "policy",
                        "content": "# Guide",
                        "section_count": 3,
                    },
                    {
                        "ref": "document:policy/missing.md",
                        "path": "missing.md",
                        "category": "policy",
                        "content": "# Missing",
                    },
                ],
            }
        ]

    monkeypatch.setattr(document_api.knowledge, "execute", execute)
    [category] = document_api.list_categories(include_coexistence=False)
    rows = {row["path"]: row for row in category["documents"]}

    assert "HAS_SECTION" in recorded["query"]
    assert rows["guide.md"]["size_bytes"] == document_file.stat().st_size
    assert rows["guide.md"]["section_count"] == 3
    assert rows["guide.md"]["updated_at"].tzinfo is not None
    assert rows["missing.md"]["size_bytes"] is None
    assert rows["missing.md"]["updated_at"] is None
    assert rows["missing.md"]["section_count"] is None


@pytest.mark.parametrize("amount", ["amount", "net_amount"])
def test_metric_comparison_ignores_order_and_unpublished_entries(
    tmp_path, monkeypatch, amount
):
    from override_fixtures import seed_override_entries_locked
    from semantica_dataagent import document_api
    from semantica_dataagent.knowledge_refs import metrics_document_ref
    from semantica_dataagent.semantic_overrides import _render_metrics_markdown

    metrics = {
        name: {
            "name": name,
            "expression": "SUM(orders.amount)",
            "tables": ["shop.orders"],
        }
        for name in ("GMV", "Revenue", "Unpublished")
    }
    seed_override_entries_locked(tmp_path, {"version": 1, "metrics": metrics})
    ref = metrics_document_ref()
    doc = {
        "ref": ref,
        "category": "语义覆盖指标",
        "path": "overrides/semantic_overrides/metrics.md",
        "generated": True,
        "content": _render_metrics_markdown(
            {
                "Revenue": metrics["Revenue"],
                "GMV": {**metrics["GMV"], "expression": f"SUM(orders.{amount})"},
            }
        ),
    }
    values = {"knowledge_generation": "test", "source_directory": str(tmp_path)}
    monkeypatch.setattr(document_api.knowledge, "settings", lambda: values)
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(
        document_api.knowledge, "execute", lambda *_: [{"doc": doc, "sections": []}]
    )
    assert document_api.read_document(ref)["coexistence"]["divergent"] is (
        amount != "amount"
    )


def test_removed_rule_keeps_legacy_anchor_read_only_and_history_accessible(
    tmp_path, monkeypatch
):
    from semantica_dataagent import document_api, revisions
    from semantica_dataagent.knowledge_refs import resolve_knowledge_ref

    root, _ = _seed_retired_rule(tmp_path)
    current = resolve_knowledge_ref(root, "knowledge:orders/policy")
    revisions.append(
        root,
        Path("model/knowledge/business/orders.yaml"),
        {
            "id": "orders",
            "rules": [{"id": "replacement", "kind": "rule", "content": "替代规则"}],
        },
        expected_rev=current.rev,
        owner="approval",
    )
    ref = "document:model/orders/policy.md"
    doc = {
        "ref": ref,
        "category": "model",
        "path": "orders/policy.md",
        "content": "# 手写口径",
    }
    monkeypatch.setattr(
        document_api.knowledge,
        "settings",
        lambda: {"knowledge_generation": "test", "source_directory": str(root)},
    )
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda _: None)
    monkeypatch.setattr(
        document_api.knowledge, "execute", lambda *_: [{"doc": doc, "sections": []}]
    )

    current_doc = document_api.read_document(ref)
    assert current_doc.get("coexistence") == {
        "entries": [current.ref],
        "divergent": None,
    }
    historical = document_api.read_document(ref, rev=current.rev)
    assert historical["state"]["lifecycle"] == "retired"
    assert historical["content"] == "# rule: policy\n\n新版"
    assert "coexistence" not in historical


def test_list_documents_returns_visible_documents_and_filters_category(
    monkeypatch, tmp_path
):
    from semantica_dataagent import app, document_api, migration_category_state
    from test_mcp_contract import call_registered

    values = {"knowledge_generation": "stale", "source_directory": str(tmp_path)}
    monkeypatch.setattr(document_api.knowledge, "settings", lambda *args: values)
    monkeypatch.setattr(document_api.knowledge, "read_graph", lambda values: values)
    decision = migration_category_state.ReadDecision(
        "test", "structured", False, "admitted", None, frozenset({"private"})
    )
    monkeypatch.setattr(
        migration_category_state, "read_policy", lambda *a, **kw: decision
    )
    docs = [
        {"ref": "document:public/a.md", "path": "a.md", "category": "public"},
        {"ref": "document:other/b.md", "path": "b.md", "category": "other"},
        {
            "ref": "document:private/hidden.md",
            "path": "hidden.md",
            "category": "private",
        },
        {
            "ref": "document:private/generated.md",
            "path": "generated.md",
            "category": "private",
            "generated": True,
        },
    ]

    def execute(graph, query, params):
        assert graph["knowledge_generation"] == "test"
        assert params["generation"] == "test"
        return [{"doc": doc} for doc in docs]

    monkeypatch.setattr(document_api.knowledge, "execute", execute)
    server = app.create_mcp()
    result = call_registered(server, "list_documents", {})
    assert not result.isError
    assert sorted(result.structuredContent["result"], key=lambda row: row["ref"]) == [
        {
            "ref": "document:other/b.md",
            "path": "b.md",
            "category": "other",
            "generated": False,
        },
        {
            "ref": "document:private/generated.md",
            "path": "generated.md",
            "category": "private",
            "generated": True,
        },
        {
            "ref": "document:public/a.md",
            "path": "a.md",
            "category": "public",
            "generated": False,
        },
    ]
    filtered = call_registered(server, "list_documents", {"category": "private"})
    assert not filtered.isError
    assert filtered.structuredContent["result"] == [
        {
            "ref": "document:private/generated.md",
            "path": "generated.md",
            "category": "private",
            "generated": True,
        }
    ]


def test_list_documents_requires_a_readable_generation(monkeypatch):
    from semantica_dataagent import document_api, migration_category_state

    monkeypatch.setattr(document_api.knowledge, "settings", dict)
    decision = migration_category_state.ReadDecision(
        None, "unavailable", False, "unavailable", None
    )
    monkeypatch.setattr(
        migration_category_state, "read_policy", lambda *a, **kw: decision
    )
    with pytest.raises(migration_category_state.NoReadableGeneration):
        document_api.list_documents()
