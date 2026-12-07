"""Ontology records and compatibility at the semantic overrides boundaries (#424)."""

import json
from copy import deepcopy
from dataclasses import replace

import pytest
import yaml
from cryptography.fernet import Fernet
from jsonschema import Draft202012Validator
from test_semantic_overrides import _headers, _setup_override_project, client  # noqa: F401

from semantica_dataagent import (
    knowledge,
    source_directory,
)
from semantica_dataagent import (
    semantic_overrides as overrides,
)
from semantica_dataagent.canonical import Record, _load_schema_and_validator
from semantica_dataagent.db import CorrectionProposal, MetadataOverride, sessions

SLUG = "flights__booking"
REF = f"concept:{SLUG}"
METRIC_KEY = "booking-count"
METRIC_REF = f"metric:{METRIC_KEY}"
MAPPING = {
    "ref": "field:flights.bookings.id",
    "description": "预订标识",
    "is_primary": True,
    "condition": "id IS NOT NULL",
}
METRIC = {"name": "预订数", "expression": "COUNT(*)", "dialect": "hive"}
LEGACY_MARKDOWN = (
    "# 已确认业务指标（语义覆盖层）\n\n"
    "## 预订数\n"
    "- 计算表达式：`COUNT(*)`\n"
    "- 方言：hive\n"
)


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    from semantica_dataagent.cli import initialize

    initialize()
    return tmp_path


def apply(source, doc, records=()):
    path = overrides.override_file_path(source)
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    return overrides.apply_overrides_detailed(list(records), source_dir=source)


def test_schema_accepts_partial_concepts_and_metric_link():
    schema = overrides.load_override_schema()
    Draft202012Validator.check_schema(schema)
    assert (
        overrides.validate_override_document(
            {
                "concepts": {SLUG: {"maps_to": [MAPPING]}, "another": {}},
                "metrics": {METRIC_KEY: {**METRIC, "concept_ref": SLUG, "grain": "日"}},
            }
        )
        == []
    )


@pytest.mark.parametrize(
    "concepts",
    [
        {"Flight": {}},
        {"预订": {}},
        {"flight booking": {}},
        {"booking\n": {}},
        {42: {}},
        {42: {"source": "ossie"}, SLUG: {"maps_to": [{"ref": ""}]}},
        {SLUG: {"source": "ossie"}},
        {SLUG: {"maps_to": [{"description": "缺引用"}]}},
        {SLUG: {"maps_to": [{"ref": " "}]}},
        {SLUG: {"maps_to": [{"ref": "references", "extra": True}]}},
        {SLUG: {"synonyms": "预订"}},
    ],
)
def test_schema_rejects_invalid_concepts(concepts):
    assert overrides.validate_override_document({"concepts": concepts})


@pytest.mark.parametrize("ref", ["concept:booking", "Booking", "预订", "booking\n"])
def test_schema_rejects_metric_concept_refs_that_are_not_slugs(ref):
    assert overrides.validate_override_document(
        {"metrics": {METRIC_KEY: {**METRIC, "concept_ref": ref}}}
    )


def test_l1_concept_patch_validates_without_a_physical_generation(source):
    def gate(entry):
        return overrides.run_l1_gate(
            target=REF,
            patch="",
            reason="更新业务术语",
            structured_patch={"concepts": {SLUG: entry}},
            target_kind="override",
            project_id="default",
        )

    report = gate({"maps_to": [MAPPING]})
    assert report.passed, report.errors
    report = gate({"maps_to": [{"ref": ""}]})
    assert not report.passed
    assert any(
        check["name"] == "json_schema" and not check["passed"]
        for check in report.checks
    )


@pytest.mark.parametrize(
    ("patch", "expected"),
    [
        ({"name": "预订"}, {"name": "预订"}),
        ({"maps_to": [], "synonyms": []}, {"maps_to": [], "synonyms": []}),
        (
            {"maps_to": [{"ref": "table:flights.bookings"}], "description": ""},
            {"maps_to": [{"ref": "table:flights.bookings"}], "description": ""},
        ),
        ({"synonyms": ["订位"]}, {"synonyms": ["订位"]}),
    ],
)
def test_merge_preserves_omitted_concept_keys_and_replaces_explicit_values(
    patch, expected
):
    entry = {"description": "原口径", "synonyms": ["原名"], "maps_to": [MAPPING]}
    base = {"concepts": {SLUG: entry}}
    result = overrides.merge_overrides_doc(base, {"concepts": {SLUG: patch}})
    assert result["concepts"] == {SLUG: {**entry, **expected}}


def legacy_sections():
    return {
        "tables": {
            "shop.orders": {
                "database": "shop",
                "name": "orders",
                "comment": "YAML表注释",
            },
        },
        "fields": {
            "shop.orders.amount": {
                "database": "shop",
                "table": "orders",
                "name": "amount",
                "comment": "YAML字段注释",
            },
        },
        "relationships": {
            "orders_to_orders": {
                "name": "orders_to_orders",
                "from_database": "shop",
                "from_table": "orders",
                "from_columns": ["amount"],
                "to_database": "shop",
                "to_table": "orders",
                "to_columns": ["amount"],
                "description": "原描述",
            },
        },
        "metrics": {METRIC_KEY: {**METRIC, "description": "原定义"}},
    }


def test_merge_and_dump_preserve_concepts_and_legacy_section_semantics():
    base = {**legacy_sections(), "concepts": {SLUG: {"name": "航班预订"}}}
    patch = deepcopy(legacy_sections())
    patch["tables"]["shop.orders"] = {
        "database": "shop",
        "name": "orders",
        "synonyms": ["订单"],
    }
    patch["fields"]["shop.orders.amount"] = {
        "database": "shop",
        "table": "orders",
        "name": "amount",
        "instructions": "单位为元",
    }
    patch["relationships"]["orders_to_orders"].pop("description")
    patch["metrics"][METRIC_KEY].pop("description")
    expected = deepcopy(patch)
    expected["tables"]["shop.orders"]["comment"] = "YAML表注释"
    expected["fields"]["shop.orders.amount"]["comment"] = "YAML字段注释"
    merged = overrides.merge_overrides_doc(base, patch)
    dumped = overrides.dump_overrides_yaml(merged)
    assert "航班预订" in dumped
    assert yaml.safe_load(dumped) == {
        "version": 1,
        **expected,
        "concepts": base["concepts"],
    }
    assert list(yaml.safe_load(dumped)) == ["version", *base]
    assert overrides.dump_overrides_yaml(yaml.safe_load(dumped)) == dumped


def test_apply_creates_schema_valid_concept_from_yaml(source):
    entry = {"name": "航班预订", "maps_to": [MAPPING]}
    result = apply(source, {"concepts": {SLUG: entry}})
    assert result.stale_overrides == []
    assert result.applied_count == 1
    (concept,) = result.records
    path = overrides.OVERRIDE_RELATIVE_PATH
    assert concept.kind == "concept"
    assert concept.data == {"ref": REF, "source": "overrides", **entry}
    assert concept.source_file == concept.source_key == path
    assert list(concept.source_files) == [path]
    _load_schema_and_validator("concept")[1].validate(concept.data)


@pytest.mark.parametrize(
    ("patch", "expected_mappings"),
    [
        pytest.param({}, [MAPPING], id="omitted"),
        pytest.param({"maps_to": []}, [], id="clear"),
        pytest.param(
            {"maps_to": [{"ref": "table:flights.bookings"}]},
            [{"ref": "table:flights.bookings"}],
            id="replace",
        ),
    ],
)
def test_apply_overlays_ossie_concept_mappings(source, patch, expected_mappings):
    data = {
        "ref": REF,
        "source": "ossie",
        "name": "预订",
        "description": "原说明",
        "synonyms": ["订票"],
        "maps_to": [MAPPING],
    }
    base = Record("concept", data, "ossie/model.yaml", "flights", ("ossie/model.yaml",))
    result = apply(source, {"concepts": {SLUG: {"name": "航班预订", **patch}}}, [base])
    assert result.stale_overrides == []
    assert result.applied_count == 1
    (concept,) = result.records
    assert concept.data == {
        **data,
        "name": "航班预订",
        "source": "overrides",
        "maps_to": expected_mappings,
    }
    assert set(concept.source_files) == {
        "ossie/model.yaml",
        overrides.OVERRIDE_RELATIVE_PATH,
    }
    assert (concept.source_file, concept.source_key) == (
        base.source_file,
        base.source_key,
    )
    assert base.data["maps_to"] == [MAPPING] and base.data["source"] == "ossie"
    _load_schema_and_validator("concept")[1].validate(concept.data)


def test_apply_new_concept_without_name_is_stale(source):
    result = apply(source, {"concepts": {SLUG: {"synonyms": []}}})
    assert result.records == []
    assert result.applied_count == 0
    (stale,) = result.stale_overrides
    assert stale["kind"] == "concept" and stale["key"] == SLUG
    assert "name" in stale["reason"]


def test_metric_with_link_creates_schema_valid_record_at_incremental_seam(source):
    result = apply(
        source,
        {
            "concepts": {SLUG: {"name": "航班预订"}},
            "metrics": {
                METRIC_KEY: {
                    **METRIC,
                    "concept_ref": SLUG,
                    "grain": "日",
                    "filters": ["1 = 1"],
                },
            },
        },
    )
    assert result.stale_overrides == []
    assert result.applied_count == 2
    (metric,) = (r for r in result.records if r.kind == "metric_definition")
    assert {k: v for k, v in metric.data.items() if k != "definition_version"} == {
        **METRIC,
        "ref": METRIC_REF,
        "concept_ref": REF,
        "grain": "日",
        "filters": ["1 = 1"],
        "source": "overrides",
    }
    _load_schema_and_validator("metric_definition")[1].validate(metric.data)
    (document,) = (r for r in result.records if r.kind == "document")
    assert (
        document.data["content"]
        == LEGACY_MARKDOWN + "- 固定过滤条件：`1 = 1`\n- 粒度：日\n"
    )
    assert knowledge.validate_records(result.records) is None
    assert {REF, METRIC_REF} <= knowledge.compute_entity_hashes(result.records).keys()
    (concept,) = knowledge.select_incremental_records(result.records, {REF})
    assert concept.kind == "concept" and concept.data["ref"] == REF
    assert knowledge.select_incremental_records(result.records, {METRIC_REF}) == [
        metric
    ]


def test_metric_can_link_to_existing_ossie_concept(source):
    base = Record("concept", {"ref": REF, "source": "ossie", "name": "航班预订"})
    result = apply(
        source, {"metrics": {METRIC_KEY: {**METRIC, "concept_ref": SLUG}}}, [base]
    )
    assert result.stale_overrides == []
    (metric,) = (r for r in result.records if r.kind == "metric_definition")
    assert {k: v for k, v in metric.data.items() if k != "definition_version"} == {
        **METRIC,
        "ref": METRIC_REF,
        "concept_ref": REF,
        "source": "overrides",
    }


@pytest.mark.parametrize(
    ("key", "concept_slug", "dialect"),
    [
        pytest.param(METRIC_KEY, SLUG, "hive", id="same-ref"),
        pytest.param(METRIC_KEY, SLUG, None, id="inherited-dialect"),
        pytest.param(METRIC_KEY, "missing", "hive", id="stale-concept"),
        pytest.param("another-count", SLUG, "hive", id="different-ref"),
    ],
)
def test_metric_override_merges_only_matching_ref_with_existing_concept(
    source, key, concept_slug, dialect
):
    original_ref = "concept:flights__orders"
    ossie_path = "ossie/flights.yaml"
    base = Record(
        "metric_definition",
        {
            "ref": METRIC_REF,
            "name": "原指标",
            "expression": "COUNT(id)",
            "dialect": "spark",
            "concept_ref": original_ref,
            "grain": "日",
            "filters": ["id IS NOT NULL"],
            "source": "ossie",
        },
        ossie_path,
        source_files=[ossie_path],
    )
    entry = {
        "name": METRIC["name"],
        "expression": METRIC["expression"],
        "concept_ref": concept_slug,
        "filters": [],
    }
    if dialect is not None:
        entry["dialect"] = dialect
    result = apply(
        source,
        {"metrics": {key: entry}},
        [
            Record("concept", {"ref": original_ref, "name": "航班订单"}),
            Record("concept", {"ref": REF, "name": "航班预订"}),
            base,
        ],
    )
    metrics = [r for r in result.records if r.kind == "metric_definition"]
    assert len(metrics) == (2 if key != METRIC_KEY else 1)
    knowledge.validate_records(result.records)
    for metric in metrics:
        _load_schema_and_validator("metric_definition")[1].validate(metric.data)

    if concept_slug == "missing":
        assert metrics == [base]
        assert result.stale_overrides == [
            {
                "kind": "metric",
                "key": key,
                "reason": "Concept concept:missing not found",
            }
        ]
        return

    assert result.stale_overrides == []
    metric = next(r for r in metrics if r.data["ref"] == f"metric:{key}")
    expected = {
        **METRIC,
        "dialect": dialect or "spark",
        "ref": f"metric:{key}",
        "concept_ref": REF,
        "filters": [],
        "source": "overrides",
    }
    data = {k: v for k, v in metric.data.items() if k != "definition_version"}
    if key == METRIC_KEY:
        assert data == {**expected, "grain": "日"}
        assert metric.source_files == [ossie_path, overrides.OVERRIDE_RELATIVE_PATH]
        assert base.data["concept_ref"] == original_ref
        assert base.source_files == [ossie_path]
    else:
        assert data == expected
        assert list(metric.source_files) == [overrides.OVERRIDE_RELATIVE_PATH]
        assert metrics[0] == base


def test_metric_with_invalid_sql_cannot_generate_definition_or_markdown(source):
    base = Record("concept", {"ref": REF, "source": "ossie", "name": "航班预订"})
    metric = {**METRIC, "concept_ref": SLUG, "expression": "SUM("}
    result = apply(source, {"metrics": {METRIC_KEY: metric}}, [base])
    assert [record.kind for record in result.records] == ["concept"]
    assert result.applied_count == 0
    (stale,) = result.stale_overrides
    assert stale["kind"] == "metric" and stale["key"] == METRIC_KEY
    assert "SQL" in stale["reason"]


@pytest.mark.parametrize(
    ("key", "dialect", "concepts"),
    [
        (METRIC_KEY, "hive", {}),
        ("Booking count", "hive", {SLUG: {"name": "航班预订"}}),
    ],
)
def test_legacy_document_metric_is_materialized_and_markdown_is_preserved(
    source, key, dialect, concepts
):
    entry = {
        "name": METRIC["name"],
        "expression": METRIC["expression"],
        "concept_ref": SLUG,
    }
    if dialect is not None:
        entry["dialect"] = dialect
    result = apply(source, {"concepts": concepts, "metrics": {key: entry}})
    (metric,) = (r.data for r in result.records if r.kind == "metric_definition")
    assert result.stale_overrides == []
    assert result.materialized_metrics == {key: metric["ref"]}
    assert metric["expression"] == entry["expression"]
    assert metric["dialect"] == dialect
    if key == "Booking count":
        assert metric["ref"].startswith("metric:legacy-")
        assert metric["legacy_key"] == key
    else:
        assert metric["ref"] == METRIC_REF
    (document,) = (r for r in result.records if r.kind == "document")
    expected = LEGACY_MARKDOWN
    assert document.data["content"].encode() == expected.encode()


@pytest.mark.parametrize(
    "dialect",
    ["ANSI_SQL", "OSSIE_SQL_2026", None],
    ids=["ansi", "spark-alias", "missing"],
)
def test_unsupported_metric_dialect_keeps_searchable_markdown(source, dialect):
    entry = {
        "name": METRIC["name"],
        "expression": METRIC["expression"],
        "concept_ref": SLUG,
    }
    if dialect is not None:
        entry["dialect"] = dialect
    result = apply(
        source,
        {
            "concepts": {SLUG: {"name": "航班预订"}},
            "metrics": {METRIC_KEY: entry},
        },
    )
    assert all(r.kind != "metric_definition" for r in result.records)
    (stale,) = result.stale_overrides
    assert stale["kind"] == "metric" and stale["key"] == METRIC_KEY
    assert "方言" in stale["reason"]
    assert result.materialized_metrics == {}
    (document,) = (r for r in result.records if r.kind == "document")
    expected = LEGACY_MARKDOWN.replace(
        "- 方言：hive\n", f"- 方言：{dialect}\n" if dialect else ""
    )
    assert document.data["content"].encode() == expected.encode()


def test_existing_document_metric_without_concept_ref_is_updated(source):
    existing = Record(
        "metric_definition", {"ref": METRIC_REF, **METRIC, "source": "overrides"}
    )
    entry = {**METRIC, "name": "新的预订数", "expression": "SUM(1)"}
    result = apply(source, {"metrics": {METRIC_KEY: entry}}, [existing])
    (metric,) = (r.data for r in result.records if r.kind == "metric_definition")
    assert metric["name"] == "新的预订数"
    assert metric["expression"] == "SUM(1)"
    assert "concept_ref" not in metric
    assert result.materialized_metrics == {}
    assert result.stale_overrides == []


def test_legacy_overrides_match_baseline_records_counts_and_markdown(source):
    # Same uncatalogued override and two table records as the existing #341 fixture.
    records = [
        Record(
            "table",
            {
                "catalog": cat,
                "database": "shop",
                "name": "orders",
                "comment": "original",
            },
            "tables.json",
        )
        for cat in ("hive", "internal")
    ]
    result = apply(
        source,
        {
            "tables": {
                "shop.orders": {
                    "database": "shop",
                    "name": "orders",
                    "comment": "legacy",
                },
                "shop.missing": {
                    "database": "shop",
                    "name": "missing",
                    "comment": "stale",
                },
            },
            "metrics": {METRIC_KEY: METRIC},
        },
        records,
    )
    path = overrides.OVERRIDE_RELATIVE_PATH
    assert [r for r in result.records if r.kind != "metric_definition"] == [
        *(
            Record(r.kind, {**r.data, "comment": "legacy"}, "tables.json", None, [path])
            for r in records
        ),
        Record(
            "document",
            {
                "category": "语义覆盖指标",
                "path": "overrides/semantic_overrides/metrics.md",
                "title": "已确认业务指标（语义覆盖层）",
                "content": LEGACY_MARKDOWN,
                "generated": True,
            },
            path,
            "overrides/__derived__/语义覆盖指标/metrics.md",
            [path],
        ),
    ]
    assert result.materialized_metrics == {METRIC_KEY: METRIC_REF}
    assert result.stale_overrides == [
        {
            "kind": "table",
            "key": "shop.missing",
            "reason": "Table shop.missing not found",
        },
    ]
    assert result.applied_count == 3


@pytest.mark.parametrize(
    "concepts", [{}, {"concepts": {SLUG: {"name": "航班预订", "maps_to": []}}}]
)
def test_sqlite_migration_preserves_all_existing_yaml_sections(client, concepts):  # noqa: F811
    from semantica_dataagent import project_context

    c, admin = client
    response = c.post(
        "/api/v1/projects",
        headers=_headers(admin),
        json={"name": "Migrate Proj", "type": "warehouse"},
    )
    response.raise_for_status()
    project_id = response.json()["id"]
    with sessions().begin() as db:
        db.add(
            MetadataOverride(
                project_id=project_id,
                target="field:shop.orders.currency",
                comment="交易币种",
            )
        )
    src = project_context.project_source_directory(project_id)
    doc = {"version": 1, **legacy_sections(), **concepts}
    with source_directory.repository(src) as root:
        path = overrides.override_file_path(root)
        path.parent.mkdir()
        path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
        source_directory.git(root, "add", overrides.OVERRIDE_RELATIVE_PATH)
        source_directory.git(root, "commit", "-m", "已有覆盖层", author="tester")

    assert overrides.migrate_legacy_metadata_overrides(project_id)
    doc["fields"]["shop.orders.currency"] = {
        "database": "shop",
        "table": "orders",
        "name": "currency",
        "comment": "交易币种",
    }
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == doc
    assert overrides.migrate_legacy_metadata_overrides(project_id) is None


@pytest.mark.parametrize(
    ("existing", "patch"),
    [
        (
            {"concepts": {SLUG: {"name": "航班预订", "synonyms": ["订位"]}}},
            {"concepts": {SLUG: {"synonyms": []}}},
        ),
        (
            {"metrics": {METRIC_KEY: METRIC}},
            {"metrics": {METRIC_KEY: {**METRIC, "concept_ref": SLUG, "grain": "日"}}},
        ),
        (
            {"metrics": {METRIC_KEY: {**METRIC, "concept_ref": SLUG, "grain": "日"}}},
            {"metrics": {METRIC_KEY: METRIC}},
        ),
    ],
)
def test_duplicate_detection_preserves_ontology_changes(source, existing, patch):
    from semantica_dataagent.knowledge_synthesizer import check_duplicate_candidate

    options = {
        "target": REF,
        "target_kind": "override",
        "resolved_path": overrides.OVERRIDE_RELATIVE_PATH,
        "patch": yaml.safe_dump(patch, allow_unicode=True),
        "structured_patch": patch,
        "reason": "更新业务术语口径",
    }
    changed = check_duplicate_candidate(
        "default",
        existing_overrides=existing,
        **options,
    )
    assert not changed.is_duplicate
    same = check_duplicate_candidate("default", existing_overrides=patch, **options)
    assert same.is_duplicate


def test_plain_comment_edit_cannot_discard_concepts(client, monkeypatch):  # noqa: F811
    c, admin = client
    headers = _headers(admin)
    project_id, _ = _setup_override_project(c, headers, monkeypatch)
    created = c.post(
        "/api/v1/corrections",
        headers=headers,
        params={"project": project_id},
        json={
            "target": "table:shop.orders",
            "target_kind": "override",
            "reason": "更新表注释与业务术语",
            "structured_patch": {
                "tables": legacy_sections()["tables"],
                "concepts": {SLUG: {"name": "航班预订"}},
            },
        },
    )
    assert created.status_code == 201, created.text
    approval_url = f"/api/v1/corrections/{created.json()['id']}/approve"
    params = {"project": project_id}
    response = c.post(
        approval_url, headers=headers, params=params, json={"patch": "表注释"}
    )
    assert response.status_code == 422, response.text
    assert "Edited patch for a structured override" in response.text
    tables = legacy_sections()["tables"]
    tables["shop.orders"]["comment"] = "审批后的表注释"
    approved = c.post(
        approval_url,
        headers=headers,
        params=params,
        json={"patch": yaml.safe_dump({"tables": tables}, allow_unicode=True)},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert approved.json()["structured_patch"]["tables"] == tables


def test_legacy_comment_correction_accepts_a_text_edit(client, monkeypatch):  # noqa: F811
    c, admin = client
    headers = _headers(admin)
    project_id, _ = _setup_override_project(c, headers, monkeypatch)
    params = {"project": project_id}
    created = c.post(
        "/api/v1/corrections",
        headers=headers,
        params=params,
        json={"target": "table:shop.orders", "reason": "更新表注释", "patch": "表注释"},
    )
    assert created.status_code == 201, created.text
    approved = c.post(
        f"/api/v1/corrections/{created.json()['id']}/approve",
        headers=headers,
        params=params,
        json={"patch": "审批后的表注释"},
    )
    assert approved.status_code == 200, approved.text
    assert (
        approved.json()["structured_patch"]["tables"]["shop.orders"]["comment"]
        == "审批后的表注释"
    )


def test_pending_table_override_does_not_hide_a_new_concept(source):
    from semantica_dataagent.knowledge_synthesizer import check_duplicate_candidate

    pending = {"tables": legacy_sections()["tables"]}
    with sessions().begin() as db:
        db.add(
            CorrectionProposal(
                owner_id="test-owner",
                target_kind="override",
                target="table:shop.orders",
                patch=yaml.safe_dump(pending),
                original="",
                diff="",
                reason="更新表注释",
                structured_patch=json.dumps(pending),
            )
        )
    candidate = {**pending, "concepts": {SLUG: {"name": "航班预订"}}}
    result = check_duplicate_candidate(
        "default",
        target="table:shop.orders",
        target_kind="override",
        resolved_path=overrides.OVERRIDE_RELATIVE_PATH,
        patch=yaml.safe_dump(candidate),
        structured_patch=candidate,
        reason="更新表注释并新增业务术语",
        existing_overrides={},
    )
    assert not result.is_duplicate
    assert result.merge_proposal_id is None


@pytest.mark.parametrize("incoming_concept", [True, False])
def test_cooldown_checks_the_incoming_concept_change(source, incoming_concept):
    from semantica_dataagent.knowledge_synthesizer import check_duplicate_candidate

    metric_patch = {"metrics": {METRIC_KEY: METRIC}}
    mixed_patch = {**metric_patch, "concepts": {SLUG: {"name": "航班预订"}}}
    earlier, incoming = (
        (metric_patch, mixed_patch) if incoming_concept else (mixed_patch, metric_patch)
    )
    with sessions().begin() as db:
        db.add(
            CorrectionProposal(
                owner_id="test-owner",
                target_kind="override",
                target=METRIC_REF,
                patch=yaml.safe_dump(earlier),
                original="",
                diff="",
                reason="调整指标",
                status="rejected",
                structured_patch=json.dumps(earlier),
            )
        )
    result = check_duplicate_candidate(
        "default",
        target=METRIC_REF,
        target_kind="override",
        resolved_path=overrides.OVERRIDE_RELATIVE_PATH,
        patch=yaml.safe_dump(incoming),
        structured_patch=incoming,
        reason="更新指标覆盖",
        existing_overrides={},
    )
    assert result.is_duplicate is not incoming_concept


def test_discovery_does_not_treat_a_mixed_patch_as_relationship_only():
    from semantica_dataagent.discovery_runner import (
        _proposal_duplicates_existing_relationship,
        _rel_entry_pair,
    )
    from semantica_dataagent.knowledge_synthesizer import SynthesizedProposal

    relationships = legacy_sections()["relationships"]
    patch = {"relationships": relationships}
    candidate = SynthesizedProposal(
        target="relationship:orders_to_orders",
        target_kind="override",
        resolved_path=overrides.OVERRIDE_RELATIVE_PATH,
        is_new_file=False,
        patch=yaml.safe_dump(patch),
        structured_patch=patch,
        diff="",
        reason="更新订单关联",
        gate_report={"passed": True},
        used_llm=False,
    )
    pair = _rel_entry_pair(relationships["orders_to_orders"])
    assert pair is not None
    assert _proposal_duplicates_existing_relationship(candidate, {pair})
    mixed = {**patch, "concepts": {SLUG: {"name": "航班预订"}}}
    candidate = replace(candidate, patch=yaml.safe_dump(mixed), structured_patch=mixed)
    assert not _proposal_duplicates_existing_relationship(candidate, {pair})


@pytest.mark.parametrize("references", [None, [], ["document:manual/orders.md"]])
def test_concept_override_inherits_clears_or_replaces_document_references(
    source, references
):
    derived = ["document:ossie/flights.md"]
    base = Record("concept", {"ref": REF, "name": "预订", "references": derived})
    patch = {} if references is None else {"references": references}
    doc = {"concepts": {SLUG: {"name": "航班预订", **patch}}}

    errors = overrides.validate_override_document(doc)
    assert errors == []
    (result,) = apply(source, doc, [base]).records
    expected = derived if references is None else references
    assert result.data["references"] == expected
    assert base.data["references"] == derived
    _load_schema_and_validator("concept")[1].validate(result.data)

    merged = overrides.merge_overrides_doc(
        {"concepts": {SLUG: {"references": derived}}}, doc
    )
    assert merged["concepts"][SLUG]["references"] == expected


def test_override_only_concept_accepts_explicit_document_references(source):
    references = ["document:manual/nested/orders.md"]
    doc = {"concepts": {SLUG: {"name": "航班预订", "references": references}}}
    assert overrides.validate_override_document(doc) == []
    (result,) = apply(source, doc).records
    assert result.data["references"] == references


@pytest.mark.parametrize(
    "references",
    [
        None,
        "document:manual/orders.md",
        [42],
        ["table:db.orders"],
        ["document:/orders.md"],
        ["document:manual/"],
        ["document:manual/orders.md\n"],
    ],
)
def test_canonical_and_override_schemas_reject_invalid_document_references(references):
    data = {"name": "航班预订", "references": references}
    assert overrides.validate_override_document({"concepts": {SLUG: data}})
    assert not _load_schema_and_validator("concept")[1].is_valid({"ref": REF, **data})


@pytest.mark.parametrize("mode", ["omit", "clear", "replace"])
def test_evidence_overlays_ossie_records_and_preserves_coarse_references(source, mode):
    model_doc = "document:ossie/flights.md"
    inherited = {
        "concept": [{"attribute": "description", "doc_ref": model_doc}],
        "metric_definition": [{"attribute": "expression", "doc_ref": model_doc}],
    }
    replacement = {
        kind: [{**items[0], "doc_ref": "document:rules/review.md"}]
        for kind, items in inherited.items()
    }
    expected = {
        "omit": inherited,
        "clear": {key: [] for key in inherited},
        "replace": replacement,
    }[mode]
    records = [
        Record(
            "concept",
            {
                "ref": REF,
                "name": "预订",
                "source": "ossie",
                "references": [model_doc],
                "evidence": inherited["concept"],
            },
        ),
        Record(
            "metric_definition",
            {
                "ref": METRIC_REF,
                **METRIC,
                "concept_ref": REF,
                "source": "ossie",
                "evidence": inherited["metric_definition"],
            },
        ),
    ]
    concept_patch = {"name": "已审核预订"}
    metric_patch = {**METRIC, "concept_ref": SLUG}
    if mode != "omit":
        concept_patch["evidence"] = expected["concept"]
        metric_patch["evidence"] = expected["metric_definition"]
    patch = {"concepts": {SLUG: concept_patch}, "metrics": {METRIC_KEY: metric_patch}}
    result = apply(source, patch, records)
    assert result.stale_overrides == []
    effective = {record.kind: record.data for record in result.records}
    assert effective["concept"]["references"] == [model_doc]
    for kind, entries in expected.items():
        assert effective[kind]["evidence"] == entries
        assert effective[kind]["source"] == "overrides"
    for record in records:
        assert record.data["evidence"] == inherited[record.kind]
        assert record.data["source"] == "ossie"

    base = {
        "concepts": {SLUG: {"evidence": inherited["concept"]}},
        "metrics": {METRIC_KEY: {**METRIC, "evidence": inherited["metric_definition"]}},
    }
    merged = overrides.merge_overrides_doc(base, patch)
    assert merged["concepts"][SLUG]["evidence"] == expected["concept"]
    assert merged["metrics"][METRIC_KEY]["evidence"] == expected["metric_definition"]


def test_existing_metric_evidence_patch_preserves_existing_link(source, monkeypatch):
    metric = Record(
        "metric_definition", {"ref": METRIC_REF, **METRIC, "concept_ref": REF}
    )
    patch = {
        "metrics": {
            METRIC_KEY: {
                **METRIC,
                "evidence": [
                    {"attribute": "expression", "doc_ref": "document:rules/booking.md"}
                ],
            }
        }
    }
    index = overrides._SchemaIndex.from_described(
        [{"database": "flights", "name": "bookings"}]
    )
    monkeypatch.setattr(overrides, "_l1_schema_index", lambda _: (index, None))
    gate = overrides.run_l1_gate(
        target=METRIC_REF,
        patch="",
        reason="补充指标出处",
        structured_patch=patch,
        target_kind="override",
        project_id="default",
    )
    assert gate.passed, gate.errors
    result = apply(source, patch, [metric])
    assert result.stale_overrides == []
    (effective,) = [
        record.data for record in result.records if record.kind == "metric_definition"
    ]
    assert effective == {
        **metric.data,
        "source": "overrides",
        "evidence": patch["metrics"][METRIC_KEY]["evidence"],
    }


@pytest.mark.parametrize("concept_slug", [None, "absent-concept", SLUG])
def test_document_metric_is_also_materialized(source, concept_slug):
    entry = {**METRIC, "description": "预订总数"}
    if concept_slug:
        entry["concept_ref"] = concept_slug
    result = apply(
        source,
        {"concepts": {SLUG: {"name": "航班预订"}}, "metrics": {METRIC_KEY: entry}},
    )
    (metric,) = (r.data for r in result.records if r.kind == "metric_definition")
    assert metric["ref"] == METRIC_REF
    assert metric["name"] == METRIC["name"]
    assert metric["description"] == "预订总数"
    assert metric.get("concept_ref") == (
        f"concept:{concept_slug}" if concept_slug else None
    )
    assert result.materialized_metrics == (
        {METRIC_KEY: METRIC_REF} if concept_slug != SLUG else {}
    )
    assert result.stale_overrides == []
