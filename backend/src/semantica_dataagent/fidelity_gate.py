"""Independent ticket-based fidelity gate for LLM document candidates (spec #958 D6).

Three separate requests judge one candidate against one source excerpt from
different angles.  A ticket only passes when the verifier returns evidence;
the burden of proof sits with the release side, not with the rejection.

The module deliberately keeps its prompts independent from the generation
prompt.  Callers pass the bare structured entry and the source excerpt; the
generation-side ``action`` / ``reason`` / ``difference`` fields never reach a
verifier request.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from . import knowledge_synthesizer
from .gates import normalize_anchor

PROMPT_VERSION = "fidelity-three-ticket-v1"

TICKET_FORWARD = "forward"
TICKET_REVERSE = "reverse"
TICKET_BACK_TRANSLATION = "back_translation"
TICKETS = (TICKET_FORWARD, TICKET_REVERSE, TICKET_BACK_TRANSLATION)

_FORWARD_PROMPT = """你是独立的文档核验员。输入只有一段来源文字和一条待审条目。
本轮只看正方向：来源段落提出的主张、范围和限定，是否被待审条目表达出来。
条目表达了该主张时，verdict 填 pass，并在 evidence 中逐字摘录来源里支撑它的锚点片段。
条目遗漏、改写或弱化了该主张时，verdict 填 fail，evidence 留空即可。
不要替条目补充来源之外的背景，也不要评价条目写得是否好听。
只输出 JSON：{"verdict":"pass|fail","evidence":"..."}。"""

_REVERSE_PROMPT = """你是独立的文档核验员。输入只有一段来源文字和一条待审条目。
本轮只看反方向：待审条目是否声称了来源段落并未支持的事情。
若每个字段都能在来源里找到依据，verdict 填 pass，并在 evidence 中按“字段 → 来源依据”逐项列出。
若存在来源未支持的断言，verdict 填 fail，evidence 留空即可。
不要因为条目用词简洁就判失败，也不要把来源之外的常识当作依据。
只输出 JSON：{"verdict":"pass|fail","evidence":"..."}。"""

_BACK_TRANSLATION_PROMPT = """你是独立的文档核验员。输入只有一段来源文字和一条待审条目。
本轮先把待审条目还原成一句完整陈述，再把还原句与来源原句对齐。
若两者在事实、范围和口径上等价，verdict 填 pass，并在 evidence 中同时写出还原句、来源原句和两处对齐点。
若不等价，verdict 填 fail，evidence 留空即可。
只做核对，不要修改条目，也不要引入来源段落没有的内容。
只输出 JSON：{"verdict":"pass|fail","evidence":"..."}。"""

TICKET_PROMPTS: dict[str, str] = {
    TICKET_FORWARD: _FORWARD_PROMPT,
    TICKET_REVERSE: _REVERSE_PROMPT,
    TICKET_BACK_TRANSLATION: _BACK_TRANSLATION_PROMPT,
}
TICKET_PROMPT_VERSIONS: dict[str, str] = {
    TICKET_FORWARD: "fidelity-forward-v1",
    TICKET_REVERSE: "fidelity-reverse-v1",
    TICKET_BACK_TRANSLATION: "fidelity-back-translation-v1",
}

_TICKET_RESPONSE_SCHEMA: dict[str, Any] = {
    "title": "fidelity_ticket_verdict",
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["pass", "fail"]},
        "evidence": {"type": "string"},
    },
    "required": ["verdict", "evidence"],
    "additionalProperties": False,
}

_PASS_WORDS = frozenset({"pass", "passed"})
_FAIL_WORDS = frozenset({"fail", "failed"})


@dataclass(frozen=True)
class FidelityContext:
    """Resolved verifier provider plus the reason it may have been skipped."""

    provider: Mapping[str, Any] | None = None
    generator: Mapping[str, Any] | None = None
    record_usage: Callable[[Any], None] | None = None
    skip_reason: str | None = None

    @property
    def enabled(self) -> bool:
        return self.provider is not None and self.skip_reason is None


def resolve_context(
    project_id: str,
    *,
    generator: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    record_usage: Callable[[Any], None] | None = None,
) -> FidelityContext:
    """Resolve the verifier provider and enforce independence from generation."""
    provider_id = str((config or {}).get("provider_id") or "").strip()
    if not provider_id:
        return FidelityContext(
            generator=generator,
            record_usage=record_usage,
            skip_reason="provider_unconfigured",
        )
    model = str((config or {}).get("model") or "").strip() or None
    provider = knowledge_synthesizer.resolve_llm_provider(
        project_id, provider_id=provider_id, model=model
    )
    if not isinstance(provider, Mapping) or not provider.get("base_url"):
        return FidelityContext(
            generator=generator,
            record_usage=record_usage,
            skip_reason="verifier_unavailable",
        )
    if isinstance(generator, Mapping) and generator.get("id"):
        if provider.get("id") == generator.get("id"):
            return FidelityContext(
                generator=generator,
                record_usage=record_usage,
                skip_reason="provider_not_independent",
            )
        if provider.get("model") == generator.get("model"):
            return FidelityContext(
                generator=generator,
                record_usage=record_usage,
                skip_reason="model_not_independent",
            )
    return FidelityContext(
        provider=dict(provider), generator=generator, record_usage=record_usage
    )


def context_excerpt(
    source_text: str | None, quote: str | None, size: int = 1200
) -> str:
    """Return the source paragraph around ``quote`` for one ticket request."""
    source = str(source_text or "")
    if not source or len(source) <= size:
        return source
    normalized_source = normalize_anchor(source)
    normalized_quote = normalize_anchor(quote)
    index = normalized_source.find(normalized_quote) if normalized_quote else -1
    if index < 0:
        return source[:size]
    ratio = index / max(len(normalized_source), 1)
    approximate = int(ratio * len(source))
    start = max(0, approximate - size // 2)
    return source[start : start + size]


def exempt_report(reason: str) -> dict[str, Any]:
    return {"status": "exempt", "reason": reason, "tickets": []}


def skipped_report(reason: str) -> dict[str, Any]:
    return {
        "status": "skipped",
        "reason": reason or "provider_unconfigured",
        "tickets": [],
    }


def _evidence_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Mapping):
        return json.dumps(dict(value), ensure_ascii=False, sort_keys=True).strip()
    if isinstance(value, (list, tuple)):
        parts = [_evidence_text(item) for item in value]
        return "；".join(part for part in parts if part)
    if value is None:
        return ""
    return str(value).strip()


def _ticket_result(
    ticket: str,
    result: Mapping[str, Any] | None,
    *,
    model: str,
    error: str | None = None,
) -> dict[str, Any]:
    verdict_raw = ""
    evidence = ""
    if isinstance(result, Mapping):
        verdict_raw = str(result.get("verdict") or "").strip().lower()
        evidence = _evidence_text(result.get("evidence"))
    if error is not None:
        verdict = "fail"
    elif verdict_raw in _PASS_WORDS:
        # A release-side pass must carry evidence; otherwise it is not a pass.
        verdict = "pass" if evidence else "fail"
        if not evidence:
            error = "missing_evidence"
    elif verdict_raw in _FAIL_WORDS:
        verdict = "fail"
    else:
        verdict = "fail"
        error = "invalid_verdict"
    payload: dict[str, Any] = {
        "ticket": ticket,
        "verdict": verdict,
        "evidence": evidence,
        "model": model,
        "prompt_version": TICKET_PROMPT_VERSIONS[ticket],
    }
    if error:
        payload["error"] = error
    return payload


def check(
    context: FidelityContext,
    *,
    entry: Mapping[str, Any],
    source_quote: str | None,
    source_context: str | None,
) -> dict[str, Any]:
    """Run the three independent tickets for one candidate entry."""
    if not context.enabled:
        return skipped_report(context.skip_reason or "verifier_unavailable")
    model = str((context.provider or {}).get("model") or "")
    payload = {
        "entry": dict(entry),
        "source_quote": str(source_quote or ""),
        "source_context": str(source_context or ""),
    }
    tickets: list[dict[str, Any]] = []
    for ticket in TICKETS:
        error: str | None = None
        result: Mapping[str, Any] | None = None
        try:
            result = knowledge_synthesizer.invoke_llm_json(
                context.provider,
                TICKET_PROMPTS[ticket],
                payload,
                response_schema=_TICKET_RESPONSE_SCHEMA,
            )
        except Exception as exc:  # noqa: BLE001 -- verifier failure is not a pass
            error = type(exc).__name__
        if context.record_usage is not None:
            context.record_usage(getattr(result, "meta", None))
        if result is None and error is None:
            error = "no_result"
        tickets.append(_ticket_result(ticket, result, model=model, error=error))
    passed = all(ticket["verdict"] == "pass" for ticket in tickets)
    report: dict[str, Any] = {
        "status": "passed" if passed else "failed",
        "model": model,
        "tickets": tickets,
    }
    if isinstance(context.generator, Mapping):
        report["generator"] = {
            "provider_id": context.generator.get("id"),
            "model": context.generator.get("model"),
        }
    return report


def failed_tickets(report: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    return [
        {
            key: ticket.get(key)
            for key in ("ticket", "verdict", "evidence", "error")
            if ticket.get(key) is not None
        }
        for ticket in (report or {}).get("tickets") or ()
        if isinstance(ticket, Mapping) and ticket.get("verdict") != "pass"
    ]
