"""Local, operator-run evaluation across a correction build."""

from __future__ import annotations

import hashlib
import json
import tempfile
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from cryptography.fernet import InvalidToken
from pydantic import BaseModel, ValidationError
from sqlalchemy import select, text

from . import project_context
from .crypto import decrypt, encrypt
from .db import (
    Build,
    CorrectionProposal,
    KnowledgeGeneration,
    MetadataOverride,
    generation_pointer,
    sessions,
)
from .eval import load_questions, write_reports
from .source_directory import git


class FreezeError(ValueError):
    """The frozen evaluation cannot be safely performed."""


class Baseline(BaseModel):
    project_id: str
    proposal_ids: list[str]
    proposal_hash: str
    generation: str
    build_id: int
    source_commit: str | None
    config_hash: str | None
    started_at: datetime
    frozen_at: datetime
    settings: dict
    files: dict[str, str]


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _digest(value) -> str:
    return _hash(json.dumps(value, sort_keys=True).encode())


def _utc(value: str | datetime) -> datetime:
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)


def _snapshot(project_id, proposal_ids, since):
    with sessions()() as db:
        # SQLite's legacy transaction mode does not start a transaction on SELECT.
        db.execute(text("BEGIN"))
        pointer = generation_pointer(db, project_id)
        generation = (
            db.get(KnowledgeGeneration, pointer.generation) if pointer else None
        )
        build = (
            db.get(Build, generation.build_id)
            if generation and generation.build_id
            else None
        )
        if (
            generation is None
            or generation.deleting
            or generation.project_id != project_id
            or build is None
            or build.project_id != project_id
            or build.status != "succeeded"
            or build.generation != generation.name
        ):
            raise FreezeError("需要已有成功构建的活跃 generation")
        proposals = db.scalars(
            select(CorrectionProposal)
            .where(
                CorrectionProposal.project_id == project_id,
                CorrectionProposal.id.in_(proposal_ids),
            )
            .order_by(CorrectionProposal.id)
        ).all()
        if len(proposals) != len(proposal_ids):
            raise FreezeError("找不到指定项目的全部提案")
        builds = db.execute(
            select(
                Build.id,
                Build.status,
                Build.started_at,
                Build.finished_at,
                Build.generation,
            )
            .where(Build.project_id == project_id)
            .order_by(Build.id)
        ).all()
        overrides = db.execute(
            select(MetadataOverride.target, MetadataOverride.comment)
            .where(MetadataOverride.project_id == project_id)
            .order_by(MetadataOverride.target)
        ).all()
        overlapping = tuple(
            (row.id, row.status, row.started_at, row.finished_at, row.generation)
            for row in builds
            if (row.finished_at and _utc(row.finished_at) >= since)
            or _utc(row.started_at) >= since
            or row.status == "running"
        )
        return build, proposals, overlapping, _digest([tuple(row) for row in overrides])


def _proposal_hash(proposals):
    return _digest(
        [
            (
                row.id,
                row.target,
                row.target_kind,
                json.loads(row.structured_patch) if row.structured_patch else row.patch,
            )
            for row in proposals
        ]
    )


def _read_baseline(path: Path):
    try:
        baseline = Baseline.model_validate_json((path / "baseline.json").read_bytes())
        files = {}
        for name in ("report.json", "report.md", "scores.enc"):
            data = (path / name).read_bytes()
            if _hash(data) != baseline.files.get(name):
                raise FreezeError("冻结报告或配对数据哈希不一致")
            files[name] = data
        return baseline, json.loads(decrypt(files["scores.enc"].decode()))
    except (OSError, ValidationError, ValueError, InvalidToken) as exc:
        if isinstance(exc, FreezeError):
            raise
        raise FreezeError("不可严格归因：冻结基线缺失或无法验证") from None


def _settings(args, project, questions_hash, provider_and_url, overrides):
    provider, url = provider_and_url or (None, None)
    effective_url = args.mcp_url or url
    project_settings = {
        key: value
        for key, value in project.values.items()
        if key.startswith("embedding_") or key in ("neo4j_uri", "milvus_uri")
    }
    from .skill import read_skill

    source = Path(__file__).parent
    scorer = _digest(
        {
            name: _hash((source / name).read_bytes())
            for name in (
                "eval.py",
                "eval_freeze.py",
                "cli.py",
                "sql_validation.py",
                "knowledge.py",
            )
        }
    )
    return {
        "questions_sha256": questions_hash,
        "model": args.model,
        "agent": args.agent,
        "top_k": args.top_k,
        "agent_timeout": args.agent_timeout if provider else None,
        "provider_sha256": _digest(
            (provider.id, provider.type, provider.base_url, effective_url)
        )
        if provider
        else None,
        "prompt_sha256": _digest(
            (
                read_skill(
                    project.project_type,
                    project.retrieval_mode,
                    exclusive=project.migration_exclusive,
                ),
                _hash((source / "pi_runner.py").read_bytes()),
                _hash((source / "agent_plugin.py").read_bytes()),
            )
        )
        if provider
        else None,
        "settings_sha256": _digest(project_settings),
        "metadata_overrides_sha256": overrides,
        "scorer_sha256": scorer,
    }


def _retained_target(build: Build) -> bool:
    with sessions()() as db:
        row = db.get(KnowledgeGeneration, build.generation)
        return bool(
            row
            and not row.deleting
            and row.project_id == build.project_id
            and row.build_id == build.id
        )


def _target_build(baseline, project, build_id, snapshot):
    _, proposals, overlaps, _ = snapshot
    with sessions()() as db:
        target = db.get(Build, build_id)
    if (
        target is None
        or target.project_id != project.project_id
        or target.status != "succeeded"
    ):
        raise FreezeError("目标 Build 必须属于指定项目且已 succeeded")
    if (
        not target.generation
        or target.generation == baseline.generation
        or not _retained_target(target)
    ):
        raise FreezeError("不可单独归因：目标 Build 的新 generation 已不可读")
    if any(row.status == "approved" and not row.commit_sha for row in proposals):
        raise FreezeError("不可严格归因：已批准的旧式覆盖提案没有源提交")
    if (
        not (
            target.build_type == "incremental"
            or (target.build_type == "full" and target.fallback_reason)
        )
        or target.correction_proposal_id not in baseline.proposal_ids
        or not target.finished_at
        or _utc(target.started_at) < baseline.frozen_at
        or any(
            row.status != "approved"
            or not row.commit_sha
            or not row.reviewed_at
            or not baseline.frozen_at
            <= _utc(row.reviewed_at)
            <= _utc(target.started_at)
            for row in proposals
        )
    ):
        raise FreezeError("目标 Build 与冻结提案及批准时间不匹配")
    if _proposal_hash(proposals) != baseline.proposal_hash:
        raise FreezeError("批准的提案版本与冻结时不同")
    if not target.source_commit:
        raise FreezeError("不可严格归因：目标 Build 缺少可复现的源提交")
    commits = {row.commit_sha for row in proposals}
    source_matches = False
    commits_verified = False
    batch_ids = list(baseline.proposal_ids)
    if baseline.source_commit:
        try:
            if root := project.source_directory_value:
                git(
                    root,
                    "merge-base",
                    "--is-ancestor",
                    baseline.source_commit,
                    target.source_commit,
                )
                actual = git(
                    root,
                    "rev-list",
                    f"{baseline.source_commit}..{target.source_commit}",
                )
                sources = set(actual.decode().splitlines())
                if not commits <= sources:
                    raise FreezeError("目标 Build 未包含全部提案提交")
                commits_verified = True
                with sessions()() as db:
                    batch = db.execute(
                        select(
                            CorrectionProposal.id, CorrectionProposal.commit_sha
                        ).where(
                            CorrectionProposal.project_id == project.project_id,
                            CorrectionProposal.status == "approved",
                            CorrectionProposal.commit_sha.in_(sources),
                            CorrectionProposal.reviewed_at >= baseline.frozen_at,
                            CorrectionProposal.reviewed_at <= _utc(target.started_at),
                        )
                    ).all()
                batch_ids = sorted({row.id for row in batch} | set(batch_ids))
                source_matches = sources == commits | {row.commit_sha for row in batch}
        except FreezeError:
            raise
        except (OSError, ValueError):
            pass
    if not commits_verified and (
        len(commits) != 1 or target.source_commit not in commits
    ):
        raise FreezeError("不可严格归因：无法确认目标 Build 包含冻结提案提交")
    others = [
        row[0] for row in overlaps if row[0] not in (baseline.build_id, target.id)
    ]
    return target, others, source_matches, batch_ids


def _scores(reports, questions):
    trials = [{row["id"]: row for row in report["results"]} for report in reports]
    outcomes = []
    for question in questions:
        sample = [trial[question.id] for trial in trials]
        values = {}
        for metric, measure in (
            (
                "table_recall",
                lambda row: (
                    row["table_recall_at_5"]
                    if "检索失败" not in row["failure_categories"]
                    else None
                ),
            ),
            (
                "sql_caliber",
                lambda row: (
                    int(row["caliber_hit"])
                    if len(reports) == 3
                    and "agent 失败" not in row["failure_categories"]
                    else None
                ),
            ),
        ):
            counts = Counter(map(measure, sample))
            value, votes = counts.most_common(1)[0]
            values[metric] = (
                value
                if votes > len(sample) // 2 and question.answer_confirmed
                else None
            )
            values[f"{metric}_unstable"] = len(counts) > 1
        outcomes.append(values)
    return outcomes


def _paired(before, after, questions):
    metrics = {}
    regressions = {}
    for metric in ("table_recall", "sql_caliber"):
        counts = {
            "comparable": 0,
            "improved": 0,
            "regressed": 0,
            "unchanged": 0,
            "unstable": 0,
            "before_mean": 0.0,
            "after_mean": 0.0,
        }
        for left, right, question in zip(before, after, questions, strict=True):
            counts["unstable"] += (
                left[f"{metric}_unstable"] or right[f"{metric}_unstable"]
            )
            a, b = left[metric], right[metric]
            if a is None or b is None:
                continue
            counts["comparable"] += 1
            counts["before_mean"] += a
            counts["after_mean"] += b
            if b < a:
                counts["regressed"] += 1
                if question.split == "dev":
                    regressions.setdefault(question.id, []).append(metric)
            else:
                counts["improved" if b > a else "unchanged"] += 1
        count = counts["comparable"]
        if count:
            counts["before_mean"] /= count
            counts["after_mean"] /= count
        else:
            del counts["before_mean"], counts["after_mean"]
        counts["low_sample"] = count < 5
        metrics[metric] = counts
    metrics["verified_answer"] = {
        "comparable": 0,
        "low_sample": True,
        "status": "未执行结果验证",
    }
    return metrics, regressions


def _write_artifacts(output, report, scores=None, baseline=None):
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".eval-") as tmp:
        stage = Path(tmp)
        md, payload = write_reports(report, stage / "report")
        if baseline:
            score_path = stage / "scores.enc"
            score_path.write_text(encrypt(json.dumps(scores)), encoding="utf-8")
            score_path.chmod(0o600)
            baseline.files = {
                path.name: _hash(path.read_bytes())
                for path in (md, payload, score_path)
            }
            (stage / "baseline.json").write_text(
                baseline.model_dump_json(indent=2), encoding="utf-8"
            )
        stage.rename(output)


def run_frozen_evaluation(args, evaluate, resolve_provider):
    if args.generation:
        raise FreezeError("冻结和配对评测由活跃代和目标 Build 决定 generation")
    if bool(args.baseline) != (args.build_id is not None):
        raise FreezeError("--baseline 与 --build-id 必须同时指定")
    if args.report.exists():
        raise FreezeError("评测报告目录已存在")
    try:
        return _run(args, evaluate, resolve_provider)
    except (OSError, project_context.ProjectNotFound):
        raise FreezeError("无法读取项目、题集或写入评测产物") from None


def _run(args, evaluate, resolve_provider):
    project = project_context.current_project(args.project)
    project_id = project.project_id
    started = datetime.now(UTC)
    baseline, before_scores = (
        _read_baseline(args.baseline) if args.baseline else (None, None)
    )
    ids = baseline.proposal_ids if baseline else sorted(set(args.freeze_proposal))
    if project.status != "active":
        raise FreezeError("评测要求项目处于活跃状态")
    if baseline and baseline.project_id != project_id:
        raise FreezeError("冻结基线属于其他项目")
    since = baseline.started_at if baseline else started
    snapshot = _snapshot(project_id, ids, since)
    active, proposals, overlaps, overrides = snapshot
    if baseline:
        target, others, source_matches, batch_ids = _target_build(
            baseline, project, args.build_id, snapshot
        )
    elif (
        any(row.status != "pending" or row.commit_sha for row in proposals) or overlaps
    ):
        raise FreezeError("冻结基线需要提案待批且当前构建稳定")
    raw = args.questions.read_bytes()
    try:
        questions = load_questions(args.questions, text=raw.decode())
    except (ValueError, TypeError):
        raise FreezeError("无法读取评测题集") from None
    provider = resolve_provider(args, args.model) if args.agent else None
    settings = _settings(args, project, _hash(raw), provider, overrides)
    if baseline and baseline.settings != settings:
        raise FreezeError("题集、模型、提示、设置或评分器与冻结基线不同")
    evaluated_build = target if baseline else active
    count = 3 if args.agent else 1
    reports = [
        evaluate(args, questions, evaluated_build.generation, provider_and_url=provider)
        for _ in range(count)
    ]
    final = _snapshot(project_id, ids, since)
    finished = datetime.now(UTC)
    if (
        (
            not baseline
            and (final[0].id != active.id or final[0].generation != active.generation)
        )
        or (baseline and not _retained_target(target))
        or _proposal_hash(final[1]) != _proposal_hash(proposals)
        or [(p.status, p.reviewed_at, p.commit_sha) for p in final[1]]
        != [(p.status, p.reviewed_at, p.commit_sha) for p in proposals]
        or final[3] != overrides
        or _settings(
            args,
            project_context.current_project(project_id),
            _hash(args.questions.read_bytes()),
            resolve_provider(args, args.model) if args.agent else None,
            final[3],
        )
        != settings
    ):
        raise FreezeError("评测期间提案、活跃代或评测配置发生变化")
    if not baseline and final[2]:
        raise FreezeError("冻结期间存在构建活动")
    scores = _scores(reports, questions)
    report = reports[0]
    dev_ids = {question.id for question in questions if question.split == "dev"}
    report["results"] = [row for row in report["results"] if row["id"] in dev_ids]
    report["campaign"] = {
        "project_id": project_id,
        "proposal_ids": batch_ids if baseline else ids,
        "generation": evaluated_build.generation,
        "build_id": evaluated_build.id,
        "settings": settings,
        "trials": count,
        "displayed_trial": 1,
    }
    if baseline:
        others = sorted(
            set(others)
            | {
                row[0]
                for row in final[2]
                if row[0] not in (baseline.build_id, target.id)
            }
        )
        report["attribution"] = (
            "不可单独归因"
            if others
            or active.id != target.id
            or final[0].id != target.id
            or not source_matches
            or (not baseline.config_hash or baseline.config_hash != target.config_hash)
            else ("批次对比" if len(batch_ids) > 1 else "提案对比")
        )
        report["other_build_ids"] = others
        report["baseline"] = {
            "generation": baseline.generation,
            "report_path": str(args.baseline / "report.json"),
            "sha256": baseline.files["report.json"],
        }
        report["paired"], report["regressions"] = _paired(
            before_scores, scores, questions
        )
        _write_artifacts(args.report, report)
    else:
        manifest = Baseline(
            project_id=project_id,
            proposal_ids=ids,
            proposal_hash=_proposal_hash(proposals),
            generation=active.generation,
            build_id=active.id,
            source_commit=active.source_commit,
            config_hash=active.config_hash,
            started_at=started,
            frozen_at=finished,
            settings=settings,
            files={},
        )
        _write_artifacts(args.report, report, scores, manifest)
    print(args.report / "report.md")
    return 0
