"""Correction proposals submitted via HTTP/MCP with L1 gate and Git recovery."""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import logging
import os
import tempfile
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import unquote

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator
from sqlalchemy import and_, case, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import object_session

from . import auto_build, knowledge, markdown, project_context, proposal_suppression
from . import gates as deterministic_gates
from .adjudications import (
    Adjudication,
    Candidate,
    current_build,
    override_attributes,
    override_fact_refs,
)
from .api_time import UtcDatetime
from .auth import Requester
from .auth import current_requester as rest_requester
from .auto_apply_review import AUTO_REVIEW_WINDOW
from .auto_apply_review import effective_limit as effective_auto_apply_limit
from .build_queue import active_build
from .clarification import _owned_conversation
from .db import (
    Conversation,
    CorrectionProposal,
    DiscoveryPlan,
    DiscoveryPlanDecision,
    EntityHealthStatus,
    KnowledgeGap,
    KnowledgeGeneration,
    MetadataOverride,
    Project,
    ProjectAudit,
    ProjectPendingBuild,
    User,
    sessions,
)
from .document_coexistence import MarkdownWriteLock
from .evolution_gate import correction_retry_blocker
from .knowledge_refs import entries_from_data
from .knowledge_synthesizer import (
    LLMUnavailableError,
    OverrideKey,
    _derive_override_target,
    append_override_merge_reason,
    check_duplicate_candidate,
    markdown_root_for_project,
    merge_override_entries,
    override_coverage,
    route_decision,
    unified_diff_text,
)
from .mcp_context import bind_mcp_context, current_conversation_id, current_requester
from .permissions import evaluate, require_permission
from .project_api import (
    project_path_permission_scope,
    project_permission_scope,
    project_scope,
)
from .project_context import add_queued_build
from .provenance import ReviewState, override_source
from .refs import bounded_ref
from .semantic_overrides import (
    OVERRIDE_RELATIVE_PATH,
    GateReport,
    GateValidationError,
    _current_schema_index,
    _l1_schema_index,
    _SchemaIndex,
    approval_definition,
    bind_override_review,
    commit_override_changes,
    dtb_metric_baselines,
    dump_overrides_yaml,
    legacy_target_to_patch,
    load_overrides_file,
    merge_overrides_doc,
    migrate_legacy_metadata_overrides,
    normalize_override_document,
    normalize_structured_patch,
    override_entry_path,
    override_metric_ref,
    override_snapshot,
    read_model_overrides_at,
    run_l1_gate,
    strip_review_metadata,
    validate_markdown_relpath,
    validate_review_metadata,
    write_override_document_locked,
)
from .source_directory import git, relative, repository, safe
from .source_freeze import (
    CategoryFreezeRecordError,
    CategoryFrozenError,
    category_for_path,
    guard_source_paths,
)
from .source_freeze import (
    _load_store as load_category_freezes,
)

logger = logging.getLogger(__name__)

Text = Annotated[str, Field(min_length=1, max_length=20000, pattern=r"\S")]
TargetKind = Literal["document", "override", "ossie"]
ProposalSource = Literal["manual", "feedback", "mcp", "evolution", "discovery"]
ProposalStatus = Literal[
    "pending",
    "applying",
    "approved",
    "auto_applied",
    "needs_review",
    "rejected",
    "reverted",
    "reverting",
    "cancelled",
    "stale",
]
DestinationKind = Literal[
    "historical_ticket", "knowledge_doc", "semantic_override", "ossie_model"
]

_TRUSTED_EVOLUTION_SOURCE: ContextVar[bool] = ContextVar(
    "trusted_evolution_source", default=False
)
_TRUSTED_DISCOVERY_SOURCE: ContextVar[bool] = ContextVar(
    "trusted_discovery_source", default=False
)
_TRUSTED_FEEDBACK_SOURCE: ContextVar[bool] = ContextVar(
    "trusted_feedback_source", default=False
)


@contextmanager
def trusted_evolution_source():
    """Authorize internal ``evolution_runner`` calls to emit ``source='evolution'`` proposals."""
    token = _TRUSTED_EVOLUTION_SOURCE.set(True)
    try:
        yield
    finally:
        _TRUSTED_EVOLUTION_SOURCE.reset(token)


@contextmanager
def trusted_discovery_source():
    """Authorize internal ``discovery_runner`` calls to emit ``source='discovery'`` proposals."""
    token = _TRUSTED_DISCOVERY_SOURCE.set(True)
    try:
        yield
    finally:
        _TRUSTED_DISCOVERY_SOURCE.reset(token)


@contextmanager
def trusted_feedback_source():
    """Authorize internal feedback curation calls to emit ``source='feedback'`` proposals."""
    token = _TRUSTED_FEEDBACK_SOURCE.set(True)
    try:
        yield
    finally:
        _TRUSTED_FEEDBACK_SOURCE.reset(token)


def _validate_doc_relpath(target: str, project_id: str) -> str:
    if not target.startswith("document:"):
        raise ValueError("Document target must start with document:")
    md_root = markdown_root_for_project(project_id)
    return validate_markdown_relpath(
        target[len("document:") :],
        markdown_root=md_root,
        require_category_subdir=True,
    )


def _with_placeholder_gate(report: GateReport, target: str, patch: str) -> GateReport:
    """Reject historical-ticket drafts that still carry unresolved placeholders."""
    from .historical_tickets import historical_ticket_placeholder_errors

    errors = historical_ticket_placeholder_errors(target, patch)
    if not errors:
        return report
    return GateReport(
        passed=False,
        checks=[
            *report.checks,
            {
                "name": "historical_ticket_placeholders",
                "passed": False,
                "details": errors,
            },
        ],
        errors=[*report.errors, *errors],
    )


def _evolution_doc_relpath(target: str) -> str:
    return _validate_doc_relpath(target, project_context.DEFAULT_PROJECT_ID)


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = (path.stat().st_mode & 0o777) if path.exists() else 0o644
    name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            name = stream.name
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        name = None
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if name is not None:
            Path(name).unlink(missing_ok=True)


def _journal_path(root: Path, proposal_id: str) -> Path:
    return root / ".git" / f"dataagent-correction-{proposal_id}.json"


def _revert_journal_path(root: Path, proposal_id: str) -> Path:
    return root / ".git" / f"dataagent-revert-{proposal_id}.json"


def _write_json_file(path: Path, payload: dict[str, Any], prefix: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=prefix)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _read_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _write_journal(root: Path, proposal_id: str, payload: dict[str, Any]) -> None:
    _write_json_file(_journal_path(root, proposal_id), payload, ".correction-journal-")


def _read_journal(root: Path, proposal_id: str) -> dict[str, Any] | None:
    return _read_json_file(_journal_path(root, proposal_id))


def _remove_journal(root: Path, proposal_id: str) -> None:
    _journal_path(root, proposal_id).unlink(missing_ok=True)


def _write_revert_journal(
    root: Path, proposal_id: str, payload: dict[str, Any]
) -> None:
    _write_json_file(
        _revert_journal_path(root, proposal_id), payload, ".revert-journal-"
    )


def _read_revert_journal(root: Path, proposal_id: str) -> dict[str, Any] | None:
    return _read_json_file(_revert_journal_path(root, proposal_id))


def _remove_revert_journal(root: Path, proposal_id: str) -> None:
    _revert_journal_path(root, proposal_id).unlink(missing_ok=True)


def _validate_git_author(name: str) -> str:
    if any(c in name for c in "<>\n\r\x00") or name != name.strip() or not name:
        raise ValueError("Invalid git author")
    return name


def _token_name(db, token_id: str) -> str:
    row = db.get(User, token_id)
    if row is not None and row.name:
        return row.name
    return token_id


def _settings(project_id):
    if project_id in (None, project_context.DEFAULT_PROJECT_ID):
        return knowledge.settings()
    return knowledge.settings(project_id)


def _parse_structured_patch_arg(
    structured_patch: dict[str, Any] | str | None,
) -> dict[str, Any] | None:
    if structured_patch is None:
        return None
    if isinstance(structured_patch, str):
        stripped = structured_patch.strip()
        if not stripped:
            return None
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"structured_patch is not valid JSON: {exc}") from exc
        if isinstance(parsed, dict):
            return parsed
        raise ValueError("structured_patch JSON must decode to an object")
    if isinstance(structured_patch, dict):
        return structured_patch
    raise ValueError("structured_patch must be a mapping or JSON object string")


def _resolve_target_kind(
    target: str,
    requested_kind: str | None,
    structured_patch: dict[str, Any] | None,
) -> TargetKind:
    if requested_kind is not None:
        if requested_kind not in {"document", "override", "ossie"}:
            raise ValueError(f"Unsupported target_kind: {requested_kind}")
        if requested_kind == "document" and structured_patch is not None:
            raise ValueError("Document corrections cannot carry structured_patch")
        return requested_kind  # type: ignore[return-value]
    if structured_patch is not None or target.startswith(
        ("table:", "field:", "concept:")
    ):
        return "override"
    return "document"


def _unified_diff(target: str, old: str, new: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=target,
            tofile=target,
        )
    )


def _unstage_path(root: Path, source_path: str) -> None:
    has_head = False
    try:
        git(root, "rev-parse", "--verify", "HEAD")
        has_head = True
    except ValueError:
        has_head = False
    if has_head:
        try:
            git(root, "cat-file", "-e", f"HEAD:{source_path}")
            git(root, "reset", "--quiet", "HEAD", "--", source_path)
            return
        except ValueError:
            pass
    git(root, "rm", "-r", "-f", "--cached", "--ignore-unmatch", "--", source_path)


def propose_correction(
    target: Text,
    patch: str = "",
    reason: Text = "",
    project_id: str = "default",
    *,
    source: Literal["mcp"] = "mcp",
    target_kind: TargetKind | None = None,
    structured_patch: dict[str, Any] | str | None = None,
) -> dict:
    """Propose a correction or structured semantic override from an MCP caller."""
    if source != "mcp":
        raise ValueError("MCP corrections must use source='mcp'")
    return propose_in_project(
        project_id or project_context.DEFAULT_PROJECT_ID,
        target,
        patch,
        reason,
        source="mcp",
        target_kind=target_kind,
        structured_patch=structured_patch,
    )


def _changed_document_sections(original: str, patch: str) -> list[tuple[str, ...]]:
    """Use the Markdown heading paths addressed by a full-document replacement."""
    if not original:
        return []

    def sections(content: str) -> dict[tuple[str, ...], list[str]]:
        result: dict[tuple[str, ...], list[str]] = {}
        for part in markdown.chunks(content):
            result.setdefault(tuple(part["section"]), []).extend(
                line.strip() for line in part["content"].splitlines() if line.strip()
            )
        return result

    before, after = sections(original), sections(patch)
    return sorted(
        key for key in before.keys() | after.keys() if before.get(key) != after.get(key)
    )


def _evolution_queue_id(
    project_id: str,
    plugin: str,
    trace_ids: list[str],
    kind: TargetKind,
    target: str,
    change: object,
) -> str:
    payload = json.dumps(
        [project_id, plugin, sorted(set(trace_ids)), kind, target, change],
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


def _split_proposal_id(proposal_id: str) -> str:
    return hashlib.sha256(f"{proposal_id}:split".encode()).hexdigest()[:32]


def _submission_result(db, view: ProposalView) -> dict[str, Any]:
    result = {**view.model_dump(mode="json"), "proposal_id": view.id}
    other = db.get(CorrectionProposal, _split_proposal_id(view.id))
    if other is not None and other.project_id == view.project_id:
        result["proposal_ids"] = [view.id, other.id]
    return result


def _enqueued_evolution_proposal(
    project_id: str, proposal_id: str
) -> dict[str, Any] | None:
    with sessions()() as db:
        row = db.get(CorrectionProposal, proposal_id)
        if row is None:
            row = db.get(CorrectionProposal, _split_proposal_id(proposal_id))
        if row is None or row.project_id != project_id or row.source != "evolution":
            return None
        return {
            **_submission_result(db, ProposalView.model_validate(row)),
            "already_enqueued": True,
        }


def _already_enqueued(row: CorrectionProposal) -> dict[str, Any]:
    view = ProposalView.model_validate(row)
    return {
        **view.model_dump(mode="json"),
        "proposal_id": row.id,
        "already_enqueued": True,
    }


def _legacy_evolution_document(
    project_id: str, path: str, plugin: str, trace_ids: list[str], patch: str
) -> dict[str, Any] | None:
    with sessions()() as db:
        rows = db.scalars(
            select(CorrectionProposal).where(
                CorrectionProposal.project_id == project_id,
                CorrectionProposal.source == "evolution",
                CorrectionProposal.target_kind == "document",
                CorrectionProposal.source_path == path,
            )
        )
        for row in rows:
            evidence = ProposalView.model_validate(row).evidence or {}
            trigger = evidence.get("trigger_evidence") or {}
            if (
                trigger.get("trace_source_plugin") == plugin
                and sorted(set(trigger.get("trace_ids") or []))
                == sorted(set(trace_ids))
                and _changed_document_sections(
                    row.original, row.original_patch or row.patch
                )
                == _changed_document_sections(row.original, patch)
            ):
                return _already_enqueued(row)
    return None


def _ontology_patch(kind: TargetKind, patch: dict[str, Any] | None) -> bool:
    return bool(
        kind == "override"
        and patch
        and patch.get("concepts")
        and not any(
            patch.get(section)
            for section in ("tables", "fields", "relationships", "metrics")
        )
    )


def _ontology_origin_allowed(target: str, evidence: Mapping[str, Any]) -> bool:
    return not target.startswith("document:") and not _markdown_origin(evidence)


def _document_auto_origin_allowed(
    target: str, evidence: Mapping[str, Any], report: Mapping[str, Any] | None
) -> bool:
    """Allow upload-origin ontology additions once every hard gate has passed.

    Graph document discovery keeps its historical manual route (it carries a
    plan but no upload generation).  Upload-driven conversion is the path the
    auto-structured-conversion spec turns into an automatic write.
    """
    if str(target).startswith("document:"):
        return False
    if not isinstance(evidence, Mapping) or not evidence.get("upload_generation"):
        return False
    gate_result = report.get("hard_gates") if isinstance(report, Mapping) else None
    return deterministic_gates.hard_gates_passed(gate_result)


def _markdown_origin(metadata: Mapping[str, Any]) -> bool:
    return (
        metadata.get("source") in ("markdown", "document")
        or bool(metadata.get("chunk_ref"))
        or bool(metadata.get("document_ref"))
        or any(
            str(path).lower().endswith((".md", ".markdown"))
            for path in (
                metadata.get("source_file"),
                metadata.get("source_path"),
                metadata.get("source_key"),
                *(metadata.get("source_files") or ()),
            )
        )
    )


def _published_concepts(project_id: str) -> dict[str, dict[str, Any]] | None:
    # Runners can bind a generation for synthesis. Approval compares with the
    # project's current generation and overlays writes still waiting for a build.
    try:
        with sessions()() as db:
            values = project_context.normalize_values(
                project_context._read_settings(db, project_id)
            )
        rows = knowledge.execute(
            knowledge.read_graph(values),
            """
            MATCH (c:SDAConcept {generation:$generation})
            OPTIONAL MATCH (c)-[m:MAPS_TO]->(target:SDAEntity {generation:$generation})
            RETURN properties(c) AS concept,
              collect(CASE WHEN target IS NOT NULL THEN m{.*, ref: target.ref} END) AS mappings
            """,
            {"generation": values[project_context.GENERATION_KEY]},
        )
    except (KeyError, knowledge.StorageUnavailable, ValueError, RuntimeError, OSError):
        logger.warning(
            "Could not read current concepts for approval in project %s", project_id
        )
        return None
    return {
        row["concept"]["ref"].removeprefix("concept:"): {
            **row["concept"],
            "maps_to": row["mappings"]
            + [
                {"ref": ref}
                for ref in row["concept"].get("mapping_refs") or ()
                if ref not in {item["ref"] for item in row["mappings"]}
            ],
        }
        for row in rows
    }


def _concept_terms(slug: str, entry: Mapping[str, Any]) -> set[str]:
    return {
        value.strip().casefold()
        for value in (slug, entry.get("name", ""), *(entry.get("synonyms") or ()))
        if value and value.strip()
    }


def _ontology_mapping_schema(project_id, patch, base, published) -> _SchemaIndex | None:
    if published is not None and any(
        entry.get("maps_to")
        for slug in patch.get("concepts", {})
        for entry in (
            patch["concepts"][slug],
            published.get(slug, {}),
            base.get("concepts", {}).get(slug, {}),
        )
    ):
        return _current_schema_index(project_id)[0]
    return None


def _mapping_targets(
    schema: _SchemaIndex | None, refs: set[str]
) -> set[tuple[str, ...]] | None:
    if not refs:
        return set()
    if schema is None:
        return None
    targets: set[tuple[str, ...]] = set()
    for ref in refs:
        parsed = proposal_suppression.concept_mapping_target(ref)
        if parsed is None:
            return None
        kind, catalog, _, _, _ = parsed
        table_parts = ref.partition(":")[2].split(".")
        field = table_parts.pop() if kind == "field" else None
        database, table = table_parts[-2:]
        matches = [
            key
            for key in schema.by_db_table.get((database, table), ())
            if (catalog is None or key[0].casefold() == catalog)
            and (field is None or field in schema.tables[key])
        ]
        if len(matches) != 1:
            return None
        if ref != f"{kind}:" + ".".join(part for part in (*matches[0], field) if part):
            return None
        targets.add((kind, *matches[0], field or ""))
    return targets


def _pure_ontology_addition(
    patch: dict[str, Any],
    base: dict[str, Any],
    published: dict[str, dict[str, Any]] | None,
    schema: _SchemaIndex | None,
) -> bool:
    # Target provenance × operation (after L1, cooldown, project switch/freeze).
    #                         Create     Append synonym/mapping     Edit/remove
    # Markdown                manual     manual                     manual
    # Other/override          auto*      auto*                      manual
    # Unknown effective state manual     manual                     manual
    # * Only for an unambiguous ontology delta within quota. Semantic metrics,
    # relationships, documents, and other overrides always use human approval.
    if published is None:
        return False
    effective = {slug: dict(entry) for slug, entry in published.items()}
    for slug, entry in base.get("concepts", {}).items():
        effective.setdefault(slug, {}).update(entry)
    merged = dict(effective)
    has_addition = False
    for slug, delta in patch["concepts"].items():
        before = effective.get(slug)
        if before is None:
            if not delta.get("name"):
                return False
            merged[slug] = delta
            has_addition = True
            continue
        if _markdown_origin(before):
            return False
        if not before.get("name") and not delta.get("name"):
            return False
        for key, value in delta.items():
            previous = before.get(key)
            if key in {"synonyms", "maps_to"}:
                remaining = iter(value)
                if any(
                    not any(old == item for item in remaining)
                    for old in (previous or ())
                ):
                    return False
                has_addition |= any(item not in (previous or ()) for item in value)
            elif key == "references":
                # Published references are edges. Do not replace them automatically.
                if value != previous:
                    return False
            elif value != previous:
                return False
        merged[slug] = {**before, **delta}

    terms_by_slug = {
        slug: _concept_terms(slug, entry) for slug, entry in merged.items()
    }
    for slug in patch["concepts"]:
        entry = merged[slug]
        if any(
            terms_by_slug[slug] & terms
            for other, terms in terms_by_slug.items()
            if other != slug
        ):
            return False
        refs = [mapping["ref"] for mapping in entry.get("maps_to") or ()]
        targets = _mapping_targets(schema, set(refs))
        if targets is None or len(targets) > 1 or len(refs) != len(set(refs)):
            return False
    return has_addition


@dataclass(frozen=True)
class AutoApplyDecision:
    row: int
    action: Literal["auto", "manual", "needs_review", "reject"]
    reason: str

    def as_dict(self) -> dict:
        return {"row": self.row, "action": self.action, "reason": self.reason}


def decide_auto_apply(
    *,
    red_line: bool = False,
    blocked: str | None = None,
    addition: bool = False,
    credibility: str | None = None,
    machine_checked: bool = False,
    assertions_preserved: bool = False,
    behavior_unchanged: bool = False,
    behavior_assessed: bool = False,
    sql_rewrite: bool = False,
    regression_passed: bool = False,
    gates: Mapping[str, Any] | None = None,
) -> AutoApplyDecision:
    if gates is not None and not deterministic_gates.hard_gates_passed(gates):
        return AutoApplyDecision(0, "reject", "hard_gate_failed")
    if red_line:
        return AutoApplyDecision(1, "reject", "red_line")
    if blocked or credibility in {"stale", "conflicted"}:
        return AutoApplyDecision(2, "needs_review", blocked or credibility)
    if addition and machine_checked:
        return AutoApplyDecision(3, "auto", "validated_addition")
    if credibility == "inferred":
        return AutoApplyDecision(4, "manual", "inferred_edit")
    if credibility == "verified" and not sql_rewrite:
        checked = machine_checked and assertions_preserved
        if behavior_unchanged:
            return AutoApplyDecision(
                5, "auto" if checked else "manual", "unchanged_behavior"
            )
        return AutoApplyDecision(
            6, "auto" if checked and behavior_assessed else "manual", "changed_behavior"
        )
    if sql_rewrite:
        return AutoApplyDecision(
            7,
            "auto" if machine_checked and regression_passed else "manual",
            "metric_regression",
        )
    return AutoApplyDecision(8, "manual", "no_auto_rule")


def _override_keys(patch: Mapping | None) -> set[tuple[str, str]]:
    return {
        (section, key)
        for section in ("concepts", "metrics", "relationships", "tables", "fields")
        for key in (patch or {}).get(section, {})
    }


def _review_state(report: Mapping, now: datetime) -> ReviewState:
    state = ReviewState.model_validate(report.get("auto_review", {}))
    if state.review_deadline is not None and state.review_deadline <= now:
        return ReviewState()
    return state


def _make_unpublished_lock(report, commit):
    refs = [
        {key: revision[key] for key in ("section", "key", "rev")}
        for revision in report.get("revisions", ())
        if not revision.get("generation")
    ]
    if refs:
        report["unpublished_lock_initialized"] = True
        report["unpublished_lock"] = {
            "revision_refs": refs,
            "commit": commit,
            "candidate_builds": [],
        }


def _unpublished_lock(row, report):
    # Upgrade pre-#768 proposals as they encounter a submission or a build.
    if (
        "unpublished_lock" not in report
        and not report.get("unpublished_lock_initialized")
        and "auto_review_generation" not in report
        and row.approval_tier == "auto"
        and row.status in ("auto_applied", "reverting")
        and row.commit_sha
    ):
        _make_unpublished_lock(report, row.commit_sha)
        if "unpublished_lock" in report:
            row.gate_report = json.dumps(report, ensure_ascii=False)
    return report.get("unpublished_lock")


def _invalidate_unpublished_refs(db, row, report, head, commit, actor_id, *, reason):
    from .project_audit import record_project_audit

    lock = report["unpublished_lock"]
    applied = _parse_override_snapshot(row.patch, "提案后 YAML")
    removed = []
    remaining = []
    for ref in lock["revision_refs"]:
        section, key = ref["section"], ref["key"]
        same = _override_snapshot_value(head, section, key) == _override_snapshot_value(
            applied, section, key
        )
        (remaining if same else removed).append(ref)
    if removed:
        if remaining:
            lock["revision_refs"] = remaining
        else:
            del report["unpublished_lock"]
        report["unpublished_lock_initialized"] = True
        row.gate_report = json.dumps(report, ensure_ascii=False)
        actor = db.get(User, actor_id)
        record_project_audit(
            db,
            project_id=row.project_id,
            actor_id=actor_id,
            actor_name=actor.name if actor is not None else actor_id,
            action="migration_unpublished_revisions_invalidated",
            detail={
                "proposal_id": row.id,
                "commit": commit,
                "reason": reason,
                "released": removed,
            },
        )
    return remaining


def _revision_lock_rows(db, project_id):
    return db.scalars(
        select(CorrectionProposal)
        .filter_by(project_id=project_id, approval_tier="auto")
        .where(CorrectionProposal.status.in_(("auto_applied", "reverting", "reverted")))
    )


def _reconcile_unpublished_locks(
    db, project_id, root, commit, actor_id, *, withdrawn_id=None
):
    head = None
    for row in _revision_lock_rows(db, project_id):
        if (
            not row.source_directory
            or Path(row.source_directory).expanduser().resolve() != root
        ):
            continue
        report = json.loads(row.gate_report or "{}")
        if _unpublished_lock(row, report):
            if head is None:
                head = read_model_overrides_at(root, commit)
            _invalidate_unpublished_refs(
                db,
                row,
                report,
                head,
                commit,
                actor_id,
                reason="withdrawn" if row.id == withdrawn_id else "head_overwritten",
            )


def reconcile_uploaded_revision_locks(project_id, root, commit, actor_id):
    """Reconcile against the committed upload while the source lock is held."""
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        _reconcile_unpublished_locks(db, project_id, root, commit, actor_id)


def _overlapping_auto_review(
    db, project_id, patch, *, source_directory, actor_id, excluding=None
) -> bool:
    keys = _override_keys(patch)
    now = datetime.now(UTC)
    if not keys:
        return False
    rows = db.query(CorrectionProposal).filter_by(
        project_id=project_id, approval_tier="auto"
    )
    root = Path(source_directory).expanduser().resolve()
    head = None
    for row in rows.filter(
        CorrectionProposal.status.in_(
            ("pending", "applying", "auto_applied", "reverting", "reverted")
        )
    ):
        if row.id == excluding or not keys.intersection(
            _override_keys(json.loads(row.structured_patch or "{}"))
        ):
            continue
        report = json.loads(row.gate_report or "{}")
        if "auto_apply_decision" not in report:
            continue
        # Concurrent submissions also share the pre-commit auto-approval reservation.
        if row.status in ("pending", "applying"):
            return True
        lock = (
            _unpublished_lock(row, report)
            if row.source_directory
            and Path(row.source_directory).expanduser().resolve() == root
            else None
        )
        if lock and any(
            (ref["section"], ref["key"]) in keys for ref in lock["revision_refs"]
        ):
            if head is None:
                commit = git(root, "rev-parse", "HEAD").decode().strip()
                head = read_model_overrides_at(root, commit)
            remaining = _invalidate_unpublished_refs(
                db, row, report, head, commit, actor_id, reason="head_overwritten"
            )
            if any((ref["section"], ref["key"]) in keys for ref in remaining):
                return True
        if _review_state(report, now).write_locked and any(
            revision["generation"] and (revision["section"], revision["key"]) in keys
            for revision in report.get("revisions", ())
        ):
            return True
    return False


def auto_review_revisions(records) -> dict[str, str]:
    return {
        item["id"]: item["rev"]
        for record in records
        if record.kind in {"concept", "metric_definition"}
        for item in entries_from_data(record.data)
        if item.get("rev")
    }


def _revision_in_snapshot(ref, revisions):
    return (
        revisions.get(override_entry_path(ref["section"], ref["key"]).stem)
        == ref["rev"]
    )


def record_candidate_revision_locks(db, build):
    published = build.pending_auto_reviews
    if not published:
        return
    for row in _revision_lock_rows(db, build.project_id):
        report = json.loads(row.gate_report or "{}")
        lock = _unpublished_lock(row, report)
        if lock and any(
            _revision_in_snapshot(ref, published) for ref in lock["revision_refs"]
        ):
            candidates = lock["candidate_builds"]
            if build.id not in candidates:
                candidates.append(build.id)
                row.gate_report = json.dumps(report, ensure_ascii=False)


def publish_auto_reviews(
    db, build, generation: str, switched_at: datetime, published: Mapping[str, str]
) -> None:
    """Start review for revisions served by the snapshot that is switching in."""
    rows = db.scalars(
        select(CorrectionProposal)
        .filter_by(project_id=build.project_id, approval_tier="auto")
        .where(CorrectionProposal.status.in_(("auto_applied", "reverted")))
    )
    for row in rows:
        report = json.loads(row.gate_report or "{}")
        if "auto_apply_decision" not in report:
            continue
        _unpublished_lock(row, report)
        revisions = report.get("revisions") or ()
        observed = []
        superseded = False
        for revision in revisions:
            entry_id = override_entry_path(revision["section"], revision["key"]).stem
            if entry_id in published:
                if published[entry_id] == revision["rev"]:
                    observed.append(revision)
                else:
                    superseded = True
        if row.status == "reverted":
            if (
                not observed
                and "auto_review_generation" in report
                and "rollback_generation" not in report
            ):
                report["auto_review_closed"] = report["auto_review"]
                report["auto_review"] = ReviewState().model_dump(mode="json")
                report["rollback_generation"] = generation
                row.gate_report = json.dumps(report, ensure_ascii=False)
            continue
        if "auto_review_generation" in report:
            newly_observed = [
                revision for revision in observed if not revision.get("generation")
            ]
            if newly_observed:
                for revision in newly_observed:
                    revision["generation"] = generation
                row.gate_report = json.dumps(report, ensure_ascii=False)
            continue
        if not observed:
            if superseded:
                report["auto_review"] = ReviewState().model_dump(mode="json")
                row.gate_report = json.dumps(report, ensure_ascii=False)
            continue
        report["auto_review"] = ReviewState(
            status="pending_review",
            review_started_at=switched_at,
            review_deadline=switched_at + timedelta(days=7),
            write_locked=True,
        ).model_dump(mode="json")
        report["auto_review_generation"] = generation
        for revision in observed:
            revision["generation"] = generation
        row.gate_report = json.dumps(report, ensure_ascii=False)


def release_published_revision_locks(db, build, published, actor_id):
    """Remove published refs from the proposal-level lock shared with #768.

    Each revision_refs entry uses the section, key and rev of a gate_report
    revision. Keep the lock while any of its revisions is still unpublished.
    """
    _settle_candidate_locks(db, build, actor_id, published=published)


def discard_candidate_locks(db, build, actor_id):
    """Remove the discarded build's membership while keeping its revision locks."""
    _settle_candidate_locks(db, build, actor_id, published={})


def _settle_candidate_locks(db, build, actor_id, *, published):
    from .project_audit import record_project_audit

    actor = db.get(User, actor_id)
    for row in db.scalars(
        select(CorrectionProposal)
        .filter_by(project_id=build.project_id, approval_tier="auto")
        .where(CorrectionProposal.gate_report.contains('"unpublished_lock"'))
    ):
        report = json.loads(row.gate_report)
        lock = report.get("unpublished_lock")
        if not lock:
            continue
        refs = lock["revision_refs"]
        remaining = [ref for ref in refs if not _revision_in_snapshot(ref, published)]
        candidates = lock.get("candidate_builds", [])
        if len(remaining) == len(refs) and build.id not in candidates:
            continue
        if refs and not remaining:
            del report["unpublished_lock"]
            report["unpublished_lock_initialized"] = True
        else:
            lock["revision_refs"] = remaining
            lock["candidate_builds"] = [
                candidate for candidate in candidates if candidate != build.id
            ]
        row.gate_report = json.dumps(report, ensure_ascii=False)
        if len(remaining) != len(refs):
            record_project_audit(
                db,
                project_id=build.project_id,
                actor_id=actor_id,
                actor_name=actor.name if actor is not None else actor_id,
                action="migration_unpublished_revisions_published",
                detail={
                    "proposal_id": row.id,
                    "build_id": build.id,
                    "generation": build.generation,
                    "released": [ref for ref in refs if ref not in remaining],
                },
            )


def _proposal_categories(project_id: str, report: Mapping) -> set[str]:
    evidence = report.get("evidence", {}).get("trigger_evidence", {})
    refs = [evidence.get(key) for key in ("doc_ref", "chunk_ref", "document_ref")]
    refs.extend(report.get("document_refs") or ())
    categories = set(report.get("admission_categories") or ())
    for ref in refs:
        if not isinstance(ref, str) or not ref.startswith("document:"):
            continue
        path = unquote(ref.removeprefix("document:").split("#", 1)[0])
        # References are relative to the project's Markdown root.
        path = f"{markdown_root_for_project(project_id)}/{path}"
        try:
            category = category_for_path(project_id, path)
        except ValueError:
            continue
        if category:
            categories.add(category)
    return categories


def _read_admission_blockers(project, report: dict) -> None:
    from .coverage import read_report

    categories = _proposal_categories(project.project_id, report)
    if not categories:
        return
    blockers = set(report.get("admission_blockers") or ())
    try:
        coverage = read_report(project, None)
    except (KeyError, knowledge.StorageUnavailable, OSError, RuntimeError, ValueError):
        blockers.add("coverage_unavailable")
    else:
        for category in categories:
            health = coverage.categories.get(category)
            if health is None:
                blockers.add("coverage_unavailable")
            else:
                blockers.update(health.admission_blockers)
                if health.health.drifted_sections:
                    blockers.add("drifted_evidence")
    report["admission_blockers"] = sorted(blockers)


def _bind_candidate_assessment(project, patch, base, report: dict) -> None:
    """Verify that the paired release report evaluated this metric patch."""
    assessment = report.get("auto_apply_assessment")
    if not isinstance(assessment, dict) or not patch or not patch.get("metrics"):
        return
    assessment = dict(assessment)
    report["auto_apply_assessment"] = assessment
    assessment.pop("candidate_regression_passed", None)
    paired = assessment.pop("paired_report", None)
    if not isinstance(paired, dict):
        return
    release = paired.get("release_gate") or {}
    evidence = paired.get("evidence") or {}
    candidate = evidence.get("candidate_generation")
    if (
        release.get("passed") is not True
        or release.get("source") != "candidate_double_read"
        or release.get("blockers") != []
        or evidence.get("baseline_generation") != project.generation
        or not isinstance(candidate, str)
        or not candidate
        or candidate == project.generation
        or (paired.get("metadata") or {}).get("project") != project.project_id
    ):
        return
    root = project_context.candidate_generations_dir(project.project_id)
    try:
        source = safe(root, relative(f"{candidate}/source"))
        candidate_doc, _ = load_overrides_file(source)
        expected = merge_overrides_doc(base, patch)
        for section, key in _override_keys(patch):
            if strip_review_metadata(
                candidate_doc[section][key]
            ) != strip_review_metadata(expected[section][key]):
                return
    except (OSError, KeyError, ValueError):
        return
    assessment["candidate_generation"] = candidate
    assessment["candidate_regression_passed"] = True


def _auto_decision(db, project_id, kind, patch, base, published, schema, report):
    hard_gates = report.get("hard_gates")
    if hard_gates is not None and not deterministic_gates.hard_gates_passed(hard_gates):
        return decide_auto_apply(gates=hard_gates)
    keys = _override_keys(patch)
    categories = _proposal_categories(project_id, report)
    blocked = None
    if report.get("admission_blockers"):
        blocked = "admission_blockers"
    if categories:
        try:
            freezes = load_category_freezes(db, project_id, operation="auto_apply")
            if categories.intersection(freezes.categories):
                blocked = "category_write_locked"
        except CategoryFreezeRecordError:
            blocked = "category_write_locked"
    if (
        not patch
        or kind != "override"
        or not keys
        or any(section not in {"concepts", "metrics"} for section, _ in keys)
    ):
        return decide_auto_apply(blocked=blocked, gates=hard_gates)
    red_line = False
    markdown_definition = False
    addition = _ontology_patch(kind, patch) and _pure_ontology_addition(
        patch, base, published, schema
    )
    verified = True
    has_existing = False
    inferred = False
    assertions_preserved = True
    behavior_unchanged = True
    sql_rewrite = False
    for section, key in keys:
        entry = patch[section][key]
        before = base.get(section, {}).get(key)
        if section == "concepts" and published is not None:
            before = {**published.get(key, {}), **(before or {})} or None
        ref = f"concept:{key}" if section == "concepts" else override_metric_ref(key)
        health = db.get(EntityHealthStatus, (project_id, ref))
        if health is not None and health.status != "active":
            blocked = "dependency_or_evidence"
        if before is None:
            verified = False
            continue
        if (
            section == "concepts"
            and "maps_to" in entry
            and any(
                old.get("ref") not in {item.get("ref") for item in entry["maps_to"]}
                for old in before.get("maps_to") or ()
            )
        ):
            blocked = "mapping_rebind"
        has_existing = True
        markdown_definition |= _markdown_origin(before)
        state = before.get("state") or before.get("state_json") or {}
        if isinstance(state, str):
            state = json.loads(state)
        credibility = state.get("credibility")
        if credibility in {"stale", "conflicted"}:
            blocked = credibility
        if state.get("lifecycle") in {"suppressed", "retired"}:
            blocked = "inactive_definition"
        verified &= credibility == "verified" or before.get("verified_by_human") is True
        inferred |= (
            credibility == "inferred" or before.get("verified_by_human") is False
        )
        if section == "metrics":
            sql_rewrite |= any(
                field in entry and entry[field] != before.get(field)
                for field in ("expression", "dialect")
            )
            # Metrics replace the complete entry. An omission can relax a
            # constraint just as much as an explicit deletion.
            red_line |= any(
                any(
                    item not in (entry.get(field) or ())
                    for item in before.get(field) or ()
                )
                for field in ("filters", "constraints")
            )
            red_line |= any(
                before.get(field) and before[field] != entry.get(field)
                for field in (
                    "instructions",
                    "grain",
                    "concept_ref",
                    "table",
                    "tables",
                    "dependencies",
                )
            )
        else:
            assertions_preserved &= all(
                field not in entry
                or all(item in (entry[field] or ()) for item in before.get(field) or ())
                for field in ("synonyms", "maps_to", "references", "assertions")
            )
        behavior_unchanged &= all(
            field in {"description", "comment"} or value == before.get(field)
            for field, value in strip_review_metadata(entry).items()
        )

    # Only server-produced assessment evidence is accepted here. Submission
    # evidence and eval_candidate are user inputs and cannot waive these gates.
    proof = report.get("auto_apply_assessment") or {}
    generation = _published_generation(db, project_id)
    proof_matches = (
        isinstance(proof, dict)
        and proof.get("definition_digest")
        == _definition_digest(generation, "", patch, base)
        and proof.get("patch_sha256")
        == hashlib.sha256(
            json.dumps(patch, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
    )
    if markdown_definition:
        return decide_auto_apply(red_line=red_line, blocked=blocked, gates=hard_gates)
    candidate = None
    if proof_matches and isinstance(proof.get("candidate_generation"), str):
        candidate = db.get(KnowledgeGeneration, proof["candidate_generation"])
    return decide_auto_apply(
        red_line=red_line,
        blocked=blocked,
        addition=addition and not inferred and not verified,
        credibility="verified"
        if has_existing and verified
        else "inferred"
        if inferred
        else None,
        machine_checked=bool(report.get("passed"))
        and (
            addition
            or (
                published is not None
                and bool(patch.get("concepts"))
                and behavior_unchanged
            )
            or (proof_matches and proof.get("machine_checked") is True)
        ),
        assertions_preserved=assertions_preserved,
        behavior_unchanged=behavior_unchanged,
        behavior_assessed=addition
        or (proof_matches and proof.get("behavior_assessed") is True),
        sql_rewrite=sql_rewrite,
        regression_passed=(
            proof_matches
            and proof.get("candidate_regression_passed") is True
            and proof.get("constraints_preserved") is True
            and candidate is not None
            and candidate.project_id == project_id
            and candidate.build_id == 0
            and candidate.name != generation
        ),
        gates=hard_gates,
    )


def _record_auto_decision(report, proposal_id, target, patch, decision):
    report["auto_apply_decision"] = decision.as_dict()
    candidate_id = f"proposal:{proposal_id}"
    accepted = decision.action == "auto"
    report["adjudications"] = [
        Adjudication(
            fact_ref=bounded_ref(ref),
            attribute="$entry",
            candidates=[Candidate(id=candidate_id, value=value)],
            winners=[candidate_id] if accepted else [],
            rejected_reasons={} if accepted else {candidate_id: decision.reason},
            build_id=None,
            stage="approval",
        ).model_dump(mode="json")
        for ref, value in (
            [
                (
                    key
                    if section in {"tables", "fields", "relationships"}
                    else override_metric_ref(key)
                    if section == "metrics"
                    else f"concept:{key}",
                    patch[section][key],
                )
                for section, key in sorted(_override_keys(patch))
            ]
            or [(target, None)]
        )
    ]


def _ontology_route_enabled(db, project_id: str) -> bool:
    return not project_context.project_is_frozen(
        project_id, db
    ) and project_context.ontology_auto_apply_enabled(db, project_id)


def _within_ontology_quota(
    db,
    project_id: str,
    source: ProposalSource,
    evidence: Mapping[str, Any],
    patch: Mapping[str, Any],
) -> bool:
    limit = effective_auto_apply_limit(db, project_id)
    # Keep ADR-0015 concept accounting independent of T19 metric rewrites.
    counts = {
        section: len(patch[section])
        for section in ("concepts", "metrics")
        if patch.get(section)
    }
    if any(count > limit for count in counts.values()):
        return False
    run_key = {"discovery": "discovery_run_id", "evolution": "evolution_run_id"}.get(
        source
    )
    run_id = evidence.get(run_key) if run_key else None
    reserved = db.query(CorrectionProposal).filter_by(
        project_id=project_id, approval_tier="auto"
    )
    report = CorrectionProposal.gate_report
    safe_report = case((func.json_valid(report), report), else_="{}")
    if isinstance(run_id, str) and run_id:
        reserved = reserved.filter(
            CorrectionProposal.source == source,
            func.json_extract(safe_report, f"$.evidence.trigger_evidence.{run_key}")
            == run_id,
        )
    else:
        proposal = CorrectionProposal
        applied_on = func.date(
            func.coalesce(
                func.json_extract(safe_report, "$.auto_applied_at"), proposal.created_at
            )
        )
        reserved = reserved.filter(
            or_(
                proposal.status.in_(("pending", "applying")),
                and_(
                    or_(
                        proposal.auto_applied.is_(True),
                        proposal.approval_origin == "auto_l1",
                    ),
                    applied_on == datetime.now(UTC).date().isoformat(),
                ),
            )
        )
    patches = reserved.with_entities(CorrectionProposal.structured_patch)
    for (stored_patch,) in patches:
        if stored_patch is None:
            continue  # Legacy unstructured corrections have no concept entries.
        try:
            previous = json.loads(stored_patch)
        except (TypeError, ValueError):
            return False
        if not isinstance(previous, dict):
            return False
        for section, consumed in counts.items():
            entries = previous.get(section, {})
            if not isinstance(entries, dict):
                return False
            counts[section] = consumed + len(entries)
            if counts[section] > limit:
                return False
    return True


def _split_correction_inputs(
    kind: TargetKind, target: str, patch_text: str, patch: dict[str, Any] | None
) -> list[tuple[str, str, dict[str, Any] | None]]:
    original = [(target, patch_text, patch)]
    if (
        kind != "override"
        or not patch
        or not patch.get("concepts")
        or _ontology_patch(kind, patch)
    ):
        return original
    try:
        normalized = normalize_structured_patch(patch)
    except ValueError:
        # Keep the invalid original intact for L1 schema validation.
        return original
    ontology = {"version": 1, "concepts": normalized["concepts"]}
    remaining = {**normalized, "concepts": {}}
    ordered = (
        (ontology, remaining)
        if target.startswith("concept:")
        else (remaining, ontology)
    )
    result: list[tuple[str, str, dict[str, Any] | None]] = []
    for part in ordered:
        part_target = _derive_override_target(part)
        assert part_target is not None
        result.append((part_target, dump_overrides_yaml(part), part))
    return result


def _submission_gate_payload(
    report: GateReport,
    extra: dict[str, Any] | None,
    eval_candidate: dict[str, Any] | None,
) -> dict[str, Any]:
    payload = report.to_dict()
    for key, value in (extra or {}).items():
        if key in {"checks", "errors"} and isinstance(value, list):
            payload[key] = [*payload.get(key, []), *value]
        elif key != "passed":
            payload[key] = value
    cleaned = {
        key: value for key, value in (eval_candidate or {}).items() if value is not None
    }
    if cleaned:
        payload["eval_candidate"] = cleaned
    return payload


def _feedback_withdrawal_allows_retry(
    project_id: str,
    requester_id: str,
    conversation_id: str | None,
    evidence: Mapping[str, Any],
) -> bool:
    """A user withdrawing their own pending feedback may submit that turn again."""
    turn_id = evidence.get("turn_id")
    if conversation_id is None or not isinstance(turn_id, int):
        return False
    with sessions()() as db:
        rows = (
            db.query(CorrectionProposal)
            .filter_by(
                project_id=project_id,
                conversation_id=conversation_id,
                source="feedback",
                status="rejected",
                reviewer_id=requester_id,
            )
            .all()
        )
        return any(
            proposal_suppression.trigger_evidence(row.gate_report).get("turn_id")
            == turn_id
            for row in rows
        )


# Discovery plan linkage is independent of correction batch and deletion handling.
def _published_generation(db, project_id: str) -> str:
    return project_context._read_settings(db, project_id).get(
        project_context.GENERATION_KEY, project_context.DEFAULT_PROJECT_ID
    )


def _definition_digest(
    generation: str,
    target: str,
    patch: Mapping[str, Any] | None,
    baseline: Mapping[str, Any] | str | None,
) -> dict[str, Any]:
    # A published generation identifies the immutable base definition. The
    # projection additionally captures writes not yet published by a build.
    values = (
        approval_definition(baseline, patch)
        if patch is not None and isinstance(baseline, Mapping)
        else [([target], baseline)]
    )
    encoded = json.dumps([generation, values], sort_keys=True, ensure_ascii=False)
    return {
        "generation": generation,
        "keys": [key for key, _ in values],
        "definition_hash": hashlib.sha256(encoded.encode()).hexdigest(),
    }


def _evidence_identity_value(
    evidence: Mapping[str, Any] | None, *keys: str
) -> str | None:
    """Return the first non-empty string identity value from proposal evidence."""
    if not isinstance(evidence, Mapping):
        return None
    for key in keys:
        value = evidence.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _append_evidence_to_patch(
    project: project_context.ProjectContext,
    base: Mapping[str, Any],
    patch: dict[str, Any] | None,
) -> dict[str, Any]:
    entries = [
        (section, slug, entry)
        for section, overrides in (patch or {}).items()
        if isinstance(overrides, dict)
        for slug, entry in overrides.items()
    ]
    if len(entries) != 1:
        raise ValueError("append_evidence requires one concept or metric override")
    section, slug, entry = entries[0]
    if section not in {"concepts", "metrics"} or len(entry.get("evidence", [])) != 1:
        raise ValueError("append_evidence requires exactly one evidence declaration")
    declaration = entry["evidence"][0]
    previous = base[section].get(slug, {}).get("evidence")
    if previous is None:
        previous = []
        if project_context.generation_is_built(project.project_id, project.generation):
            try:
                rows = knowledge.execute(
                    knowledge.read_graph(project.values),
                    """
                    MATCH (owner:SDAEntity {generation:$generation, ref:$ref})
                          -[:HAS_EVIDENCE]->(e:SDAEvidence {
                              generation:$generation, project_id:$project_id
                          })
                    RETURN e{.attribute, .doc_ref, .section_ref, .section_path,
                             .line_start, .line_end, .anchor_sha256} AS declaration
                    ORDER BY e.ref
                    """,
                    {
                        "generation": project.generation,
                        "project_id": project.project_id,
                        "ref": f"{section[:-1]}:{slug}",
                    },
                )
            except (
                KeyError,
                knowledge.StorageUnavailable,
                OSError,
                RuntimeError,
            ) as exc:
                raise ValueError("Cannot read published evidence for append") from exc
            previous = [
                {
                    key: value
                    for key, value in row["declaration"].items()
                    if value is not None
                }
                for row in rows
            ]

    def identity(item):
        return (item["attribute"], item["doc_ref"], item.get("section_ref"))

    if any(identity(item) == identity(declaration) for item in previous):
        raise ValueError("Evidence declaration already exists")
    return {section: {slug: {**entry, "evidence": [*previous, declaration]}}}


def propose_in_project(
    project_id: str,
    target: Text,
    patch: str = "",
    reason: Text = "",
    *,
    source: ProposalSource = "mcp",
    target_kind: TargetKind | None = None,
    structured_patch: dict[str, Any] | str | None = None,
    conversation_id: str | None = None,
    eval_candidate: dict[str, Any] | None = None,
    extra_gate_report: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
    append_evidence: bool = False,
    proposal_id: str | None = None,
    plan_id: str | None = None,
    knowledge_gap_id: str | None = None,
) -> dict:
    """Propose replacement content, a new Markdown document, or a structured semantic override inside one project."""
    requester = current_requester()
    if plan_id is not None:
        with sessions()() as db:
            plan = db.get(DiscoveryPlan, plan_id)
            if source != "discovery" or plan is None or plan.project_id != project_id:
                raise ValueError("Discovery plan not found in project")
    if knowledge_gap_id is not None:
        with sessions()() as db:
            gap = db.get(KnowledgeGap, knowledge_gap_id)
            if gap is None or gap.project_id != project_id or gap.status != "confirmed":
                raise ValueError("Confirmed knowledge gap not found in project")
    resolved_conversation_id = (
        conversation_id if conversation_id is not None else current_conversation_id()
    )
    if resolved_conversation_id:
        _owned_conversation(resolved_conversation_id, requester.id)
        with sessions()() as db:
            conv = db.get(Conversation, resolved_conversation_id)
            if conv is None or conv.project_id != project_id:
                raise ValueError("Conversation not found in project")
    if not str(reason or "").strip():
        raise ValueError("Correction reason must not be blank")
    if source not in {"manual", "feedback", "mcp", "evolution", "discovery"}:
        raise ValueError(f"Unsupported correction source: {source}")
    if source == "evolution" and not _TRUSTED_EVOLUTION_SOURCE.get():
        raise ValueError(
            "Evolution proposals can only be submitted by the evolution runner"
        )
    if source == "discovery" and not _TRUSTED_DISCOVERY_SOURCE.get():
        raise ValueError(
            "Discovery proposals can only be submitted by the discovery runner"
        )
    if source == "feedback" and not _TRUSTED_FEEDBACK_SOURCE.get():
        raise ValueError(
            "Feedback proposals can only be submitted by the historical ticket curator"
        )

    parsed_patch = _parse_structured_patch_arg(structured_patch)
    if parsed_patch is not None:
        validate_review_metadata(parsed_patch)
    resolved_kind = _resolve_target_kind(target, target_kind, parsed_patch)
    patch_text = str(patch or "")

    values = _settings(project_id)
    project = project_context.from_values(values, project_id)

    if resolved_kind == "document":
        if not target.startswith("document:"):
            raise ValueError("Unsupported correction target")
        if not patch_text.strip():
            raise ValueError("Correction patch must not be blank")
    elif parsed_patch is None:
        if (
            resolved_kind == "ossie"
            and target.startswith("ossie:")
            and source == "evolution"
        ):
            if not patch_text.strip():
                raise ValueError("Correction patch must not be blank")
        elif target.startswith("concept:"):
            raise ValueError("Concept corrections require structured_patch")
        elif not target.startswith(("table:", "field:")):
            raise ValueError("Unsupported correction target")
        elif not patch_text.strip():
            raise ValueError("Correction patch must not be blank")

    original = ""
    doc_source_path: str | None = None
    is_new_file = False
    if parsed_patch is None:
        if (
            resolved_kind == "ossie"
            and target.startswith("ossie:")
            and source == "evolution"
        ):
            rel_ossie = str(relative(target[len("ossie:") :]))
            if not rel_ossie.startswith("ossie/") or not rel_ossie.endswith(
                (".yaml", ".yml")
            ):
                raise ValueError("Ossie target path must live under ossie/*.yaml")
            if project.source_directory_value:
                cand = Path(project.source_directory_value) / rel_ossie
                if cand.is_file():
                    original = cand.read_text(encoding="utf-8")
        else:
            try:
                known = (
                    knowledge.existing_refs([target])
                    if project_id == project_context.DEFAULT_PROJECT_ID
                    else knowledge.existing_refs([target], project_id)
                )
            except (KeyError, knowledge.StorageUnavailable, ValueError, RuntimeError):
                if source != "evolution" and resolved_kind != "document":
                    raise
                known = set()
            if target not in known:
                if resolved_kind == "document":
                    rel_doc = _validate_doc_relpath(target, project_id)
                    doc_source_path = rel_doc
                    if project.source_directory_value:
                        cand = safe(
                            Path(project.source_directory_value), relative(rel_doc)
                        )
                        if cand.is_file():
                            original = cand.read_text(encoding="utf-8")
                        else:
                            is_new_file = True
                    else:
                        is_new_file = True
                else:
                    raise ValueError(
                        "Target is not in the current knowledge generation"
                    )
            else:
                rows = knowledge.execute(
                    knowledge.read_graph(values),
                    "MATCH (n:SDAEntity {generation:$generation, ref:$ref}) RETURN properties(n) AS node",
                    {"generation": project.generation, "ref": target},
                )
                if len(rows) != 1:
                    raise ValueError("Correction target is ambiguous or missing")
                node = rows[0]["node"]
                if target.startswith("document:") and (
                    node.get("generated") or not node.get("source_file")
                ):
                    raise ValueError("Document has no editable source")
                doc_source_path = (
                    str(node.get("source_file"))
                    if target.startswith("document:") and node.get("source_file")
                    else None
                )
                original = node.get(
                    "content" if target.startswith("document:") else "comment", ""
                )
                if doc_source_path and project.source_directory_value:
                    cand = safe(
                        Path(project.source_directory_value), relative(doc_source_path)
                    )
                    if cand.is_file():
                        original = cand.read_text(encoding="utf-8")

    trace_ids = (evidence or {}).get("trace_ids")
    plugin = (evidence or {}).get("trace_source_plugin")
    evolution_idempotent = (
        source == "evolution"
        and proposal_id is None
        and bool(trace_ids)
        and bool(plugin)
        and (doc_source_path is not None or parsed_patch is not None)
    )
    if evolution_idempotent:
        assert isinstance(trace_ids, list) and isinstance(plugin, str)
        proposal_id = _evolution_queue_id(
            project_id,
            plugin,
            trace_ids,
            resolved_kind,
            doc_source_path or target,
            _changed_document_sections(original, patch_text)
            if doc_source_path is not None
            else parsed_patch,
        )
        existing = _enqueued_evolution_proposal(project_id, proposal_id)
        if existing is None and doc_source_path is not None:
            existing = _legacy_evolution_document(
                project_id, doc_source_path, plugin, trace_ids, patch_text
            )
        if existing is not None:
            return existing

    proposal_id = proposal_id or uuid.uuid4().hex
    base_doc: dict[str, Any] = {}
    if parsed_patch is not None and not project.source_directory_value:
        raise ValueError("Structured overrides require a configured source_directory")
    if resolved_kind != "document" and project.source_directory_value:
        src_root = Path(project.source_directory_value)
        override_original = override_snapshot(src_root)
        base_doc = _parse_override_snapshot(override_original, "当前语义覆盖")
        if parsed_patch is not None:
            original = override_original
    elif resolved_kind == "ossie":
        raise ValueError("Structured overrides require a configured source_directory")

    if append_evidence:
        if resolved_kind != "override":
            raise ValueError("append_evidence requires a structured override")
        parsed_patch = _append_evidence_to_patch(project, base_doc, parsed_patch)

    inputs = _split_correction_inputs(resolved_kind, target, patch_text, parsed_patch)
    rejected_parts: list[tuple[str, ValueError]] = []
    validated = []
    for index, (part_target, part_text, part_patch) in enumerate(inputs):
        gate_report = run_l1_gate(
            target=part_target,
            patch=part_text,
            reason=reason,
            structured_patch=part_patch,
            target_kind=resolved_kind,
            project_id=project_id,
            resolved_path=doc_source_path,
            is_new_file=is_new_file,
        )
        if not gate_report.passed:
            gate_report.checks.append(
                {
                    "name": "auto_apply_decision",
                    **decide_auto_apply(red_line=True).as_dict(),
                }
            )
            rejected_parts.append((part_target, GateValidationError(gate_report)))
            continue
        gate_payload = _submission_gate_payload(
            gate_report,
            extra_gate_report,
            None
            if len(inputs) > 1 and _ontology_patch(resolved_kind, part_patch)
            else eval_candidate,
        )
        part_id = proposal_id if index == 0 else _split_proposal_id(proposal_id)
        validated.append((part_id, part_target, part_text, part_patch, gate_payload))
    if not validated:
        raise rejected_parts[0][1]

    gate_extra = extra_gate_report or {}
    trigger_evidence: dict[str, Any] = {}
    if isinstance(evidence, dict):
        trigger_evidence.update(evidence)
    elif isinstance(gate_extra.get("discovery_evidence"), dict):
        trigger_evidence.update(gate_extra["discovery_evidence"])
    elif isinstance(gate_extra.get("provenance"), dict):
        trigger_evidence.update(gate_extra["provenance"])
    if knowledge_gap_id and "knowledge_gap_id" not in trigger_evidence:
        trigger_evidence["knowledge_gap_id"] = knowledge_gap_id
    if resolved_conversation_id and "conversation_id" not in trigger_evidence:
        trigger_evidence["conversation_id"] = resolved_conversation_id
    with sessions()() as db:
        document_auto_origin = any(
            _document_auto_origin_allowed(target, trigger_evidence, report)
            for _, _, _, part, report in validated
            if _ontology_patch(resolved_kind, part)
        )
        read_ontology = (
            any(_ontology_patch(resolved_kind, part) for _, _, _, part, _ in validated)
            and _ontology_route_enabled(db, project_id)
            and (
                _ontology_origin_allowed(target, trigger_evidence)
                or document_auto_origin
            )
        )
    published = _published_concepts(project_id) if read_ontology else None
    ontology = next(
        (
            part
            for _, _, _, part, _ in validated
            if _ontology_patch(resolved_kind, part)
        ),
        {},
    )
    schema = _ontology_mapping_schema(project_id, ontology, base_doc, published)

    parts = []
    for part_id, part_target, part_text, part, part_report in validated:
        if part is not None:
            part = normalize_structured_patch(part)
            if not part_text.strip():
                part_text = dump_overrides_yaml(part)
            repairing_dtb_baseline = False
            if part["metrics"]:
                baselines = dtb_metric_baselines(
                    Path(project.source_directory_value), project_id, part["metrics"]
                )
                part_report["dtb_metric_baselines"] = baselines
                provenance = part_report.get("provenance") or {}
                repairing_dtb_baseline = (
                    source == "evolution"
                    and provenance.get("dtb_baseline_repair") is True
                )
                if repairing_dtb_baseline and (
                    list(baselines.values()) != [provenance.get("dtb_baseline_hash")]
                ):
                    raise ValueError("DTB calculation changed since impact analysis")
            merged_doc = merge_overrides_doc(base_doc, part)
            part_diff = _unified_diff(
                OVERRIDE_RELATIVE_PATH, original, dump_overrides_yaml(merged_doc)
            )
            if (not part_diff or merged_doc == base_doc) and not repairing_dtb_baseline:
                rejected_parts.append(
                    (
                        part_target,
                        ValueError("Correction does not change model/overrides"),
                    )
                )
                continue
        elif is_new_file and doc_source_path:
            part_diff = unified_diff_text(
                doc_source_path, "", part_text, is_new_file=True
            )
        else:
            part_diff = _unified_diff(part_target, original, part_text)
            if not part_diff:
                rejected_parts.append(
                    (part_target, ValueError("Correction does not change the target"))
                )
                continue
            if resolved_kind in {"override", "ossie"}:
                part = legacy_target_to_patch(part_target, part_text)
        if not part_report.get("routing"):
            destination = "md" if resolved_kind == "document" else "ontology"
            part_report["routing"] = route_decision(
                "knowledge_gap" if knowledge_gap_id else source,
                "explicit_target",
                destination,
                reason,
            )
        part_report["evidence"] = {
            "source_type": source,
            "summary_reason": reason,
            "trigger_evidence": trigger_evidence,
        }
        if part is not None and _ontology_origin_allowed(part_target, trigger_evidence):
            part_report["document_refs"] = sorted(
                {
                    item["doc_ref"]
                    for section, key in _override_keys(part)
                    for item in part[section][key].get("evidence", ())
                    if isinstance(item.get("doc_ref"), str)
                }
            )
            _read_admission_blockers(project, part_report)
            _bind_candidate_assessment(project, part, base_doc, part_report)
        parts.append((part_id, part_target, part, part_text, part_diff, part_report))

    auto_ids: list[str] = []
    created_ids: list[str] = []
    review_conflicts: list[str] = []
    try:
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            if evolution_idempotent:
                existing = _enqueued_evolution_proposal(project_id, proposal_id)
                if existing is not None:
                    return existing
            if plan_id is not None:
                prior = db.get(CorrectionProposal, proposal_id)
                if (
                    prior is not None
                    and prior.project_id == project_id
                    and prior.plan_id == plan_id
                ):
                    return _already_enqueued(prior)
            upload_generation = trigger_evidence.get("upload_generation")
            if (
                upload_generation
                and source == "discovery"
                and not project_context._generation_is_readable(
                    db, project_id, upload_generation, allow_candidate=False
                )
            ):
                raise ValueError("Published generation unavailable")
            author = _token_name(db, requester.id)
            for part_id, part_target, part, part_text, part_diff, part_report in parts:
                decision = _auto_decision(
                    db,
                    project_id,
                    resolved_kind,
                    part,
                    base_doc,
                    published,
                    schema,
                    part_report,
                )
                if (
                    decision.action == "auto"
                    and _published_generation(db, project_id) != project.generation
                ):
                    decision = decide_auto_apply(blocked="generation_changed")
                document_auto = _document_auto_origin_allowed(
                    part_target, trigger_evidence, part_report
                )
                auto_allowed = (
                    decision.action == "auto"
                    and knowledge_gap_id is None
                    and (plan_id is None or document_auto)
                    and _ontology_route_enabled(db, project_id)
                    and (
                        _ontology_origin_allowed(part_target, trigger_evidence)
                        or document_auto
                    )
                )
                if (
                    decision.action == "reject"
                    and decision.reason == "hard_gate_failed"
                ):
                    rejected_parts.append((part_target, ValueError(decision.reason)))
                    continue
                window_conflict = auto_allowed and _overlapping_auto_review(
                    db,
                    project_id,
                    part,
                    source_directory=project.source_directory_value,
                    actor_id=requester.id,
                )
                if window_conflict:
                    conflict_report = CorrectionProposal.gate_report
                    safe_report = case(
                        (func.json_valid(conflict_report), conflict_report), else_="{}"
                    )
                    prior = db.scalar(
                        select(CorrectionProposal.id)
                        .filter_by(
                            project_id=project_id,
                            owner_id=requester.id,
                            target=part_target,
                            status="needs_review",
                        )
                        .where(
                            CorrectionProposal.structured_patch
                            == json.dumps(part, ensure_ascii=False),
                            func.json_extract(
                                safe_report, "$.auto_apply_decision.reason"
                            )
                            == "review_window_conflict",
                        )
                        .order_by(CorrectionProposal.created_at.desc())
                        .limit(1)
                    )
                    if prior is not None:
                        review_conflicts.append(prior)
                        continue
                    decision = decide_auto_apply(blocked="review_window_conflict")
                if part is not None and resolved_kind == "override":
                    blocker = correction_retry_blocker(
                        db, project_id, part, trigger_evidence
                    )
                    if blocker is not None and not window_conflict:
                        rejected_parts.append(
                            (
                                part_target,
                                ValueError(
                                    f"Correction duplicates or is in cooldown from proposal {blocker}"
                                ),
                            )
                        )
                        continue
                elif resolved_kind == "document" and not (
                    source == "feedback"
                    and _feedback_withdrawal_allows_retry(
                        project_id,
                        requester.id,
                        resolved_conversation_id,
                        trigger_evidence,
                    )
                ):
                    duplicate = check_duplicate_candidate(
                        project_id,
                        target=part_target,
                        target_kind=resolved_kind,
                        resolved_path=doc_source_path or "",
                        patch=part_text,
                        structured_patch=None,
                        reason=reason,
                        original=original,
                        is_new_file=is_new_file,
                        raw_evidence=trigger_evidence,
                    )
                    if duplicate.is_duplicate:
                        rejected_parts.append(
                            (
                                part_target,
                                ValueError(duplicate.reason or "Duplicate correction"),
                            )
                        )
                        continue
                batch_id = None
                if auto_allowed and not window_conflict:
                    if not _within_ontology_quota(
                        db, project_id, source, trigger_evidence, part
                    ):
                        decision = AutoApplyDecision(
                            decision.row, "manual", "batch_quota"
                        )
                elif decision.action == "auto":
                    decision = AutoApplyDecision(
                        decision.row, "manual", "approval_policy"
                    )
                _record_auto_decision(part_report, part_id, part_target, part, decision)
                if decision.action == "auto" and (
                    part_report.get("change_gate") or {}
                ).get("delayed"):
                    # High-impact changes (metric expression, deprecation,
                    # oversized diffs) are written to overrides but do not wake
                    # an immediate build.  The existing 7-day review window is
                    # opened now so the change can be withdrawn before the next
                    # build publishes it.
                    opened_at = datetime.now(UTC)
                    part_report["auto_review"] = ReviewState(
                        status="pending_review",
                        review_started_at=opened_at,
                        review_deadline=opened_at + AUTO_REVIEW_WINDOW,
                        write_locked=True,
                    ).model_dump(mode="json")
                    part_report["build_deferred"] = True
                if window_conflict:
                    review_conflicts.append(part_id)
                if decision.action == "auto":
                    author = _validate_git_author(author)
                    batch_id = auto_build.reserve_correction_batch(
                        db, project_id, author
                    )
                    auto_ids.append(part_id)
                if part is not None and project.source_directory_value:
                    digest_base = base_doc
                elif part is not None:
                    override = db.get(MetadataOverride, (project_id, part_target))
                    digest_base = override.comment if override is not None else None
                else:
                    digest_base = original
                row = CorrectionProposal(
                    id=part_id,
                    expected_digest=_definition_digest(
                        plan.generation if plan_id is not None else project.generation,
                        doc_source_path or part_target,
                        part,
                        digest_base,
                    ),
                    project_id=project_id,
                    source_directory=project.source_directory_value,
                    owner_id=requester.id,
                    conversation_id=resolved_conversation_id,
                    knowledge_gap_id=knowledge_gap_id,
                    doc_ref=_evidence_identity_value(
                        trigger_evidence, "doc_ref", "document_ref"
                    ),
                    section_ref=_evidence_identity_value(
                        trigger_evidence, "section_ref"
                    ),
                    target_key=part_target,
                    target=part_target,
                    patch=part_text,
                    original_patch=part_text,
                    original=original,
                    diff=part_diff,
                    reason=reason,
                    status="needs_review"
                    if decision.action == "needs_review"
                    else "pending",
                    approval_tier="auto" if batch_id else "manual",
                    batch_id=batch_id,
                    plan_id=plan_id,
                    source=source,
                    target_kind=resolved_kind,
                    source_path=(
                        doc_source_path
                        if resolved_kind == "document"
                        else (
                            OVERRIDE_RELATIVE_PATH
                            if resolved_kind == "override"
                            and project.source_directory_value
                            else None
                        )
                    ),
                    structured_patch=(
                        json.dumps(part, ensure_ascii=False)
                        if part is not None
                        else None
                    ),
                    gate_report=json.dumps(part_report, ensure_ascii=False),
                )
                db.add(row)
                created_ids.append(part_id)
    except IntegrityError:
        if evolution_idempotent:
            existing = _enqueued_evolution_proposal(project_id, proposal_id)
            if existing is not None:
                return existing
        raise

    if not created_ids and not review_conflicts:
        if evolution_idempotent:
            existing = _enqueued_evolution_proposal(project_id, proposal_id)
            if existing is not None:
                return existing
        raise rejected_parts[0][1]
    for auto_id in auto_ids:
        _apply_auto_proposal(auto_id, author)
    if review_conflicts:
        raise HTTPException(
            409,
            detail={
                "code": "review_window_conflict",
                "proposal_ids": review_conflicts,
                "other_proposal_ids": [
                    item for item in created_ids if item not in review_conflicts
                ],
                "suggested_action": "manual_review",
            },
        )
    with sessions()() as db:
        view = ProposalView.model_validate(db.get(CorrectionProposal, created_ids[0]))
        result = _submission_result(db, view)
    if rejected_parts:
        result["rejected_parts"] = [
            {"target": rejected_target, "detail": str(error)}
            for rejected_target, error in rejected_parts
        ]
    return result


router = APIRouter()


DEPRECATION_SOURCE = "source_deletion"


def record_source_deletions(
    *,
    project_id: str,
    build_id: int,
    actor_id: str,
    deleted: list[dict[str, Any]],
    db=None,
) -> int:
    """React to deleted source documents without deleting structure.

    In-flight proposals triggered by the deleted document are cancelled. Each
    still-published concept/metric mentioned by it receives a manual soft
    deprecation proposal; the affected entity is marked stale. The document's
    evidence declarations stay in place and are reported as missing by the
    normal evidence status rules.
    """
    if db is not None:
        return _record_source_deletions(
            db,
            project_id=project_id,
            build_id=build_id,
            actor_id=actor_id,
            deleted=deleted,
        )
    with sessions().begin() as own:
        return _record_source_deletions(
            own,
            project_id=project_id,
            build_id=build_id,
            actor_id=actor_id,
            deleted=deleted,
        )


def _record_source_deletions(
    db, *, project_id: str, build_id: int, actor_id: str, deleted: list[dict[str, Any]]
) -> int:
    created = 0
    actor = db.get(User, actor_id)
    actor_name = actor.name if actor is not None else actor_id
    audit_details: list[dict[str, Any]] = []
    if not deleted:
        return 0
    values = project_context._read_settings(db, project_id)
    source_dir = project_context.from_values(values, project_id).source_directory_value
    try:
        baseline = load_overrides_file(Path(source_dir))[0] if source_dir else {}
    except (OSError, ValueError, yaml.YAMLError):
        logger.warning("Cannot snapshot deprecation overrides for %s", project_id)
        baseline = None
    proposals = db.scalars(
        select(CorrectionProposal).filter_by(project_id=project_id, status="pending")
    ).all()
    deprecation_causes = {
        (
            row.target,
            proposal_suppression.trigger_evidence(row.gate_report).get("document_ref"),
        )
        for row in proposals
        if row.source == DEPRECATION_SOURCE
    }
    for item in deleted:
        doc_ref = item.get("doc_ref")
        source_file = item.get("source_file")
        if not isinstance(doc_ref, str) or not doc_ref:
            continue
        cancelled = 0
        for row in proposals:
            if row.status != "pending" or row.source == DEPRECATION_SOURCE:
                continue
            trigger = proposal_suppression.trigger_evidence(row.gate_report)
            if trigger.get("document_ref") != doc_ref:
                continue
            row.status = "cancelled"
            cancelled += 1
        logger.info(
            "source deletion %s cancelled %d in-flight proposal(s)",
            doc_ref,
            cancelled,
        )
        deprecations = 0
        for owner in item.get("owners") or ():
            owner_ref = owner.get("owner_ref")
            if not isinstance(owner_ref, str):
                continue
            kind, _, slug = owner_ref.partition(":")
            if kind not in {"concept", "metric"} or not slug:
                continue
            cause = (owner_ref, doc_ref)
            if cause not in deprecation_causes:
                deprecation_causes.add(cause)
                section = "concepts" if kind == "concept" else "metrics"
                patch = {
                    section: {
                        slug: {
                            "deprecated": True,
                            "deprecated_reason": "source_doc_deleted",
                        }
                    }
                }
                trigger_evidence = {
                    "document_ref": doc_ref,
                    "source_file": source_file,
                    "change_type": "D",
                    "build_id": build_id,
                }
                gate_report = {
                    "evidence": {
                        "trigger_evidence": trigger_evidence,
                    }
                }
                db.add(
                    CorrectionProposal(
                        id=uuid.uuid4().hex,
                        project_id=project_id,
                        owner_id=actor_id,
                        source=DEPRECATION_SOURCE,
                        source_directory=source_dir,
                        expected_digest=(
                            _definition_digest(
                                _published_generation(db, project_id),
                                owner_ref,
                                patch,
                                baseline,
                            )
                            if baseline is not None
                            else None
                        ),
                        target_kind="override",
                        target=owner_ref,
                        patch="",
                        original="",
                        diff="",
                        reason="源文档已删除，建议软弃用",
                        status="pending",
                        approval_tier="manual",
                        structured_patch=json.dumps(patch, ensure_ascii=False),
                        gate_report=json.dumps(gate_report, ensure_ascii=False),
                    )
                )
                created += 1
                deprecations += 1
            health = db.get(EntityHealthStatus, (project_id, owner_ref))
            if health is None:
                db.add(
                    EntityHealthStatus(
                        project_id=project_id,
                        entity_ref=owner_ref,
                        status="stale",
                        stale_reason="source_doc_deleted",
                    )
                )
            elif health.status == "active":
                health.status = "stale"
                health.stale_reason = "source_doc_deleted"
        audit_details.append(
            {
                "doc_ref": doc_ref,
                "source_file": source_file,
                "cancelled_proposals": cancelled,
                "deprecation_proposals": deprecations,
            }
        )
    db.add(
        ProjectAudit(
            project_id=project_id,
            actor_id=actor_id,
            actor_name=actor_name,
            action="source_document_deleted",
            detail=json.dumps(
                {"build_id": build_id, "documents": audit_details},
                ensure_ascii=False,
                sort_keys=True,
            ),
        )
    )
    return created


def reconcile_source_restoration(db, project_id, restored, serving):
    """Recheck deletion causes against the manifest of the new serving snapshot."""
    from .change_impact_service import _reconcile_health

    restored_refs = {ref for _, ref in restored}
    serving_refs = {ref for _, ref in serving}
    affected = set()
    still_missing = set()
    for row in db.scalars(
        select(CorrectionProposal).filter_by(
            project_id=project_id, source=DEPRECATION_SOURCE
        )
    ):
        evidence = proposal_suppression.trigger_evidence(row.gate_report)
        ref = evidence.get("document_ref")
        path = evidence.get("source_file")
        present = (path, ref) in serving if path else ref in serving_refs
        if not present:
            if row.status != "superseded":
                still_missing.add(row.target)
        elif (path, ref) in restored or (not path and ref in restored_refs):
            affected.add(row.target)
            if row.status == "pending":
                row.status = "superseded"
    for target in affected - still_missing:
        row = db.get(EntityHealthStatus, (project_id, target))
        if (
            row is not None
            and row.status == "stale"
            and row.stale_reason == "source_doc_deleted"
        ):
            _reconcile_health(db, project_id, target)


class ProposalView(BaseModel):
    id: str
    project_id: str
    owner_id: str
    conversation_id: str | None
    target: str
    patch: str
    original: str
    original_patch: str | None
    commit_sha: str | None
    diff: str
    reason: str
    status: str
    approval_tier: Literal["auto", "manual"] = "manual"
    auto_applied: bool = False
    approval_origin: Literal["human", "auto_l1"] | None = None
    batch_id: str | None = None
    plan_id: str | None = None
    source: str = "manual"
    target_kind: str = "document"
    destination_kind: DestinationKind = "knowledge_doc"
    is_new_file: bool = False
    structured_patch: dict[str, Any] | None = None
    gate_report: dict[str, Any] | None = None
    evidence: dict[str, Any] | None = None
    reviewer_id: str | None
    reviewed_at: UtcDatetime | None
    reverted_at: UtcDatetime | None = None
    revert_commit_sha: str | None = None
    write_lock: MarkdownWriteLock | None = None
    created_at: UtcDatetime
    model_config = {"from_attributes": True}

    @field_validator("structured_patch", "gate_report", mode="before")
    @classmethod
    def _parse_json_field(cls, value: Any) -> dict[str, Any] | None:
        if value is None or isinstance(value, dict):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return None
            return json.loads(stripped)
        return value

    @field_validator("gate_report")
    @classmethod
    def _project_review_state(cls, value):
        if value and "auto_review" in value:
            return {
                **value,
                "auto_review": _review_state(value, datetime.now(UTC)).model_dump(
                    mode="json"
                ),
            }
        return value

    @field_validator("gate_report")
    @classmethod
    def _protect_metric_binding_impact(cls, value, info: ValidationInfo):
        if (
            value
            and "metric_binding_impact" in value
            and not (info.context or {}).get("metric_binding_impact")
        ):
            return {
                key: item
                for key, item in value.items()
                if key != "metric_binding_impact"
            }
        return value

    @model_validator(mode="after")
    def _derive_evidence_and_new_file(self):
        from .historical_tickets import is_historical_ticket_target

        if self.target_kind == "override":
            self.destination_kind = "semantic_override"
        elif self.target_kind == "ossie":
            self.destination_kind = "ossie_model"
        elif is_historical_ticket_target(self.target):
            self.destination_kind = "historical_ticket"
        else:
            self.destination_kind = "knowledge_doc"
        if self.target_kind == "document" and self.diff.startswith("--- /dev/null"):
            self.is_new_file = True
        if self.evidence is None:
            gate = self.gate_report or {}
            stored_ev = gate.get("evidence")
            if isinstance(stored_ev, dict):
                self.evidence = dict(stored_ev)
            else:
                trigger_ev = {}
                if isinstance(gate.get("discovery_evidence"), dict):
                    trigger_ev = dict(gate["discovery_evidence"])
                elif isinstance(gate.get("provenance"), dict):
                    trigger_ev = dict(gate["provenance"])
                self.evidence = {
                    "source_type": self.source,
                    "summary_reason": self.reason,
                    "trigger_evidence": trigger_ev,
                }
        return self


class Approval(BaseModel):
    patch: Text | None = None
    structured_patch: dict[str, Any] | None = None
    question: str | None = Field(default=None, max_length=20000)
    reference_sql: str | None = Field(default=None, max_length=20000)
    caliber: str | None = Field(default=None, max_length=5000)
    expected_tables: list[str] | None = None
    expected_fields: list[str] | None = None
    dialect: Literal["hive", "spark", "doris"] | None = None
    category: str | None = Field(default=None, min_length=1, max_length=120)
    turn_id: int | None = None


class ProposalCreate(BaseModel):
    target: Text
    patch: str = Field(default="", max_length=20000)
    reason: Text
    source: Literal["manual"] | None = None
    target_kind: TargetKind | None = None
    structured_patch: dict[str, Any] | None = None
    evidence: dict[str, Any] | None = None
    append_evidence: bool = Field(
        default=False,
        description="Append one evidence declaration to the reviewed concept or metric evidence list.",
    )
    conversation_id: str | None = None
    knowledge_gap_id: str | None = None
    turn_id: int | None = None
    question: str | None = Field(default=None, max_length=20000)
    reference_sql: str | None = Field(default=None, max_length=20000)
    caliber: str | None = Field(default=None, max_length=5000)
    expected_tables: list[str] | None = None
    expected_fields: list[str] | None = None
    dialect: Literal["hive", "spark", "doris"] | None = None
    category: str | None = Field(default=None, min_length=1, max_length=120)


from .correction_draft import (
    DraftCorrectionRequest,
    DraftCorrectionResponse,
    draft_correction_in_project,
)


@router.post("/api/v1/corrections/draft", response_model=DraftCorrectionResponse)
def draft_proposal(
    body: DraftCorrectionRequest,
    requester: Annotated[Requester, Depends(rest_requester)],
    project: Annotated[str | None, Query()] = None,
):
    try:
        return draft_correction_in_project(body, requester, query_project=project)
    except LLMUnavailableError as exc:
        return JSONResponse(
            status_code=503,
            content={
                "detail": exc.message,
                "code": exc.code,
                "fallback": "manual_edit",
                "manual_edit_recommended": True,
            },
        )


@router.post("/api/v1/corrections", status_code=201)
def create_proposal(
    body: ProposalCreate,
    requester: Annotated[Requester, Depends(rest_requester)],
    scope: Annotated[
        project_context.ProjectContext,
        Depends(project_permission_scope("correction.submit")),
    ],
):
    if body.structured_patch is None and not body.patch.strip():
        raise HTTPException(
            422, "patch must not be blank when structured_patch is omitted"
        )
    eval_candidate = {
        "turn_id": body.turn_id,
        "question": body.question,
        "reference_sql": body.reference_sql,
        "caliber": body.caliber,
        "expected_tables": body.expected_tables,
        "expected_fields": body.expected_fields,
        "dialect": body.dialect,
        "category": body.category,
    }
    try:
        if body.source not in (None, "manual"):
            raise ValueError("REST callers may only submit source='manual' proposals")
        with bind_mcp_context(requester):
            return propose_in_project(
                scope.project_id,
                body.target,
                body.patch,
                body.reason,
                source="manual",
                target_kind=body.target_kind,
                structured_patch=body.structured_patch,
                conversation_id=body.conversation_id,
                knowledge_gap_id=body.knowledge_gap_id,
                evidence=body.evidence,
                append_evidence=body.append_evidence,
                eval_candidate=eval_candidate
                if any(v is not None for v in eval_candidate.values())
                else None,
            )
    except GateValidationError as exc:
        return JSONResponse(
            status_code=422,
            content={"detail": str(exc), "gate_report": exc.report.to_dict()},
        )
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from None


def _proposal_review_context(db, scope, requester):
    if (
        requester is not None
        and evaluate(
            db,
            requester.id,
            "correction.review",
            scope.project_id,
            project_type=scope.project_type,
        ).allowed
    ):
        return {"metric_binding_impact": True}
    return None


def _proposal_views(db, scope, requester, rows):
    context = _proposal_review_context(db, scope, requester)
    views = [ProposalView.model_validate(row, context=context) for row in rows]
    writable_documents = [
        (row, view)
        for row, view in zip(rows, views, strict=True)
        if row.target_kind == "document"
        and row.status in {"pending", "approved", "auto_applied"}
    ]
    if not writable_documents:
        return views
    try:
        store = load_category_freezes(db, scope.project_id, operation="read")
    except CategoryFreezeRecordError as exc:
        lock = MarkdownWriteLock.model_validate(exc.detail)
        for _, view in writable_documents:
            view.write_lock = lock
        return views
    if not store.categories:
        return views

    markdown_root = relative(markdown_root_for_project(scope.project_id))
    for row, view in writable_documents:
        try:
            path = relative(
                row.source_path or _validate_doc_relpath(row.target, scope.project_id)
            )
        except ValueError:
            continue
        if not path.is_relative_to(markdown_root):
            continue
        parts = path.relative_to(markdown_root).parts
        record = store.categories.get(parts[0]) if parts else None
        if record is not None:
            view.write_lock = MarkdownWriteLock(
                code=f"category_{record.state}", source_commit=record.source_commit
            )
    return views


@router.get("/api/v1/corrections", response_model=list[ProposalView])
def list_proposals(
    scope: Annotated[project_context.ProjectContext, Depends(project_scope)],
    source: Annotated[ProposalSource | None, Query()] = None,
    status: Annotated[ProposalStatus | None, Query()] = None,
    destination_kind: Annotated[DestinationKind | None, Query()] = None,
    plan_id: Annotated[str | None, Query()] = None,
    requester: Annotated[Requester | None, Depends(rest_requester)] = None,
):
    with sessions()() as db:
        query = db.query(CorrectionProposal).filter(
            CorrectionProposal.project_id == scope.project_id
        )
        if source is not None:
            query = query.filter(CorrectionProposal.source == source)
        if status is not None:
            query = query.filter(CorrectionProposal.status == status)
        if plan_id is not None:
            _current_plan(db, scope.project_id, plan_id)
            query = query.filter(CorrectionProposal.plan_id == plan_id)
        views = _proposal_views(
            db,
            scope,
            requester,
            query.order_by(CorrectionProposal.created_at.desc()).all(),
        )
        if destination_kind is not None:
            views = [v for v in views if v.destination_kind == destination_kind]
        return views


@router.get("/api/v1/corrections/{proposal_id}", response_model=ProposalView)
def get_proposal(
    proposal_id: str,
    scope: Annotated[project_context.ProjectContext, Depends(project_scope)],
    requester: Annotated[Requester, Depends(rest_requester)],
):
    with sessions()() as db:
        row = db.get(CorrectionProposal, proposal_id)
        if row is None or row.project_id != scope.project_id:
            raise HTTPException(404, "Proposal not found")
        return _proposal_views(db, scope, requester, [row])[0]


def _pending(db, proposal_id, project_id=None):
    row = db.get(CorrectionProposal, proposal_id)
    if row is None or (project_id is not None and row.project_id != project_id):
        raise HTTPException(404, "Proposal not found")
    if row.status != "pending":
        report = json.loads(row.gate_report or "{}")
        if (
            row.status != "needs_review"
            or report.get("auto_apply_decision", {}).get("action") != "needs_review"
            or report["auto_apply_decision"]["reason"] == "stale_approval_snapshot"
        ):
            raise HTTPException(409, "Proposal already reviewed")
    return row


@router.post("/api/v1/corrections/{proposal_id}/reject", response_model=ProposalView)
def reject(
    proposal_id: str,
    scope: Annotated[
        project_context.ProjectContext,
        Depends(project_permission_scope("correction.review")),
    ],
    requester: Annotated[Requester, Depends(rest_requester)],
):
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = _pending(db, proposal_id, scope.project_id)
        row.status = "rejected"
        row.reviewer_id = requester.id
        row.reviewed_at = datetime.now(UTC)
        db.flush()
        return ProposalView.model_validate(row)


def _finalize(proposal_id: str, commit_sha: str) -> ProposalView:
    source_dir_val: str | None = None
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(CorrectionProposal, proposal_id)
        if row is None or row.status != "applying":
            raise ValueError("Proposal is not applying")
        source_dir_val = row.source_directory
        is_human_review = row.reviewer_id is not None
        row.commit_sha = commit_sha
        row.status = "approved" if is_human_review else "auto_applied"
        row.auto_applied = not is_human_review
        if is_human_review:
            row.reviewed_at = datetime.now(UTC)
            row.approval_origin = "human"
        triggered_by = row.reviewer_name or _token_name(db, row.owner_id)
        batch_id = row.batch_id
        if batch_id is not None:
            row.approval_origin = "auto_l1"
            report = json.loads(row.gate_report or "{}")
            report["auto_applied_at"] = datetime.now(UTC).isoformat()
            _make_unpublished_lock(report, commit_sha)
            row.gate_report = json.dumps(report, ensure_ascii=False)
            if report.get("build_deferred"):
                pending = db.get(ProjectPendingBuild, row.project_id)
                if pending is not None and pending.correction_batch_id == batch_id:
                    pending.correction_batch_id = None
                    if not pending.upload_requested:
                        db.delete(pending)
            else:
                auto_build.finish_correction_batch_member(
                    db, row.project_id, batch_id, triggered_by
                )
        elif active_build(db, row.project_id, correction_proposal_id=row.id) is None:
            add_queued_build(
                db,
                "incremental",
                triggered_by,
                correction_proposal_id=row.id,
                project_id=row.project_id,
            )
        if row.target_kind == "override" and source_dir_val:
            root = Path(source_dir_val).expanduser().resolve()
            head_commit = git(root, "rev-parse", "HEAD").decode().strip()
            if is_human_review or head_commit != commit_sha:
                _reconcile_unpublished_locks(
                    db,
                    row.project_id,
                    root,
                    head_commit,
                    row.reviewer_id or row.owner_id,
                )
        db.flush()
        result = ProposalView.model_validate(
            row, context={"metric_binding_impact": True} if is_human_review else None
        )
    if source_dir_val:
        _remove_journal(Path(source_dir_val), proposal_id)
    if batch_id is not None:
        auto_build.pending_build_scheduler.wake()
    else:
        project_context.wake_build_queue()
    _wake_impact_recovery()
    return result


def _wake_impact_recovery() -> None:
    """Let the existing impact scheduler observe repairs without adding a queue."""
    try:
        from . import change_impact_service
        from .scheduler import instance_pull_scheduler

        change_impact_service.recover_repaired_entities()
        instance_pull_scheduler.wake()
    except Exception:  # recovery is eventually retried by the scheduler
        logger.exception("Could not wake change-impact recovery")


def _rollback_applying_row(proposal_id: str) -> None:
    with sessions().begin() as db:
        row = db.get(CorrectionProposal, proposal_id)
        if row is None or row.status != "applying":
            return
        row.status = "pending"
        if row.structured_patch:
            patch = json.loads(row.structured_patch)
            for section in ("concepts", "metrics", "relationships"):
                if section in patch:
                    patch[section] = {
                        key: strip_review_metadata(entry)
                        for key, entry in patch[section].items()
                    }
            row.structured_patch = json.dumps(patch, ensure_ascii=False)
        if row.original_patch is not None:
            row.patch = row.original_patch
        is_new_doc = (row.target_kind or "document") == "document" and not row.original
        if is_new_doc and row.source_path:
            row.diff = unified_diff_text(
                row.source_path, "", row.patch, is_new_file=True
            )
        else:
            row.diff = _unified_diff(
                OVERRIDE_RELATIVE_PATH if row.structured_patch else row.target,
                row.original,
                row.patch,
            )
        row.reviewer_id = None
        row.reviewer_name = None


def _apply_commit(root: Path, message: str) -> str | None:
    try:
        commits = (
            git(
                root,
                "log",
                "--all",
                "--format=%H",
                "--fixed-strings",
                "--grep",
                message,
            )
            .decode()
            .splitlines()
        )
    except ValueError:
        return None
    matches = [
        sha
        for sha in commits
        if git(root, "show", "-s", "--format=%B", sha).decode().rstrip()
        == message.rstrip()
    ]
    if len(matches) > 1:
        raise ValueError("Multiple commits for one correction")
    return matches[0] if matches else None


def _recover_override_applying(
    root: Path,
    proposal_id: str,
    before_content: str,
    after_content: str,
    message: str,
) -> None:
    matched = _apply_commit(root, message)
    if matched is not None:
        _remove_journal(root, proposal_id)
        _finalize(proposal_id, matched)
        return
    current = override_snapshot(root)
    if current == before_content:
        _remove_journal(root, proposal_id)
        _rollback_applying_row(proposal_id)
        return
    if current == after_content:
        raise ValueError("Override revisions changed without a correction commit")
    raise ValueError("Semantic overrides changed during correction recovery")


@dataclass(frozen=True)
class _ApplyingSnapshot:
    id: str
    repo_dir: str | None
    source_path: str | None
    original: str
    patch: str
    target_kind: str
    reviewer_id: str | None
    batch_id: str | None


def _recover_git_applying_row(row_snapshot: _ApplyingSnapshot) -> None:
    proposal_id = row_snapshot.id
    directory = row_snapshot.repo_dir
    source_path = row_snapshot.source_path
    old = row_snapshot.original
    patch = row_snapshot.patch
    target_kind = row_snapshot.target_kind

    with repository(directory) as root:
        journal = _read_journal(root, proposal_id)
        if journal is not None:
            if "batch_id" in journal and journal["batch_id"] != row_snapshot.batch_id:
                raise ValueError("Correction journal batch does not match proposal")
            source_path = journal["source_path"]
            before_existed = bool(journal["before_existed"])
            before_content = str(journal["before_content"])
            after_content = str(journal["after_content"])
            message = str(journal["commit_message"])
        else:
            before_existed = True
            before_content = old
            after_content = patch
            is_human = row_snapshot.reviewer_id is not None
            message = (
                f"Approve correction {proposal_id}"
                if is_human
                else f"Auto-apply correction {proposal_id}"
            )

        if target_kind == "override":
            _recover_override_applying(
                root,
                proposal_id,
                before_content,
                after_content,
                message,
            )
            return

        path = safe(root, relative(source_path))
        try:
            commits = (
                git(
                    root,
                    "log",
                    "--all",
                    "--format=%H",
                    "--fixed-strings",
                    "--grep",
                    message,
                )
                .decode()
                .splitlines()
            )
        except ValueError:
            commits = []
        matches = [
            sha
            for sha in commits
            if git(root, "show", "-s", "--format=%s", sha).decode().strip() == message
        ]
        if len(matches) > 1:
            raise ValueError("Multiple commits for one correction")
        if matches:
            committed = git(root, "show", f"{matches[0]}:{source_path}").decode()
            if (
                target_kind == "document" or journal is not None
            ) and committed != after_content:
                raise ValueError("Correction commit content mismatch")
            _finalize(proposal_id, matches[0])
            return

        current = path.read_text(encoding="utf-8") if path.exists() else ""
        staged_raw = (
            git(root, "diff", "--cached", "--name-only", "-z").decode().split("\0")
        )
        staged = [item for item in staged_raw if item]
        if current == before_content and (before_existed or not path.exists()):
            staged = []
        elif any(item != source_path for item in staged):
            raise ValueError("Unrelated staged changes prevent correction recovery")
        if staged:
            assert source_path is not None
            if (target_kind == "document" or journal is not None) and git(
                root, "show", f":{source_path}"
            ).decode() != after_content:
                raise ValueError("Staged document differs from correction")
            _unstage_path(root, source_path)

        if target_kind in {"override", "ossie"} and journal is None:
            # Killed in precheck before journal creation: working tree untouched
            _rollback_applying_row(proposal_id)
            return

        if current == after_content:
            if before_existed:
                _atomic_write(path, before_content)
            elif path.exists():
                path.unlink()
        elif current != before_content or (before_existed and not path.exists()):
            raise ValueError("Document changed during correction recovery")

        _remove_journal(root, proposal_id)
        _rollback_applying_row(proposal_id)


def recover_applying(only_id: str | None = None):
    """Recover document or semantic override approvals interrupted around git commit."""
    with sessions()() as db:
        query = db.query(CorrectionProposal).filter_by(status="applying")
        if only_id is not None:
            query = query.filter_by(id=only_id)
        snapshots = [
            _ApplyingSnapshot(
                id=r.id,
                repo_dir=r.source_directory,
                source_path=r.source_path,
                original=r.original,
                patch=r.patch,
                target_kind=r.target_kind or "document",
                reviewer_id=r.reviewer_id,
                batch_id=r.batch_id,
            )
            for r in query.all()
        ]
    for snap in snapshots:
        try:
            _recover_git_applying_row(snap)
        except Exception:
            logger.exception("Could not recover correction %s", snap.id)
    if only_id is None:
        # A proposal and its reservation may be durable before the Git journal
        # was written, or restored to pending after a pre-commit interruption.
        with sessions()() as db:
            pending = [
                (row.id, _token_name(db, row.owner_id))
                for row in db.query(CorrectionProposal)
                .filter_by(status="pending", approval_tier="auto")
                .order_by(CorrectionProposal.created_at, CorrectionProposal.id)
            ]
        for proposal_id, author in pending:
            try:
                _apply_auto_proposal(proposal_id, author)
            except Exception:
                logger.exception(
                    "Could not resume automatic correction %s", proposal_id
                )


def _load_structured_from_row(
    row: CorrectionProposal,
    patch_text: str,
    structured_override: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if structured_override is not None:
        return normalize_structured_patch(structured_override)
    if row.structured_patch:
        existing = json.loads(row.structured_patch)
        if patch_text == row.patch:
            return existing
        try:
            loaded = yaml.safe_load(patch_text)
        except yaml.YAMLError as exc:
            raise ValueError(
                f"Edited structured patch is not valid YAML/JSON: {exc}"
            ) from exc
        if isinstance(loaded, dict):
            return normalize_structured_patch(loaded)
        # The shape of a single-entry structured patch can match a legacy
        # comment. Only allow text edits if the stored text was the comment.
        legacy = legacy_target_to_patch(row.target, row.patch)
        if legacy is not None and normalize_structured_patch(
            legacy
        ) == normalize_structured_patch(existing):
            return legacy_target_to_patch(row.target, patch_text)
        raise ValueError(
            "Edited patch for a structured override must be valid YAML/JSON matching semantic_overrides schema"
        )
    return legacy_target_to_patch(row.target, patch_text)


def _is_plain_legacy_comment(target: str, structured: dict[str, Any] | None) -> bool:
    if not target.startswith(("table:", "field:")) or structured is None:
        return False
    if any(
        structured.get(section) for section in ("relationships", "metrics", "concepts")
    ):
        return False
    tables = structured.get("tables") or {}
    fields = structured.get("fields") or {}
    if target.startswith("table:"):
        if fields or len(tables) != 1:
            return False
        entry = next(iter(tables.values()))
        return (
            "comment" in entry
            and not entry.get("synonyms")
            and not entry.get("instructions")
        )
    if tables or len(fields) != 1:
        return False
    entry = next(iter(fields.values()))
    return (
        "comment" in entry
        and not entry.get("synonyms")
        and not entry.get("instructions")
    )


def _merged_gate_report_json(
    existing_json: str | None,
    gate_report,
    approval_eval: dict[str, Any] | None = None,
) -> str:
    """Serialize L1 gate_report while preserving L2 gate, provenance, and eval_candidate metadata."""
    payload = gate_report.to_dict()
    merged_candidate: dict[str, Any] = {}
    if existing_json:
        try:
            existing = json.loads(existing_json)
            if isinstance(existing, dict):
                if isinstance(existing.get("eval_candidate"), dict):
                    merged_candidate.update(existing["eval_candidate"])
                for preserved_key in (
                    "l1_gate",
                    "l2_gate",
                    "provenance",
                    "dtb_metric_baselines",
                    "discovery_evidence",
                    "document_refs",
                    "routing",
                    "evidence",
                    "adjudications",
                    "admission_blockers",
                    "admission_categories",
                    "auto_apply_assessment",
                    "auto_apply_decision",
                    "auto_review",
                    "auto_review_generation",
                    "hard_gates",
                    "change_gate",
                    "fidelity",
                    "build_deferred",
                    "revisions",
                ):
                    if preserved_key in existing:
                        payload[preserved_key] = existing[preserved_key]
                existing_checks = existing.get("checks")
                if isinstance(existing_checks, list):
                    seen_names = {
                        c.get("name")
                        for c in payload.get("checks", [])
                        if isinstance(c, dict)
                    }
                    for chk in existing_checks:
                        if (
                            isinstance(chk, dict)
                            and chk.get("name")
                            and chk["name"] not in seen_names
                        ):
                            payload.setdefault("checks", []).append(chk)
                            seen_names.add(chk["name"])
        except ValueError:
            pass
    if approval_eval:
        for key, value in approval_eval.items():
            if value is not None:
                merged_candidate[key] = value
    if merged_candidate:
        payload["eval_candidate"] = merged_candidate
    return json.dumps(payload, ensure_ascii=False)


def _pending_override_for_merge(
    row: CorrectionProposal | None, project_id: str, proposal_id: str
) -> CorrectionProposal:
    if (
        row is None
        or row.project_id != project_id
        or row.target_kind != "override"
        or row.status != "pending"
    ):
        raise ValueError(f"提案 {proposal_id} 已不在待审批队列，无法合并")
    return row


def merge_into_pending_proposal(
    project_id: str,
    proposal_id: str,
    *,
    structured_patch: Mapping[str, Any],
    new_keys: frozenset[OverrideKey],
    reason: str,
    trigger_evidence: Mapping[str, Any],
) -> frozenset[OverrideKey]:
    """Validate and atomically append uncovered entries to a pending override."""
    with sessions()() as db:
        row = _pending_override_for_merge(
            db.get(CorrectionProposal, proposal_id), project_id, proposal_id
        )
        snapshot = (row.structured_patch, row.reason, row.gate_report)
        target, source = row.target, row.source
    stored_patch, previous_reason, previous_gate = snapshot
    try:
        base = normalize_structured_patch(json.loads(stored_patch or "{}"))
        src_dir = project_context.source_directory_value(project_id)
        if not src_dir:
            raise ValueError(
                "Structured overrides require a configured source_directory"
            )
        root = Path(src_dir)
        original = override_snapshot(root)
        current, _ = load_overrides_file(root)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"无法读取提案 {proposal_id} 或当前语义覆盖：{exc}") from exc

    # Graph-backed validation runs outside the SQLite writer transaction.
    index, _ = _current_schema_index(project_id)
    _, still_new = override_coverage(structured_patch, base, index)
    added = new_keys & still_new
    if added:
        merged = merge_override_entries(base, structured_patch, added)
        patch = dump_overrides_yaml(merged)
        reason = append_override_merge_reason(previous_reason, reason, added)
        merged_yaml = dump_overrides_yaml(merge_overrides_doc(current, merged))
        diff = _unified_diff(OVERRIDE_RELATIVE_PATH, original, merged_yaml)
        if not diff:
            raise ValueError("Correction does not change model/overrides")
        report = run_l1_gate(
            target=target,
            patch=patch,
            reason=reason,
            structured_patch=merged,
            target_kind="override",
            project_id=project_id,
            resolved_path=OVERRIDE_RELATIVE_PATH,
        )
        if not report.passed:
            raise GateValidationError(report)

        gate = json.loads(_merged_gate_report_json(previous_gate, report))
        evidence = gate.get("evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        old_trigger = gate.get("provenance")
        old_trigger = dict(old_trigger) if isinstance(old_trigger, dict) else {}
        for previous in (
            gate.get("discovery_evidence"),
            evidence.get("trigger_evidence"),
        ):
            if isinstance(previous, dict):
                old_trigger.update(previous)
        incoming = dict(trigger_evidence)
        trigger = {**incoming, **old_trigger}
        # Preserve the original run and its scalar evidence, and keep a full
        # snapshot of each contributing run for fields shared by both.
        previous_merges = old_trigger.get("merged_trigger_evidence")
        history = previous_merges if isinstance(previous_merges, list) else []
        trigger["merged_trigger_evidence"] = [*history, incoming]
        for key in ("sql_clusters", "fk_probe_evidence"):
            old_items, new_items = old_trigger.get(key), incoming.get(key)
            if isinstance(old_items, list) and isinstance(new_items, list):
                trigger[key] = [
                    *old_items,
                    *(item for item in new_items if item not in old_items),
                ]
        gate["evidence"] = {
            **evidence,
            "source_type": source or "manual",
            "summary_reason": reason,
            "trigger_evidence": trigger,
        }
        gate["discovery_evidence"] = trigger

    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = _pending_override_for_merge(
            db.get(CorrectionProposal, proposal_id), project_id, proposal_id
        )
        if (row.structured_patch, row.reason, row.gate_report) != snapshot:
            raise ValueError(f"提案 {proposal_id} 在校验期间已更新，无法合并")
        if added:
            if row.expected_digest is None:
                raise ValueError(f"提案 {proposal_id} 缺少审批基线，请重新提交")
            baseline = _parse_override_snapshot(row.original, "原提案语义覆盖")
            for section, key in added:
                entries = baseline.setdefault(section, {})
                if key in current.get(section, {}):
                    entries[key] = current[section][key]
                else:
                    entries.pop(key, None)
            row.original = dump_overrides_yaml(baseline)
            row.expected_digest = _definition_digest(
                row.expected_digest["generation"], row.target, merged, baseline
            )
            row.structured_patch = json.dumps(merged, ensure_ascii=False)
            row.patch = patch
            row.diff = diff
            row.reason = reason
            row.gate_report = json.dumps(gate, ensure_ascii=False)
    return added


def merge_candidate_entry_into_pending(
    project_id: str,
    proposal_id: str,
    *,
    section: str,
    key: str,
    entry: Mapping[str, Any],
    reason: str,
    trigger_evidence: Mapping[str, Any],
) -> bool:
    """Merge one candidate target entry into an existing live proposal.

    Unlike :func:`merge_into_pending_proposal`, this is keyed by the document
    identity ``(project_id, doc_ref, section_ref, target_key)`` instead of
    coverage tokens, so it also merges concept patches (which have no coverage
    tokens).  Returns ``True`` when the stored proposal changed.
    """
    if section not in {"concepts", "metrics", "tables", "fields", "relationships"}:
        raise ValueError(f"unsupported override section: {section}")
    with sessions()() as db:
        row = _pending_override_for_merge(
            db.get(CorrectionProposal, proposal_id), project_id, proposal_id
        )
        snapshot = (row.structured_patch, row.reason, row.gate_report)
        target, source = row.target, row.source
    stored_patch, previous_reason, previous_gate = snapshot
    try:
        base = normalize_structured_patch(json.loads(stored_patch or "{}"))
        src_dir = project_context.source_directory_value(project_id)
        if not src_dir:
            raise ValueError(
                "Structured overrides require a configured source_directory"
            )
        root = Path(src_dir)
        original = override_snapshot(root)
        current, _ = load_overrides_file(root)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"无法读取提案 {proposal_id} 或当前语义覆盖：{exc}") from exc

    previous_entry = dict((base.get(section) or {}).get(key) or {})
    merged_entry = {**previous_entry, **dict(entry)}
    if merged_entry == previous_entry:
        return False
    merged = normalize_structured_patch(
        {
            **base,
            section: {**(base.get(section) or {}), key: merged_entry},
        }
    )
    added = frozenset({(section, key)})
    patch = dump_overrides_yaml(merged)
    reason = append_override_merge_reason(previous_reason, reason, added)
    merged_yaml = dump_overrides_yaml(merge_overrides_doc(current, merged))
    diff = _unified_diff(OVERRIDE_RELATIVE_PATH, original, merged_yaml)
    if not diff:
        raise ValueError("Correction does not change model/overrides")
    report = run_l1_gate(
        target=target,
        patch=patch,
        reason=reason,
        structured_patch=merged,
        target_kind="override",
        project_id=project_id,
        resolved_path=OVERRIDE_RELATIVE_PATH,
    )
    if not report.passed:
        raise GateValidationError(report)

    gate = json.loads(_merged_gate_report_json(previous_gate, report))
    evidence = gate.get("evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    old_trigger = gate.get("provenance")
    old_trigger = dict(old_trigger) if isinstance(old_trigger, dict) else {}
    for previous in (
        gate.get("discovery_evidence"),
        evidence.get("trigger_evidence"),
    ):
        if isinstance(previous, dict):
            old_trigger.update(previous)
    incoming = dict(trigger_evidence)
    trigger = {**incoming, **old_trigger}
    previous_merges = old_trigger.get("merged_trigger_evidence")
    history = previous_merges if isinstance(previous_merges, list) else []
    trigger["merged_trigger_evidence"] = [*history, incoming]
    gate["evidence"] = {
        **evidence,
        "source_type": source or "manual",
        "summary_reason": reason,
        "trigger_evidence": trigger,
    }
    gate["discovery_evidence"] = trigger

    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = _pending_override_for_merge(
            db.get(CorrectionProposal, proposal_id), project_id, proposal_id
        )
        if (row.structured_patch, row.reason, row.gate_report) != snapshot:
            raise ValueError(f"提案 {proposal_id} 在校验期间已更新，无法合并")
        if row.expected_digest is None:
            raise ValueError(f"提案 {proposal_id} 缺少审批基线，请重新提交")
        baseline = _parse_override_snapshot(row.original, "原提案语义覆盖")
        entries = baseline.setdefault(section, {})
        if key in current.get(section, {}):
            entries[key] = current[section][key]
        else:
            entries.pop(key, None)
        row.original = dump_overrides_yaml(baseline)
        row.expected_digest = _definition_digest(
            row.expected_digest["generation"], row.target, merged, baseline
        )
        row.structured_patch = json.dumps(merged, ensure_ascii=False)
        row.patch = patch
        row.diff = diff
        row.reason = reason
        row.gate_report = json.dumps(gate, ensure_ascii=False)
    return True


def active_document_proposal(
    project_id: str, doc_ref: str, section_ref: str, target_key: str
) -> str | None:
    """Return the live proposal id for a document-source identity, if any."""
    with sessions()() as db:
        return db.scalar(
            select(CorrectionProposal.id)
            .filter_by(
                project_id=project_id,
                doc_ref=doc_ref,
                section_ref=section_ref,
                target_key=target_key,
            )
            .where(CorrectionProposal.status.in_(("pending", "applying", "reverting")))
            .order_by(CorrectionProposal.created_at.desc())
            .limit(1)
        )


def _check_approval_snapshot(
    row: CorrectionProposal, snapshot: tuple[str, str | None, str]
) -> None:
    if (row.patch, row.structured_patch, row.reason) != snapshot:
        raise HTTPException(409, "提案内容已更新，请重新加载后审批")


def _require_current_review(db, project_id: str, requester: Requester) -> User:
    from .auth import verify_active_user_credential

    reviewer = verify_active_user_credential(db, requester)
    if reviewer is None:
        raise HTTPException(401, "Invalid token")
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "Project not found")
    require_permission(
        db,
        reviewer.id,
        "correction.review",
        project_id,
        project_type=project.type,
        project_frozen=project.status in project_context.FROZEN_STATUSES,
    )
    return reviewer


def _needs_review(
    row: CorrectionProposal, reason: str, patch: Mapping | None, origin: str
) -> ProposalView:
    row.status = "needs_review"
    row.approval_tier = "manual"
    row.batch_id = None
    row.reviewer_id = None
    row.reviewer_name = None
    report = json.loads(row.gate_report or "{}")
    report["approval_conflict"] = reason
    if report.get("auto_apply_decision", {}).get("action") == "auto":
        previous = report["auto_apply_decision"]
        report["auto_apply_decision"] = AutoApplyDecision(
            previous["row"], "needs_review", "stale_approval_snapshot"
        ).as_dict()
    db = object_session(row)
    build = current_build(db, row.project_id) if db is not None else None
    hashes = json.loads(build.entity_hashes or "{}") if build is not None else {}
    schema = _SchemaIndex.from_entity_hashes(hashes)
    targets = []
    for section, kind in (
        ("tables", "table"),
        ("fields", "field"),
        ("metrics", "metric"),
        ("concepts", "concept"),
        ("relationships", "relationship"),
    ):
        for key, entry in (patch or {}).get(section, {}).items():
            for ref in override_fact_refs(kind, key, entry, schema):
                targets.extend(
                    (ref, attribute, entry.get(attribute))
                    for attribute in override_attributes(kind, entry) or ["$entry"]
                )
    if not targets:
        targets.append((bounded_ref(row.target), "$entry", None))
    candidate_id = f"proposal:{row.id}"
    provenance = override_source({"origin": origin, "verified_by_human": False})
    report["adjudications"] = [
        Adjudication(
            fact_ref=ref,
            attribute=attribute,
            candidates=[Candidate(id=candidate_id, value=value, provenance=provenance)],
            winners=[],
            rejected_reasons={candidate_id: reason},
            build_id=build.id if build else None,
            stage="approval",
        ).model_dump(mode="json")
        for ref, attribute, value in targets
    ]
    row.gate_report = json.dumps(report, ensure_ascii=False)
    return ProposalView.model_validate(row)


def _generation_conflict(row: CorrectionProposal, generation: str) -> bool:
    return (
        row.expected_digest is None or row.expected_digest["generation"] != generation
    )


_REVIEW_CONFLICT = "目标或发布代已变更，请重新查看差异并提交提案"


def _apply_auto_proposal(proposal_id: str, author: str) -> None:
    try:
        _apply_proposal(
            proposal_id,
            reviewer_id=None,
            reviewer_name=None,
            author_name=_validate_git_author(author),
            patch_override=None,
            structured_override=None,
            auto_apply=True,
        )
    except (ValueError, HTTPException) as exc:
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            row = db.get(CorrectionProposal, proposal_id)
            if row is not None and row.status == "pending":
                patch = json.loads(row.structured_patch or "{}")
                report = json.loads(row.gate_report or "{}")
                decision = AutoApplyDecision(
                    report.get("auto_apply_decision", {}).get("row", 8),
                    "needs_review",
                    "automatic_write_failed",
                )
                row.status = "needs_review"
                row.approval_tier = "manual"
                row.batch_id = None
                report.pop("revisions", None)
                _record_auto_decision(report, row.id, row.target, patch, decision)
                row.gate_report = json.dumps(report, ensure_ascii=False)
        logger.info("Automatic correction %s requires review: %s", proposal_id, exc)


def _apply_proposal(
    proposal_id: str,
    *,
    reviewer_id: str | None,
    reviewer_name: str | None,
    author_name: str,
    patch_override: str | None,
    structured_override: dict[str, Any] | None,
    auto_apply: bool,
    project_id: str | None = None,
    approval_eval: dict[str, Any] | None = None,
    requester: Requester | None = None,
    plan_id: str | None = None,
) -> ProposalView:
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = _pending(db, proposal_id, project_id)
        if auto_apply and (row.approval_tier != "auto" or row.batch_id is None):
            raise HTTPException(409, "Proposal no longer qualifies for auto-approval")
        if requester is not None:
            _require_current_review(db, row.project_id, requester)
        if plan_id is not None and row.plan_id != plan_id:
            raise HTTPException(404, "Proposal not found in plan")
        approval_snapshot = (row.patch, row.structured_patch, row.reason)
        effective_patch = patch_override if patch_override is not None else row.patch
        try:
            effective_structured = _load_structured_from_row(
                row, effective_patch, structured_override
            )
            if effective_structured is not None:
                validate_review_metadata(effective_structured)
            if patch_override is None and structured_override is not None:
                assert effective_structured is not None
                effective_patch = dump_overrides_yaml(effective_structured)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if (
            not auto_apply
            and row.target_kind == "document"
            and effective_patch == row.original
        ):
            raise HTTPException(422, "Correction does not change the target")
        row_target = row.target
        row_reason = row.reason
        row_project_id = row.project_id
        row_source = row.source or "manual"
        if (
            row_source == "manual"
            or patch_override is not None
            or structured_override is not None
        ):
            definition_origin = "human"
        elif _markdown_origin(proposal_suppression.trigger_evidence(row.gate_report)):
            definition_origin = "md"
        else:
            definition_origin = "llm"
        row_kind = row.target_kind or _resolve_target_kind(
            row_target, None, effective_structured
        )
        if (
            row_kind == "override"
            and row_target.startswith("concept:")
            and effective_structured is None
        ):
            raise HTTPException(422, "Concept corrections require structured_patch")
        submission_gate = json.loads(row.gate_report or "{}")
        document_auto_allowed = _document_auto_origin_allowed(
            row_target,
            proposal_suppression.trigger_evidence(row.gate_report),
            submission_gate,
        )
        metric_baselines = submission_gate.get("dtb_metric_baselines")
        repair_rebase = (
            row.source == "evolution"
            and row.expected_digest is not None
            and bool(metric_baselines)
            and (submission_gate.get("provenance") or {}).get("dtb_baseline_repair")
            is True
        )
        approval_generation = _published_generation(db, row.project_id)
        if not repair_rebase and _generation_conflict(row, approval_generation):
            return _needs_review(
                row, _REVIEW_CONFLICT, effective_structured, definition_origin
            )

    gate_report = run_l1_gate(
        target=row_target,
        patch=effective_patch,
        reason=row_reason,
        structured_patch=effective_structured,
        target_kind=row_kind,
        project_id=row_project_id,
    )
    gate_report = _with_placeholder_gate(gate_report, row_target, effective_patch)
    if not gate_report.passed:
        raise HTTPException(422, str(GateValidationError(gate_report)))

    values = _settings(row_project_id)
    project = project_context.from_values(values, row_project_id)

    if row_kind != "document" and not project.source_directory_value:
        if (
            structured_override is not None
            or row_kind == "ossie"
            or not _is_plain_legacy_comment(row_target, effective_structured)
        ):
            raise HTTPException(
                422, "Structured overrides require a configured source_directory"
            )
        # Legacy DB-only metadata override without source_directory configured
        with sessions().begin() as db:
            db.execute(text("BEGIN IMMEDIATE"))
            row = _pending(db, proposal_id, project_id)
            _check_approval_snapshot(row, approval_snapshot)
            if requester is not None:
                _require_current_review(db, row.project_id, requester)
            override = db.get(MetadataOverride, (row.project_id, row.target))
            current_digest = _definition_digest(
                _published_generation(db, row.project_id),
                row.target,
                effective_structured,
                override.comment if override is not None else None,
            )
            if row.expected_digest != current_digest or row.source_directory:
                return _needs_review(
                    row, _REVIEW_CONFLICT, effective_structured, definition_origin
                )
            if override is None:
                db.add(
                    MetadataOverride(
                        project_id=row.project_id,
                        target=row.target,
                        comment=effective_patch,
                    )
                )
            else:
                override.comment = effective_patch
            row.patch = effective_patch
            row.diff = _unified_diff(row.target, row.original, effective_patch)
            row.gate_report = _merged_gate_report_json(
                row.gate_report, gate_report, approval_eval
            )
            row.status = "auto_applied" if auto_apply else "approved"
            row.auto_applied = auto_apply
            row.approval_origin = "auto_l1" if auto_apply else "human"
            row.reviewer_id = reviewer_id
            row.reviewer_name = reviewer_name
            if not auto_apply:
                row.reviewed_at = datetime.now(UTC)
            db.flush()
            result = ProposalView.model_validate(row)
        return result

    relationship_schema = None
    if row_kind != "document" and effective_structured is not None:
        if effective_structured.get("relationships"):
            relationship_schema, _ = _l1_schema_index(row_project_id)
            if relationship_schema is None:
                raise HTTPException(422, "Cannot verify DTB JOIN authority")
        migrate_legacy_metadata_overrides(row_project_id)

    doc_source_file: str | None = None
    if row_kind == "document":
        try:
            nodes = knowledge.execute(
                knowledge.read_graph(values),
                "MATCH (n:SDADocument {generation:$generation, ref:$ref}) RETURN properties(n) AS node",
                {"generation": project.generation, "ref": row_target},
            )
        except (KeyError, knowledge.StorageUnavailable, ValueError, RuntimeError):
            nodes = []
        if (
            len(nodes) == 1
            and nodes[0]["node"].get("source_file")
            and not nodes[0]["node"].get("generated")
        ):
            doc_source_file = nodes[0]["node"]["source_file"]
        elif row_target.startswith("document:"):
            try:
                candidate_rel = _validate_doc_relpath(row_target, row_project_id)
            except ValueError as exc:
                raise HTTPException(409, "Document no longer exists") from exc
            if row_source == "evolution":
                doc_source_file = candidate_rel
            else:
                with sessions()() as db:
                    snap = db.get(CorrectionProposal, proposal_id)
                    orig_empty = snap is not None and snap.original == ""
                if orig_empty or (
                    project.source_directory_value
                    and (Path(project.source_directory_value) / candidate_rel).is_file()
                ):
                    doc_source_file = candidate_rel
                else:
                    raise HTTPException(409, "Document no longer exists")
        else:
            raise HTTPException(409, "Document no longer exists")
    elif (
        row_kind == "ossie"
        and effective_structured is None
        and row_target.startswith("ossie:")
    ):
        doc_source_file = str(relative(row_target[len("ossie:") :]))

    if row_kind == "document" and doc_source_file is not None:
        from .historical_tickets import _tickets_rel_dir, check_ticket_benchmark_leakage

        ticket_dir = _tickets_rel_dir(row_project_id)[1].rstrip("/") + "/"
        if doc_source_file.startswith(ticket_dir) and check_ticket_benchmark_leakage(
            row_project_id, content=effective_patch, title=Path(doc_source_file).stem
        ):
            raise HTTPException(409, "该工单与评测题集重合，禁止写入历史工单库")

    commit_message = (
        f"Auto-apply correction {proposal_id}"
        if auto_apply
        else f"Approve correction {proposal_id}"
    )

    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = _pending(db, proposal_id, project_id)
        _check_approval_snapshot(row, approval_snapshot)
        if requester is not None:
            _require_current_review(db, row.project_id, requester)
        if (
            (not repair_rebase and _generation_conflict(row, approval_generation))
            or _published_generation(db, row.project_id) != approval_generation
            or row.source_directory != project.source_directory_value
        ):
            return _needs_review(
                row, _REVIEW_CONFLICT, effective_structured, definition_origin
            )
        if auto_apply:
            if (
                row.approval_tier != "auto"
                or row.batch_id is None
                or row.knowledge_gap_id is not None
                or not _ontology_route_enabled(db, row_project_id)
                or row_kind != "override"
                or not effective_structured
                or (
                    not _ontology_origin_allowed(
                        row_target,
                        proposal_suppression.trigger_evidence(row.gate_report),
                    )
                    and not document_auto_allowed
                )
            ):
                raise HTTPException(
                    409, "Proposal no longer qualifies for auto-approval"
                )
        else:
            row.approval_tier = "manual"
            row.batch_id = None
        row.source_directory = project.source_directory_value
        row.source_path = (
            doc_source_file if doc_source_file is not None else OVERRIDE_RELATIVE_PATH
        )
        row.status = "applying"
        row.reviewer_id = reviewer_id
        row.reviewer_name = reviewer_name
        src_dir = row.source_directory
        src_path = row.source_path
        batch_id = row.batch_id

    attempted_write = False
    written_override = None
    try:
        # Coverage and narrative share are observation metrics for document
        # conversion (spec #958 D5); only the deterministic gates decide
        # whether an upload-origin candidate may be applied.  Keep the
        # legacy coverage-based pause for other auto-apply origins.
        if auto_apply and not document_auto_allowed:
            _read_admission_blockers(project, submission_gate)
        published = _published_concepts(row_project_id) if auto_apply else None
        schema = None
        if auto_apply and src_dir and effective_structured is not None:
            prior_doc, _ = load_overrides_file(Path(src_dir))
            schema = _ontology_mapping_schema(
                row_project_id, effective_structured, prior_doc, published
            )
        with repository(src_dir) as root:
            is_override = row_kind == "override"
            path = None if is_override else safe(root, relative(src_path))
            if not is_override and src_path:
                guard_source_paths(
                    root, [relative(src_path)], operation="correction_apply"
                )
            if git(root, "diff", "--cached", "--name-only"):
                raise ValueError("Source repository has staged changes")

            if is_override:
                before_existed = True
                before_content = override_snapshot(root)
            else:
                assert path is not None
                before_existed = path.is_file()
                before_content = (
                    path.read_text(encoding="utf-8") if before_existed else ""
                )
            base_doc = (
                _parse_override_snapshot(before_content, "当前语义覆盖")
                if effective_structured is not None
                else None
            )
            if effective_structured is None:
                new_content = effective_patch
            else:
                assert base_doc is not None
                reviewed_patch = bind_override_review(
                    effective_structured,
                    root,
                    row_project_id,
                    origin=definition_origin,
                    verified=not auto_apply
                    or (submission_gate.get("auto_apply_decision", {}).get("row") == 5),
                    schema=relationship_schema,
                )
                merged_doc = merge_overrides_doc(base_doc, reviewed_patch)
                new_content = dump_overrides_yaml(merged_doc)
            metric_impact = {}
            if effective_structured and effective_structured.get("metrics"):
                from .query_api import metric_binding_impact

                with sessions()() as db:
                    db.connection().exec_driver_sql("BEGIN")
                    metric_impact = metric_binding_impact(
                        db,
                        row_project_id,
                        approval_generation,
                        reviewed_patch["metrics"],
                        base_doc["metrics"],
                    )
            with sessions().begin() as db:
                db.execute(text("BEGIN IMMEDIATE"))
                row = db.get(CorrectionProposal, proposal_id)
                if row is None or row.status != "applying":
                    raise HTTPException(409, "Proposal no longer being applied")
                if requester is not None:
                    _require_current_review(db, row.project_id, requester)
                published_generation = _published_generation(db, row.project_id)
                if published_generation != approval_generation:
                    return _needs_review(
                        row, _REVIEW_CONFLICT, effective_structured, definition_origin
                    )
                if effective_structured and effective_structured.get("metrics"):
                    reviewed_baselines = {
                        key: entry.get("dtb_baseline_hash")
                        for key, entry in reviewed_patch["metrics"].items()
                    }
                    if metric_baselines != reviewed_baselines and (
                        metric_baselines is not None or any(reviewed_baselines.values())
                    ):
                        return _needs_review(
                            row,
                            "DTB 指标计算基线已变更，请重新提交提案",
                            effective_structured,
                            definition_origin,
                        )
                current_digest = _definition_digest(
                    row.expected_digest["generation"]
                    if repair_rebase
                    else published_generation,
                    src_path if row_kind == "document" else row_target,
                    effective_structured,
                    base_doc if base_doc is not None else before_content,
                )
                if row.expected_digest != current_digest:
                    return _needs_review(
                        row, _REVIEW_CONFLICT, effective_structured, definition_origin
                    )

                current_values = project_context._read_settings(db, row.project_id)
                current_project = project_context.from_values(
                    current_values, row.project_id
                )
                if current_project.source_directory_value != src_dir:
                    return _needs_review(
                        row, _REVIEW_CONFLICT, effective_structured, definition_origin
                    )
                if auto_apply:
                    report = json.loads(row.gate_report or "{}")
                    if "admission_blockers" in submission_gate:
                        report["admission_blockers"] = submission_gate[
                            "admission_blockers"
                        ]
                    decision = _auto_decision(
                        db,
                        row_project_id,
                        row_kind,
                        effective_structured,
                        base_doc,
                        published,
                        schema,
                        report,
                    )
                    if not _ontology_route_enabled(db, row_project_id):
                        decision = AutoApplyDecision(
                            decision.row, "needs_review", "approval_policy"
                        )
                    if decision.action == "auto" and _overlapping_auto_review(
                        db,
                        row_project_id,
                        effective_structured,
                        source_directory=root,
                        actor_id=row.owner_id,
                        excluding=row.id,
                    ):
                        decision = decide_auto_apply(blocked="review_window_conflict")
                    if decision.action != "auto" or decision.row != submission_gate.get(
                        "auto_apply_decision", {}
                    ).get("row"):
                        if decision.action == "auto":
                            decision = AutoApplyDecision(
                                decision.row, "needs_review", "stale_approval_snapshot"
                            )
                        _needs_review(
                            row,
                            decision.reason,
                            effective_structured,
                            definition_origin,
                        )
                        report = json.loads(row.gate_report)
                        report["auto_apply_decision"] = decision.as_dict()
                        row.gate_report = json.dumps(report, ensure_ascii=False)
                        return ProposalView.model_validate(row)
                    _record_auto_decision(
                        report, row.id, row.target, effective_structured, decision
                    )
                    row.gate_report = json.dumps(report, ensure_ascii=False)
                if base_doc is not None and (
                    new_content == before_content
                    or (
                        row_target.startswith("concept:")
                        and merge_overrides_doc(base_doc, effective_structured)
                        == base_doc
                    )
                ):
                    raise ValueError("Correction does not change model/overrides")
                row.original = before_content
                row.patch = new_content
                if effective_structured is not None:
                    row.structured_patch = json.dumps(
                        reviewed_patch, ensure_ascii=False
                    )
                row.gate_report = _merged_gate_report_json(
                    row.gate_report, gate_report, approval_eval
                )
                if metric_impact:
                    report = json.loads(row.gate_report)
                    report["metric_binding_impact"] = metric_impact
                    row.gate_report = json.dumps(report, ensure_ascii=False)
                row.diff = unified_diff_text(
                    src_path,
                    before_content,
                    new_content,
                    is_new_file=not before_existed,
                )
                if is_override:
                    attempted_write = True
                    written_override = write_override_document_locked(
                        root,
                        merged_doc,
                        owner="approval",
                        commit_message=commit_message,
                        replace=False,
                    )
                    if not written_override:
                        raise ValueError("Correction does not change model/overrides")
                    report = json.loads(row.gate_report)
                    report["revisions"] = [
                        {
                            "section": revision.data["section"],
                            "key": revision.data["key"],
                            **revision.metadata,
                        }
                        for _, revision in written_override
                    ]
                    row.gate_report = json.dumps(report, ensure_ascii=False)
                else:
                    _write_journal(
                        root,
                        proposal_id,
                        {
                            "proposal_id": proposal_id,
                            "batch_id": batch_id,
                            "source_path": src_path,
                            "before_existed": before_existed,
                            "before_content": before_content,
                            "after_content": new_content,
                            "commit_message": commit_message,
                            "author_name": author_name,
                        },
                    )
                    attempted_write = True
                    _atomic_write(path, new_content)
            if is_override:
                sha = commit_override_changes(
                    root,
                    written_override,
                    message=commit_message,
                    author=author_name,
                )
                return _finalize(proposal_id, sha)
            git(root, "add", "--", src_path)
            git(
                root,
                "commit",
                "--quiet",
                "-m",
                commit_message,
                author=author_name,
            )
            sha = git(root, "rev-parse", "HEAD").decode().strip()
            return _finalize(proposal_id, sha)
    except (OSError, ValueError, HTTPException, CategoryFrozenError) as exc:
        if attempted_write:
            recover_applying(proposal_id)
        else:
            _rollback_applying_row(proposal_id)
        if isinstance(exc, (HTTPException, CategoryFrozenError)):
            raise
        status_code = 422 if isinstance(exc, GateValidationError) else 409
        raise HTTPException(status_code, str(exc)) from exc


@router.post("/api/v1/corrections/{proposal_id}/approve", response_model=ProposalView)
def approve(
    proposal_id: str,
    scope: Annotated[
        project_context.ProjectContext,
        Depends(project_permission_scope("correction.review")),
    ],
    requester: Annotated[Requester, Depends(rest_requester)],
    body: Approval | None = None,
):
    return _approve_proposal(proposal_id, scope.project_id, requester, body)


def _approve_proposal(
    proposal_id: str,
    project_id: str,
    requester: Requester,
    body: Approval | None = None,
    *,
    plan_id: str | None = None,
) -> ProposalView:
    with sessions()() as db:
        reviewer_name = _require_current_review(db, project_id, requester).name
    try:
        _validate_git_author(reviewer_name)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None

    approval_eval = (
        {
            "question": body.question,
            "reference_sql": body.reference_sql,
            "caliber": body.caliber,
            "expected_tables": body.expected_tables,
            "expected_fields": body.expected_fields,
            "dialect": body.dialect,
            "category": body.category,
            "turn_id": body.turn_id,
        }
        if body
        else None
    )
    return _apply_proposal(
        proposal_id,
        reviewer_id=requester.id,
        reviewer_name=reviewer_name,
        author_name=reviewer_name,
        patch_override=body.patch if body else None,
        structured_override=body.structured_patch if body else None,
        auto_apply=False,
        project_id=project_id,
        requester=requester,
        plan_id=plan_id,
        approval_eval=approval_eval
        if approval_eval and any(v is not None for v in approval_eval.values())
        else None,
    )


# Discovery plan review uses the existing per-proposal state machine.
class DiscoveryPlanView(BaseModel):
    id: str
    project_id: str
    event_id: str
    generation: str
    document_ref: str
    status: Literal["pending", "partial", "completed"]
    counts: dict[str, int]
    proposal_ids: list[str]
    gate_reports: list[dict[str, Any]]


class DiscoveryPlanApproval(BaseModel):
    plan: DiscoveryPlanView
    errors: dict[str, Any]
    approved_ids: list[str]
    needs_review_ids: list[str]


def _current_plan(db, project_id: str, plan_id: str) -> DiscoveryPlan:
    plan = db.get(DiscoveryPlan, plan_id)
    if (
        plan is None
        or plan.project_id != project_id
        or plan.generation != _published_generation(db, project_id)
    ):
        raise HTTPException(404, "Discovery plan not found")
    return plan


@router.get("/api/v1/discovery/plans/{plan_id}", response_model=DiscoveryPlanView)
def get_discovery_plan(
    plan_id: str,
    scope: Annotated[
        project_context.ProjectContext,
        Depends(project_permission_scope("correction.review", allow_frozen=True)),
    ],
) -> DiscoveryPlanView:
    with sessions()() as db:
        plan = _current_plan(db, scope.project_id, plan_id)
        rows = db.execute(
            select(CorrectionProposal.id, CorrectionProposal.status)
            .where(
                CorrectionProposal.project_id == scope.project_id,
                CorrectionProposal.plan_id == plan_id,
            )
            .order_by(CorrectionProposal.created_at, CorrectionProposal.id)
        ).all()
        reports = list(
            db.scalars(
                select(DiscoveryPlanDecision.gate_report)
                .where(DiscoveryPlanDecision.plan_id == plan_id)
                .order_by(DiscoveryPlanDecision.id)
            )
        )
        counts: dict[str, int] = {}
        for row in rows:
            counts[row.status] = counts.get(row.status, 0) + 1
        for report in reports:
            if report["decision"] == "rejected":
                counts["gate_rejected"] = counts.get("gate_rejected", 0) + 1
            elif report["decision"] == "deduplicated":
                action = report["evidence"]["reconciliation"]["action"]
                key = action if action in {"noop", "retain"} else "deduplicated"
                counts[key] = counts.get(key, 0) + 1
        unfinished = (
            counts.get("pending", 0)
            + counts.get("needs_review", 0)
            + counts.get("applying", 0)
            + counts.get("reverting", 0)
        )
        status = (
            "completed"
            if not unfinished
            else "partial"
            if unfinished < len(rows)
            else "pending"
        )
        return DiscoveryPlanView(
            id=plan.id,
            project_id=plan.project_id,
            event_id=plan.event_id,
            generation=plan.generation,
            document_ref=plan.document_ref,
            status=status,
            counts=counts,
            proposal_ids=[row.id for row in rows],
            gate_reports=reports,
        )


@router.post(
    "/api/v1/discovery/plans/{plan_id}/approve", response_model=DiscoveryPlanApproval
)
def approve_discovery_plan(
    plan_id: str,
    scope: Annotated[
        project_context.ProjectContext,
        Depends(project_permission_scope("correction.review")),
    ],
    requester: Annotated[Requester, Depends(rest_requester)],
) -> DiscoveryPlanApproval:
    plan = get_discovery_plan(plan_id, scope)
    approved_ids = []
    needs_review_ids = []
    errors = {}
    for proposal_id in plan.proposal_ids:
        try:
            result = _approve_proposal(
                proposal_id, scope.project_id, requester, plan_id=plan_id
            )
        except HTTPException as exc:
            with sessions()() as db:
                row = db.get(CorrectionProposal, proposal_id)
                if (
                    exc.detail == "Proposal already reviewed"
                    and row is not None
                    and row.project_id == scope.project_id
                    and row.plan_id == plan_id
                ):
                    if row.status == "approved":
                        continue
                    if row.status == "needs_review":
                        needs_review_ids.append(proposal_id)
            errors[proposal_id] = {"status_code": exc.status_code, "detail": exc.detail}
        except CategoryFrozenError as exc:
            errors[proposal_id] = {
                "status_code": exc.status_code,
                "detail": exc.detail,
            }
        else:
            if result.status == "needs_review":
                needs_review_ids.append(proposal_id)
                errors[proposal_id] = {"status_code": 409, "detail": _REVIEW_CONFLICT}
            else:
                approved_ids.append(proposal_id)
    return DiscoveryPlanApproval(
        plan=get_discovery_plan(plan_id, scope),
        errors=errors,
        approved_ids=approved_ids,
        needs_review_ids=needs_review_ids,
    )


def _abort_revert_if_active(root: Path) -> None:
    if (root / ".git" / "REVERT_HEAD").exists():
        git(root, "revert", "--abort")
        return
    try:
        unmerged = git(root, "diff", "--name-only", "--diff-filter=U").strip()
    except ValueError:
        unmerged = b""
    if unmerged:
        git(root, "revert", "--abort")


def _restore_reverting_row(proposal_id: str, prior_status: str) -> None:
    with sessions().begin() as db:
        row = db.get(CorrectionProposal, proposal_id)
        if row is not None and row.status == "reverting":
            row.status = prior_status


_MISSING_OVERRIDE_KEY = object()


def _parse_override_snapshot(text: str | None, label: str) -> dict[str, Any]:
    if not text or not text.strip():
        return normalize_override_document({"version": 1})
    try:
        loaded = yaml.safe_load(text)
        return normalize_override_document(loaded)
    except (TypeError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"{label}无法解析为语义覆盖 YAML：{exc}") from exc


def _override_snapshot_value(doc: Mapping[str, Any], section: str, key: str) -> Any:
    entries = doc.get(section)
    if not isinstance(entries, Mapping) or key not in entries:
        return _MISSING_OVERRIDE_KEY
    return entries[key]


def _json_override_value(value: Any) -> Any:
    if value is _MISSING_OVERRIDE_KEY:
        return None
    return copy.deepcopy(value)


class RollbackDependencies(ValueError):
    def __init__(self, references: list[str]):
        self.references = references
        super().__init__(
            "当前有效代仍有指标引用，须转人工处理："
            + "、".join(references)
            + "；请先解除引用后重试"
        )


def _metric_concept_references(
    project_id: str, refs: set[str], *, generation: str | None = None
) -> list[str]:
    if not refs:
        return []
    values = _settings(project_id)
    project = project_context.from_values(values, project_id)
    try:
        rows = knowledge.execute(
            knowledge.read_graph(project.values),
            """
            MATCH (m:SDAMetricDefinition {generation:$generation})
            WHERE m.concept_ref IN $refs
               OR any(
                    ref IN $refs
                    WHERE coalesce(m.dependencies_json, '') CONTAINS ('"' + ref + '"')
               )
            RETURN DISTINCT m.ref AS ref
            ORDER BY ref
            """,
            {"generation": generation or project.generation, "refs": sorted(refs)},
        )
    except (
        KeyError,
        knowledge.StorageUnavailable,
        ValueError,
        RuntimeError,
        OSError,
    ) as exc:
        raise ValueError(
            "无法读取当前有效代中的指标引用，暂不能删除概念或自动回滚，请稍后重试"
        ) from exc
    return sorted({str(row["ref"]) for row in rows if row.get("ref")})


def _structured_revert_message(proposal_id: str, commit_sha: str) -> str:
    return (
        f"Structured revert correction {proposal_id}\n\n"
        f"This reverts commit {commit_sha}.\n"
    )


def _build_structured_revert_plan(
    root: Path,
    *,
    proposal_id: str,
    project_id: str,
    target_kind: str,
    structured_patch: str,
    original: str,
    applied: str,
    source_path: str,
    commit_sha: str,
    auto_applied: bool = False,
) -> dict[str, Any]:
    try:
        patch = normalize_structured_patch(json.loads(structured_patch))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"提案的 structured_patch 无法解析：{exc}") from exc
    original_doc = _parse_override_snapshot(original, "提案前 YAML ")
    applied_doc = _parse_override_snapshot(applied, "提案后 YAML ")
    is_override = target_kind == "override" or source_path == OVERRIDE_RELATIVE_PATH
    path = None if is_override else safe(root, relative(source_path))
    if is_override:
        before_existed = True
        before_content = override_snapshot(root)
    elif path.is_file():
        before_existed = True
        before_content = path.read_text(encoding="utf-8")
    elif path.exists():
        raise ValueError("语义覆盖目标不是普通文件")
    else:
        before_existed = False
        before_content = ""
    current_doc = _parse_override_snapshot(before_content, "当前 YAML ")

    changed_keys: list[tuple[str, str, Any, Any]] = []
    conflicts: list[str] = []
    for section in ("tables", "fields", "relationships", "metrics", "concepts"):
        for key in patch.get(section) or {}:
            before = _override_snapshot_value(original_doc, section, key)
            after = _override_snapshot_value(applied_doc, section, key)
            if before == after:
                continue
            current = _override_snapshot_value(current_doc, section, key)
            if current == before:
                continue
            if current != after:
                conflicts.append(f"{section}/{key}")
                continue
            changed_keys.append((section, key, before, after))

    if conflicts:
        raise ValueError(
            "结构化回滚冲突：覆盖键 "
            + "、".join(conflicts)
            + " 已被后续提案修改，请管理员手工处理"
        )

    affected_refs = {
        f"concept:{key}" if section == "concepts" else override_metric_ref(key)
        for section, key, before, _after in changed_keys
        if (section == "concepts" and before is _MISSING_OVERRIDE_KEY)
        or (auto_applied and section in {"concepts", "metrics"})
    }
    if not auto_applied:
        references = _metric_concept_references(project_id, affected_refs)
        if references:
            raise RollbackDependencies(references)

    reverse_doc = copy.deepcopy(current_doc)
    for section, key, before, _after in changed_keys:
        entries = reverse_doc.setdefault(section, {})
        if before is _MISSING_OVERRIDE_KEY:
            entries.pop(key, None)
        else:
            entries[key] = copy.deepcopy(before)
    after_content = dump_overrides_yaml(reverse_doc)
    delete_file = (
        (not is_override)
        and not original.strip()
        and not any(
            reverse_doc[section] for section in reverse_doc if section != "version"
        )
    )
    return {
        "mode": "structured",
        "override": is_override,
        "source_path": source_path,
        "before_existed": before_existed,
        "before_content": before_content,
        "after_content": after_content,
        "delete_file": delete_file,
        "commit_message": _structured_revert_message(proposal_id, commit_sha),
        "covered_keys": [
            {"section": section, "key": key}
            for section, key, _before, _after in changed_keys
        ],
        "before_values": [
            {
                "section": section,
                "key": key,
                "existed": before is not _MISSING_OVERRIDE_KEY,
                "value": _json_override_value(before),
            }
            for section, key, before, _after in changed_keys
        ],
        "applied_values": [
            {
                "section": section,
                "key": key,
                "existed": after is not _MISSING_OVERRIDE_KEY,
                "value": _json_override_value(after),
            }
            for section, key, _before, after in changed_keys
        ],
    }


def _finalize_revert(
    proposal_id: str,
    revert_sha: str,
    actor_name: str,
    *,
    mode: str = "git",
    actor_id: str = "system",
) -> ProposalView:
    source_dir_val: str | None = None
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.get(CorrectionProposal, proposal_id)
        if row is None or row.status != "reverting":
            raise ValueError("Proposal is not reverting")
        source_dir_val = row.source_directory
        report = json.loads(row.gate_report or "{}")
        _unpublished_lock(row, report)
        if "rollback_review" in report:
            del report["rollback_review"]
            row.gate_report = json.dumps(report, ensure_ascii=False)
        row.status = "reverted"
        row.revert_commit_sha = revert_sha
        row.reverted_at = datetime.now(UTC)
        row.auto_applied = False
        if source_dir_val and (
            row.target_kind == "override" or row.source_path == OVERRIDE_RELATIVE_PATH
        ):
            root = Path(source_dir_val).expanduser().resolve()
            commit = git(root, "rev-parse", "HEAD").decode().strip()
            _reconcile_unpublished_locks(
                db, row.project_id, root, commit, actor_id, withdrawn_id=row.id
            )
        proposal_suppression.write_revert_entry(
            db,
            proposal_id,
            mode=mode,
            reverted_at=row.reverted_at,
        )
        # Both Git and the structured revert (#596) can finalize here. The
        # reverted row participates in proposal_suppression's cooldown pool.
        if (
            active_build(db, row.project_id, correction_proposal_id=f"revert:{row.id}")
            is None
        ):
            add_queued_build(
                db,
                "incremental",
                actor_name,
                correction_proposal_id=f"revert:{row.id}",
                project_id=row.project_id,
            )
        db.flush()
        result = ProposalView.model_validate(row)
    if source_dir_val:
        _remove_revert_journal(Path(source_dir_val), proposal_id)
    project_context.wake_build_queue()
    _wake_impact_recovery()
    return result


def _find_revert_commit(root: Path, commit_sha: str) -> str | None:
    needle = f"This reverts commit {commit_sha}."
    try:
        commits = (
            git(
                root,
                "log",
                "--all",
                "--format=%H",
                "--fixed-strings",
                "--grep",
                needle,
            )
            .decode()
            .splitlines()
        )
    except ValueError:
        return None
    matches = [
        sha
        for sha in commits
        if needle in git(root, "show", "-s", "--format=%B", sha).decode()
    ]
    if len(matches) > 1:
        raise ValueError("Multiple revert commits for one correction")
    return matches[0] if matches else None


def _recover_structured_revert_write(
    root: Path, journal: Mapping[str, Any], source_path: str
) -> str | None:
    """Finish a structured YAML write, or undo an uncommitted one."""
    path = safe(root, relative(source_path))
    current_exists = path.is_file()
    current = path.read_text(encoding="utf-8") if current_exists else ""
    before_existed = bool(journal.get("before_existed", True))
    before_content = str(journal.get("before_content") or "")
    after_content = str(journal.get("after_content") or "")
    delete_file = bool(journal.get("delete_file"))
    staged = [
        item
        for item in git(root, "diff", "--cached", "--name-only").decode().splitlines()
        if item
    ]

    written = (
        (not current_exists)
        if delete_file
        else (current_exists and current == after_content)
    )
    if written:
        if any(item != source_path for item in staged):
            raise ValueError(
                "Unrelated staged changes prevent structured revert recovery"
            )
        if not staged:
            git(root, "add", "--", source_path)
        git(
            root,
            "commit",
            "--quiet",
            "--allow-empty",
            "-m",
            str(journal["commit_message"]),
            author=str(journal.get("actor_name") or "system"),
        )
        return git(root, "rev-parse", "HEAD").decode().strip()

    untouched = current_exists == before_existed and (
        not current_exists or current == before_content
    )
    if untouched:
        if source_path in staged:
            _unstage_path(root, source_path)
        return None

    raise ValueError("Semantic overrides changed during structured revert recovery")


@dataclass(frozen=True)
class _RevertingSnapshot:
    id: str
    repo_dir: str | None
    commit_sha: str | None
    reviewer_id: str | None
    reviewer_name: str | None


def _recover_git_reverting_row(snap: _RevertingSnapshot) -> None:
    if not snap.repo_dir:
        prior = "approved" if snap.reviewer_id is not None else "auto_applied"
        _restore_reverting_row(snap.id, prior)
        return
    with repository(snap.repo_dir) as root:
        journal = _read_revert_journal(root, snap.id)
        prior_status = (
            str(journal["prior_status"])
            if journal and journal.get("prior_status") in {"approved", "auto_applied"}
            else ("approved" if snap.reviewer_id is not None else "auto_applied")
        )
        commit_sha = (
            str(journal["commit_sha"])
            if journal and journal.get("commit_sha")
            else (snap.commit_sha or "")
        )
        actor_name = (
            str(journal["actor_name"])
            if journal and journal.get("actor_name")
            else (snap.reviewer_name or "system")
        )
        mode = (
            str(journal.get("mode") or "git")
            if journal and journal.get("mode") in {"git", "structured"}
            else "git"
        )
        matched_sha = _find_revert_commit(root, commit_sha) if commit_sha else None
        if matched_sha:
            _finalize_revert(
                snap.id,
                matched_sha,
                actor_name,
                mode=mode,
                actor_id=str(journal.get("actor_id") or "system")
                if journal
                else "system",
            )
            return
        if mode == "structured":
            source_path = str(journal.get("source_path") or "") if journal else ""
            if not source_path:
                raise ValueError("Structured revert journal has no target file")
            if journal and (
                journal.get("override") is True or source_path == OVERRIDE_RELATIVE_PATH
            ):
                current = override_snapshot(root)
                if current == str(journal.get("before_content") or ""):
                    _remove_revert_journal(root, snap.id)
                    _restore_reverting_row(snap.id, prior_status)
                    return
                if current == str(journal.get("after_content") or ""):
                    raise ValueError(
                        "Structured override revert changed without a commit"
                    )
                raise ValueError("Semantic overrides changed during revert recovery")
            written_sha = _recover_structured_revert_write(root, journal, source_path)
            if written_sha:
                _finalize_revert(snap.id, written_sha, actor_name, mode="structured")
                return
            _remove_revert_journal(root, snap.id)
            _restore_reverting_row(snap.id, prior_status)
            return
        _abort_revert_if_active(root)
        _remove_revert_journal(root, snap.id)
        _restore_reverting_row(snap.id, prior_status)


def recover_reverting(only_id: str | None = None) -> None:
    """Recover correction reverts interrupted around git revert or DB finalization."""
    with sessions()() as db:
        query = db.query(CorrectionProposal).filter_by(status="reverting")
        if only_id is not None:
            query = query.filter_by(id=only_id)
        snapshots = [
            _RevertingSnapshot(
                id=r.id,
                repo_dir=r.source_directory,
                commit_sha=r.commit_sha,
                reviewer_id=r.reviewer_id,
                reviewer_name=r.reviewer_name,
            )
            for r in query.all()
        ]
    for snap in snapshots:
        try:
            _recover_git_reverting_row(snap)
        except Exception:
            logger.exception("Could not recover revert for correction %s", snap.id)


@router.post("/api/v1/corrections/{proposal_id}/revert", response_model=ProposalView)
def revert(
    proposal_id: str,
    scope: Annotated[
        project_context.ProjectContext,
        Depends(project_permission_scope("correction.review")),
    ],
    requester: Annotated[Requester, Depends(rest_requester)],
):
    project_id = scope.project_id
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        actor_name = _token_name(db, requester.id)
        row = db.get(CorrectionProposal, proposal_id)
        if row is None or row.project_id != project_id:
            raise HTTPException(404, "Proposal not found")
        if row.status not in {"approved", "auto_applied"}:
            raise HTTPException(
                409, f"Proposal cannot be reverted from status {row.status}"
            )
        if not row.commit_sha or not row.source_directory:
            raise HTTPException(409, "Proposal has no Git commit to revert")
        try:
            _validate_git_author(actor_name)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        prior_status = row.status
        commit_sha = row.commit_sha
        source_dir = row.source_directory
        source_path = row.source_path
        target_kind = row.target_kind
        structured_patch = row.structured_patch
        original_snapshot = row.original
        applied_snapshot = row.patch
        structured_revert = bool(
            structured_patch
            and source_path
            and (row.target_kind == "override" or source_path == OVERRIDE_RELATIVE_PATH)
        )
        row.status = "reverting"
        rollback_generation = (
            _published_generation(db, project_id)
            if structured_revert and prior_status == "auto_applied"
            else None
        )

    attempted_revert = False
    try:
        if rollback_generation is not None:
            refs = {
                f"concept:{key}" if section == "concepts" else override_metric_ref(key)
                for section, key in _override_keys(json.loads(structured_patch))
                if section in {"concepts", "metrics"}
            }
            references = _metric_concept_references(
                project_id, refs, generation=rollback_generation
            )
            if references:
                raise RollbackDependencies(references)
        with repository(source_dir) as root:
            if git(root, "diff", "--cached", "--name-only"):
                raise HTTPException(409, "Source repository has staged changes")
            pre_revert_head = git(root, "rev-parse", "HEAD").decode().strip()
            if structured_revert:
                assert structured_patch is not None
                assert source_path is not None
                if source_path != OVERRIDE_RELATIVE_PATH:
                    guard_source_paths(
                        root,
                        [relative(source_path)],
                        operation="correction_revert",
                    )
                plan = _build_structured_revert_plan(
                    root,
                    proposal_id=proposal_id,
                    project_id=project_id,
                    target_kind=target_kind,
                    structured_patch=structured_patch,
                    original=original_snapshot,
                    applied=applied_snapshot,
                    source_path=source_path,
                    commit_sha=commit_sha,
                    auto_applied=prior_status == "auto_applied",
                )
                if rollback_generation is not None:
                    with sessions()() as db:
                        if _published_generation(db, project_id) != rollback_generation:
                            raise HTTPException(409, "发布代已切换，请重新检查回滚依赖")
                _write_revert_journal(
                    root,
                    proposal_id,
                    {
                        "proposal_id": proposal_id,
                        "prior_status": prior_status,
                        "commit_sha": commit_sha,
                        "pre_revert_head": pre_revert_head,
                        "actor_name": actor_name,
                        "actor_id": requester.id,
                        **plan,
                    },
                )
                attempted_revert = True
                if plan.get("override"):
                    apply_doc = _parse_override_snapshot(
                        plan["after_content"], "回滚后语义覆盖"
                    )
                    written = write_override_document_locked(
                        root,
                        apply_doc,
                        owner="approval",
                        commit_message=plan["commit_message"],
                        replace=True,
                    )
                    revert_sha = commit_override_changes(
                        root,
                        written,
                        message=plan["commit_message"],
                        author=actor_name,
                        allow_empty=True,
                    )
                    return _finalize_revert(
                        proposal_id,
                        revert_sha,
                        actor_name,
                        mode="structured",
                        actor_id=requester.id,
                    )
                path = safe(root, relative(source_path))
                if plan.get("delete_file"):
                    if path.exists():
                        path.unlink()
                else:
                    _atomic_write(path, plan["after_content"])
                git(root, "add", "--", source_path)
                git(
                    root,
                    "commit",
                    "--quiet",
                    "--allow-empty",
                    "-m",
                    plan["commit_message"],
                    author=actor_name,
                )
                revert_sha = git(root, "rev-parse", "HEAD").decode().strip()
                return _finalize_revert(
                    proposal_id, revert_sha, actor_name, mode="structured"
                )
            else:
                changed_paths = [
                    line
                    for line in git(
                        root,
                        "show",
                        "--pretty=format:",
                        "--name-only",
                        commit_sha,
                    )
                    .decode("utf-8", errors="replace")
                    .splitlines()
                    if line.strip()
                ]
                guard_source_paths(root, changed_paths, operation="correction_revert")
                _write_revert_journal(
                    root,
                    proposal_id,
                    {
                        "proposal_id": proposal_id,
                        "prior_status": prior_status,
                        "commit_sha": commit_sha,
                        "pre_revert_head": pre_revert_head,
                        "actor_name": actor_name,
                    },
                )
                attempted_revert = True
                try:
                    git(root, "revert", "--no-edit", commit_sha, author=actor_name)
                except ValueError as exc:
                    _abort_revert_if_active(root)
                    _remove_revert_journal(root, proposal_id)
                    _restore_reverting_row(proposal_id, prior_status)
                    raise HTTPException(409, f"Git revert failed: {exc}") from exc
                revert_sha = git(root, "rev-parse", "HEAD").decode().strip()
                return _finalize_revert(proposal_id, revert_sha, actor_name)
    except RollbackDependencies as exc:
        with sessions().begin() as db:
            row = db.get(CorrectionProposal, proposal_id)
            if row is not None and row.status == "reverting":
                row.status = prior_status
                report = json.loads(row.gate_report or "{}")
                report["rollback_review"] = {
                    "action": "needs_review",
                    "reason": "reverse_dependencies",
                    "dependencies": exc.references,
                }
                row.gate_report = json.dumps(report, ensure_ascii=False)
        raise HTTPException(409, str(exc)) from None
    except (HTTPException, CategoryFrozenError):
        if not attempted_revert:
            _restore_reverting_row(proposal_id, prior_status)
        raise
    except (OSError, ValueError) as exc:
        if attempted_revert:
            recover_reverting(proposal_id)
        else:
            _restore_reverting_row(proposal_id, prior_status)
        raise HTTPException(409, str(exc)) from exc


_OVERRIDE_SECTIONS = ("tables", "fields", "relationships", "metrics", "concepts")


class DocumentRevertSkipped(BaseModel):
    section: str
    key: str
    reason: str
    references: list[str] = Field(default_factory=list)


class DocumentRevertResult(BaseModel):
    doc_ref: str
    reverted: list[dict[str, str]]
    skipped: list[DocumentRevertSkipped]
    commit_sha: str | None = None


def _document_entry_refs(section: str, entry: Mapping[str, Any]) -> set[str]:
    refs = {
        item["doc_ref"]
        for item in entry.get("evidence") or ()
        if isinstance(item, Mapping) and isinstance(item.get("doc_ref"), str)
    }
    if not refs and section == "concepts":
        refs = {item for item in entry.get("references") or () if isinstance(item, str)}
    return refs


def revert_document_contributions(
    project_id: str, doc_ref: str, requester: Requester
) -> DocumentRevertResult:
    """Remove every override entry whose evidence names this document."""
    if not doc_ref.startswith("document:"):
        doc_ref = f"document:{doc_ref.lstrip('/')}"
    values = _settings(project_id)
    project = project_context.from_values(values, project_id)
    source_dir = project.source_directory_value
    if not source_dir:
        raise HTTPException(422, "Structured overrides require a source_directory")
    with sessions()() as db:
        actor_name = _token_name(db, requester.id)
    _validate_git_author(actor_name)

    reverted: list[dict[str, str]] = []
    skipped: list[DocumentRevertSkipped] = []
    with repository(source_dir) as root:
        if git(root, "diff", "--cached", "--name-only"):
            raise HTTPException(409, "Source repository has staged changes")
        before_content = override_snapshot(root)
        if not before_content:
            return DocumentRevertResult(doc_ref=doc_ref, reverted=[], skipped=skipped)
        document = _parse_override_snapshot(before_content, "当前语义覆盖")
        remove: dict[str, list[str]] = {}
        for section in _OVERRIDE_SECTIONS:
            for key, entry in (document.get(section) or {}).items():
                if not isinstance(entry, Mapping):
                    continue
                refs = _document_entry_refs(section, entry)
                if doc_ref not in refs:
                    continue
                others = sorted(refs - {doc_ref})
                if others:
                    skipped.append(
                        DocumentRevertSkipped(
                            section=section,
                            key=key,
                            reason="modified_by_other_document",
                            references=others,
                        )
                    )
                    continue
                remove.setdefault(section, []).append(key)

        for key in list(remove.get("concepts", ())):
            references = _metric_concept_references(project_id, {f"concept:{key}"})
            if references:
                remove["concepts"].remove(key)
                skipped.append(
                    DocumentRevertSkipped(
                        section="concepts",
                        key=key,
                        reason="downstream_dependencies",
                        references=references,
                    )
                )
        if not any(remove.values()):
            return DocumentRevertResult(doc_ref=doc_ref, reverted=[], skipped=skipped)

        patch = {
            section: {key: copy.deepcopy(document[section][key]) for key in keys}
            for section, keys in remove.items()
            if keys
        }
        after = copy.deepcopy(document)
        for section, keys in remove.items():
            for key in keys:
                after[section].pop(key, None)
        plan = _build_structured_revert_plan(
            root,
            proposal_id=f"document-contributions:{doc_ref}",
            project_id=project_id,
            target_kind="override",
            structured_patch=json.dumps(patch, ensure_ascii=False),
            original=dump_overrides_yaml(after),
            applied=before_content,
            source_path=OVERRIDE_RELATIVE_PATH,
            commit_sha="document-contributions",
            auto_applied=True,
        )
        message = f"按文档回滚 {doc_ref} 的语义贡献"
        apply_doc = _parse_override_snapshot(plan["after_content"], "回滚后语义覆盖")
        written = write_override_document_locked(
            root,
            apply_doc,
            owner="approval",
            commit_message=message,
            replace=True,
        )
        revert_sha = None
        if written:
            revert_sha = commit_override_changes(
                root,
                written,
                message=message,
                author=actor_name,
                allow_empty=True,
            )
        reverted = list(plan["covered_keys"])
    return DocumentRevertResult(
        doc_ref=doc_ref,
        reverted=reverted,
        skipped=skipped,
        commit_sha=revert_sha,
    )


@router.post(
    "/api/v1/projects/{project_id}/documents/{doc_ref:path}/revert-contributions",
    response_model=DocumentRevertResult,
)
def revert_document_contributions_route(
    doc_ref: str,
    scope: Annotated[
        project_context.ProjectContext,
        Depends(project_path_permission_scope("correction.review", allow_frozen=False)),
    ],
    requester: Annotated[Requester, Depends(rest_requester)],
):
    return revert_document_contributions(scope.project_id, doc_ref, requester)
