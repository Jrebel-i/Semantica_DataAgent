"""Frozen evaluations use isolated SQLite and generation-aware fake storage."""

import json
from datetime import UTC, datetime
from stat import S_IMODE

import pytest
from cryptography.fernet import Fernet
from semantica_dataagent import cli, knowledge, project_context, sql_validation
from semantica_dataagent.db import (
    Build,
    CorrectionProposal,
    GenerationPointer,
    KnowledgeGeneration,
    MetadataOverride,
    sessions,
)
from semantica_dataagent.eval import load_questions
from semantica_dataagent.source_directory import git


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    cli.initialize()
    root = tmp_path / "fixture-source"
    root.mkdir()
    git(root, "init")
    git(root, "commit", "--allow-empty", "-m", "baseline", author="Fixture")
    before_commit = git(root, "rev-parse", "HEAD").decode().strip()
    monkeypatch.setattr(
        project_context.ProjectContext,
        "source_directory_value",
        property(lambda _: str(root)),
    )
    with sessions().begin() as db:
        db.add(GenerationPointer(project_id="default", generation="old"))
        db.add(KnowledgeGeneration(project_id="default", name="old", build_id=1))
        db.add(
            Build(
                id=1,
                status="succeeded",
                started_at="2026-01-01T00:00:00Z",
                finished_at="2026-01-01T00:00:01Z",
                counts="{}",
                generation="old",
                source_commit=before_commit,
                config_hash="fixture",
            )
        )
        db.add(
            CorrectionProposal(
                id="p1",
                owner_id="operator",
                target="test",
                original="",
                patch="patch",
                diff="diff",
                reason="fixture",
            )
        )
    questions = tmp_path / "questions.yaml"
    questions.write_text(
        """
- id: public-one
  question: Fixture public
  expected_tables: [fixture.orders]
  expected_fields: [id]
  caliber: fixture
  reference_sql: SELECT id FROM fixture.orders
- id: private-one
  question: private question text
  split: holdout
  expected_tables: [fixture.private_orders]
  expected_fields: [private_answer_field]
  caliber: private expected answer
  reference_sql: SELECT private_answer_field FROM fixture.private_orders
""",
        encoding="utf-8",
    )
    calls = []

    def search(query, *_args, **_kwargs):
        generation = project_context.current_project().generation
        calls.append(generation)
        table = "orders" if query == "Fixture public" else "private_orders"
        return (
            [{"type": "table", "ref": f"table:fixture.{table}"}]
            if generation == "new"
            else []
        )

    monkeypatch.setattr(knowledge, "search", search)
    monkeypatch.setattr(sql_validation, "validate_sql", lambda *_: {"status": "pass"})
    base, after = tmp_path / "baseline", tmp_path / "after"

    def run(*args, report=base):
        try:
            return cli.main(
                ["eval", "--questions", str(questions), "--report", str(report), *args]
            )
        except SystemExit as exc:
            pytest.fail(f"eval did not accept frozen evaluation: {exc}")

    def activate(status="succeeded", unrelated=False):
        git(
            root,
            "commit",
            "--allow-empty",
            "-m",
            "Approve correction p1",
            author="Fixture",
        )
        after_commit = git(root, "rev-parse", "HEAD").decode().strip()
        now = datetime.now(UTC)
        with sessions().begin() as db:
            proposal = db.get(CorrectionProposal, "p1")
            proposal.status = "approved"
            proposal.reviewed_at = now
            proposal.commit_sha = after_commit
            db.add(
                Build(
                    id=2,
                    status=status,
                    started_at=now.isoformat(),
                    finished_at=now.isoformat() if status == "succeeded" else None,
                    counts="{}",
                    generation="new",
                    source_commit=after_commit,
                    config_hash="fixture",
                    build_type="incremental",
                    correction_proposal_id="p1",
                )
            )
            if status == "succeeded":
                db.add(
                    KnowledgeGeneration(project_id="default", name="new", build_id=2)
                )
                db.query(GenerationPointer).filter_by(
                    project_id="default"
                ).one().generation = "new"
            if unrelated:
                db.add(
                    Build(
                        id=3,
                        status="running",
                        started_at="2026-01-01T00:00:00Z",
                        counts="{}",
                        generation="other",
                        build_type="incremental",
                    )
                )

    return run, activate, base, after, questions, calls


@pytest.mark.parametrize("unrelated", [False, True])
def test_freeze_and_pair_after_target_build(campaign, unrelated, capsys):
    run, activate, base, after, _, calls = campaign
    assert run("--freeze-proposal", "p1") == 0
    activate(unrelated=unrelated)
    assert run("--baseline", str(base), "--build-id", "2", report=after) == 0
    summary = json.loads((after / "report.json").read_text())
    assert summary["paired"]["table_recall"]["improved"] == 2
    assert summary["attribution"] == ("不可单独归因" if unrelated else "提案对比")
    assert "低样本参考" in (after / "report.md").read_text()
    for directory in (base, after):
        for path in directory.glob("report.*"):
            assert "private-one" not in path.read_text()
            assert "private question text" not in path.read_text()
    assert "private question text" not in capsys.readouterr().out
    assert calls.count("old") == calls.count("new") == 2


def test_unsuccessful_build_cannot_run_after_evaluation(campaign, capsys):
    run, activate, base, after, _, calls = campaign
    assert run("--freeze-proposal", "p1") == 0
    activate("running")
    assert run("--baseline", str(base), "--build-id", "2", report=after) == 1
    assert "succeeded" in capsys.readouterr().err
    assert calls == ["old", "old"]
    assert not after.exists()


def _assert_no_holdout_details(artifact, holdout):
    for secret in (
        holdout.id,
        holdout.question,
        holdout.reference_sql,
        holdout.expected_tables[0],
        holdout.expected_fields[0],
        holdout.caliber,
    ):
        assert secret not in artifact


def test_frozen_scores_are_private(campaign):
    run, _, base, _, _, _ = campaign
    assert run("--freeze-proposal", "p1") == 0
    assert S_IMODE((base / "scores.enc").stat().st_mode) == 0o600


def test_holdout_is_aggregated_in_both_reports(campaign):
    run, activate, base, after, questions, _ = campaign
    assert run("--freeze-proposal", "p1") == 0
    activate()
    assert run("--baseline", str(base), "--build-id", "2", report=after) == 0

    holdout = next(q for q in load_questions(questions) if q.split == "holdout")
    assert holdout.question == "private question text"
    for directory in (base, after):
        serialized = (directory / "report.json").read_text()
        markdown = (directory / "report.md").read_text()
        for artifact in (serialized, markdown):
            _assert_no_holdout_details(artifact, holdout)
            assert "public-one" in artifact

        report = json.loads(serialized)
        assert report["metrics"]["questions"] == 2
        assert [row["id"] for row in report["results"]] == ["public-one"]
        assert report["results"][0]["reference_sql"] == "SELECT id FROM fixture.orders"
        assert report["results"][0]["table_recall_at_5"] == float(directory == after)
    assert report["paired"]["table_recall"]["comparable"] == 2


def test_legacy_override_approval_cannot_be_attributed(campaign, monkeypatch, capsys):
    run, _, base, after, _, calls = campaign
    monkeypatch.setattr(
        project_context.ProjectContext,
        "source_directory_value",
        property(lambda _: None),
    )
    target = "table:fixture.orders"
    with sessions().begin() as db:
        proposal = db.get(CorrectionProposal, "p1")
        proposal.target = target
        proposal.target_kind = "override"
    assert run("--freeze-proposal", "p1") == 0

    # Model a historical DB-only approval: it writes MetadataOverride directly,
    # records no reviewed commit, and the build it triggered carries no source.
    base_commit = None
    with sessions().begin() as db:
        proposal = db.get(CorrectionProposal, "p1")
        proposal.status = "approved"
        proposal.reviewed_at = datetime.now(UTC)
        base_commit = db.get(Build, 1).source_commit
        db.add(
            MetadataOverride(
                project_id="default", target=target, comment=proposal.patch
            )
        )
        db.add(
            Build(
                id=2,
                status="succeeded",
                started_at=datetime.now(UTC).isoformat(),
                finished_at=datetime.now(UTC).isoformat(),
                counts="{}",
                generation="new",
                source_commit=base_commit,
                config_hash="fixture",
                build_type="incremental",
                correction_proposal_id="p1",
            )
        )
        db.add(KnowledgeGeneration(project_id="default", name="new", build_id=2))

    assert run("--baseline", str(base), "--build-id", "2", report=after) == 1
    assert capsys.readouterr().err == ("不可严格归因：已批准的旧式覆盖提案没有源提交\n")
    assert calls == ["old", "old"]
    assert not after.exists()


@pytest.mark.parametrize("changed", ["report", "questions", "top_k"])
def test_changed_inputs_fail_before_after_evaluation(campaign, changed):
    run, activate, base, after, questions, calls = campaign
    assert run("--freeze-proposal", "p1") == 0
    activate()
    extra = []
    if changed == "questions":
        questions.write_text(questions.read_text() + "\n# a different revision\n")
    elif changed == "report":
        (base / "report.md").write_text("changed")
    else:
        extra = ["--top-k", "6"]
    assert run("--baseline", str(base), "--build-id", "2", *extra, report=after) == 1
    assert calls == ["old", "old"]
    assert not after.exists()


def test_baseline_rejects_proposal_approved_during_evaluation(
    campaign, monkeypatch, capsys
):
    run, _activate, base, _, _, _ = campaign
    original_search = knowledge.search

    def moving_search(*args, **kwargs):
        result = original_search(*args, **kwargs)
        with sessions().begin() as db:
            db.get(CorrectionProposal, "p1").status = "approved"
        return result

    monkeypatch.setattr(knowledge, "search", moving_search)
    assert run("--freeze-proposal", "p1") == 1
    assert not base.exists()
    assert "发生变化" in capsys.readouterr().err


def test_zero_comparable_has_explicit_message(campaign):
    run, activate, base, after, questions, _ = campaign
    questions.write_text(
        questions.read_text().replace(
            "  caliber:", "  answer_confirmed: false\n  caliber:"
        )
    )
    assert run("--freeze-proposal", "p1") == 0
    activate()
    assert run("--baseline", str(base), "--build-id", "2", report=after) == 0
    markdown = (after / "report.md").read_text()
    assert "无可比较题" in markdown
    assert "None" not in markdown


def test_mixed_proposals_in_one_snapshot_are_a_batch(campaign):
    run, activate, base, after, _, _ = campaign
    assert run("--freeze-proposal", "p1") == 0
    activate()
    root = project_context.current_project().source_directory_value
    git(
        root, "commit", "--allow-empty", "-m", "Approve correction p2", author="Fixture"
    )
    additional_commit = git(root, "rev-parse", "HEAD").decode().strip()
    with sessions().begin() as db:
        target = db.get(Build, 2)
        db.add(
            CorrectionProposal(
                id="p2",
                owner_id="operator",
                target="other",
                original="",
                patch="other",
                diff="diff",
                reason="fixture",
                status="approved",
                reviewed_at=db.get(CorrectionProposal, "p1").reviewed_at,
                commit_sha=additional_commit,
            )
        )
        target.source_commit = additional_commit
    assert run("--baseline", str(base), "--build-id", "2", report=after) == 0
    report = json.loads((after / "report.json").read_text())
    assert report["attribution"] == "批次对比"
    assert report["campaign"]["proposal_ids"] == ["p1", "p2"]


def test_agent_freeze_uses_trusted_marker_and_three_trials(campaign, monkeypatch):
    from collections import Counter
    from contextlib import contextmanager

    from semantica_dataagent import eval as evaluation
    from semantica_dataagent.agent_types import ProviderConfig

    run, activate, base, after, _, _ = campaign
    exercised = []
    monkeypatch.setenv("DATAAGENT_EVAL_MCP_TOKEN", "fixture-mcp-token")
    monkeypatch.setattr(
        cli,
        "_provider",
        lambda *_: (
            ProviderConfig(
                id="fixture",
                name="fixture",
                type="anthropic-messages",
                base_url="https://model.invalid",
                models=["fake"],
            ),
            "http://fixture/mcp/",
        ),
    )

    @contextmanager
    def marker(url, project_id, generation):
        assert (url, project_id) == ("http://fixture/mcp/", "default")
        yield f"fixture-marker-{generation}"

    async def collect(questions, *, mcp_eval_token, **kwargs):
        exercised.append(mcp_eval_token)
        return (
            {
                q.id: [
                    q.reference_sql if mcp_eval_token.endswith("old") else "SELECT 1"
                ]
                for q in questions
            },
            {},
            {},
            {},
        )

    monkeypatch.setattr(evaluation, "generation_eval_token", marker)
    monkeypatch.setattr(evaluation, "collect_agent_answers", collect)
    agent = ("--agent", "pi", "--model", "fake")
    assert run("--freeze-proposal", "p1", *agent) == 0
    activate()
    assert (
        run(
            "--baseline",
            str(base),
            "--build-id",
            "2",
            "--agent",
            "pi",
            "--model",
            "wrong",
            report=after,
        )
        == 1
    )
    assert run("--baseline", str(base), "--build-id", "2", *agent, report=after) == 0
    result = json.loads((after / "report.json").read_text())
    assert Counter(exercised) == {"fixture-marker-old": 3, "fixture-marker-new": 3}
    assert result["paired"]["sql_caliber"]["regressed"] == 2
    assert result["regressions"] == {"public-one": ["sql_caliber"]}


@pytest.mark.parametrize("superseded", [False, True])
def test_pairs_with_successful_fallback_even_after_another_build(campaign, superseded):
    run, activate, base, after, _, calls = campaign
    assert run("--freeze-proposal", "p1") == 0
    activate()
    with sessions().begin() as db:
        target = db.get(Build, 2)
        target.build_type = "full"
        target.fallback_reason = "incremental_failed"
        if superseded:
            now = datetime.now(UTC).isoformat()
            db.add(
                Build(
                    id=3,
                    status="succeeded",
                    started_at=now,
                    finished_at=now,
                    counts="{}",
                    generation="later",
                    source_commit=target.source_commit,
                )
            )
            db.add(KnowledgeGeneration(project_id="default", name="later", build_id=3))
            db.query(GenerationPointer).filter_by(
                project_id="default"
            ).one().generation = "later"
    assert run("--baseline", str(base), "--build-id", "2", report=after) == 0
    result = json.loads((after / "report.json").read_text())
    assert result["campaign"]["generation"] == "new"
    assert result["attribution"] == ("不可单独归因" if superseded else "提案对比")
    assert calls == ["old", "old", "new", "new"]
