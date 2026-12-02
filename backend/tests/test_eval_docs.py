"""Unit and CLI tests for docs passage baseline evaluation (#481)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from cryptography.fernet import Fernet

from semantica_dataagent import cli, project_context, table_api
from semantica_dataagent.db import (
    Build,
    GenerationPointer,
    KnowledgeGeneration,
    generation_pointer,
    sessions,
)
from semantica_dataagent.eval_docs import (
    DocsEvalValidationError,
    compute_content_hash,
    evaluate_docs_passages,
    load_docs_eval_dataset,
    load_frozen_candidates,
    render_docs_markdown,
    validate_docs_eval_payload,
)
from semantica_dataagent.markdown import MarkdownAdapter, chunks, doc_ref
from semantica_dataagent.project_api import create_project_record

REPO_ROOT = Path(__file__).resolve().parents[2]


def _passage(doc_id: str, ref: str, text: str) -> dict[str, str]:
    return {
        "doc_id": doc_id,
        "ref": ref,
        "content_hash": compute_content_hash(text),
    }


def _hit(
    doc_id: str,
    ref: str,
    text: str | None,
    *,
    score: float = 0.03,
    sources: list[str] | None = None,
    category: str | None = None,
    section: str | None = None,
) -> dict:
    item: dict = {
        "ref": ref,
        "doc_id": doc_id,
        "score": score,
        "sources": sources or ["fulltext", "vector"],
    }
    if text is not None:
        item["content"] = text
    if category is not None:
        item["category"] = category
    if section is not None:
        item["section"] = section
    return item


def _init_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    project_name: str | None = None,
    generation: str = "gen_v1",
    active_generation: str | None = None,
    project_type: str = "warehouse",
) -> str:
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_PROJECTS_ROOT", str(tmp_path / "projects"))
    cli.initialize()
    project_id = "default"
    if project_name is not None:
        project_id = create_project_record(project_name, project_type).id
    active = active_generation or generation
    with sessions().begin() as db:
        db.add(
            Build(
                id=1,
                project_id=project_id,
                status="succeeded",
                started_at="2026-12-01T00:00:00Z",
                finished_at="2026-12-01T00:00:05Z",
                counts="{}",
                generation=generation,
            )
        )
        db.add(
            KnowledgeGeneration(
                name=generation,
                project_id=project_id,
                build_id=1,
            )
        )
        pointer = generation_pointer(db, project_id)
        if pointer is None:
            db.add(GenerationPointer(project_id=project_id, generation=active))
        else:
            pointer.generation = active
    return project_id


def test_load_valid_dataset_normalizes_hash_and_optional_fields(tmp_path: Path):
    text = "支付销售额按支付成功时间归属。"
    upper_hash = compute_content_hash(text).upper()
    yaml_path = tmp_path / "docs.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            {
                "project": "warehouse-a",
                "generation": "gen_20261201",
                "notes": "  合成评测集  ",
                "questions": [
                    {
                        "id": "q1",
                        "question": "  支付销售额按什么时间归属？ ",
                        "category": "metrics",
                        "top_k": 3,
                        "acceptable_passages": [
                            {
                                "doc_id": "document:metrics/sales.md",
                                "ref": "document:metrics/sales.md#chunk-1",
                                "content_hash": upper_hash,
                            }
                        ],
                    },
                    {
                        "id": "q2",
                        "question": "未收录问题？",
                        "category": None,
                        "acceptable_passages": [],
                    },
                ],
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    dataset = load_docs_eval_dataset(yaml_path)
    assert dataset.project == "warehouse-a"
    assert dataset.generation == "gen_20261201"
    assert dataset.notes == "合成评测集"
    assert dataset.source == "docs.yaml"
    assert len(dataset.questions) == 2

    q1, q2 = dataset.questions
    assert q1.question == "支付销售额按什么时间归属？"
    assert q1.category == "metrics"
    assert q1.top_k == 3
    assert q1.answerable is True
    assert q1.acceptable_passages[0].content_hash == upper_hash.lower()

    assert q2.category is None
    assert q2.top_k is None
    assert q2.answerable is False
    assert q2.acceptable_passages == ()


@pytest.mark.parametrize(
    ("mutator", "pattern"),
    [
        (lambda p: "not-a-mapping", "object"),
        (lambda p: {**p, "extra_top": 1}, "unsupported field"),
        (lambda p: {k: v for k, v in p.items() if k != "project"}, "project"),
        (lambda p: {**p, "project": "   "}, "project"),
        (lambda p: {**p, "project": "bad proj"}, "project"),
        (lambda p: {**p, "generation": ""}, "generation"),
        (lambda p: {**p, "generation": 123}, "generation"),
        (lambda p: {**p, "questions": []}, "non-empty list"),
        (lambda p: {**p, "questions": ["bad"]}, "must be an object"),
        (
            lambda p: {
                **p,
                "questions": [{**p["questions"][0], "unknown": "x"}],
            },
            "unsupported field",
        ),
        (
            lambda p: {
                **p,
                "questions": [p["questions"][0], dict(p["questions"][0])],
            },
            "duplicate question id",
        ),
        (
            lambda p: {
                **p,
                "questions": [{**p["questions"][0], "id": True}],
            },
            "id",
        ),
        (
            lambda p: {
                **p,
                "questions": [{**p["questions"][0], "question": "   "}],
            },
            "question",
        ),
        (
            lambda p: {
                **p,
                "questions": [{**p["questions"][0], "category": ""}],
            },
            "category",
        ),
        (
            lambda p: {
                **p,
                "questions": [{**p["questions"][0], "category": " metrics "}],
            },
            "category",
        ),
        (
            lambda p: {
                **p,
                "questions": [{**p["questions"][0], "category": 123}],
            },
            "category",
        ),
        (
            lambda p: {
                **p,
                "questions": [{**p["questions"][0], "top_k": 0}],
            },
            "top_k",
        ),
        (
            lambda p: {
                **p,
                "questions": [{**p["questions"][0], "top_k": 101}],
            },
            "top_k",
        ),
        (
            lambda p: {
                **p,
                "questions": [{**p["questions"][0], "top_k": True}],
            },
            "top_k",
        ),
        (
            lambda p: {
                **p,
                "questions": [{**p["questions"][0], "top_k": 3.0}],
            },
            "top_k",
        ),
        (
            lambda p: {
                **p,
                "questions": [
                    {
                        k: v
                        for k, v in p["questions"][0].items()
                        if k != "acceptable_passages"
                    }
                ],
            },
            "acceptable_passages is required",
        ),
        (
            lambda p: {
                **p,
                "questions": [{**p["questions"][0], "acceptable_passages": None}],
            },
            "acceptable_passages must be a list",
        ),
        (
            lambda p: {
                **p,
                "questions": [
                    {
                        **p["questions"][0],
                        "acceptable_passages": [
                            {
                                **p["questions"][0]["acceptable_passages"][0],
                                "extra": 1,
                            }
                        ],
                    }
                ],
            },
            "unsupported field",
        ),
        (
            lambda p: {
                **p,
                "questions": [
                    {
                        **p["questions"][0],
                        "acceptable_passages": [
                            {
                                **p["questions"][0]["acceptable_passages"][0],
                                "doc_id": " document:a.md ",
                            }
                        ],
                    }
                ],
            },
            "doc_id",
        ),
        (
            lambda p: {
                **p,
                "questions": [
                    {
                        **p["questions"][0],
                        "acceptable_passages": [
                            {
                                **p["questions"][0]["acceptable_passages"][0],
                                "ref": "",
                            }
                        ],
                    }
                ],
            },
            "ref",
        ),
        (
            lambda p: {
                **p,
                "questions": [
                    {
                        **p["questions"][0],
                        "acceptable_passages": [
                            {
                                **p["questions"][0]["acceptable_passages"][0],
                                "content_hash": "deadbeef",
                            }
                        ],
                    }
                ],
            },
            "content_hash",
        ),
        (
            lambda p: {
                **p,
                "questions": [
                    {
                        **p["questions"][0],
                        "acceptable_passages": [
                            p["questions"][0]["acceptable_passages"][0],
                            dict(p["questions"][0]["acceptable_passages"][0]),
                        ],
                    }
                ],
            },
            "duplicate acceptable passage ref",
        ),
    ],
)
def test_strict_validator_rejects_invalid_annotations(mutator, pattern):
    valid_payload = {
        "project": "default",
        "generation": "g1",
        "questions": [
            {
                "id": "q1",
                "question": "支付销售额是否扣除退款？",
                "acceptable_passages": [
                    _passage(
                        "document:metrics/sales.md",
                        "document:metrics/sales.md#chunk-1",
                        "全额退款从净支付销售额扣除。",
                    )
                ],
            }
        ],
    }
    broken = mutator(valid_payload)
    with pytest.raises(DocsEvalValidationError, match=pattern):
        validate_docs_eval_payload(broken)


def test_load_rejects_invalid_yaml_syntax(tmp_path: Path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("project: default\nquestions: [\n", encoding="utf-8")
    with pytest.raises(DocsEvalValidationError, match="invalid docs eval YAML"):
        load_docs_eval_dataset(bad)


def test_scoring_cohorts_multiple_passages_top_k_lt_5_and_unanswerable():
    p_a1 = ("document:metrics/a.md", "document:metrics/a.md#chunk-1", "规则A1")
    p_a2 = ("document:metrics/a.md", "document:metrics/a.md#chunk-2", "规则A2")
    p_b = ("document:metrics/b.md", "document:metrics/b.md#chunk-1", "规则B")
    p_c = ("document:metrics/c.md", "document:metrics/c.md#chunk-1", "规则C")
    p_lt = ("document:ops/d.md", "document:ops/d.md#chunk-2", "字典字段")
    p_lt_miss = ("document:ops/e.md", "document:ops/e.md#chunk-1", "缺失字典")
    noise = ("document:other.md", "document:other.md#chunk-9", "无关段落")

    dataset = validate_docs_eval_payload(
        {
            "project": "proj_1",
            "generation": "gen_9",
            "questions": [
                {
                    "id": "q_multi",
                    "question": "问题1（多可接受段落）",
                    "acceptable_passages": [_passage(*p_a1), _passage(*p_a2)],
                },
                {
                    "id": "q_below5",
                    "question": "问题2（top_k=7 第6位命中）",
                    "top_k": 7,
                    "acceptable_passages": [_passage(*p_b)],
                },
                {
                    "id": "q_miss",
                    "question": "问题3（未召回）",
                    "acceptable_passages": [_passage(*p_c)],
                },
                {
                    "id": "q_lt5_hit",
                    "question": "问题4（top_k=3 第2位命中）",
                    "top_k": 3,
                    "acceptable_passages": [_passage(*p_lt)],
                },
                {
                    "id": "q_lt5_miss",
                    "question": "问题5（top_k=2 未命中）",
                    "top_k": 2,
                    "acceptable_passages": [_passage(*p_lt_miss)],
                },
                {
                    "id": "q_unans_5",
                    "question": "问题6（无答案 top_k=5）",
                    "acceptable_passages": [],
                },
                {
                    "id": "q_unans_2",
                    "question": "问题7（无答案 top_k=2）",
                    "top_k": 2,
                    "acceptable_passages": [],
                },
            ],
        }
    )

    candidates = {
        "q_multi": [
            _hit(*noise, score=0.05),
            _hit(*p_a2, score=0.04),
            _hit(*noise, score=0.03),
            _hit(*p_a1, score=0.02),
            _hit(*noise, score=0.01),
        ],
        "q_below5": [_hit(noise[0], f"{noise[1]}-{i}", noise[2]) for i in range(5)]
        + [_hit(*p_b), _hit(*noise)],
        "q_miss": [_hit(*noise)],
        # Provide 5 hits even though q_lt5_hit has top_k=3; rank 4 must be ignored!
        "q_lt5_hit": [
            _hit(*noise),
            _hit(*p_lt),
            _hit(*noise),
            _hit(*p_a1),
        ],
        "q_lt5_miss": [_hit(*noise), _hit(*noise), _hit(*p_lt_miss)],
        "q_unans_5": [_hit(*noise)],
        "q_unans_2": [],
    }

    report, _ = evaluate_docs_passages(
        dataset,
        candidates=candidates,
        now=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
    )

    assert report["project"] == "proj_1"
    assert report["generation"] == "gen_9"

    counts = report["counts"]
    assert counts["total_questions"] == 7
    assert counts["answerable_questions"] == 5
    assert counts["answerable_top_k_ge_5"] == 3
    assert counts["answerable_top_k_lt_5"] == 2
    assert counts["top_k_lt_5_total"] == 3
    assert counts["unanswerable_questions"] == 2
    assert counts["unanswerable_top_k_lt_5"] == 1

    # Primary cohort (only q_multi, q_below5, q_miss -> denominator is strictly 3!)
    metrics = report["metrics"]
    assert metrics["questions"] == 3
    assert metrics["candidate_coverage"] == {
        "numerator": 2,
        "denominator": 3,
        "value": pytest.approx(2 / 3),
    }
    assert metrics["hit_at_5"] == {
        "numerator": 1,
        "denominator": 3,
        "value": pytest.approx(1 / 3),
    }
    assert metrics["mrr"] == {
        "numerator": pytest.approx(0.5 + 1 / 6),
        "denominator": 3,
        "value": pytest.approx((0.5 + 1 / 6) / 3),
    }
    assert metrics["recalled_below_5"] == 1
    assert metrics["missed"] == 1

    # top_k < 5 cohort (answerable q_lt5_hit + q_lt5_miss -> denominator 2; q_unans_2 excluded!)
    lt5 = report["top_k_lt_5"]
    assert lt5["total_questions"] == 3
    assert lt5["answerable_questions"] == 2
    assert lt5["unanswerable_questions"] == 1
    assert lt5["hit_at_5"]["applicable"] is False
    assert lt5["hit_at_5"]["value"] is None
    assert lt5["candidate_coverage"] == {
        "numerator": 1,
        "denominator": 2,
        "value": pytest.approx(0.5),
    }
    assert lt5["mrr"] == {
        "numerator": pytest.approx(0.5),
        "denominator": 2,
        "value": pytest.approx(0.25),
    }

    # Unanswerable cohort
    unans = report["unanswerable"]
    assert unans["questions"] == 2
    assert unans["top_k_lt_5_questions"] == 1
    assert unans["questions_with_hits"] == 1
    assert unans["zero_hit_questions"] == 1
    assert unans["total_retrieved_passages"] == 1

    by_id = {row["id"]: row for row in report["results"]}
    assert by_id["q_multi"]["matched_ranks"] == [2, 4]
    assert by_id["q_multi"]["first_hit_rank"] == 2
    assert by_id["q_multi"]["matched_acceptable_refs"] == [p_a2[1], p_a1[1]]
    assert by_id["q_multi"]["acceptable_passage_recall"] == 1.0
    assert by_id["q_below5"]["status"] == "recalled_below_5"
    assert by_id["q_below5"]["hit_at_5"] is False
    assert by_id["q_below5"]["covered"] is True
    assert by_id["q_lt5_hit"]["top_k"] == 3
    assert by_id["q_lt5_hit"]["retrieved_count"] == 3
    assert by_id["q_lt5_hit"]["hit_at_5"] is None
    assert by_id["q_lt5_miss"]["covered"] is False
    assert by_id["q_unans_5"]["answerable"] is False
    assert by_id["q_unans_5"]["hit_at_5"] is None
    assert by_id["q_unans_5"]["reciprocal_rank"] is None


def test_empty_primary_cohort_avoids_zero_division():
    dataset = validate_docs_eval_payload(
        {
            "project": "default",
            "generation": "g1",
            "questions": [
                {
                    "id": "q_lt3",
                    "question": "小窗口问题",
                    "top_k": 3,
                    "acceptable_passages": [
                        _passage("document:a.md", "document:a.md#chunk-1", "正文")
                    ],
                },
                {
                    "id": "q_unans",
                    "question": "无答案问题",
                    "acceptable_passages": [],
                },
            ],
        }
    )
    report, _ = evaluate_docs_passages(
        dataset,
        candidates={
            "q_lt3": [_hit("document:a.md", "document:a.md#chunk-1", "正文")],
            "q_unans": [],
        },
    )
    assert report["metrics"]["questions"] == 0
    assert report["metrics"]["candidate_coverage"]["value"] is None
    assert report["metrics"]["hit_at_5"]["value"] is None
    assert report["metrics"]["mrr"]["value"] is None
    assert report["top_k_lt_5"]["candidate_coverage"]["value"] == 1.0
    md = render_docs_markdown(report)
    assert "N/A (0/0)" in md


def test_content_hash_drift_detection_and_strict_mode():
    doc_id = "document:metrics/sales.md"
    ref = "document:metrics/sales.md#chunk-1"
    expected_text = "原始口径：扣除当日全额退款。"
    drifted_text = "修改口径：不扣除退款。"

    dataset = validate_docs_eval_payload(
        {
            "project": "default",
            "generation": "g2",
            "questions": [
                {
                    "id": "q_drift",
                    "question": "支付销售额是否扣除退款？",
                    "acceptable_passages": [_passage(doc_id, ref, expected_text)],
                },
                {
                    "id": "q_doc_mismatch",
                    "question": "doc_id 不一致检查",
                    "acceptable_passages": [_passage(doc_id, ref, expected_text)],
                },
                {
                    "id": "q_missing_text",
                    "question": "缺少正文文本检查",
                    "acceptable_passages": [_passage(doc_id, ref, expected_text)],
                },
            ],
        }
    )
    # Even if a hit carries a forged/stale content_hash field, actual text must be rehashed!
    forged_hit = _hit(doc_id, ref, drifted_text)
    forged_hit["content_hash"] = compute_content_hash(expected_text)
    candidates = {
        "q_drift": [forged_hit],
        "q_doc_mismatch": [_hit("document:other/sales.md", ref, expected_text)],
        "q_missing_text": [{"ref": ref, "doc_id": doc_id}],
    }

    default_report, _ = evaluate_docs_passages(dataset, candidates=candidates)
    assert default_report["counts"]["content_hash_drifted_questions"] == 2
    assert default_report["counts"]["content_hash_drifts"] == 2
    assert default_report["counts"]["unverified_content_questions"] == 1
    by_id = {row["id"]: row for row in default_report["results"]}

    assert by_id["q_drift"]["content_hash_drift"] is True
    assert by_id["q_drift"]["hit_at_5"] is True
    drift_item = by_id["q_drift"]["drifted_passages"][0]
    assert drift_item["expected_content_hash"] == compute_content_hash(expected_text)
    assert drift_item["actual_content_hash"] == compute_content_hash(drifted_text)
    assert drift_item["content_hash_drift"] is True

    # doc_id mismatch must never count as a valid match
    assert by_id["q_doc_mismatch"]["hit_at_5"] is False
    assert by_id["q_doc_mismatch"]["covered"] is False
    assert by_id["q_doc_mismatch"]["drifted_passages"][0]["doc_id_mismatch"] is True

    # missing content flagged as unverified
    assert by_id["q_missing_text"]["unverified_content_refs"] == [ref]

    md = render_docs_markdown(default_report)
    assert "正文哈希漂移（需复核标注）" in md
    assert compute_content_hash(drifted_text) in md

    # Strict mode rejects drifted and unverified passages from counting as hits
    strict_report, _ = evaluate_docs_passages(
        dataset, candidates=candidates, strict_content_hash=True
    )
    strict_by_id = {row["id"]: row for row in strict_report["results"]}
    assert strict_by_id["q_drift"]["hit_at_5"] is False
    assert strict_by_id["q_drift"]["covered"] is False
    assert strict_by_id["q_drift"]["content_hash_drift"] is True
    assert strict_by_id["q_missing_text"]["hit_at_5"] is False
    assert strict_report["metrics"]["hit_at_5"]["numerator"] == 0


def test_demo_dataset_matches_synthetic_demo_knowledge_chunks():
    dataset = load_docs_eval_dataset(
        REPO_ROOT / "eval" / "demo" / "docs_questions.yaml"
    )
    frozen = load_frozen_candidates(
        REPO_ROOT / "eval" / "demo" / "docs_candidates.json"
    )

    res = MarkdownAdapter().read(REPO_ROOT / "samples" / "demo", {})
    demo_chunks: dict[str, tuple[str, str]] = {}
    for record in res.records:
        data = record.data
        if data["path"] == "index.md":
            continue
        did = doc_ref(data["category"], data["path"])
        for idx, part in enumerate(chunks(data["content"]), 1):
            demo_chunks[f"{did}#chunk-{idx}"] = (
                did,
                compute_content_hash(part["content"]),
            )

    assert any(len(q.acceptable_passages) > 1 for q in dataset.questions)
    assert any(q.category is not None for q in dataset.questions)
    assert any(not q.answerable for q in dataset.questions)
    assert any(q.top_k is not None and q.top_k < 5 for q in dataset.questions)

    for q in dataset.questions:
        for p in q.acceptable_passages:
            assert p.ref in demo_chunks, f"{p.ref} missing from samples/demo"
            assert demo_chunks[p.ref] == (p.doc_id, p.content_hash)

    report, _ = evaluate_docs_passages(dataset, candidates=frozen)
    assert report["drift"]["drifted_passages"] == 0
    assert report["metrics"]["questions"] == 5
    assert report["metrics"]["candidate_coverage"] == {
        "numerator": 4,
        "denominator": 5,
        "value": pytest.approx(0.8),
    }
    assert report["metrics"]["hit_at_5"] == {
        "numerator": 3,
        "denominator": 5,
        "value": pytest.approx(0.6),
    }
    assert report["top_k_lt_5"]["total_questions"] == 1
    assert report["unanswerable"]["questions"] == 1


def test_cli_offline_deterministic_replay(tmp_path: Path, capsys):
    questions = REPO_ROOT / "eval" / "demo" / "docs_questions.yaml"
    candidates = REPO_ROOT / "eval" / "demo" / "docs_candidates.json"

    prefix_a = tmp_path / "run_a"
    prefix_b = tmp_path / "run_b"

    assert (
        cli.main(
            [
                "eval-docs",
                "--questions",
                str(questions),
                "--candidates",
                str(candidates),
                "--report",
                str(prefix_a),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "candidate_coverage=80.00% (4/5)" in out
    assert "hit@5=60.00% (3/5)" in out

    assert (
        cli.main(
            [
                "eval-docs",
                "--questions",
                str(questions),
                "--candidates",
                str(candidates),
                "--report",
                str(prefix_b),
            ]
        )
        == 0
    )

    payload_a = json.loads((tmp_path / "run_a.json").read_text(encoding="utf-8"))
    payload_b = json.loads((tmp_path / "run_b.json").read_text(encoding="utf-8"))
    for key in (
        "project",
        "generation",
        "dataset_sha256",
        "candidates_sha256",
        "counts",
        "metrics",
        "top_k_lt_5",
        "unanswerable",
        "drift",
        "results",
    ):
        assert payload_a[key] == payload_b[key]

    # Fixed clock + now yields byte-for-byte identical report artifacts
    dataset = load_docs_eval_dataset(questions)
    frozen = load_frozen_candidates(candidates)
    fixed_now = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    r1, s1 = evaluate_docs_passages(
        dataset, candidates=frozen, now=fixed_now, clock=lambda: 100.0
    )
    r2, s2 = evaluate_docs_passages(
        dataset, candidates=frozen, now=fixed_now, clock=lambda: 200.0
    )
    assert json.dumps(r1, sort_keys=True) == json.dumps(r2, sort_keys=True)
    assert json.dumps(s1, sort_keys=True) == json.dumps(s2, sort_keys=True)
    assert render_docs_markdown(r1) == render_docs_markdown(r2)


def test_cli_live_retrieval_binds_generation_passes_category_and_saves_candidates(
    tmp_path: Path, monkeypatch, capsys
):
    project_id = _init_db(
        tmp_path,
        monkeypatch,
        project_name="wh1",
        generation="wh1_gen_2",
        active_generation="wh1_active",
    )
    assert project_id == "wh1"

    p1 = ("document:metrics/a.md", "document:metrics/a.md#chunk-1", "口径A正文")
    p2 = ("document:ops/b.md", "document:ops/b.md#chunk-1", "口径B正文")
    dataset_path = tmp_path / "live.yaml"
    dataset_path.write_text(
        yaml.safe_dump(
            {
                "project": "wh1",
                "generation": "wh1_gen_2",
                "questions": [
                    {
                        "id": "q1",
                        "question": "口径A怎么算？",
                        "category": "metrics",
                        "acceptable_passages": [_passage(*p1)],
                    },
                    {
                        "id": "q2",
                        "question": "口径B怎么算？",
                        "top_k": 2,
                        "acceptable_passages": [_passage(*p2)],
                    },
                ],
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    calls: list[dict] = []

    def fake_search_knowledge(query, scope, top_k=5, category=None, project_id=None):
        bound_gen = project_context.current_project(project_id).generation
        calls.append(
            {
                "query": query,
                "scope": scope,
                "top_k": top_k,
                "category": category,
                "project_id": project_id,
                "generation": bound_gen,
            }
        )
        if query == "口径A怎么算？":
            return [_hit(*p1, category="metrics")]
        return [
            _hit("document:noise.md", "document:noise.md#chunk-1", "噪音"),
            _hit(*p2),
        ]

    monkeypatch.setattr(table_api, "search_knowledge", fake_search_knowledge)

    frozen_path = tmp_path / "frozen.json"
    live_prefix = tmp_path / "live_report"
    rc = cli.main(
        [
            "eval-docs",
            "--questions",
            str(dataset_path),
            "--report",
            str(live_prefix),
            "--save-candidates",
            str(frozen_path),
        ]
    )
    assert rc == 0, capsys.readouterr().err
    assert calls == [
        {
            "query": "口径A怎么算？",
            "scope": "docs",
            "top_k": 5,
            "category": "metrics",
            "project_id": "wh1",
            "generation": "wh1_gen_2",
        },
        {
            "query": "口径B怎么算？",
            "scope": "docs",
            "top_k": 2,
            "category": None,
            "project_id": "wh1",
            "generation": "wh1_gen_2",
        },
    ]

    # Replay from saved frozen candidates must not touch search_knowledge
    monkeypatch.setattr(
        table_api,
        "search_knowledge",
        lambda *a, **kw: pytest.fail("frozen replay should not call live search"),
    )
    replay_prefix = tmp_path / "replay_report"
    assert (
        cli.main(
            [
                "eval-docs",
                "--questions",
                str(dataset_path),
                "--candidates",
                str(frozen_path),
                "--report",
                str(replay_prefix),
            ]
        )
        == 0
    )
    live_json = json.loads((tmp_path / "live_report.json").read_text(encoding="utf-8"))
    replay_json = json.loads(
        (tmp_path / "replay_report.json").read_text(encoding="utf-8")
    )
    assert live_json["metrics"] == replay_json["metrics"]
    assert live_json["top_k_lt_5"] == replay_json["top_k_lt_5"]
    assert [r["retrieved_passages"] for r in live_json["results"]] == [
        r["retrieved_passages"] for r in replay_json["results"]
    ]


def test_cli_rejects_unbuilt_generation_mismatch_and_invalid_top_k(
    tmp_path: Path, monkeypatch, capsys
):
    _init_db(tmp_path, monkeypatch, generation="built_gen")

    dataset_path = tmp_path / "q.yaml"
    dataset_path.write_text(
        yaml.safe_dump(
            {
                "project": "default",
                "generation": "missing_gen",
                "questions": [
                    {
                        "id": "q1",
                        "question": "测试问题",
                        "acceptable_passages": [],
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit):
        cli.main(
            [
                "eval-docs",
                "--questions",
                str(dataset_path),
                "--report",
                str(tmp_path / "bad_topk"),
                "--top-k",
                "0",
            ]
        )

    rc = cli.main(
        [
            "eval-docs",
            "--questions",
            str(dataset_path),
            "--report",
            str(tmp_path / "missing_gen_report"),
        ]
    )
    assert rc == 1
    assert "unavailable" in capsys.readouterr().err
    assert not (tmp_path / "missing_gen_report.json").exists()

    # Frozen candidates project/generation/top_k mismatch rejection
    frozen_path = tmp_path / "cand.json"
    frozen_path.write_text(
        json.dumps(
            {
                "project": "other_proj",
                "generation": "missing_gen",
                "default_top_k": 5,
                "questions": [
                    {
                        "id": "q1",
                        "question": "测试问题",
                        "category": None,
                        "top_k": 5,
                        "candidates": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    rc_mismatch = cli.main(
        [
            "eval-docs",
            "--questions",
            str(dataset_path),
            "--candidates",
            str(frozen_path),
            "--report",
            str(tmp_path / "mismatch_report"),
        ]
    )
    assert rc_mismatch == 1
    assert "does not match" in capsys.readouterr().err

    # Too-shallow frozen snapshot for requested top_k=5
    shallow_path = tmp_path / "shallow.json"
    shallow_path.write_text(
        json.dumps(
            {
                "project": "default",
                "generation": "missing_gen",
                "default_top_k": 3,
                "questions": [
                    {
                        "id": "q1",
                        "question": "测试问题",
                        "category": None,
                        "top_k": 3,
                        "candidates": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    rc_shallow = cli.main(
        [
            "eval-docs",
            "--questions",
            str(dataset_path),
            "--candidates",
            str(shallow_path),
            "--top-k",
            "5",
            "--report",
            str(tmp_path / "shallow_report"),
        ]
    )
    assert rc_shallow == 1
    assert "smaller than required top_k" in capsys.readouterr().err


def test_retrieval_error_on_one_question_is_isolated_and_counted():
    p1 = ("document:metrics/a.md", "document:metrics/a.md#chunk-1", "规则A")
    dataset = validate_docs_eval_payload(
        {
            "project": "default",
            "generation": "g1",
            "questions": [
                {
                    "id": "q_err",
                    "question": "报错题",
                    "acceptable_passages": [_passage(*p1)],
                },
                {
                    "id": "q_ok",
                    "question": "正常题",
                    "acceptable_passages": [_passage(*p1)],
                },
            ],
        }
    )

    def retrieve(question, top_k):
        if question.id == "q_err":
            raise RuntimeError("milvus timeout")
        return [_hit(*p1)]

    report, _ = evaluate_docs_passages(dataset, retrieve=retrieve)
    assert report["counts"]["retrieval_errors"] == 1
    assert report["metrics"]["hit_at_5"] == {
        "numerator": 1,
        "denominator": 2,
        "value": pytest.approx(0.5),
    }
    by_id = {row["id"]: row for row in report["results"]}
    assert by_id["q_err"]["status"] == "retrieval_error"
    assert "RuntimeError: milvus timeout" in by_id["q_err"]["retrieval_error"]
    assert by_id["q_ok"]["status"] == "hit_top5"


def test_eval_docs_capture_post_fusion_pre_rerank_into_paired_compare(
    tmp_path: Path, monkeypatch, capsys
):
    from semantica_dataagent import eval_docs_compare, knowledge, rerank_config
    from semantica_dataagent.db import ProjectSetting

    project_id = _init_db(
        tmp_path,
        monkeypatch,
        project_name="wh-export-compare",
        generation="gen_export",
        project_type="warehouse",
    )
    # Enable rerank on project + set a failing/reordering transport to prove export bypasses rerank!
    rerank_calls = 0

    def fail_rerank(_req):
        nonlocal rerank_calls
        rerank_calls += 1
        raise AssertionError("eval-docs capture must not trigger online rerank")

    import httpx

    monkeypatch.setattr(
        rerank_config, "_rerank_transport", httpx.MockTransport(fail_rerank)
    )
    with sessions().begin() as db:
        db.add(
            ProjectSetting(project_id=project_id, key="rerank_enabled", value="true")
        )

    chunks = [
        {
            "ref": f"document:noise/d{i}.md#chunk-{i}",
            "doc_id": f"document:noise/d{i}.md",
            "section": f"噪音 {i}",
            "content": f"无关背景说明第 {i} 条",
            "category": "metrics",
        }
        for i in range(1, 6)
    ]
    target_content = "准确口径答案：第6条在重排前处于融合第6位，重排后应进入第1位。"
    chunks.append(
        {
            "ref": "document:metrics/target.md#chunk-6",
            "doc_id": "document:metrics/target.md",
            "section": "核心口径",
            "content": target_content,
            "category": "metrics",
        }
    )
    chunks.append(
        {
            "ref": "document:noise/d7.md#chunk-7",
            "doc_id": "document:noise/d7.md",
            "section": "噪音 7",
            "content": "无关背景说明第 7 条",
            "category": "metrics",
        }
    )

    class _Stores:
        def execute_query(self, query: str, _params: dict):
            if "db.index.fulltext.queryNodes" in query:
                # Reverse order so target lands at fused rank 6 (below top_k=5!)
                return {
                    "success": True,
                    "records": [
                        {"source": "fulltext", "item": dict(c)} for c in chunks
                    ],
                }
            return {"success": True, "records": []}

        def search(self, **_kwargs):
            return [[{"entity": {"metadata": dict(c)}} for c in chunks]]

    stores = _Stores()
    monkeypatch.setattr(knowledge, "read_graph", lambda _v: stores)
    monkeypatch.setattr(knowledge, "read_vectors", lambda _v: stores)
    monkeypatch.setattr(knowledge, "embedding_embed", lambda *_a: [[1.0, 0.0]])

    dataset_path = tmp_path / "export_q.yaml"
    dataset_path.write_text(
        yaml.safe_dump(
            {
                "project": project_id,
                "generation": "gen_export",
                "questions": [
                    {
                        "id": "q_rank6",
                        "question": "第6位融合候选重排后能进前五吗？",
                        "category": "metrics",
                        "top_k": 5,
                        "key_question": True,
                        "acceptable_passages": [
                            _passage(
                                "document:metrics/target.md",
                                "document:metrics/target.md#chunk-6",
                                target_content,
                            )
                        ],
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    frozen_path = tmp_path / "frozen_pre_rerank.json"
    baseline_prefix = tmp_path / "baseline"
    rc = cli.main(
        [
            "eval-docs",
            "--questions",
            str(dataset_path),
            "--top-k",
            "5",
            "--save-candidates",
            str(frozen_path),
            "--report",
            str(baseline_prefix),
        ]
    )
    assert rc == 0, capsys.readouterr().err
    assert rerank_calls == 0

    snapshot_payload = json.loads(frozen_path.read_text(encoding="utf-8"))
    assert snapshot_payload["candidate_stage"] == "post_fusion_pre_rerank"
    assert snapshot_payload["rerank_applied"] is False
    saved_entry = snapshot_payload["questions"][0]
    assert saved_entry["top_k"] == 5
    assert len(saved_entry["candidates"]) == 7

    baseline_report = json.loads(
        (tmp_path / "baseline.json").read_text(encoding="utf-8")
    )
    row_base = baseline_report["results"][0]
    assert row_base["window_covered"] is False
    assert row_base["prefix_covered"] is True
    assert row_base["recalled_outside_window"] is True
    assert row_base["status"] == "recalled_below_5"
    assert baseline_report["metrics"]["window_coverage"]["value"] == pytest.approx(0.0)
    assert baseline_report["metrics"]["fusion_prefix_coverage"][
        "value"
    ] == pytest.approx(1.0)

    # Now feed the saved snapshot into paired compare and verify rank 6 -> rank 1!
    frozen_obj = load_frozen_candidates(frozen_path)

    def promote_rank6(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        scores = [
            {
                "index": idx,
                "relevance_score": 0.99 if "准确口径答案" in doc else 0.2 - idx * 0.01,
            }
            for idx, doc in enumerate(body["documents"])
        ]
        return httpx.Response(200, json={"results": scores})

    compare_report = eval_docs_compare.evaluate_docs_compare(
        load_docs_eval_dataset(dataset_path),
        frozen_obj,
        rerank_config_obj=rerank_config.RerankConfig(
            url="https://rerank.example.test",
            model="m1",
            timeout_seconds=5.0,
            concurrency=2,
            max_candidates=30,
            query_max_tokens=64,
            passage_max_tokens=128,
            batch_max_tokens=4096,
        ),
        transport=httpx.MockTransport(promote_rank6),
    )
    assert compare_report["metrics"]["hit_at_5"]["baseline"]["value"] == pytest.approx(
        0.0
    )
    assert compare_report["metrics"]["hit_at_5"]["rerank"]["value"] == pytest.approx(
        1.0
    )
    assert compare_report["results"][0]["rerank_first_rank"] == 1
    assert compare_report["results"][0]["sent_batch_covered"] is True
