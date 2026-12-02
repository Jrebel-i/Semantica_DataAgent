"""Deterministic input builder, concurrency gate, and single-call rerank client."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from . import rerank_config
from .rerank_config import RerankConfig

LOGGER = logging.getLogger(__name__)

TOKENIZER_VERSION = "regex-cjk-v1"
INPUT_POLICY_VERSION = "v3"
MAX_PREFIX_CANDIDATES = 30

# Deterministic pure-Python tokenization: each CJK ideograph, each ASCII
# word/number run, and each remaining non-whitespace character counts as 1 token.
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff]|[A-Za-z0-9_]+|[^\s]")

RerankStatus = Literal["off", "skipped", "applied", "fallback"]


@dataclass(frozen=True)
class RerankInputBatch:
    """Deterministic rerank request inputs derived from fused candidates."""

    query: str
    query_tokens: int
    documents: tuple[str, ...]
    original_indices: tuple[int, ...]
    prefix_limit: int
    skip_reason: str | None = None


@dataclass(frozen=True)
class RerankOutcome:
    """Request-level outcome metadata for warehouse docs reranking."""

    status: RerankStatus
    reason: str
    model: str | None
    candidate_count: int
    elapsed_ms: float
    policy_fingerprint: str


class _RerankSlotGate:
    """Non-blocking process-level concurrency gate for online rerank calls."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0

    @contextmanager
    def try_slot(self, limit: int) -> Iterator[bool]:
        acquired = False
        with self._lock:
            if self._active < limit:
                self._active += 1
                acquired = True
        try:
            yield acquired
        finally:
            if acquired:
                with self._lock:
                    if self._active > 0:
                        self._active -= 1


_SLOT_GATE = _RerankSlotGate()


def _reset_state_after_fork() -> None:
    """Reset process-level concurrency gate in forked children."""
    global _SLOT_GATE
    _SLOT_GATE = _RerankSlotGate()


os.register_at_fork(after_in_child=_reset_state_after_fork)


def count_tokens(text: str) -> int:
    """Count deterministic tokens using TOKENIZER_VERSION."""
    if not text:
        return 0
    return len(_TOKEN_RE.findall(text))


def truncate_text(text: str, max_tokens: int) -> tuple[str, int]:
    """Truncate ``text`` to at most ``max_tokens`` tokens, preserving prefix."""
    if not text or max_tokens <= 0:
        return "", 0
    matches = list(_TOKEN_RE.finditer(text))
    if not matches:
        return "", 0
    if len(matches) <= max_tokens:
        return text, len(matches)
    end = matches[max_tokens - 1].end()
    return text[:end].rstrip(), max_tokens


def format_passage(item: Mapping[str, Any]) -> str:
    """Format a candidate passage as ``section\\ncontent`` or ``content`` (omit path)."""
    content = str(item.get("content") or "").strip()
    if not content:
        return ""
    section = str(item.get("section") or "").strip()
    if section:
        return f"{section}\n{content}"
    return content


def format_and_truncate_passage(
    item: Mapping[str, Any], max_tokens: int
) -> tuple[str, int]:
    """Truncate a passage while guaranteeing budget for ``content`` ahead of ``section``."""
    if max_tokens <= 0:
        return "", 0
    content = str(item.get("content") or "").strip()
    if not content:
        return "", 0
    section = str(item.get("section") or "").strip()
    if not section:
        return truncate_text(content, max_tokens)

    content_tokens = count_tokens(content)
    if content_tokens <= 0:
        return "", 0
    section_tokens = count_tokens(section)
    if section_tokens + content_tokens <= max_tokens:
        return f"{section}\n{content}", section_tokens + content_tokens

    min_content_budget = max(1, max_tokens // 2)
    content_budget = min(
        content_tokens, max(min_content_budget, max_tokens - section_tokens)
    )
    section_budget = max_tokens - content_budget
    truncated_content, actual_content_tokens = truncate_text(content, content_budget)
    if not truncated_content or actual_content_tokens <= 0:
        return "", 0
    if section_budget > 0:
        truncated_section, actual_section_tokens = truncate_text(
            section, section_budget
        )
        if truncated_section and actual_section_tokens > 0:
            return (
                f"{truncated_section}\n{truncated_content}",
                actual_section_tokens + actual_content_tokens,
            )
    return truncated_content, actual_content_tokens


def compute_policy_fingerprint(
    *,
    ranking_version: str,
    rerank_enabled: bool,
    config: RerankConfig | None,
) -> str:
    """Compute deterministic SHA-256 over ranking and rerank input policy."""
    payload = [
        ranking_version,
        rerank_enabled,
        config.model if config is not None else None,
        INPUT_POLICY_VERSION,
        TOKENIZER_VERSION,
        config.max_candidates if config is not None else None,
        config.query_max_tokens if config is not None else None,
        config.passage_max_tokens if config is not None else None,
        config.batch_max_tokens if config is not None else None,
    ]
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def build_rerank_inputs(
    query: str,
    candidates: Sequence[Mapping[str, Any]],
    config: RerankConfig,
) -> RerankInputBatch:
    """Build deterministic rerank inputs from the fused candidate prefix."""
    prefix_limit = min(MAX_PREFIX_CANDIDATES, config.max_candidates)
    truncated_query, query_tokens = truncate_text(
        query.strip(), config.query_max_tokens
    )

    documents: list[str] = []
    original_indices: list[int] = []
    total_tokens = query_tokens

    if total_tokens <= config.batch_max_tokens:
        for idx, item in enumerate(candidates[:prefix_limit]):
            truncated_doc, doc_tokens = format_and_truncate_passage(
                item, config.passage_max_tokens
            )
            if not truncated_doc or doc_tokens <= 0:
                continue
            if total_tokens + doc_tokens > config.batch_max_tokens:
                break
            documents.append(truncated_doc)
            original_indices.append(idx)
            total_tokens += doc_tokens

    skip_reason = "insufficient_candidates" if len(documents) < 2 else None
    return RerankInputBatch(
        query=truncated_query,
        query_tokens=query_tokens,
        documents=tuple(documents),
        original_indices=tuple(original_indices),
        prefix_limit=prefix_limit,
        skip_reason=skip_reason,
    )


def log_rerank_outcome(
    outcome: RerankOutcome,
    *,
    project_id: str,
    scope: str,
) -> None:
    """Emit safe request-level structured log without query, content, or secrets."""
    LOGGER.info(
        "rerank_docs project_id=%s scope=%s status=%s reason=%s model=%s candidate_count=%d elapsed_ms=%.1f",
        project_id,
        scope,
        outcome.status,
        outcome.reason,
        outcome.model or "-",
        outcome.candidate_count,
        outcome.elapsed_ms,
    )


def rerank_docs_candidates(
    query: str,
    candidates: Sequence[Mapping[str, Any]],
    *,
    config: RerankConfig | None,
    ranking_version: str,
    rerank_enabled: bool = True,
    api_key: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[list[dict[str, Any]], RerankOutcome]:
    """Rerank eligible docs candidates in a single HTTP call with whole-batch fallback."""
    baseline = [dict(item) for item in candidates]
    fingerprint = compute_policy_fingerprint(
        ranking_version=ranking_version,
        rerank_enabled=rerank_enabled,
        config=config,
    )

    if config is None or not config.url or not config.model:
        return baseline, RerankOutcome(
            status="fallback",
            reason="invalid_config",
            model=config.model if config is not None else None,
            candidate_count=0,
            elapsed_ms=0.0,
            policy_fingerprint=fingerprint,
        )

    try:
        validated_url = rerank_config.validate_rerank_url(config.url)
        validated_model = rerank_config.validate_rerank_model(config.model)
    except ValueError:
        return baseline, RerankOutcome(
            status="fallback",
            reason="invalid_config",
            model=config.model,
            candidate_count=0,
            elapsed_ms=0.0,
            policy_fingerprint=fingerprint,
        )

    secret = (
        api_key
        if api_key is not None
        else (rerank_config.resolve_rerank_api_key() or "")
    )
    try:
        rerank_config.validate_rerank_transport_security(validated_url, secret=secret)
    except ValueError:
        return baseline, RerankOutcome(
            status="fallback",
            reason="insecure_url",
            model=validated_model,
            candidate_count=0,
            elapsed_ms=0.0,
            policy_fingerprint=fingerprint,
        )

    batch = build_rerank_inputs(query, baseline, config)
    if batch.skip_reason is not None:
        return baseline, RerankOutcome(
            status="skipped",
            reason=batch.skip_reason,
            model=validated_model,
            candidate_count=len(batch.documents),
            elapsed_ms=0.0,
            policy_fingerprint=fingerprint,
        )

    with _SLOT_GATE.try_slot(config.concurrency) as acquired:
        if not acquired:
            return baseline, RerankOutcome(
                status="fallback",
                reason="concurrency_exhausted",
                model=validated_model,
                candidate_count=len(batch.documents),
                elapsed_ms=0.0,
                policy_fingerprint=fingerprint,
            )

        target_url = rerank_config.rerank_endpoint_url(validated_url)
        headers = {
            "accept": "application/json",
            "content-type": "application/json",
            "user-agent": "semantica-dataagent-rerank",
        }
        if secret:
            headers["authorization"] = f"Bearer {secret}"

        body = {
            "model": validated_model,
            "query": batch.query,
            "documents": list(batch.documents),
        }

        started = time.monotonic()
        try:
            status, raw_bytes = rerank_config.post_rerank_json(
                url=target_url,
                headers=headers,
                body=body,
                timeout_seconds=config.timeout_seconds,
                transport=transport,
            )
        except httpx.TimeoutException:
            elapsed_ms = (time.monotonic() - started) * 1000
            return baseline, RerankOutcome(
                status="fallback",
                reason="timeout",
                model=validated_model,
                candidate_count=len(batch.documents),
                elapsed_ms=elapsed_ms,
                policy_fingerprint=fingerprint,
            )
        except rerank_config.RerankResponseTooLargeError:
            elapsed_ms = (time.monotonic() - started) * 1000
            return baseline, RerankOutcome(
                status="fallback",
                reason="invalid_response",
                model=validated_model,
                candidate_count=len(batch.documents),
                elapsed_ms=elapsed_ms,
                policy_fingerprint=fingerprint,
            )
        except httpx.HTTPError:
            elapsed_ms = (time.monotonic() - started) * 1000
            return baseline, RerankOutcome(
                status="fallback",
                reason="transport_error",
                model=validated_model,
                candidate_count=len(batch.documents),
                elapsed_ms=elapsed_ms,
                policy_fingerprint=fingerprint,
            )

        if status == 429:
            elapsed_ms = (time.monotonic() - started) * 1000
            return baseline, RerankOutcome(
                status="fallback",
                reason="rate_limited",
                model=validated_model,
                candidate_count=len(batch.documents),
                elapsed_ms=elapsed_ms,
                policy_fingerprint=fingerprint,
            )
        if not 200 <= status < 300:
            elapsed_ms = (time.monotonic() - started) * 1000
            return baseline, RerankOutcome(
                status="fallback",
                reason="http_error",
                model=validated_model,
                candidate_count=len(batch.documents),
                elapsed_ms=elapsed_ms,
                policy_fingerprint=fingerprint,
            )

        try:
            payload = rerank_config.parse_rerank_json_payload(raw_bytes)
            parsed = rerank_config.validate_rerank_response_payload(
                payload, len(batch.documents)
            )
        except (
            ValueError,
            TypeError,
            UnicodeDecodeError,
            OverflowError,
            RecursionError,
        ):
            elapsed_ms = (time.monotonic() - started) * 1000
            return baseline, RerankOutcome(
                status="fallback",
                reason="invalid_response",
                model=validated_model,
                candidate_count=len(batch.documents),
                elapsed_ms=elapsed_ms,
                policy_fingerprint=fingerprint,
            )
        elapsed_ms = (time.monotonic() - started) * 1000

    sent_items = [baseline[idx] for idx in batch.original_indices]
    ranked_pairs = sorted(parsed, key=lambda pair: (-pair[1], pair[0]))
    for target_slot, (sent_pos, _score) in zip(
        batch.original_indices, ranked_pairs, strict=True
    ):
        baseline[target_slot] = sent_items[sent_pos]

    return baseline, RerankOutcome(
        status="applied",
        reason="ok",
        model=validated_model,
        candidate_count=len(batch.documents),
        elapsed_ms=elapsed_ms,
        policy_fingerprint=fingerprint,
    )
