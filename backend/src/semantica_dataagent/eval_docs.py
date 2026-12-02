"""Docs passage evaluation baseline: strict annotation validation and replay."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .eval import _atomic_write, _report_paths

MIN_TOP_K = 1
MAX_TOP_K = 100
DEFAULT_TOP_K = 5
HIT_AT_K = 5
CANDIDATE_STAGE_PRE_RERANK = "post_fusion_pre_rerank"
DEFAULT_CANDIDATE_PREFIX_LIMIT = 30

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_DATASET_KEYS = frozenset({"project", "generation", "questions", "notes"})
_QUESTION_KEYS = frozenset(
    {
        "id",
        "question",
        "category",
        "top_k",
        "acceptable_passages",
        "notes",
        "key_question",
    }
)
_PASSAGE_KEYS = frozenset({"doc_id", "ref", "content_hash"})
_CANDIDATE_FILE_KEYS = frozenset(
    {
        "schema_version",
        "project",
        "generation",
        "default_top_k",
        "dataset_sha256",
        "candidate_stage",
        "rerank_applied",
        "candidate_prefix_limit",
        "questions",
    }
)
_CANDIDATE_QUESTION_KEYS = frozenset(
    {
        "id",
        "question",
        "category",
        "top_k",
        "candidate_count",
        "candidates",
        "retrieval_error",
        "duration_ms",
    }
)


class DocsEvalError(ValueError):
    """Raised when a docs passage evaluation run cannot proceed."""


class DocsEvalValidationError(DocsEvalError):
    """Raised when an annotation dataset or frozen candidate snapshot is invalid."""


@dataclass(frozen=True, slots=True)
class AcceptablePassage:
    """Annotated acceptable passage anchor for a docs evaluation question."""

    doc_id: str
    ref: str
    content_hash: str

    def to_dict(self) -> dict[str, str]:
        return {
            "doc_id": self.doc_id,
            "ref": self.ref,
            "content_hash": self.content_hash,
        }


@dataclass(frozen=True, slots=True)
class DocsEvalQuestion:
    """Single annotated docs passage retrieval evaluation question."""

    id: str
    question: str
    acceptable_passages: tuple[AcceptablePassage, ...]
    category: str | None = None
    top_k: int | None = None
    notes: str = ""
    key_question: bool = False

    @property
    def answerable(self) -> bool:
        return len(self.acceptable_passages) > 0


@dataclass(frozen=True, slots=True)
class DocsEvalDataset:
    """Validated docs passage evaluation dataset bound to a project and generation."""

    project: str
    generation: str
    questions: tuple[DocsEvalQuestion, ...]
    notes: str = ""
    source: str | None = None
    sha256: str | None = None


@dataclass(frozen=True, slots=True)
class FrozenQuestionCandidates:
    """Frozen candidate list for a single question, reusable across paired runs."""

    id: str
    question: str
    category: str | None
    top_k: int | None
    candidates: tuple[dict[str, Any], ...]
    retrieval_error: str | None = None
    duration_ms: int | None = None


@dataclass(frozen=True, slots=True)
class FrozenDocsCandidates:
    """Frozen candidate snapshot bound to a specific project and generation."""

    project: str
    generation: str
    default_top_k: int
    questions: tuple[FrozenQuestionCandidates, ...]
    dataset_sha256: str | None = None
    candidate_stage: str | None = None
    rerank_applied: bool | None = None
    candidate_prefix_limit: int | None = None
    source: str | None = None
    sha256: str | None = None


def compute_content_hash(content: str) -> str:
    """Return the canonical UTF-8 SHA-256 hex digest of passage text."""
    if not isinstance(content, str):
        raise TypeError("passage content must be a string")
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _check_allowed_keys(
    mapping: Mapping[str, Any], allowed: frozenset[str], where: str
) -> None:
    extra = sorted(set(mapping.keys()) - allowed)
    if extra:
        raise DocsEvalValidationError(
            f"{where} contains unsupported field(s): {', '.join(extra)}"
        )


def _require_identifier(value: Any, field: str, where: str) -> str:
    if not isinstance(value, str):
        raise DocsEvalValidationError(f"{where}.{field} must be a non-empty string")
    if (
        not value
        or value != value.strip()
        or any(ch.isspace() or ord(ch) < 32 for ch in value)
    ):
        raise DocsEvalValidationError(
            f"{where}.{field} must be a non-empty string without whitespace or control chars"
        )
    return value


def _require_anchor_str(value: Any, field: str, where: str) -> str:
    if not isinstance(value, str):
        raise DocsEvalValidationError(f"{where}.{field} must be a non-empty string")
    if not value or value != value.strip() or any(ord(ch) < 32 for ch in value):
        raise DocsEvalValidationError(
            f"{where}.{field} must be a non-empty string without leading/trailing whitespace"
        )
    return value


def _require_question_text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DocsEvalValidationError(f"{where}.question must be a non-empty string")
    return value.strip()


def _validate_optional_category(mapping: Mapping[str, Any], where: str) -> str | None:
    if "category" not in mapping or mapping["category"] is None:
        return None
    value = mapping["category"]
    if not isinstance(value, str):
        raise DocsEvalValidationError(f"{where}.category must be a string")
    if not value or value != value.strip() or any(ord(ch) < 32 for ch in value):
        raise DocsEvalValidationError(
            f"{where}.category must be a non-empty string without leading/trailing whitespace"
        )
    return value


def _validate_optional_top_k(mapping: Mapping[str, Any], where: str) -> int | None:
    if "top_k" not in mapping or mapping["top_k"] is None:
        return None
    value = mapping["top_k"]
    if isinstance(value, bool) or not isinstance(value, int):
        raise DocsEvalValidationError(f"{where}.top_k must be an integer")
    if not MIN_TOP_K <= value <= MAX_TOP_K:
        raise DocsEvalValidationError(
            f"{where}.top_k must be between {MIN_TOP_K} and {MAX_TOP_K}"
        )
    return value


def _validate_optional_notes(mapping: Mapping[str, Any], where: str) -> str:
    if "notes" not in mapping or mapping["notes"] is None:
        return ""
    value = mapping["notes"]
    if not isinstance(value, str):
        raise DocsEvalValidationError(f"{where}.notes must be a string")
    return value.strip()


def _validate_optional_bool(
    mapping: Mapping[str, Any], field: str, where: str, *, default: bool = False
) -> bool:
    if field not in mapping or mapping[field] is None:
        return default
    value = mapping[field]
    if not isinstance(value, bool):
        raise DocsEvalValidationError(f"{where}.{field} must be a boolean")
    return value


def _validate_content_hash(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise DocsEvalValidationError(
            f"{where}.content_hash must be a 64-character SHA-256 hex digest"
        )
    return value.lower()


def validate_docs_eval_payload(
    payload: Any,
    *,
    source: str | None = None,
    sha256: str | None = None,
) -> DocsEvalDataset:
    """Strictly validate a parsed docs passage annotation payload."""
    if not isinstance(payload, Mapping):
        raise DocsEvalValidationError("docs eval dataset must be a YAML/JSON object")
    _check_allowed_keys(payload, _DATASET_KEYS, "dataset")
    project = _require_identifier(payload.get("project"), "project", "dataset")
    generation = _require_identifier(payload.get("generation"), "generation", "dataset")
    notes = _validate_optional_notes(payload, "dataset")

    raw_questions = payload.get("questions")
    if not isinstance(raw_questions, list) or not raw_questions:
        raise DocsEvalValidationError("dataset.questions must be a non-empty list")

    questions: list[DocsEvalQuestion] = []
    seen_ids: set[str] = set()
    for index, row in enumerate(raw_questions, 1):
        if not isinstance(row, Mapping):
            raise DocsEvalValidationError(f"question #{index} must be an object")
        label = row.get("id") if isinstance(row.get("id"), str) else "no-id"
        where = f"question #{index} ({label})"
        _check_allowed_keys(row, _QUESTION_KEYS, where)

        question_id = _require_identifier(row.get("id"), "id", where)
        if question_id in seen_ids:
            raise DocsEvalValidationError(f"duplicate question id: {question_id}")
        seen_ids.add(question_id)

        question_text = _require_question_text(row.get("question"), where)
        category = _validate_optional_category(row, where)
        top_k = _validate_optional_top_k(row, where)

        candidate_count = row.get("candidate_count")
        if candidate_count is not None and (
            isinstance(candidate_count, bool)
            or not isinstance(candidate_count, int)
            or candidate_count < 0
        ):
            raise DocsEvalValidationError(
                f"{where}.candidate_count must be a non-negative integer"
            )
        q_notes = _validate_optional_notes(row, where)
        key_question = _validate_optional_bool(row, "key_question", where)

        if "acceptable_passages" not in row:
            raise DocsEvalValidationError(f"{where}.acceptable_passages is required")
        raw_passages = row["acceptable_passages"]
        if not isinstance(raw_passages, list):
            raise DocsEvalValidationError(f"{where}.acceptable_passages must be a list")

        passages: list[AcceptablePassage] = []
        seen_refs: set[str] = set()
        for p_idx, item in enumerate(raw_passages, 1):
            p_where = f"{where}.acceptable_passages[{p_idx}]"
            if not isinstance(item, Mapping):
                raise DocsEvalValidationError(f"{p_where} must be an object")
            _check_allowed_keys(item, _PASSAGE_KEYS, p_where)
            doc_id = _require_anchor_str(item.get("doc_id"), "doc_id", p_where)
            ref = _require_anchor_str(item.get("ref"), "ref", p_where)
            if ref in seen_refs:
                raise DocsEvalValidationError(
                    f"{where} has duplicate acceptable passage ref: {ref}"
                )
            seen_refs.add(ref)
            content_hash = _validate_content_hash(item.get("content_hash"), p_where)
            passages.append(
                AcceptablePassage(
                    doc_id=doc_id,
                    ref=ref,
                    content_hash=content_hash,
                )
            )

        questions.append(
            DocsEvalQuestion(
                id=question_id,
                question=question_text,
                acceptable_passages=tuple(passages),
                category=category,
                top_k=top_k,
                notes=q_notes,
                key_question=key_question,
            )
        )

    return DocsEvalDataset(
        project=project,
        generation=generation,
        questions=tuple(questions),
        notes=notes,
        source=source,
        sha256=sha256,
    )


def load_docs_eval_dataset(
    path: str | Path, *, text: str | None = None
) -> DocsEvalDataset:
    """Load and strictly validate a docs passage annotation YAML file."""
    source_path = Path(path)
    raw = text if text is not None else source_path.read_text(encoding="utf-8")
    try:
        payload = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise DocsEvalValidationError(f"invalid docs eval YAML: {exc}") from None
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return validate_docs_eval_payload(payload, source=source_path.name, sha256=digest)


def validate_frozen_candidates_payload(
    payload: Any, *, source: str | None = None, sha256: str | None = None
) -> FrozenDocsCandidates:
    """Validate a frozen candidate snapshot payload."""
    if not isinstance(payload, Mapping):
        raise DocsEvalValidationError("frozen candidates must be a JSON/YAML object")
    _check_allowed_keys(payload, _CANDIDATE_FILE_KEYS, "candidates")
    project = _require_identifier(payload.get("project"), "project", "candidates")
    generation = _require_identifier(
        payload.get("generation"), "generation", "candidates"
    )
    default_top_k = payload.get("default_top_k", DEFAULT_TOP_K)
    if isinstance(default_top_k, bool) or not isinstance(default_top_k, int):
        raise DocsEvalValidationError("candidates.default_top_k must be an integer")
    if not MIN_TOP_K <= default_top_k <= MAX_TOP_K:
        raise DocsEvalValidationError(
            f"candidates.default_top_k must be between {MIN_TOP_K} and {MAX_TOP_K}"
        )

    dataset_sha256 = payload.get("dataset_sha256")
    if dataset_sha256 is not None:
        dataset_sha256 = _validate_content_hash(dataset_sha256, "candidates")

    candidate_stage = payload.get("candidate_stage")
    if candidate_stage is not None:
        if not isinstance(candidate_stage, str) or not candidate_stage.strip():
            raise DocsEvalValidationError(
                "candidates.candidate_stage must be a non-empty string"
            )
        candidate_stage = candidate_stage.strip()

    rerank_applied = payload.get("rerank_applied")
    if rerank_applied is not None and not isinstance(rerank_applied, bool):
        raise DocsEvalValidationError("candidates.rerank_applied must be a boolean")

    candidate_prefix_limit = payload.get("candidate_prefix_limit")
    if candidate_prefix_limit is not None and (
        isinstance(candidate_prefix_limit, bool)
        or not isinstance(candidate_prefix_limit, int)
        or candidate_prefix_limit < 1
    ):
        raise DocsEvalValidationError(
            "candidates.candidate_prefix_limit must be a positive integer"
        )

    raw_questions = payload.get("questions")
    if not isinstance(raw_questions, list) or not raw_questions:
        raise DocsEvalValidationError("candidates.questions must be a non-empty list")

    entries: list[FrozenQuestionCandidates] = []
    seen_ids: set[str] = set()
    for index, row in enumerate(raw_questions, 1):
        if not isinstance(row, Mapping):
            raise DocsEvalValidationError(
                f"candidates.questions[{index}] must be an object"
            )
        label = row.get("id") if isinstance(row.get("id"), str) else "no-id"
        where = f"candidates.questions[{index}] ({label})"
        _check_allowed_keys(row, _CANDIDATE_QUESTION_KEYS, where)
        qid = _require_identifier(row.get("id"), "id", where)
        if qid in seen_ids:
            raise DocsEvalValidationError(f"duplicate candidate question id: {qid}")
        seen_ids.add(qid)
        question_text = _require_question_text(row.get("question"), where)
        category = _validate_optional_category(row, where)
        top_k = _validate_optional_top_k(row, where)

        candidate_count = row.get("candidate_count")
        if candidate_count is not None and (
            isinstance(candidate_count, bool)
            or not isinstance(candidate_count, int)
            or candidate_count < 0
        ):
            raise DocsEvalValidationError(
                f"{where}.candidate_count must be a non-negative integer"
            )

        raw_candidates = row.get("candidates")
        if not isinstance(raw_candidates, list):
            raise DocsEvalValidationError(f"{where}.candidates must be a list")
        normalized_candidates: list[dict[str, Any]] = []
        for c_idx, cand in enumerate(raw_candidates, 1):
            if not isinstance(cand, Mapping):
                raise DocsEvalValidationError(
                    f"{where}.candidates[{c_idx}] must be an object"
                )
            normalized_candidates.append(dict(cand))

        retrieval_error = row.get("retrieval_error")
        if retrieval_error is not None and not isinstance(retrieval_error, str):
            raise DocsEvalValidationError(
                f"{where}.retrieval_error must be a string or null"
            )
        duration_ms = row.get("duration_ms")
        if "duration_ms" in row and (
            isinstance(duration_ms, bool)
            or not isinstance(duration_ms, int)
            or duration_ms < 0
        ):
            raise DocsEvalValidationError(
                f"{where}.duration_ms must be a non-negative integer"
            )

        entries.append(
            FrozenQuestionCandidates(
                id=qid,
                question=question_text,
                category=category,
                top_k=top_k,
                candidates=tuple(normalized_candidates),
                retrieval_error=retrieval_error,
                duration_ms=duration_ms,
            )
        )

    return FrozenDocsCandidates(
        project=project,
        generation=generation,
        default_top_k=default_top_k,
        questions=tuple(entries),
        dataset_sha256=dataset_sha256,
        candidate_stage=candidate_stage,
        rerank_applied=rerank_applied,
        candidate_prefix_limit=candidate_prefix_limit,
        source=source,
        sha256=sha256,
    )


def load_frozen_candidates(
    path: str | Path, *, text: str | None = None
) -> FrozenDocsCandidates:
    """Load and validate a frozen candidate snapshot JSON or YAML file."""
    source_path = Path(path)
    raw = text if text is not None else source_path.read_text(encoding="utf-8")
    try:
        payload = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise DocsEvalValidationError(f"invalid candidates file: {exc}") from None
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return validate_frozen_candidates_payload(
        payload, source=source_path.name, sha256=digest
    )


def save_frozen_candidates(path: str | Path, snapshot: Mapping[str, Any]) -> Path:
    """Atomically persist a frozen candidate snapshot as formatted JSON."""
    target = Path(path)
    serialized = (
        json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )
    _atomic_write(target, serialized)
    return target


def _extract_content_hash(hit: Mapping[str, Any]) -> tuple[str | None, bool]:
    raw_content = hit.get("content")
    if isinstance(raw_content, str):
        return compute_content_hash(raw_content), True
    declared = hit.get("content_hash")
    if isinstance(declared, str) and _SHA256_RE.fullmatch(declared):
        return declared.lower(), False
    return None, False


def _prepare_frozen_candidate(hit: Mapping[str, Any]) -> dict[str, Any]:
    record = dict(hit)
    actual_hash, _ = _extract_content_hash(record)
    if actual_hash is not None:
        record["content_hash"] = actual_hash
    return record


def evaluate_candidate_match(
    hit: Mapping[str, Any],
    acceptable_by_ref: Mapping[str, AcceptablePassage],
    *,
    strict_content_hash: bool,
) -> dict[str, Any]:
    raw_ref = hit.get("ref")
    ref = raw_ref if isinstance(raw_ref, str) else str(raw_ref or "")
    raw_doc_id = hit.get("doc_id")
    doc_id = str(raw_doc_id) if raw_doc_id is not None else None
    actual_hash, content_present = _extract_content_hash(hit)
    anchor = acceptable_by_ref.get(ref)

    matched = False
    content_hash_matched: bool | None = None
    content_hash_drift = False
    doc_id_mismatch = False
    expected_hash: str | None = None

    if anchor is not None:
        expected_hash = anchor.content_hash
        doc_id_mismatch = doc_id is not None and doc_id != anchor.doc_id
        if actual_hash is not None:
            content_hash_matched = actual_hash == expected_hash
            content_hash_drift = not content_hash_matched
        if doc_id_mismatch:
            matched = False
        elif strict_content_hash:
            matched = content_hash_matched is True
        else:
            matched = True

    return {
        "ref": ref,
        "doc_id": doc_id,
        "actual_hash": actual_hash,
        "content_present": content_present,
        "anchor": anchor,
        "expected_hash": expected_hash,
        "matched": matched,
        "content_hash_matched": content_hash_matched,
        "content_hash_drift": content_hash_drift,
        "doc_id_mismatch": doc_id_mismatch,
    }


def score_docs_question(
    question: DocsEvalQuestion,
    hits: Sequence[Mapping[str, Any]] | None,
    *,
    project: str,
    generation: str,
    top_k: int | None = None,
    retrieval_error: str | None = None,
    duration_ms: int = 0,
    strict_content_hash: bool = False,
) -> dict[str, Any]:
    """Score one docs question against an ordered list of retrieved candidate hits."""
    effective_top_k = (
        top_k
        if top_k is not None
        else (question.top_k if question.top_k is not None else DEFAULT_TOP_K)
    )
    if isinstance(effective_top_k, bool) or not isinstance(effective_top_k, int):
        raise DocsEvalValidationError("top_k must be an integer")
    if not MIN_TOP_K <= effective_top_k <= MAX_TOP_K:
        raise DocsEvalValidationError(
            f"top_k must be between {MIN_TOP_K} and {MAX_TOP_K}"
        )

    raw_hits = list(hits or [])
    prefix_slice = raw_hits[: max(DEFAULT_CANDIDATE_PREFIX_LIMIT, effective_top_k)]
    acceptable_by_ref = {item.ref: item for item in question.acceptable_passages}

    retrieved_passages: list[dict[str, Any]] = []
    drifted_passages: list[dict[str, Any]] = []
    unverified_content_refs: list[str] = []
    matched_acceptable_refs: list[str] = []
    seen_matched_refs: set[str] = set()
    matched_ranks: list[int] = []

    prefix_first_hit_rank: int | None = None
    for rank, hit in enumerate(prefix_slice, 1):
        if not isinstance(hit, Mapping):
            raise DocsEvalValidationError(
                f"retrieved candidate at rank {rank} for {question.id} must be a mapping"
            )
        checked = evaluate_candidate_match(
            hit, acceptable_by_ref, strict_content_hash=strict_content_hash
        )
        if checked["matched"] and prefix_first_hit_rank is None:
            prefix_first_hit_rank = rank

        if rank > effective_top_k:
            continue

        anchor = checked["anchor"]
        ref = checked["ref"]
        doc_id = checked["doc_id"]
        actual_hash = checked["actual_hash"]
        expected_hash = checked["expected_hash"]
        content_hash_drift = checked["content_hash_drift"]
        doc_id_mismatch = checked["doc_id_mismatch"]

        if anchor is not None:
            if actual_hash is None and ref not in unverified_content_refs:
                unverified_content_refs.append(ref)
            if doc_id_mismatch or content_hash_drift:
                drifted_passages.append(
                    {
                        "question_id": question.id,
                        "rank": rank,
                        "doc_id": doc_id,
                        "expected_doc_id": anchor.doc_id,
                        "ref": ref,
                        "expected_content_hash": expected_hash,
                        "actual_content_hash": actual_hash,
                        "doc_id_mismatch": doc_id_mismatch,
                        "content_hash_drift": content_hash_drift,
                    }
                )

        if checked["matched"]:
            matched_ranks.append(rank)
            if ref not in seen_matched_refs:
                seen_matched_refs.add(ref)
                matched_acceptable_refs.append(ref)

        passage_entry: dict[str, Any] = {
            "rank": rank,
            "doc_id": doc_id,
            "ref": ref,
            "content_hash": actual_hash,
            "content_present": checked["content_present"],
            "matched_acceptable": checked["matched"],
            "content_hash_matched": checked["content_hash_matched"],
            "content_hash_drift": content_hash_drift,
            "doc_id_mismatch": doc_id_mismatch,
            "expected_content_hash": expected_hash,
        }
        for optional_key in ("section", "category", "path", "score", "sources"):
            if optional_key in hit and hit[optional_key] is not None:
                value = hit[optional_key]
                passage_entry[optional_key] = (
                    list(value) if optional_key == "sources" else value
                )
        retrieved_passages.append(passage_entry)

    retrieved_refs = [entry["ref"] for entry in retrieved_passages]
    missing_acceptable_refs = [
        item.ref
        for item in question.acceptable_passages
        if item.ref not in seen_matched_refs
    ]
    first_hit_rank = matched_ranks[0] if matched_ranks else None
    top_k_lt_5 = effective_top_k < HIT_AT_K

    if question.answerable:
        covered: bool | None = first_hit_rank is not None
        window_covered: bool | None = covered
        prefix_covered: bool | None = prefix_first_hit_rank is not None
        recalled_outside_window = bool(prefix_covered and not covered)
        reciprocal_rank: float | None = (
            1.0 / first_hit_rank if first_hit_rank is not None else 0.0
        )
        acceptable_passage_recall: float | None = len(matched_acceptable_refs) / len(
            question.acceptable_passages
        )
        hit_at_5: bool | None = (
            None
            if top_k_lt_5
            else (first_hit_rank is not None and first_hit_rank <= HIT_AT_K)
        )
        if retrieval_error:
            status = "retrieval_error"
        elif top_k_lt_5:
            status = "hit_within_top_k" if covered else "missed"
        elif hit_at_5:
            status = "hit_top5"
        elif covered or prefix_covered:
            status = "recalled_below_5"
        else:
            status = "missed"
    else:
        covered = None
        window_covered = None
        prefix_covered = None
        recalled_outside_window = False
        reciprocal_rank = None
        acceptable_passage_recall = None
        hit_at_5 = None
        status = "retrieval_error" if retrieval_error else "unanswerable"

    return {
        "id": question.id,
        "question": question.question,
        "category": question.category,
        "notes": question.notes,
        "project": project,
        "generation": generation,
        "top_k": effective_top_k,
        "top_k_lt_5": top_k_lt_5,
        "answerable": question.answerable,
        "acceptable_passages": [
            item.to_dict() for item in question.acceptable_passages
        ],
        "retrieved_count": len(retrieved_passages),
        "available_candidate_count": len(raw_hits),
        "retrieved_refs": retrieved_refs,
        "retrieved_passages": retrieved_passages,
        "matched_acceptable_refs": matched_acceptable_refs,
        "missing_acceptable_refs": missing_acceptable_refs,
        "covered": covered,
        "window_covered": window_covered,
        "prefix_covered": prefix_covered,
        "prefix_first_hit_rank": prefix_first_hit_rank,
        "recalled_outside_window": recalled_outside_window,
        "hit_at_5": hit_at_5,
        "first_hit_rank": first_hit_rank,
        "matched_ranks": matched_ranks,
        "reciprocal_rank": reciprocal_rank,
        "acceptable_passage_recall": acceptable_passage_recall,
        "status": status,
        "content_hash_drift": bool(drifted_passages),
        "drifted_passages": drifted_passages,
        "unverified_content_refs": unverified_content_refs,
        "retrieval_error": retrieval_error,
        "duration_ms": duration_ms,
    }


def _ratio(numerator: float, denominator: int) -> dict[str, int | float | None]:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "value": (numerator / denominator) if denominator > 0 else None,
    }


def _p95(values: Sequence[int]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return float(ordered[index])


def aggregate_docs_results(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate per-question scores while keeping unanswerable and top_k < 5 separate."""
    answerable_ge5 = [
        row for row in results if row["answerable"] and not row["top_k_lt_5"]
    ]
    top_k_lt_5_all = [row for row in results if row["top_k_lt_5"]]
    top_k_lt_5_answerable = [row for row in top_k_lt_5_all if row["answerable"]]
    unanswerable_all = [row for row in results if not row["answerable"]]

    ge5_count = len(answerable_ge5)
    ge5_covered = sum(1 for row in answerable_ge5 if row["covered"])
    ge5_prefix_covered = sum(
        1
        for row in answerable_ge5
        if (
            row.get("prefix_covered")
            if row.get("prefix_covered") is not None
            else row["covered"]
        )
    )
    ge5_outside_window = sum(
        1 for row in answerable_ge5 if row.get("recalled_outside_window")
    )
    ge5_hit5 = sum(1 for row in answerable_ge5 if row["hit_at_5"])
    ge5_mrr_sum = sum(float(row["reciprocal_rank"] or 0.0) for row in answerable_ge5)

    lt5_answerable_count = len(top_k_lt_5_answerable)
    lt5_covered = sum(1 for row in top_k_lt_5_answerable if row["covered"])
    lt5_prefix_covered = sum(
        1
        for row in top_k_lt_5_answerable
        if (
            row.get("prefix_covered")
            if row.get("prefix_covered") is not None
            else row["covered"]
        )
    )
    lt5_mrr_sum = sum(
        float(row["reciprocal_rank"] or 0.0) for row in top_k_lt_5_answerable
    )

    drift_items = [
        item for row in results for item in (row.get("drifted_passages") or [])
    ]
    drifted_questions = sum(1 for row in results if row.get("content_hash_drift"))
    unverified_questions = sum(
        1 for row in results if row.get("unverified_content_refs")
    )
    durations = [int(row.get("duration_ms") or 0) for row in results]

    counts = {
        "total_questions": len(results),
        "answerable_questions": ge5_count + lt5_answerable_count,
        "answerable_top_k_ge_5": ge5_count,
        "answerable_top_k_lt_5": lt5_answerable_count,
        "top_k_lt_5_total": len(top_k_lt_5_all),
        "unanswerable_questions": len(unanswerable_all),
        "unanswerable_top_k_lt_5": sum(
            1 for row in unanswerable_all if row["top_k_lt_5"]
        ),
        "retrieval_errors": sum(1 for row in results if row.get("retrieval_error")),
        "content_hash_drifted_questions": drifted_questions,
        "content_hash_drifts": len(drift_items),
        "unverified_content_questions": unverified_questions,
    }

    metrics = {
        "cohort": "answerable_top_k_ge_5",
        "questions": ge5_count,
        "candidate_coverage": _ratio(ge5_covered, ge5_count),
        "window_coverage": _ratio(ge5_covered, ge5_count),
        "fusion_prefix_coverage": _ratio(ge5_prefix_covered, ge5_count),
        "hit_at_5": _ratio(ge5_hit5, ge5_count),
        "mrr": _ratio(ge5_mrr_sum, ge5_count),
        "recalled_below_5": sum(
            1 for row in answerable_ge5 if row["status"] == "recalled_below_5"
        ),
        "recalled_outside_window": ge5_outside_window,
        "missed": sum(1 for row in answerable_ge5 if row["status"] == "missed"),
    }

    top_k_lt_5 = {
        "cohort": "top_k_lt_5",
        "total_questions": len(top_k_lt_5_all),
        "answerable_questions": lt5_answerable_count,
        "unanswerable_questions": len(top_k_lt_5_all) - lt5_answerable_count,
        "candidate_coverage": _ratio(lt5_covered, lt5_answerable_count),
        "window_coverage": _ratio(lt5_covered, lt5_answerable_count),
        "fusion_prefix_coverage": _ratio(lt5_prefix_covered, lt5_answerable_count),
        "hit_at_5": {
            "applicable": False,
            "reason": "top_k < 5",
            "numerator": None,
            "denominator": 0,
            "value": None,
        },
        "mrr": _ratio(lt5_mrr_sum, lt5_answerable_count),
        "question_ids": [row["id"] for row in top_k_lt_5_all],
    }

    unanswerable = {
        "cohort": "unanswerable",
        "questions": len(unanswerable_all),
        "top_k_lt_5_questions": counts["unanswerable_top_k_lt_5"],
        "questions_with_hits": sum(
            1 for row in unanswerable_all if row["retrieved_count"] > 0
        ),
        "zero_hit_questions": sum(
            1 for row in unanswerable_all if row["retrieved_count"] == 0
        ),
        "total_retrieved_passages": sum(
            row["retrieved_count"] for row in unanswerable_all
        ),
        "question_ids": [row["id"] for row in unanswerable_all],
    }

    drift = {
        "drifted_questions": drifted_questions,
        "drifted_passages": len(drift_items),
        "unverified_questions": unverified_questions,
        "items": drift_items,
    }

    timing = {
        "total_ms": sum(durations),
        "mean_ms": (sum(durations) / len(durations)) if durations else 0.0,
        "p95_ms": _p95(durations),
    }

    return {
        "counts": counts,
        "metrics": metrics,
        "top_k_lt_5": top_k_lt_5,
        "unanswerable": unanswerable,
        "drift": drift,
        "timing": timing,
    }


def _resolve_frozen_entries(
    dataset: DocsEvalDataset,
    candidates: FrozenDocsCandidates | Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    effective_project: str,
    effective_generation: str,
    default_top_k: int,
) -> tuple[dict[str, FrozenQuestionCandidates], str | None, str | None]:
    if isinstance(candidates, FrozenDocsCandidates):
        if candidates.project != effective_project:
            raise DocsEvalValidationError(
                f"frozen candidates project {candidates.project!r} does not match "
                f"target project {effective_project!r}"
            )
        if candidates.generation != effective_generation:
            raise DocsEvalValidationError(
                f"frozen candidates generation {candidates.generation!r} does not match "
                f"target generation {effective_generation!r}"
            )
        if (
            candidates.dataset_sha256 is not None
            and dataset.sha256 is not None
            and candidates.dataset_sha256 != dataset.sha256
        ):
            raise DocsEvalValidationError(
                "frozen candidates dataset_sha256 does not match the question dataset"
            )
        by_id = {entry.id: entry for entry in candidates.questions}
        missing = [q.id for q in dataset.questions if q.id not in by_id]
        if missing:
            raise DocsEvalValidationError(
                f"frozen candidates missing question(s): {', '.join(missing)}"
            )
        for q in dataset.questions:
            entry = by_id[q.id]
            if entry.question != q.question:
                raise DocsEvalValidationError(
                    f"frozen candidates question text mismatch for {q.id}"
                )
            if entry.category != q.category:
                raise DocsEvalValidationError(
                    f"frozen candidates category mismatch for {q.id}"
                )
            expected_top_k = q.top_k if q.top_k is not None else default_top_k
            if entry.top_k is not None and entry.top_k < expected_top_k:
                raise DocsEvalValidationError(
                    f"frozen candidates top_k ({entry.top_k}) for {q.id} is smaller "
                    f"than required top_k ({expected_top_k})"
                )
        return by_id, candidates.source, candidates.sha256

    if isinstance(candidates, Mapping):
        by_id = {}
        missing = [q.id for q in dataset.questions if q.id not in candidates]
        if missing:
            raise DocsEvalValidationError(
                f"frozen candidates missing question(s): {', '.join(missing)}"
            )
        for q in dataset.questions:
            raw_list = candidates[q.id]
            if not isinstance(raw_list, Sequence) or isinstance(raw_list, (str, bytes)):
                raise DocsEvalValidationError(
                    f"candidates for {q.id} must be a sequence of mappings"
                )
            normalized = []
            for idx, item in enumerate(raw_list, 1):
                if not isinstance(item, Mapping):
                    raise DocsEvalValidationError(
                        f"candidate #{idx} for {q.id} must be a mapping"
                    )
                normalized.append(dict(item))
            by_id[q.id] = FrozenQuestionCandidates(
                id=q.id,
                question=q.question,
                category=q.category,
                top_k=q.top_k if q.top_k is not None else default_top_k,
                candidates=tuple(normalized),
            )
        return by_id, None, None

    raise TypeError(
        "candidates must be FrozenDocsCandidates or a mapping by question id"
    )


def build_frozen_candidates_snapshot(
    dataset: DocsEvalDataset,
    hits_by_question: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    project: str | None = None,
    generation: str | None = None,
    default_top_k: int = DEFAULT_TOP_K,
    retrieval_errors: Mapping[str, str | None] | None = None,
    durations_ms: Mapping[str, int] | None = None,
    candidate_stage: str | None = None,
    rerank_applied: bool | None = None,
    candidate_prefix_limit: int | None = None,
) -> dict[str, Any]:
    """Build a serializable frozen candidate snapshot compatible with #485."""
    effective_project = project or dataset.project
    effective_generation = generation or dataset.generation
    effective_prefix_limit = candidate_prefix_limit or DEFAULT_CANDIDATE_PREFIX_LIMIT
    entries = []
    for q in dataset.questions:
        actual_top_k = q.top_k if q.top_k is not None else default_top_k
        prefix_slice = list(hits_by_question.get(q.id, ()))[
            : max(effective_prefix_limit, actual_top_k)
        ]
        entries.append(
            {
                "id": q.id,
                "question": q.question,
                "category": q.category,
                "top_k": actual_top_k,
                "candidate_count": len(prefix_slice),
                "retrieval_error": (retrieval_errors or {}).get(q.id),
                **(
                    {"duration_ms": durations_ms[q.id]}
                    if durations_ms and q.id in durations_ms
                    else {}
                ),
                "candidates": [_prepare_frozen_candidate(hit) for hit in prefix_slice],
            }
        )
    snapshot: dict[str, Any] = {
        "schema_version": 1,
        "project": effective_project,
        "generation": effective_generation,
        "default_top_k": default_top_k,
        "questions": entries,
    }
    if candidate_stage is not None:
        snapshot["candidate_stage"] = candidate_stage
    if rerank_applied is not None:
        snapshot["rerank_applied"] = rerank_applied
    if candidate_prefix_limit is not None:
        snapshot["candidate_prefix_limit"] = candidate_prefix_limit
    if dataset.sha256 is not None:
        snapshot["dataset_sha256"] = dataset.sha256
    return snapshot


def evaluate_docs_passages(
    dataset: DocsEvalDataset,
    *,
    retrieve: Callable[[DocsEvalQuestion, int], Sequence[Mapping[str, Any]]]
    | None = None,
    candidates: FrozenDocsCandidates
    | Mapping[str, Sequence[Mapping[str, Any]]]
    | None = None,
    project: str | None = None,
    generation: str | None = None,
    default_top_k: int = DEFAULT_TOP_K,
    strict_content_hash: bool = False,
    now: datetime | None = None,
    clock: Callable[[], float] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run docs passage evaluation and return (report, frozen_candidates_snapshot)."""
    if retrieve is not None and candidates is not None:
        raise ValueError("specify at most one of retrieve or candidates")
    if isinstance(default_top_k, bool) or not isinstance(default_top_k, int):
        raise DocsEvalValidationError("default_top_k must be an integer")
    if not MIN_TOP_K <= default_top_k <= MAX_TOP_K:
        raise DocsEvalValidationError(
            f"default_top_k must be between {MIN_TOP_K} and {MAX_TOP_K}"
        )

    effective_project = project or dataset.project
    effective_generation = generation or dataset.generation
    timer = clock or time.monotonic

    frozen_by_id: dict[str, FrozenQuestionCandidates] | None = None
    candidates_source: str | None = None
    candidates_sha256: str | None = None
    if candidates is not None:
        frozen_by_id, candidates_source, candidates_sha256 = _resolve_frozen_entries(
            dataset,
            candidates,
            effective_project=effective_project,
            effective_generation=effective_generation,
            default_top_k=default_top_k,
        )
        replay_source = "frozen_candidates"
    elif retrieve is not None:
        replay_source = "custom_retriever"
    else:
        replay_source = "live"

    from . import table_api

    using_fusion_capture = (
        table_api.search_knowledge is table_api._DEFAULT_SEARCH_KNOWLEDGE
    )

    def _default_retrieve(
        question: DocsEvalQuestion, top_k: int
    ) -> list[dict[str, Any]]:
        if not using_fusion_capture:
            return table_api.search_knowledge(
                question.question,
                "docs",
                top_k,
                question.category,
                project_id=effective_project,
            )
        return table_api.capture_docs_fusion_candidates(
            question.question,
            top_k,
            question.category,
            project_id=effective_project,
            prefix_limit=DEFAULT_CANDIDATE_PREFIX_LIMIT,
        )

    active_retrieve = retrieve or _default_retrieve

    results: list[dict[str, Any]] = []
    hits_by_question: dict[str, list[dict[str, Any]]] = {}
    retrieval_errors: dict[str, str | None] = {}
    durations_ms: dict[str, int] = {}

    for question in dataset.questions:
        actual_top_k = question.top_k if question.top_k is not None else default_top_k
        retrieval_error: str | None = None
        if frozen_by_id is not None:
            entry = frozen_by_id[question.id]
            raw_hits = [dict(item) for item in entry.candidates]
            retrieval_error = entry.retrieval_error
            duration_ms = entry.duration_ms
        else:
            started = timer()
            try:
                raw_hits = [
                    dict(item)
                    for item in (active_retrieve(question, actual_top_k) or [])
                ]
            except Exception as exc:  # noqa: BLE001 - report captures retrieval failures
                raw_hits = []
                retrieval_error = f"{type(exc).__name__}: {exc}"
            duration_ms = max(0, round((timer() - started) * 1000))

        hits_by_question[question.id] = list(raw_hits)
        retrieval_errors[question.id] = retrieval_error
        if duration_ms is not None:
            durations_ms[question.id] = duration_ms
        results.append(
            score_docs_question(
                question,
                raw_hits,
                project=effective_project,
                generation=effective_generation,
                top_k=actual_top_k,
                retrieval_error=retrieval_error,
                duration_ms=duration_ms or 0,
                strict_content_hash=strict_content_hash,
            )
        )

    aggregated = aggregate_docs_results(results)
    current_time = now or datetime.now(UTC)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=UTC)
    else:
        current_time = current_time.astimezone(UTC)
    timestamp = current_time.isoformat()
    snapshot_stage = None
    snapshot_rerank_applied = None
    snapshot_prefix_limit = None
    if isinstance(candidates, FrozenDocsCandidates):
        snapshot_stage = candidates.candidate_stage
        snapshot_rerank_applied = candidates.rerank_applied
        snapshot_prefix_limit = candidates.candidate_prefix_limit
    elif replay_source == "live" and using_fusion_capture:
        snapshot_stage = CANDIDATE_STAGE_PRE_RERANK
        snapshot_rerank_applied = False
        snapshot_prefix_limit = DEFAULT_CANDIDATE_PREFIX_LIMIT
    snapshot = build_frozen_candidates_snapshot(
        dataset,
        hits_by_question,
        project=effective_project,
        generation=effective_generation,
        default_top_k=default_top_k,
        retrieval_errors=retrieval_errors,
        durations_ms=durations_ms,
        candidate_stage=snapshot_stage,
        rerank_applied=snapshot_rerank_applied,
        candidate_prefix_limit=snapshot_prefix_limit,
    )

    report: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": timestamp,
        "mode": "docs_retrieval_baseline",
        "replay_source": replay_source,
        "project": effective_project,
        "annotated_project": dataset.project,
        "generation": effective_generation,
        "annotated_generation": dataset.generation,
        "source": dataset.source,
        "dataset_sha256": dataset.sha256,
        "candidates_source": candidates_source,
        "candidates_sha256": candidates_sha256,
        "default_top_k": default_top_k,
        "strict_content_hash": strict_content_hash,
        **aggregated,
        "scoring": {
            "candidate_coverage": (
                "Fraction of answerable (top_k >= 5) questions with at least one "
                "acceptable passage appearing in the retrieved candidates within top_k."
            ),
            "hit_at_5": (
                "Fraction of answerable (top_k >= 5) questions with at least one "
                "acceptable passage ranked in the top 5 positions."
            ),
            "mrr": (
                "Mean reciprocal rank of the first acceptable passage across "
                "answerable (top_k >= 5) questions; misses contribute 0."
            ),
            "top_k_lt_5": (
                "Queries with actual top_k < 5 are aggregated separately and excluded "
                "from Hit@5 and primary answerable MRR/candidate_coverage denominators."
            ),
            "unanswerable": (
                "Questions with empty acceptable_passages ([]) are unanswerable; they "
                "are aggregated separately and excluded from all answerable denominators."
            ),
            "content_hash_drift": (
                "Flags any retrieved passage matching an annotated ref whose UTF-8 "
                "SHA-256 content_hash differs from the annotation anchor."
            ),
        },
        "results": results,
    }
    return report, snapshot


def _fmt_ratio_rate(metric: Mapping[str, Any]) -> str:
    value = metric.get("value")
    numerator = metric.get("numerator")
    denominator = metric.get("denominator")
    if value is None:
        return f"N/A ({numerator or 0}/{denominator or 0})"
    return f"{float(value):.2%} ({numerator}/{denominator})"


def _fmt_ratio_score(metric: Mapping[str, Any]) -> str:
    value = metric.get("value")
    numerator = metric.get("numerator")
    denominator = metric.get("denominator")
    if value is None or numerator is None:
        return f"N/A (0/{denominator or 0})"
    return f"{float(value):.4f} ({float(numerator):.4f}/{denominator})"


def _md_cell(value: Any) -> str:
    return str(value).replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def _status_label(status: str) -> str:
    return {
        "hit_top5": "前5命中",
        "recalled_below_5": "已召回但靠后",
        "missed": "未召回",
        "hit_within_top_k": "top_k<5命中",
        "unanswerable": "无答案",
        "retrieval_error": "检索失败",
    }.get(status, status)


def render_docs_markdown(report: Mapping[str, Any]) -> str:
    """Render a structured Markdown report for docs passage baseline evaluation."""
    counts = report["counts"]
    metrics = report["metrics"]
    top_k_lt_5 = report["top_k_lt_5"]
    unanswerable = report["unanswerable"]
    drift = report["drift"]
    timing = report["timing"]

    lines = [
        "# 文档段落评测基线报告",
        "",
        f"- 生成时间：{report.get('generated_at', '')}",
        f"- 回放来源：{report.get('replay_source', '')}",
        f"- 项目：{report.get('project', '')}",
        f"- 知识代：{report.get('generation', '')}",
    ]
    if report.get("annotated_project") != report.get("project") or report.get(
        "annotated_generation"
    ) != report.get("generation"):
        lines.append(
            f"- 标注锚点：{report.get('annotated_project')} / {report.get('annotated_generation')}"
        )
    lines.extend(
        [
            f"- 题集：{report.get('source') or ''}",
            f"- 默认 top_k：{report.get('default_top_k')}",
        ]
    )
    if report.get("candidates_source"):
        lines.append(f"- 候选快照：{report['candidates_source']}")

    prefix_cov = metrics.get("fusion_prefix_coverage")
    lines.extend(
        [
            "",
            "## 可回答题核心指标（top_k >= 5）",
            "",
            "| 指标 | 值 |",
            "| --- | --- |",
            f"| 可回答题数（top_k >= 5 分母） | {metrics['questions']} |",
            f"| 融合前缀覆盖率（fusion_prefix_coverage） | {_fmt_ratio_rate(prefix_cov)} |"
            if prefix_cov is not None
            else f"| 融合前缀覆盖率（fusion_prefix_coverage） | {_fmt_ratio_rate(metrics['candidate_coverage'])} |",
            f"| 候选覆盖率（candidate_coverage / [:top_k]） | {_fmt_ratio_rate(metrics['candidate_coverage'])} |",
            f"| 前 5 命中率（Hit@5） | {_fmt_ratio_rate(metrics['hit_at_5'])} |",
            f"| 平均倒数排名（MRR） | {_fmt_ratio_score(metrics['mrr'])} |",
            f"| 已召回但靠后（>5） | {metrics['recalled_below_5']} |",
            f"| 未召回 | {metrics['missed']} |",
            f"| 正文哈希漂移题数 / 段落数 | {counts['content_hash_drifted_questions']} / {counts['content_hash_drifts']} |",
            f"| 检索错误题数 | {counts['retrieval_errors']} |",
            f"| 耗时（总计 / 均值 / P95） | {timing['total_ms']} ms / {timing['mean_ms']:.1f} ms / {timing['p95_ms']:.1f} ms |",
            "",
            "## top_k < 5 查询单独统计",
            "",
        ]
    )

    if top_k_lt_5["total_questions"] == 0:
        lines.append("无。")
    else:
        lines.extend(
            [
                "| 指标 | 值 |",
                "| --- | --- |",
                f"| top_k < 5 总题数 | {top_k_lt_5['total_questions']} |",
                f"| 可回答题数（分母） | {top_k_lt_5['answerable_questions']} |",
                f"| 无答案题数 | {top_k_lt_5['unanswerable_questions']} |",
                f"| 候选覆盖率 | {_fmt_ratio_rate(top_k_lt_5['candidate_coverage'])} |",
                f"| MRR（top_k < 5 内） | {_fmt_ratio_score(top_k_lt_5['mrr'])} |",
                "| Hit@5 | N/A（top_k < 5 不计入 Hit@5 与主 MRR 分母） |",
                f"| 题号 | {', '.join(top_k_lt_5['question_ids'])} |",
            ]
        )

    lines.extend(["", "## 无答案题单独统计", ""])
    if unanswerable["questions"] == 0:
        lines.append("无。")
    else:
        lines.extend(
            [
                "| 指标 | 值 |",
                "| --- | --- |",
                f"| 无答案题数 | {unanswerable['questions']} |",
                f"| 其中 top_k < 5 题数 | {unanswerable['top_k_lt_5_questions']} |",
                f"| 召回至少 1 段题数 | {unanswerable['questions_with_hits']} |",
                f"| 零召回题数 | {unanswerable['zero_hit_questions']} |",
                f"| 合计返回段落数 | {unanswerable['total_retrieved_passages']} |",
                "",
                "| 题号 | 分类 | top_k | 返回数 | 有序检索 ref |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for row in report["results"]:
            if row["answerable"]:
                continue
            refs_text = "；".join(_md_cell(ref) for ref in row["retrieved_refs"]) or "—"
            lines.append(
                f"| {_md_cell(row['id'])} | {_md_cell(row['category'] or '—')} | "
                f"{row['top_k']} | {row['retrieved_count']} | {refs_text} |"
            )

    lines.extend(["", "## 正文哈希漂移（需复核标注）", ""])
    if not drift["items"]:
        lines.append("无。")
    else:
        lines.extend(
            [
                "| 题号 | 排名 | doc_id | ref | 标注哈希 | 实际哈希 |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for item in drift["items"]:
            lines.append(
                f"| {_md_cell(item['question_id'])} | {item['rank']} | "
                f"{_md_cell(item.get('doc_id') or '—')} | {_md_cell(item['ref'])} | "
                f"{item['expected_content_hash']} | "
                f"{item.get('actual_content_hash') or '缺失'} |"
            )

    lines.extend(
        [
            "",
            "## 逐题有序结果",
            "",
            "| 题号 | 分类 | top_k | 状态 | 首个命中排名 | RR | 哈希漂移 | 有序检索 ref |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for row in report["results"]:
        rank_text = (
            str(row["first_hit_rank"]) if row["first_hit_rank"] is not None else "—"
        )
        rr_text = (
            f"{row['reciprocal_rank']:.4f}"
            if row["reciprocal_rank"] is not None
            else "—"
        )
        drift_text = "是" if row["content_hash_drift"] else "否"
        refs_text = (
            "；".join(
                f"{p['rank']}. {_md_cell(p['ref'])}" for p in row["retrieved_passages"]
            )
            or "—"
        )
        lines.append(
            f"| {_md_cell(row['id'])} | {_md_cell(row['category'] or '—')} | "
            f"{row['top_k']} | {_status_label(row['status'])} | {rank_text} | "
            f"{rr_text} | {drift_text} | {refs_text} |"
        )

    lines.extend(["", "### 逐题段落锚点与哈希明细", ""])
    for row in report["results"]:
        lines.append(f"#### {row['id']}：{row['question']}")
        lines.append("")
        lines.append(
            f"- 项目 / 知识代：`{row['project']}` / `{row['generation']}`，"
            f"实际 top_k：{row['top_k']}，分类：{row['category'] or '无'}"
        )
        if row["acceptable_passages"]:
            anchors = "；".join(
                f"`{p['ref']}` (`doc_id={p['doc_id']}`, `hash={p['content_hash']}`)"
                for p in row["acceptable_passages"]
            )
            lines.append(f"- 可接受段落：{anchors}")
        else:
            lines.append("- 可接受段落：无（无答案题）")
        if row.get("retrieval_error"):
            lines.append(f"- 检索错误：`{row['retrieval_error']}`")
        if row["retrieved_passages"]:
            for p in row["retrieved_passages"]:
                flags = []
                if p["matched_acceptable"]:
                    flags.append("命中")
                if p["content_hash_drift"]:
                    flags.append("哈希漂移")
                if p["doc_id_mismatch"]:
                    flags.append("doc_id不一致")
                flag_suffix = f" [{' / '.join(flags)}]" if flags else ""
                lines.append(
                    f"  - #{p['rank']} `{p['ref']}` (`doc_id={p.get('doc_id') or '—'}`, "
                    f"`hash={p.get('content_hash') or '—'}`){flag_suffix}"
                )
        else:
            lines.append("- 返回段落：无")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_docs_reports(
    report: Mapping[str, Any], prefix: str | Path
) -> tuple[Path, Path]:
    """Atomically write Markdown and JSON reports for docs passage evaluation."""
    markdown, payload = _report_paths(prefix)
    _atomic_write(
        payload, json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )
    _atomic_write(markdown, render_docs_markdown(report))
    return markdown, payload


def run_cli(args: Any) -> int:
    """Execute the `semantica-dataagent eval-docs` CLI command."""
    from . import project_context

    if not MIN_TOP_K <= args.top_k <= MAX_TOP_K:
        raise SystemExit(f"--top-k must be between {MIN_TOP_K} and {MAX_TOP_K}")

    try:
        dataset = load_docs_eval_dataset(args.questions)
        effective_project = getattr(args, "project", None) or dataset.project
        effective_generation = getattr(args, "generation", None) or dataset.generation
        candidates_path = getattr(args, "candidates", None)

        if candidates_path is not None:
            frozen = load_frozen_candidates(candidates_path)
            report, snapshot = evaluate_docs_passages(
                dataset,
                candidates=frozen,
                project=effective_project,
                generation=effective_generation,
                default_top_k=args.top_k,
                strict_content_hash=bool(getattr(args, "strict_content_hash", False)),
            )
        else:
            project_context.current_project(effective_project)
            if not project_context.generation_is_built(
                effective_project, effective_generation
            ):
                raise DocsEvalError(
                    f"generation {effective_generation!r} is unavailable for "
                    f"project {effective_project!r}"
                )
            binding = (
                project_context.bind_generation(effective_project, effective_generation)
                if effective_generation
                else nullcontext()
            )
            with binding:
                report, snapshot = evaluate_docs_passages(
                    dataset,
                    project=effective_project,
                    generation=effective_generation,
                    default_top_k=args.top_k,
                    strict_content_hash=bool(
                        getattr(args, "strict_content_hash", False)
                    ),
                )

        save_candidates = getattr(args, "save_candidates", None)
        if save_candidates is not None:
            save_frozen_candidates(save_candidates, snapshot)
        markdown, payload = write_docs_reports(report, args.report)
    except (
        DocsEvalError,
        project_context.ProjectNotFound,
        OSError,
        ValueError,
    ) as exc:
        print(f"eval-docs failed: {exc}", file=sys.stderr)
        return 1

    metrics = report["metrics"]
    cov = _fmt_ratio_rate(metrics["candidate_coverage"])
    hit5 = _fmt_ratio_rate(metrics["hit_at_5"])
    mrr = _fmt_ratio_score(metrics["mrr"])
    print(
        f"eval-docs project={report['project']} generation={report['generation']} "
        f"questions={report['counts']['total_questions']} "
        f"candidate_coverage={cov} hit@5={hit5} mrr={mrr}"
    )
    print(f"report markdown: {markdown}")
    print(f"report json: {payload}")
    return 0
