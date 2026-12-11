"""Unified LLM knowledge synthesizer with project context retrieval, routing, deduplication, and L1 validation."""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from functools import cache
from pathlib import Path
from typing import Any, Literal, TypedDict

import httpx
from cryptography.fernet import InvalidToken
from semantica.utils.exceptions import ProcessingError

from . import (
    knowledge,
    project_context,
    proposal_suppression,
    provider_probe,
    semantic_overrides,
)
from .agent_profile_api import _catalog_set
from .agent_types import ProviderConfig
from .assistant_catalog import is_catalog_governed, resolve_system_default_llm
from .crypto import decrypt
from .db import (
    CorrectionProposal,
    ProjectEvolutionConfig,
    ProjectSetting,
    Provider,
    Setting,
    sessions,
)
from .discovery_filters import DiscoveryFilterConfigError
from .eval import extract_tables_and_fields
from .markdown import doc_ref
from .semantic_overrides import (
    OVERRIDE_RELATIVE_PATH,
    dump_overrides_yaml,
    empty_overrides_doc,
    load_overrides_file,
    merge_overrides_doc,
    normalize_override_document,
    normalize_structured_patch,
    override_snapshot,
    run_l1_gate,
    scrub_untrusted_text,
    validate_markdown_relpath,
    validate_override_document,
)
from .storage_errors import StorageUnavailable

logger = logging.getLogger(__name__)

TargetKind = Literal["document", "override"]
ProposalSource = Literal["manual", "mcp", "evolution", "discovery"]
OverrideKey = tuple[str, str]
_OVERRIDE_SECTIONS = ("tables", "fields", "relationships", "metrics")
_OVERRIDE_TARGET_SECTIONS = (
    ("field", "fields"),
    ("table", "tables"),
    ("relationship", "relationships"),
    ("metric", "metrics"),
    ("concept", "concepts"),
)
_OVERRIDE_TARGET_PREFIXES = tuple(
    f"{prefix}:" for prefix, _ in _OVERRIDE_TARGET_SECTIONS
)

_MAX_CONTEXT_TABLES = 20
_MAX_CONTEXT_DOCS = 10
_MAX_DOC_CHARS = 3000
_LLM_TIMEOUT_SECONDS = 120.0
_LLM_MAX_TOKENS = 32768
_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]{2,}", re.IGNORECASE)


class LLMUnavailableError(RuntimeError):
    """Raised when no LLM provider/model is configured or the LLM output is unusable."""

    def __init__(
        self,
        message: str = "未配置可用大模型或模型调用失败，请先配置模型或切换为手工编辑",
        *,
        code: str = "llm_unavailable",
    ) -> None:
        self.code = code
        self.message = message
        self.manual_edit_recommended = True
        super().__init__(message)


@dataclass(frozen=True)
class DuplicateCheckResult:
    """Result of comparing a candidate proposal against existing knowledge and pending queue."""

    is_duplicate: bool
    duplicate_of: str | None = None
    reason: str | None = None
    new_keys: frozenset[OverrideKey] | None = None
    merge_proposal_id: str | None = None
    merge_batch_index: int | None = None
    concept_retry_evidence: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class SynthesizedProposal:
    """Structured knowledge evolution / correction candidate ready for preview or persistence."""

    target: str
    target_kind: TargetKind
    resolved_path: str
    is_new_file: bool
    patch: str
    structured_patch: dict[str, Any] | None
    diff: str
    reason: str
    gate_report: dict[str, Any]
    used_llm: bool
    source_generated: bool = False
    caliber: str | None = None
    reference_sql: str | None = None
    is_duplicate: bool = False
    duplicate_of: str | None = None
    duplicate_reason: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)
    merge_proposal_id: str | None = None
    new_keys: frozenset[OverrideKey] | None = None


def markdown_root_for_project(project_id: str) -> str:
    """Return the configured relative Markdown root directory for a project."""
    try:
        cfg = project_context.plugin_config("source", "markdown", project_id)
    except Exception:  # noqa: BLE001
        return "knowledge"
    if cfg and isinstance(cfg[1], Mapping):
        raw = str(cfg[1].get("path") or "knowledge").strip().strip("/")
        if raw:
            return raw
    return "knowledge"


def _project_type_for(project_id: str) -> str:
    try:
        return project_context.project_type(project_id)
    except Exception:  # noqa: BLE001
        return project_context.DEFAULT_PROJECT_TYPE


def unified_diff_text(
    path: str, old: str, new: str, *, is_new_file: bool = False
) -> str:
    """Render a unified diff, using ``/dev/null -> b/<path>`` for newly created files."""
    from_file = "/dev/null" if is_new_file else path
    to_file = f"b/{path}" if is_new_file else path
    old_lines = [] if is_new_file else old.splitlines(keepends=True)
    return "".join(
        difflib.unified_diff(
            old_lines,
            new.splitlines(keepends=True),
            fromfile=from_file,
            tofile=to_file,
        )
    )


def _configured_system_setting(db, key: str, env_key: str) -> str | None:
    row = db.get(Setting, key)
    value = row.value.strip() if row is not None and row.value else ""
    if value:
        return value
    env_val = os.environ.get(env_key, "").strip()
    return env_val or None


def resolve_llm_provider(
    project_id: str,
    *,
    source_type: str = "manual",
    provider_id: str | None = None,
    model: str | None = None,
) -> dict[str, Any] | None:
    """Resolve the active LLM provider/model from explicit override, project config, or system default."""
    explicit_pid = provider_id.strip() if isinstance(provider_id, str) else None
    explicit_model = model.strip() if isinstance(model, str) else None

    with sessions()() as db:
        configured_pid: str | None = explicit_pid or None
        configured_model: str | None = explicit_model or None

        if not configured_pid:
            if source_type == "evolution":
                evo_row = db.get(ProjectEvolutionConfig, project_id)
                if evo_row is not None:
                    configured_pid = (evo_row.provider_id or "").strip() or None
                    configured_model = (
                        configured_model or (evo_row.model or "").strip() or None
                    )
                if not configured_pid:
                    evo_cfg = project_context.evolution_config(project_id, db)
                    configured_pid = evo_cfg.get("evolution_provider_id")
                    configured_model = configured_model or evo_cfg.get(
                        "evolution_model"
                    )
            elif source_type == "discovery":
                try:
                    disc_cfg = project_context.discovery_config(project_id, db)
                except DiscoveryFilterConfigError:
                    pass  # This lookup selects a model. History reads still reject the configuration.
                else:
                    configured_pid = disc_cfg.get("provider_id")
                    configured_model = configured_model or disc_cfg.get("model")

        system_pid = _configured_system_setting(
            db, "assistant_provider_id", "DATAAGENT_ASK_PROVIDER_ID"
        )
        system_model = _configured_system_setting(
            db, "assistant_model", "DATAAGENT_ASK_MODEL"
        )
        governed = is_catalog_governed(db)

        row: Provider | None = None
        used_fallback_provider = False
        chosen_model: str | None = None
        if configured_pid:
            row = db.get(Provider, configured_pid)
            if row is None and explicit_pid:
                return None
        if row is None and not explicit_pid:
            if governed:
                resolved_sys = resolve_system_default_llm(db)
                if resolved_sys is None:
                    return None
                row, chosen_model = resolved_sys
            else:
                if system_pid:
                    row = db.get(Provider, system_pid)
                if row is None:
                    row = (
                        db.query(Provider).order_by(Provider.name, Provider.id).first()
                    )
                    used_fallback_provider = row is not None

        if row is None or not row.base_url:
            return None

        try:
            models = [
                str(m).strip() for m in json.loads(row.models or "[]") if str(m).strip()
            ]
        except ValueError:
            models = []

        catalog = _catalog_set(row)
        if chosen_model is None:
            if configured_model:
                if catalog is not None and configured_model not in catalog:
                    return None
                chosen_model = configured_model
            elif catalog is not None:
                resolved_sys = resolve_system_default_llm(db)
                if (
                    resolved_sys is not None
                    and resolved_sys[0].id == row.id
                    and resolved_sys[1] in catalog
                ):
                    chosen_model = resolved_sys[1]
                else:
                    chosen_model = next((m for m in models if m in catalog), "")
            elif system_model and (not models or system_model in models):
                chosen_model = system_model
            elif used_fallback_provider:
                chosen_model = models[0] if models else ""
            else:
                chosen_model = models[0] if models else ""
        if not chosen_model:
            return None

        api_key = ""
        if row.api_key:
            try:
                api_key = decrypt(row.api_key)
            except (InvalidToken, ValueError):
                api_key = ""

        return {
            "id": row.id,
            "name": row.name,
            "type": row.type,
            "base_url": row.base_url,
            "model": chosen_model,
            "api_key": api_key,
        }


def route_decision(
    source_type: str, model_choice: str, destination: str, reason: str
) -> dict[str, Any]:
    """Apply the same destination constraint to all synthesis entry points."""
    markdown_input = source_type in {"document_discovery", "markdown_upload"}
    allowed = ["ontology"] if markdown_input else ["md", "ontology"]
    return {
        "source_type": source_type,
        "model_choice": model_choice,
        "destination": destination,
        "allowed_destinations": allowed,
        "allowed": destination in allowed,
        "reason": scrub_untrusted_text(reason),
    }


def _migration_category_state(project_id: str, category: str) -> str:
    with sessions()() as db:
        row = db.get(ProjectSetting, (project_id, "migration_category_state"))
        value = row.value if row else None
    try:
        data = json.loads(value) if value else None
    except (TypeError, ValueError):
        return "pending"
    entry = data.get(category) if isinstance(data, dict) else None
    state = entry.get("state") if isinstance(entry, dict) else None
    return state if state in ("adopted", "degraded") else "pending"


def _build_system_prompt(allow_multi: bool) -> str:
    base = (
        "你是企业级数仓语义知识库演进与纠错专家。请根据输入的脱敏上下文（项目类型、表与字段元数据、"
        "已有知识文档列表与摘要、已有语义覆盖、以及触发输入）归纳高质量知识变更，并严格输出纯 JSON 对象（禁止输出 Markdown 代码块以外的解释）。\n"
        "路由规则（必须严格遵守）：\n"
        "1. 若项目类型为 warehouse，且变更属于单表/单字段说明、同义词、使用约束、外键关系(relationship)、单一指标口径(metric)或业务概念，"
        '路由到 structured_patch（目标为 model/overrides），设置 route="override"。\n'
        '   - structured_patch 必须符合 semantic_overrides v1 schema：{"version": 1, "tables"|"fields"|"relationships"|"metrics"|"concepts": {...}}。\n'
        "   - 表覆盖必填 database, name 及至少一项 comment/synonyms/instructions；字段覆盖必填 database, table, name 及至少一项 comment/synonyms/instructions。\n"
        "   - 外键覆盖必填 name, from_database, from_table, from_columns, to_database, to_table, to_columns。\n"
        "   - 指标覆盖必填 name, expression（以及推荐 dialect, tables, filters, description）。\n"
        '   - 若变更新增业务概念，或补充已有概念的定义、同义词、映射或引用，设置 route="override"，'
        'target 为 concept:<slug>，输出 structured_patch={"version": 1, "concepts": {"<slug>": {...}}}。'
        "新增概念提供 name，更新概念沿用原 slug 并填写变更字段。"
        "更新概念时，maps_to 与 references 是整体替换；若要修改任一列表，必须给出完整列表，"
        "省略该字段表示保留原值。"
        "已有概念清单见 existing_overrides.concepts，必须复用已有 slug，避免同义重复造概念。"
        "concepts[*].maps_to[*].ref 只能是 table:<database>.<table> 或 field:<database>.<table>.<column>；"
        "表带 catalog 时必须写成 table:<catalog>.<database>.<table> 或 "
        "field:<catalog>.<database>.<table>.<column>，不能省略 catalog；"
        "concepts[*].references 只能是 document:<path>。该格式约束对 discovery、feedback、evolution 均适用。\n"
        "2. 若变更属于跨表业务规则、专题口径说明、常见问题排查或文档型项目知识，优先合并进已有最匹配的 Markdown 文档对应章节："
        '设置 route="existing_document"，target 为该文档的 ref（不可选择 generated=true 的派生文档），并在 patch 中输出整合后的完整 Markdown 文档全文。\n'
        "3. 若确实没有匹配的已有非派生 Markdown 文档且不适合语义覆盖，建议新建 Markdown 文档："
        '设置 route="new_document"，new_doc_path 为相对路径 `<markdown_root>/<category>/<slug>.md`（禁止路径穿越、隐藏文件、非 .md 后缀及顶层目录），'
        "target 为 `document:<new_doc_path>`，并在 patch 中输出规范的完整 Markdown 内容。\n"
        "4. 若 caller 已显式指定可编辑目标 target，则遵守该目标类型输出对应 patch 或 structured_patch。\n"
        "5. 文档纠错请始终提供完整 Markdown patch；若内容可表达为 relationship、metric 或 concept，"
        "同时提供符合 schema 的 structured_patch。FAQ 和排障指南不得转为结构化条目。\n"
    )
    if allow_multi:
        return (
            base
            + '输出格式：{"proposals": [{"route": "override|existing_document|new_document", "target": "...", "reason": "...", "structured_patch": {...}?, "patch": "..."?, "new_doc_path": "..."?, "reference_sql": "..."?}]}'
        )
    return (
        base
        + '输出格式：{"route": "override|existing_document|new_document", "target": "...", "reason": "...", "structured_patch": {...}?, "patch": "..."?, "new_doc_path": "..."?, "reference_sql": "..."?}'
    )


def _llm_max_tokens() -> int:
    try:
        max_tokens = int(os.getenv("DATAAGENT_LLM_MAX_TOKENS", str(_LLM_MAX_TOKENS)))
    except ValueError:
        return _LLM_MAX_TOKENS
    return max_tokens if max_tokens > 0 else _LLM_MAX_TOKENS


class LLMJsonResult(dict):
    """Parsed JSON object plus non-payload call metadata.

    Existing callers only consume the parsed object (``dict``) and compare it
    against plain dicts, so this subclasses ``dict`` and keeps token usage /
    structured-output mode on a separate ``meta`` attribute.  ``json.dumps`` and
    equality ignore ``meta``, so payload shape stays byte-compatible.
    """

    def __init__(
        self,
        data: Mapping[str, Any],
        *,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(data)
        self.meta: dict[str, Any] = dict(meta or {})


def _llm_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def _llm_usage_meta(provider_type: str, data: Any) -> dict[str, int | None]:
    """Normalize provider token-usage fields into ``input_tokens``/``output_tokens``.

    Any field the provider omits stays ``None`` (unknown), never ``0``: the spec
    forbids treating an unreadable value as empty.
    """
    if not isinstance(data, Mapping):
        return {"input_tokens": None, "output_tokens": None}
    if provider_type == "google-generative-ai":
        usage = data.get("usageMetadata")
        if not isinstance(usage, Mapping):
            return {"input_tokens": None, "output_tokens": None}
        return {
            "input_tokens": _llm_int_or_none(usage.get("promptTokenCount")),
            "output_tokens": _llm_int_or_none(usage.get("candidatesTokenCount")),
        }
    usage = data.get("usage")
    if not isinstance(usage, Mapping):
        return {"input_tokens": None, "output_tokens": None}
    if provider_type == "openai-completions":
        return {
            "input_tokens": _llm_int_or_none(usage.get("prompt_tokens")),
            "output_tokens": _llm_int_or_none(usage.get("completion_tokens")),
        }
    return {
        "input_tokens": _llm_int_or_none(usage.get("input_tokens")),
        "output_tokens": _llm_int_or_none(usage.get("output_tokens")),
    }


_RESPONSE_FORMAT_FALLBACK_STATUS = frozenset({400, 404, 415, 422})


def invoke_llm_json(
    provider_cfg: Mapping[str, Any] | None,
    system_prompt: str,
    payload_data: Mapping[str, Any],
    *,
    temperature: float = 0.0,
    response_schema: Mapping[str, Any] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> LLMJsonResult | None:
    """Invoke a resolved LLM provider with a custom system prompt and parse a JSON object.

    Generation is pinned to ``temperature=0``.  When ``response_schema`` is
    given, providers that accept ``response_format`` (OpenAI-compatible chat /
    responses) receive a ``json_schema`` structured-output request.  Anthropic
    and Google wire formats do not carry the same ``response_format`` shape, and
    some OpenAI-compatible gateways reject it (HTTP 4xx); in those cases we fall
    back to injecting the schema into the prompt (``response_schema`` still
    honoured) and mark the fallback in ``LLMJsonResult.meta["response_format"]``.
    Server-side validation remains the authority either way.
    """
    if not isinstance(provider_cfg, Mapping) or not provider_cfg.get("base_url"):
        return None
    base_url = str(provider_cfg["base_url"]).rstrip("/")
    provider_type = str(provider_cfg.get("type") or "openai-completions")
    if provider_type == "openai-chat":
        provider_type = "openai-completions"
    model = str(provider_cfg.get("model") or "").strip()
    api_key = str(provider_cfg.get("api_key") or "")
    if not model:
        return None

    user_payload = json.dumps(dict(payload_data), ensure_ascii=False)
    prompt = system_prompt
    if response_schema is not None:
        prompt = (
            system_prompt
            + "\n\n输出必须严格符合以下 JSON Schema（只输出 JSON 对象，不要附加解释）：\n"
            + json.dumps(dict(response_schema), ensure_ascii=False)
        )

    provider_obj = ProviderConfig(
        id=str(provider_cfg.get("id") or "synth"),
        name=str(provider_cfg.get("name") or "synth"),
        type=provider_type,
        base_url=base_url,
        models=[model],
        api_key=api_key or None,
    )
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if provider_type == "anthropic-messages":
        headers["anthropic-version"] = "2023-06-01"
        if api_key:
            headers["x-api-key"] = api_key
        url = f"{base_url}/v1/messages"
    elif provider_type == "openai-responses":
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        url = f"{base_url}/responses"
    elif provider_type == "google-generative-ai":
        if api_key:
            headers["x-goog-api-key"] = api_key
        resource = model if model.startswith("models/") else f"models/{model}"
        url = f"{base_url}/{resource}:generateContent"
    else:
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        url = f"{base_url}/chat/completions"

    schema_name = (
        str(response_schema.get("title") or "structured_response")
        if isinstance(response_schema, Mapping)
        else "structured_response"
    )
    supports_response_format = response_schema is not None and provider_type in {
        "openai-completions",
        "openai-responses",
    }

    def _build_body(use_response_format: bool) -> dict[str, Any]:
        if provider_type == "anthropic-messages":
            return {
                "model": model,
                "max_tokens": _llm_max_tokens(),
                "temperature": temperature,
                "system": prompt,
                "messages": [{"role": "user", "content": user_payload}],
            }
        if provider_type == "openai-responses":
            body: dict[str, Any] = {
                "model": model,
                "temperature": temperature,
                "instructions": prompt,
                "input": [{"role": "user", "content": user_payload}],
                "store": False,
                "stream": False,
            }
            if use_response_format and response_schema is not None:
                body["text"] = {
                    "format": {
                        "type": "json_schema",
                        "name": schema_name,
                        "schema": dict(response_schema),
                        "strict": False,
                    }
                }
            return body
        if provider_type == "google-generative-ai":
            return {
                "systemInstruction": {"parts": [{"text": prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_payload}]}],
                "generationConfig": {"temperature": temperature},
            }
        body = {
            "model": model,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": user_payload},
            ],
        }
        if use_response_format and response_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "schema": dict(response_schema),
                    "strict": False,
                },
            }
        return body

    format_mode = "json_schema" if supports_response_format else "prompt"
    try:
        resp = httpx.post(
            url,
            headers=headers,
            json=_build_body(supports_response_format),
            timeout=_LLM_TIMEOUT_SECONDS,
            trust_env=False,
        )
        if (
            supports_response_format
            and resp.status_code in _RESPONSE_FORMAT_FALLBACK_STATUS
        ):
            # Gateway/provider did not accept response_format; keep the schema in
            # the prompt and rely on server-side validation instead.
            format_mode = "prompt"
            resp = httpx.post(
                url,
                headers=headers,
                json=_build_body(False),
                timeout=_LLM_TIMEOUT_SECONDS,
                trust_env=False,
            )
        resp.raise_for_status()
        data = resp.json()
        usage_meta = _llm_usage_meta(provider_type, data)
        meta: dict[str, Any] = {
            **usage_meta,
            "response_format": format_mode,
            "provider_type": provider_type,
            "model": model,
            "temperature": temperature,
        }
        text = provider_probe._response_text(provider_obj, data)
        if not text and isinstance(data, Mapping):
            choices = data.get("choices")
            if (
                isinstance(choices, list)
                and choices
                and isinstance(choices[0], Mapping)
            ):
                msg = choices[0].get("message")
                if isinstance(msg, Mapping) and isinstance(msg.get("content"), str):
                    text = msg["content"]
        try:
            return LLMJsonResult(provider_probe.parse_json_object(text), meta=meta)
        except (ValueError, TypeError):
            if (
                provider_type != "anthropic-messages"
                or not provider_probe._response_truncated(provider_obj, data)
            ):
                raise
            output_tokens = usage_meta["output_tokens"]
            logger.warning(
                "Knowledge synthesizer could not parse JSON after reaching the output token limit "
                "(stop_reason=max_tokens, output_tokens=%s)",
                output_tokens,
            )
            if diagnostics is not None:
                diagnostics["error"] = (
                    f"output truncated at token limit (output_tokens={output_tokens})"
                )
            return None
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        if diagnostics is not None:
            diagnostics["error"] = f"{type(exc).__name__}: {exc}"[:500]
        logger.warning("Knowledge synthesizer LLM call failed: %s", type(exc).__name__)
        return None


def generate_with_llm(context: dict[str, Any]) -> dict[str, Any] | None:
    """Invoke the configured LLM provider to synthesize structured/Markdown knowledge proposals."""
    provider_cfg = context.get("provider")
    allow_multi = bool(context.get("allow_multi"))
    system_prompt = _build_system_prompt(allow_multi)
    payload_data = {k: v for k, v in context.items() if k != "provider"}
    return invoke_llm_json(provider_cfg, system_prompt, payload_data)


def fetch_node(
    values: Mapping[str, Any], generation: str, ref: str
) -> dict[str, Any] | None:
    """Fetch one entity or RELATES_TO edge from the active Neo4j generation."""
    try:
        if ref.startswith("relationship:"):
            rel_rows = knowledge.execute(
                knowledge.read_graph(values),
                (
                    "MATCH (a:SDATable {generation:$generation})-[r:RELATES_TO {ref:$ref}]->(b:SDATable {generation:$generation}) "
                    "RETURN {ref: r.ref, name: r.name, description: r.description, instructions: r.instructions, "
                    "from_catalog: a.catalog, from_database: a.database, from_table: a.name, from_columns: r.from_columns, "
                    "to_catalog: b.catalog, to_database: b.database, to_table: b.name, to_columns: r.to_columns} AS node"
                ),
                {"generation": generation, "ref": ref},
            )
            if rel_rows and isinstance(rel_rows[0].get("node"), dict):
                return dict(rel_rows[0]["node"])
        rows = knowledge.execute(
            knowledge.read_graph(values),
            "MATCH (n:SDAEntity {generation:$generation, ref:$ref}) RETURN properties(n) AS node",
            {"generation": generation, "ref": ref},
        )
    except (KeyError, StorageUnavailable, ValueError, RuntimeError):
        return None
    if len(rows) == 1 and isinstance(rows[0].get("node"), dict):
        return dict(rows[0]["node"])
    return None


def _tokens(text: str) -> set[str]:
    return {m.group(0).lower() for m in _TOKEN_RE.finditer(text or "") if m.group(0)}


def _list_graph_documents(
    values: Mapping[str, Any], generation: str
) -> list[dict[str, Any]]:
    try:
        rows = knowledge.execute(
            knowledge.read_graph(values),
            (
                "MATCH (d:SDADocument {generation:$generation}) "
                "WHERE coalesce(d.generated, false) = false "
                "RETURN d.ref AS ref, d.category AS category, d.path AS path, "
                "d.source_file AS source_file, d.title AS title, d.content AS content"
            ),
            {"generation": generation},
        )
    except (KeyError, StorageUnavailable, ValueError, RuntimeError, OSError):
        return []
    docs: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        source_file = str(row.get("source_file") or "").strip()
        path = str(row.get("path") or "").strip()
        category = str(row.get("category") or "").strip()
        if path == "index.md" or source_file.startswith("ossie/"):
            continue
        ref = str(row.get("ref") or "").strip()
        if not ref and category and path:
            ref = doc_ref(category, path)
        if not ref:
            continue
        docs.append(
            {
                "ref": ref,
                "category": category,
                "path": path,
                "source_file": source_file,
                "title": str(row.get("title") or "").strip(),
                "content": str(row.get("content") or ""),
            }
        )
    return docs


def _list_disk_documents(
    source_dir: Path | None, markdown_root: str
) -> list[dict[str, Any]]:
    if source_dir is None or not source_dir.is_dir():
        return []
    root_dir = source_dir / markdown_root
    if not root_dir.is_dir() or root_dir.is_symlink():
        return []
    docs: list[dict[str, Any]] = []
    root_resolved = source_dir.resolve()
    for category_dir in sorted(
        p
        for p in root_dir.iterdir()
        if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")
    ):
        for md_path in sorted(category_dir.rglob("*.md")):
            if not md_path.is_file() or md_path.is_symlink():
                continue
            try:
                if not md_path.resolve().is_relative_to(root_resolved):
                    continue
                content = md_path.read_text(encoding="utf-8")
            except OSError:
                continue
            rel_in_cat = md_path.relative_to(category_dir).as_posix()
            if rel_in_cat == "index.md":
                continue
            rel_source = md_path.relative_to(source_dir).as_posix()
            title = next(
                (
                    line[2:].strip()
                    for line in content.splitlines()
                    if line.startswith("# ")
                ),
                rel_in_cat,
            )
            docs.append(
                {
                    "ref": doc_ref(category_dir.name, rel_in_cat),
                    "category": category_dir.name,
                    "path": rel_in_cat,
                    "source_file": rel_source,
                    "title": title,
                    "content": content,
                }
            )
    return docs


def _collect_documents(
    values: Mapping[str, Any],
    generation: str,
    source_dir: Path | None,
    markdown_root: str,
) -> list[dict[str, Any]]:
    by_source: dict[str, dict[str, Any]] = {}
    for doc in _list_graph_documents(values, generation):
        key = doc.get("source_file") or doc["ref"]
        by_source[key] = doc
    for doc in _list_disk_documents(source_dir, markdown_root):
        key = doc.get("source_file") or doc["ref"]
        if key in by_source:
            existing = dict(by_source[key])
            existing["content"] = doc["content"]
            existing["source_file"] = doc["source_file"]
            by_source[key] = existing
        else:
            by_source[key] = doc
    return list(by_source.values())


def _safe_search_refs(project_id: str, query_text: str) -> set[str]:
    if not query_text.strip():
        return set()
    try:
        hits = knowledge.search(
            query_text[:500], "all", top_k=10, project_id=project_id
        )
    except Exception:  # noqa: BLE001
        return set()
    return {
        str(item.get("ref") or "").strip()
        for item in hits
        if isinstance(item, Mapping) and item.get("ref")
    }


def _compact_table(table: Mapping[str, Any]) -> dict[str, Any]:
    fields = [
        {
            "name": str(f.get("name") or ""),
            "type": str(f.get("type") or ""),
            "comment": scrub_untrusted_text(str(f.get("comment") or ""))[:200],
            **({"synonyms": list(f["synonyms"])} if f.get("synonyms") else {}),
            **(
                {"instructions": scrub_untrusted_text(str(f["instructions"]))[:200]}
                if f.get("instructions")
                else {}
            ),
        }
        for f in (table.get("fields") or [])[:60]
        if isinstance(f, Mapping) and f.get("name")
    ]
    item: dict[str, Any] = {
        "database": str(table.get("database") or ""),
        "name": str(table.get("name") or ""),
        "comment": scrub_untrusted_text(str(table.get("comment") or ""))[:300],
        "fields": fields,
    }
    if table.get("catalog"):
        item["catalog"] = str(table["catalog"])
    if table.get("synonyms"):
        item["synonyms"] = list(table["synonyms"])
    if table.get("instructions"):
        item["instructions"] = scrub_untrusted_text(str(table["instructions"]))[:300]
    if table.get("relationships"):
        item["relationships"] = list(table["relationships"])[:15]
    return item


def collect_project_context(
    project_id: str,
    *,
    query_text: str = "",
    target: str | None = None,
    sql_blocks: Sequence[Mapping[str, Any]] = (),
    max_tables: int = _MAX_CONTEXT_TABLES,
    max_docs: int = _MAX_CONTEXT_DOCS,
) -> dict[str, Any]:
    """Retrieve relevant tables, fields, Markdown documents, overrides, and pending proposals."""
    values = knowledge.settings(project_id)
    project = project_context.from_values(values, project_id)
    proj_type = _project_type_for(project_id)
    md_root = markdown_root_for_project(project_id)
    src_dir = (
        Path(project.source_directory_value) if project.source_directory_value else None
    )

    sql_tables: set[str] = set()
    for block in sql_blocks:
        if isinstance(block, Mapping) and str(block.get("sql") or "").strip():
            try:
                tbls, _ = extract_tables_and_fields(
                    str(block["sql"]), str(block.get("dialect") or "hive")
                )
                sql_tables.update(t.lower() for t in tbls)
            except ValueError:
                continue

    search_refs = _safe_search_refs(project_id, query_text)
    query_tokens = _tokens(query_text + " " + (target or ""))

    all_docs = _collect_documents(values, project.generation, src_dir, md_root)
    scored_docs: list[tuple[int, dict[str, Any]]] = []
    for doc in all_docs:
        score = 0
        if target and (
            target == doc["ref"] or target == f"document:{doc.get('source_file')}"
        ):
            score += 100
        if doc["ref"] in search_refs:
            score += 20
        doc_tokens = _tokens(
            f"{doc.get('title', '')} {doc.get('category', '')} {doc.get('path', '')} {doc.get('content', '')[:1000]}"
        )
        score += len(query_tokens & doc_tokens)
        scored_docs.append((score, doc))
    scored_docs.sort(key=lambda pair: (-pair[0], pair[1].get("source_file", "")))
    selected_docs = [doc for _, doc in scored_docs[:max_docs]]

    selected_tables: list[dict[str, Any]] = []
    if proj_type == "warehouse":
        try:
            described = knowledge.describe(summary=False, project_id=project_id)
        except (
            KeyError,
            ProcessingError,
            StorageUnavailable,
            ValueError,
            RuntimeError,
            ConnectionError,
            OSError,
        ):
            described = []
        scored_tables: list[tuple[int, dict[str, Any]]] = []
        for tbl in described:
            if not isinstance(tbl, Mapping):
                continue
            db_name = str(tbl.get("database") or "")
            t_name = str(tbl.get("name") or "")
            cat = str(tbl.get("catalog") or "")
            full_no_cat = f"{db_name}.{t_name}".lower()
            full_cat = f"{cat}.{db_name}.{t_name}".lower() if cat else ""
            t_ref = f"table:{full_cat or full_no_cat}"
            score = 0
            if target and (
                target == t_ref
                or target == f"table:{full_no_cat}"
                or target.startswith(f"field:{full_no_cat}.")
                or (full_cat and target.startswith(f"field:{full_cat}."))
                or full_no_cat in target.lower()
            ):
                score += 100
            if full_no_cat in sql_tables or (full_cat and full_cat in sql_tables):
                score += 50
            if t_ref in search_refs or f"table:{full_no_cat}" in search_refs:
                score += 20
            field_names = " ".join(
                f"{f.get('name', '')} {f.get('comment', '')}"
                for f in (tbl.get("fields") or [])
                if isinstance(f, Mapping)
            )
            tbl_tokens = _tokens(
                f"{db_name} {t_name} {tbl.get('comment', '')} {field_names}"
            )
            score += len(query_tokens & tbl_tokens)
            scored_tables.append((score, dict(tbl)))
        scored_tables.sort(
            key=lambda pair: (
                -pair[0],
                str(pair[1].get("database") or ""),
                str(pair[1].get("name") or ""),
            )
        )
        selected_tables = [_compact_table(tbl) for _, tbl in scored_tables[:max_tables]]

    overrides_doc: dict[str, Any] = {"version": 1}
    if src_dir is not None and src_dir.is_dir():
        try:
            overrides_doc, _ = load_overrides_file(src_dir)
        except ValueError:
            overrides_doc = {"version": 1}

    categories = sorted(
        {
            str(d.get("category") or "").strip()
            for d in all_docs
            if str(d.get("category") or "").strip()
        }
    )

    return {
        "project_id": project_id,
        "project_type": proj_type,
        "generation": project.generation,
        "markdown_root": md_root,
        "source_dir": src_dir,
        "categories": categories,
        "tables": selected_tables,
        "documents": [
            {
                "ref": d["ref"],
                "category": d["category"],
                "path": d["path"],
                "source_file": d["source_file"],
                "title": scrub_untrusted_text(d["title"]),
                "content": scrub_untrusted_text(d["content"][:_MAX_DOC_CHARS]),
            }
            for d in selected_docs
        ],
        "all_documents": all_docs,
        "existing_overrides": overrides_doc,
        "values": values,
    }


def _normalize_text_for_dup(text: str) -> str:
    return " ".join(str(text or "").split()).casefold()


def _jaccard_overlap(a: str, b: str) -> float:
    ta = _tokens(a)
    tb = _tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _extract_added_lines(old_text: str, new_text: str) -> str:
    old_set = {line.strip() for line in old_text.splitlines() if line.strip()}
    added = [
        line.strip()
        for line in new_text.splitlines()
        if line.strip() and line.strip() not in old_set
    ]
    return "\n".join(added)


def _dup_catalog(value: Any) -> str:
    return str(value or "").strip().casefold()


def _current_schema_index(
    project_id: str,
) -> tuple[semantic_overrides._SchemaIndex | None, str | None]:
    return semantic_overrides._current_schema_index(project_id)


def _resolve_dup_table(
    schema_index: semantic_overrides._SchemaIndex | None,
    catalog: Any,
    database: Any,
    name: Any,
) -> tuple[str, tuple[str, str, str] | None]:
    """Resolve one table ref through B2's candidate set.

    Returns ``("resolved", key)`` for a unique physical table, ``("ambiguous",
    None)`` when a catalog-less ref has several same-name candidates, and
    ``("unavailable", None)`` when the index is missing or has no match.
    """
    if schema_index is None:
        return "unavailable", None
    db = str(database or "").strip()
    table = str(name or "").strip()
    if not db or not table:
        return "unavailable", None
    matches = schema_index.match_table(str(catalog or "").strip() or None, db, table)
    if len(matches) == 1:
        return "resolved", matches[0]
    if len(matches) > 1:
        return "ambiguous", None
    return "unavailable", None


def _table_identity(
    schema_index: semantic_overrides._SchemaIndex | None,
    catalog: Any,
    database: Any,
    name: Any,
) -> tuple[str, tuple[Any, ...]] | None:
    status, key = _resolve_dup_table(schema_index, catalog, database, name)
    if status == "resolved":
        assert key is not None
        return "resolved", key
    if status == "ambiguous":
        return None
    db = str(database or "").strip().casefold()
    table = str(name or "").strip().casefold()
    if not db or not table:
        return None
    return "literal", (_dup_catalog(catalog), db, table)


def _table_entry_identity(
    schema_index: semantic_overrides._SchemaIndex | None,
    key: Any,
    entry: Mapping[str, Any],
) -> tuple[str, tuple[Any, ...]] | None:
    database = str(entry.get("database") or "").strip()
    name = str(entry.get("name") or "").strip()
    catalog = str(entry.get("catalog") or "").strip()
    parts = [part.strip() for part in str(key or "").split(".") if part.strip()]
    if not catalog and len(parts) == 3 and parts[-2:] == [database, name]:
        catalog = parts[0]
    return _table_identity(schema_index, catalog, database, name)


def _field_entry_identity(
    schema_index: semantic_overrides._SchemaIndex | None,
    key: Any,
    entry: Mapping[str, Any],
) -> tuple[Any, ...] | None:
    database = str(entry.get("database") or "").strip()
    table = str(entry.get("table") or "").strip()
    name = str(entry.get("name") or "").strip()
    catalog = str(entry.get("catalog") or "").strip()
    parts = [part.strip() for part in str(key or "").split(".") if part.strip()]
    if (
        not catalog
        and len(parts) == 4
        and parts[-3:-1] == [database, table]
        and parts[-1] == name
    ):
        catalog = parts[0]
    table_identity = _table_identity(schema_index, catalog, database, table)
    if table_identity is None or not name:
        return None
    return (table_identity, name.casefold())


def _entry_identity(
    section: str,
    schema_index: semantic_overrides._SchemaIndex | None,
    key: Any,
    entry: Mapping[str, Any],
) -> tuple[Any, ...] | None:
    if section == "tables":
        return _table_entry_identity(schema_index, key, entry)
    return _field_entry_identity(schema_index, key, entry)


def _norm_rel_pair(
    entry: Mapping[str, Any],
    schema_index: semantic_overrides._SchemaIndex | None = None,
) -> (
    tuple[
        tuple[Any, ...],
        tuple[tuple[str, str], ...],
        tuple[Any, ...],
    ]
    | None
):
    fcat = str(entry.get("from_catalog") or "").strip()
    fdb = str(entry.get("from_database") or "").strip()
    ftbl = str(entry.get("from_table") or "").strip()
    tcat = str(entry.get("to_catalog") or "").strip()
    tdb = str(entry.get("to_database") or "").strip()
    ttbl = str(entry.get("to_table") or "").strip()
    fcols = tuple(
        str(c).strip().casefold()
        for c in (entry.get("from_columns") or ())
        if str(c).strip()
    )
    tcols = tuple(
        str(c).strip().casefold()
        for c in (entry.get("to_columns") or ())
        if str(c).strip()
    )
    if not (fdb and ftbl and tdb and ttbl and fcols and tcols):
        return None
    if len(fcols) != len(tcols):
        return None
    from_status, from_key = _resolve_dup_table(schema_index, fcat, fdb, ftbl)
    to_status, to_key = _resolve_dup_table(schema_index, tcat, tdb, ttbl)
    if from_status == "ambiguous" or to_status == "ambiguous":
        return None
    if from_status == "resolved" and to_status == "resolved":
        from_id: tuple[Any, ...] = ("resolved", from_key)
        to_id: tuple[Any, ...] = ("resolved", to_key)
    else:
        from_id = ("literal", (_dup_catalog(fcat), fdb.casefold(), ftbl.casefold()))
        to_id = ("literal", (_dup_catalog(tcat), tdb.casefold(), ttbl.casefold()))
    # Column position is arbitrary, but from/to positions pair up: reorder whole
    # pairs instead of sorting each side independently.
    pairs = tuple(sorted(zip(fcols, tcols, strict=True)))
    reversed_pairs = tuple(sorted((to_col, from_col) for from_col, to_col in pairs))
    forward = (from_id, pairs, to_id)
    reverse = (to_id, reversed_pairs, from_id)
    return min(forward, reverse)


def _override_matches_existing(
    existing_doc: Mapping[str, Any],
    candidate: Mapping[str, Any],
    schema_index: semantic_overrides._SchemaIndex | None = None,
) -> bool:
    if concepts := candidate.get("concepts"):
        existing_concepts = existing_doc.get("concepts")
        if not isinstance(concepts, Mapping) or not isinstance(
            existing_concepts, Mapping
        ):
            return False
        for slug, entry in concepts.items():
            existing_entry = existing_concepts.get(slug)
            if (
                not isinstance(entry, Mapping)
                or not isinstance(existing_entry, Mapping)
                or any(
                    existing_entry.get(attr) != value for attr, value in entry.items()
                )
            ):
                return False
        if any(candidate.get(section, {}) != {} for section in _OVERRIDE_SECTIONS):
            # Mixed patches must be valid and wholly covered. A fuzzy legacy
            # entry match could hide a real change in the mixed patch.
            try:
                base = normalize_override_document(dict(existing_doc))
                return merge_overrides_doc(base, dict(candidate)) == base
            except ValueError:
                return False
        return not validate_override_document(dict(candidate))
    for section in ("tables", "fields"):
        cand_sec = candidate.get(section) or {}
        exist_sec = existing_doc.get(section) or {}
        for key, entry in cand_sec.items():
            if not isinstance(entry, Mapping):
                return False
            identity = _entry_identity(section, schema_index, key, entry)
            existing_entry = None
            for existing_key, candidate_entry in exist_sec.items():
                if not isinstance(candidate_entry, Mapping):
                    continue
                existing_identity = _entry_identity(
                    section, schema_index, existing_key, candidate_entry
                )
                if identity is not None and identity == existing_identity:
                    existing_entry = candidate_entry
                    break
            if existing_entry is None:
                return False
            for attr in ("comment", "instructions"):
                val = str(entry.get(attr) or "").strip()
                if val and _normalize_text_for_dup(val) not in _normalize_text_for_dup(
                    str(existing_entry.get(attr) or "")
                ):
                    return False
            cand_syn = {
                str(s).strip().lower()
                for s in (entry.get("synonyms") or ())
                if str(s).strip()
            }
            exist_syn = {
                str(s).strip().lower()
                for s in (existing_entry.get("synonyms") or ())
                if str(s).strip()
            }
            if cand_syn and not cand_syn.issubset(exist_syn):
                return False
    existing_pairs = {
        pair
        for v in (existing_doc.get("relationships") or {}).values()
        if isinstance(v, Mapping)
        for pair in (_norm_rel_pair(v, schema_index),)
        if pair is not None
    }
    for rentry in (candidate.get("relationships") or {}).values():
        if not isinstance(rentry, Mapping):
            return False
        pair = _norm_rel_pair(rentry, schema_index)
        if pair is None or pair not in existing_pairs:
            return False
    for mkey, mentry in (candidate.get("metrics") or {}).items():
        exist_metrics = existing_doc.get("metrics") or {}
        if mkey not in exist_metrics:
            return False
        em = exist_metrics[mkey]
        if any(mentry.get(attr) != em.get(attr) for attr in ("concept_ref", "grain")):
            return False
        if _normalize_text_for_dup(
            str(mentry.get("expression") or "")
        ) != _normalize_text_for_dup(str(em.get("expression") or "")):
            return False
        for attr in ("description", "instructions", "dialect"):
            val = _normalize_text_for_dup(str(mentry.get(attr) or ""))
            if val and val != _normalize_text_for_dup(str(em.get(attr) or "")):
                return False
        cand_filters = sorted(
            _normalize_text_for_dup(str(f))
            for f in (mentry.get("filters") or ())
            if str(f).strip()
        )
        exist_filters = sorted(
            _normalize_text_for_dup(str(f))
            for f in (em.get("filters") or ())
            if str(f).strip()
        )
        if cand_filters != exist_filters:
            return False
        cand_tables = {
            str(t).strip().lower()
            for t in (
                ([mentry["table"]] if mentry.get("table") else [])
                + list(mentry.get("tables") or ())
            )
            if str(t).strip()
        }
        exist_tables = {
            str(t).strip().lower()
            for t in (
                ([em["table"]] if em.get("table") else [])
                + list(em.get("tables") or ())
            )
            if str(t).strip()
        }
        if cand_tables != exist_tables:
            return False
        cand_syn = {
            str(s).strip().lower()
            for s in (mentry.get("synonyms") or ())
            if str(s).strip()
        }
        exist_syn = {
            str(s).strip().lower() for s in (em.get("synonyms") or ()) if str(s).strip()
        }
        if cand_syn and not cand_syn.issubset(exist_syn):
            return False
    return True


def _override_coverage_tokens(
    patch: Mapping[str, Any], schema_index: semantic_overrides._SchemaIndex | None
) -> dict[OverrideKey, set[tuple[Any, ...]]]:
    tokens = {}
    for section in _OVERRIDE_SECTIONS:
        entries = patch.get(section)
        if not isinstance(entries, Mapping):
            continue
        for key, entry in entries.items():
            if not isinstance(entry, Mapping):
                continue
            if section == "metrics":
                identities = {("key", key)}
                expr = _normalize_text_for_dup(str(entry.get("expression") or ""))
                if expr:
                    identities.add(("expression", expr))
            else:
                identity = (
                    _norm_rel_pair(entry, schema_index)
                    if section == "relationships"
                    else _entry_identity(section, schema_index, key, entry)
                )
                identities = {identity} if identity is not None else set()
            tokens[section, key] = {(section, *identity) for identity in identities}
    return tokens


def override_coverage(
    candidate: Mapping[str, Any],
    existing: Mapping[str, Any],
    schema_index: semantic_overrides._SchemaIndex | None,
) -> tuple[frozenset[OverrideKey], frozenset[OverrideKey]]:
    """Return covered and new entries, addressed by section and candidate key."""
    if candidate.get("concepts"):
        # Concept patches are compared as a whole because partial merges select
        # only the four legacy sections.
        if _override_matches_existing(existing, candidate, schema_index):
            keys = frozenset(
                (section, key)
                for section in (*_OVERRIDE_SECTIONS, "concepts")
                for key in (candidate.get(section) or {})
            )
            return keys, frozenset()
        return frozenset(), frozenset()
    known = set().union(*_override_coverage_tokens(existing, schema_index).values())
    tokens = _override_coverage_tokens(candidate, schema_index)
    covered = frozenset(key for key, identities in tokens.items() if identities & known)
    return covered, frozenset(tokens) - covered


def select_override_entries(
    patch: Mapping[str, Any], keys: frozenset[OverrideKey]
) -> dict[str, Any]:
    selected: dict[str, Any] = {"version": 1}
    for section in _OVERRIDE_SECTIONS:
        entries = patch.get(section) or {}
        selected[section] = {
            key: entry for key, entry in entries.items() if (section, key) in keys
        }
    return selected


def merge_override_entries(
    base: dict[str, Any], candidate: Mapping[str, Any], keys: frozenset[OverrideKey]
) -> dict[str, Any]:
    for section, key in sorted(keys):
        if key in (base.get(section) or {}):
            raise ValueError(f"语义覆盖键 {section}/{key} 已被不同对象使用")
    return normalize_structured_patch(
        merge_overrides_doc(base, select_override_entries(candidate, keys))
    )


def override_key_summary(keys: frozenset[OverrideKey]) -> str:
    return "、".join(f"{section}/{key}" for section, key in sorted(keys))


def append_override_merge_reason(
    previous: str, incoming: str, keys: frozenset[OverrideKey]
) -> str:
    note = f"\n\n合并新增覆盖键 {override_key_summary(keys)}：{incoming}"[:10000]
    return previous[: 20000 - len(note)] + note


def _overrides_overlap(
    a: Mapping[str, Any],
    b: Mapping[str, Any],
    schema_index: semantic_overrides._SchemaIndex | None = None,
) -> bool:
    if json.dumps(a, sort_keys=True, ensure_ascii=False) == json.dumps(
        b, sort_keys=True, ensure_ascii=False
    ):
        return True
    if concepts := a.get("concepts"):
        other_concepts = b.get("concepts")
        return (
            isinstance(concepts, Mapping)
            and isinstance(other_concepts, Mapping)
            and not concepts.keys().isdisjoint(other_concepts)
        )
    for r_a in (a.get("relationships") or {}).values():
        if isinstance(r_a, Mapping):
            pair_a = _norm_rel_pair(r_a, schema_index)
            if pair_a is None:
                continue
            for r_b in (b.get("relationships") or {}).values():
                if isinstance(r_b, Mapping) and pair_a == _norm_rel_pair(
                    r_b, schema_index
                ):
                    return True
    for mkey_a, m_a in (a.get("metrics") or {}).items():
        m_b_map = b.get("metrics") or {}
        if mkey_a in m_b_map:
            return True
        expr_a = _normalize_text_for_dup(str(m_a.get("expression") or ""))
        for m_b in m_b_map.values():
            if expr_a and expr_a == _normalize_text_for_dup(
                str(m_b.get("expression") or "")
            ):
                return True
    for section in ("tables", "fields"):
        sec_a = a.get(section) or {}
        sec_b = b.get(section) or {}
        for key_a, ea in sec_a.items():
            if not isinstance(ea, Mapping):
                continue
            identity_a = _entry_identity(section, schema_index, key_a, ea)
            if identity_a is None:
                continue
            for key_b, eb in sec_b.items():
                if not isinstance(eb, Mapping):
                    continue
                if _entry_identity(section, schema_index, key_b, eb) != identity_a:
                    continue
                text_a = _normalize_text_for_dup(
                    f"{ea.get('comment', '')} {ea.get('instructions', '')} {' '.join(ea.get('synonyms') or ())}"
                )
                text_b = _normalize_text_for_dup(
                    f"{eb.get('comment', '')} {eb.get('instructions', '')} {' '.join(eb.get('synonyms') or ())}"
                )
                if text_a == text_b or _jaccard_overlap(text_a, text_b) >= 0.8:
                    return True
    return False


def check_duplicate_candidate(
    project_id: str,
    *,
    target: str,
    target_kind: TargetKind,
    resolved_path: str,
    patch: str,
    structured_patch: dict[str, Any] | None,
    reason: str,
    original: str = "",
    is_new_file: bool = False,
    existing_overrides: Mapping[str, Any] | None = None,
    existing_docs: Sequence[Mapping[str, Any]] = (),
    raw_evidence: Mapping[str, Any] | None = None,
) -> DuplicateCheckResult:
    """Detect whether a candidate proposal duplicates existing knowledge or is blocked by proposal history."""
    schema_index: semantic_overrides._SchemaIndex | None = None
    if target_kind == "override" and structured_patch is not None:
        if existing_overrides is not None:
            base_doc = dict(existing_overrides)
        else:
            src_dir_val = project_context.source_directory_value(project_id)
            if src_dir_val and Path(src_dir_val).is_dir():
                try:
                    base_doc, _ = load_overrides_file(Path(src_dir_val))
                except ValueError:
                    base_doc = empty_overrides_doc()
            else:
                base_doc = empty_overrides_doc()
        if any(
            structured_patch.get(section)
            for section in ("tables", "fields", "relationships")
        ):
            schema_index, _ = _current_schema_index(project_id)
        try:
            current_yaml = dump_overrides_yaml(base_doc)
            merged_yaml = dump_overrides_yaml(
                merge_overrides_doc(base_doc, structured_patch)
            )
            if current_yaml == merged_yaml or _override_matches_existing(
                base_doc, structured_patch, schema_index
            ):
                return DuplicateCheckResult(
                    True,
                    duplicate_of="existing_knowledge",
                    reason="该语义覆盖内容已存在于当前 model/overrides 中",
                )
        except ValueError:
            pass

    if target_kind == "document":
        norm_patch = _normalize_text_for_dup(patch)
        norm_orig = _normalize_text_for_dup(original)
        if not is_new_file and norm_patch and norm_patch == norm_orig:
            return DuplicateCheckResult(
                True,
                duplicate_of="existing_knowledge",
                reason="文档内容与现有知识文档完全一致，无新增变化",
            )
        if not is_new_file and original:
            added = _extract_added_lines(original, patch)
            if added and (
                _normalize_text_for_dup(added) in norm_orig
                or _jaccard_overlap(added, original) >= 0.9
            ):
                return DuplicateCheckResult(
                    True,
                    duplicate_of="existing_knowledge",
                    reason="新增规则说明已包含在当前文档中",
                )
        if is_new_file:
            for doc in existing_docs:
                doc_src = str(doc.get("source_file") or "")
                doc_content = str(doc.get("content") or "")
                if doc_src == resolved_path:
                    return DuplicateCheckResult(
                        True,
                        duplicate_of="existing_knowledge",
                        reason=f"目标文档 {resolved_path} 已存在",
                    )
                if doc_content and (
                    norm_patch == _normalize_text_for_dup(doc_content)
                    or SequenceMatcher(
                        None, norm_patch, _normalize_text_for_dup(doc_content)
                    ).ratio()
                    >= 0.92
                ):
                    return DuplicateCheckResult(
                        True,
                        duplicate_of="existing_knowledge",
                        reason=f"建议新建文档内容与已有文档 {doc_src or doc.get('ref')} 高度重复",
                    )

    norm_reason = _normalize_text_for_dup(reason)
    norm_patch_fp = hashlib.sha256(
        _normalize_text_for_dup(patch).encode("utf-8")
    ).hexdigest()
    covered_keys: frozenset[OverrideKey] = frozenset()
    candidate_keys: frozenset[OverrideKey] = frozenset()
    first_overlap_id = None
    merge_proposal_id = None
    concept_retry_evidence = None
    with sessions()() as db:
        proposals = proposal_suppression.duplicate_pool(
            db, project_id, ("pending", "applying", "reverting")
        )
        for prop in proposals.order_by(CorrectionProposal.created_at.desc()).all():
            suppressed = prop.status in {"rejected", "reverted"}
            label = "冷却中的" if suppressed else "待审批"
            duplicate_of = (
                f"suppressed_proposal:{prop.id}"
                if suppressed
                else f"pending_proposal:{prop.id}"
            )
            prop_kind = prop.target_kind or "document"
            if (
                target_kind == "override"
                and prop_kind == "override"
                and structured_patch is not None
            ):
                try:
                    other_sp = (
                        json.loads(prop.structured_patch)
                        if prop.structured_patch
                        else None
                    )
                except ValueError:
                    other_sp = None
                if prop.status in {"pending", "applying"}:
                    if isinstance(other_sp, Mapping):
                        covered, new = override_coverage(
                            structured_patch, other_sp, schema_index
                        )
                        if covered:
                            covered_keys |= covered
                            candidate_keys = covered | new
                            first_overlap_id = first_overlap_id or prop.id
                            if prop.status == "pending" and merge_proposal_id is None:
                                merge_proposal_id = prop.id
                            if covered_keys == candidate_keys:
                                return DuplicateCheckResult(
                                    True,
                                    duplicate_of=f"pending_proposal:{first_overlap_id}",
                                    reason=f"候选覆盖键已由待审批提案 {first_overlap_id} 等覆盖",
                                )
                    continue
                if (
                    isinstance(other_sp, Mapping)
                    and _overrides_overlap(structured_patch, other_sp, schema_index)
                    and (
                        not structured_patch.get("concepts")
                        or _override_matches_existing(
                            other_sp, structured_patch, schema_index
                        )
                    )
                ):
                    retry_evidence = proposal_suppression.retry_evidence(
                        prop, raw_evidence or {}, structured_patch=structured_patch
                    )
                    if retry_evidence is None:
                        return DuplicateCheckResult(
                            True,
                            duplicate_of=duplicate_of,
                            reason=f"与{label}提案 {prop.id} 的结构化覆盖重叠",
                        )
                    if (
                        concept_retry_evidence is None
                        and retry_evidence.get("concept_batch_fallback") is True
                    ):
                        # Retain the newest matching rejection's evidence scope.
                        concept_retry_evidence = retry_evidence
            if target_kind == "document" and prop_kind == "document":
                other_fp = hashlib.sha256(
                    _normalize_text_for_dup(prop.patch).encode("utf-8")
                ).hexdigest()
                same_target = prop.target == target or (
                    prop.source_path and prop.source_path == resolved_path
                )
                if (
                    same_target
                    and (
                        other_fp == norm_patch_fp
                        or (
                            norm_reason
                            and _jaccard_overlap(
                                norm_reason, _normalize_text_for_dup(prop.reason)
                            )
                            >= 0.8
                        )
                        or SequenceMatcher(
                            None,
                            _normalize_text_for_dup(patch),
                            _normalize_text_for_dup(prop.patch),
                        ).ratio()
                        >= 0.9
                    )
                    and proposal_suppression.blocks_retry(prop, raw_evidence or {})
                ):
                    return DuplicateCheckResult(
                        True,
                        duplicate_of=duplicate_of,
                        reason=f"与{label}文档提案 {prop.id} 内容或目标重复",
                    )
                if (
                    not same_target
                    and (
                        other_fp == norm_patch_fp
                        or (
                            _jaccard_overlap(patch, prop.patch) >= 0.85
                            and _jaccard_overlap(reason, prop.reason) >= 0.8
                        )
                    )
                    and proposal_suppression.blocks_retry(prop, raw_evidence or {})
                ):
                    return DuplicateCheckResult(
                        True,
                        duplicate_of=duplicate_of,
                        reason=f"与{label}文档提案 {prop.id} 语义高度重复",
                    )
    if covered_keys:
        return DuplicateCheckResult(
            False,
            new_keys=candidate_keys - covered_keys,
            merge_proposal_id=merge_proposal_id,
        )
    return DuplicateCheckResult(False, concept_retry_evidence=concept_retry_evidence)


def _match_existing_doc(
    candidate_target: str, docs: Sequence[Mapping[str, Any]]
) -> dict[str, Any] | None:
    cand = candidate_target.strip()
    if not cand:
        return None
    for doc in docs:
        if cand in {
            doc.get("ref"),
            doc.get("source_file"),
            f"document:{doc.get('source_file')}",
        }:
            return dict(doc)
    return None


def _fetch_editable_document(
    values: Mapping[str, Any], generation: str, target: str
) -> dict[str, Any] | None:
    node = fetch_node(values, generation, target)
    if (
        node is None
        or node.get("generated")
        or not node.get("source_file")
        or str(node["source_file"]).startswith("ossie/")
    ):
        return None
    return {
        "ref": target,
        "category": str(node.get("category") or ""),
        "source_file": str(node["source_file"]),
        "content": str(node.get("content") or ""),
    }


def _derive_override_target(structured_patch: Mapping[str, Any]) -> str | None:
    for prefix, section in _OVERRIDE_TARGET_SECTIONS:
        entries = structured_patch.get(section)
        if isinstance(entries, Mapping) and entries:
            first_key = next(iter(entries.keys()))
            return f"{prefix}:{first_key}"
    return None


def _normalize_new_doc_target(raw_path_or_target: str, markdown_root: str) -> str:
    raw = str(raw_path_or_target or "").strip()
    if raw.startswith("document:"):
        raw = raw[len("document:") :].strip()
    if (
        raw
        and not raw.startswith(f"{markdown_root}/")
        and "/" in raw
        and not raw.startswith("/")
        and ".." not in raw.split("/")
        and len([p for p in raw.split("/") if p]) >= 2
        and raw.lower().endswith(".md")
    ):
        raw = f"{markdown_root}/{raw}"
    return validate_markdown_relpath(
        raw, markdown_root=markdown_root, require_category_subdir=True
    )


def _build_single_candidate(
    item: Mapping[str, Any],
    *,
    project_id: str,
    proj_type: str,
    md_root: str,
    src_dir: Path | None,
    values: Mapping[str, Any],
    generation: str,
    explicit_target: str | None,
    explicit_node: dict[str, Any] | None,
    explicit_doc: dict[str, Any] | None,
    explicit_generated: bool,
    all_docs: Sequence[Mapping[str, Any]],
    existing_overrides: Mapping[str, Any],
    default_reference_sql: str | None,
    source_type: str,
    raw_evidence: Mapping[str, Any],
    description_hint: str,
) -> SynthesizedProposal:
    route = str(item.get("route") or "").strip().lower()
    model_route = route
    raw_target = str(item.get("target") or explicit_target or "").strip()
    reason = (
        str(item.get("reason") or "").strip()
        or scrub_untrusted_text(description_hint)[:200]
    )
    raw_structured = item.get("structured_patch")
    patch_value = item.get("patch")
    raw_patch = patch_value if isinstance(patch_value, str) else ""
    new_doc_path = str(item.get("new_doc_path") or "").strip()
    sql_value = item.get("reference_sql")
    reference_sql = (
        sql_value.strip()
        if isinstance(sql_value, str) and sql_value.strip()
        else default_reference_sql
    )

    route_by_category = (
        source_type in {"manual", "evolution"} and not explicit_generated
    )
    document = explicit_doc
    new_document_target = ""
    if route_by_category:
        if explicit_target:
            if document is None and explicit_target.startswith("document:"):
                new_document_target = explicit_target
        elif route == "new_document" and new_doc_path:
            new_document_target = new_doc_path
        else:
            document = _match_existing_doc(raw_target, all_docs)
            if (
                document is None
                and route == "existing_document"
                and raw_target.startswith("document:")
            ):
                document = _fetch_editable_document(values, generation, raw_target)
            if document is None:
                new_document_target = new_doc_path or (
                    raw_target
                    if route != "existing_document"
                    and raw_target.startswith("document:")
                    else ""
                )
    category = str((document or {}).get("category") or "")
    if not category and new_document_target:
        try:
            rel_path = _normalize_new_doc_target(new_document_target, md_root)
        except ValueError:
            pass
        else:
            category = Path(rel_path).relative_to(md_root).parts[0]
    structured_for_document = False
    if (
        route_by_category
        and (document or new_document_target)
        and category
        and category.lower() not in {"faq", "faqs"}
        and isinstance(raw_structured, Mapping)
        and _migration_category_state(project_id, category) in {"adopted", "degraded"}
    ):
        try:
            normalized = normalize_structured_patch(dict(raw_structured))
        except ValueError:
            pass
        else:
            structured_for_document = bool(
                any(normalized[key] for key in ("relationships", "metrics", "concepts"))
                and not any(normalized[key] for key in ("tables", "fields"))
                and not any(
                    raw_patch.strip()
                    and str(entry.get("description") or "").strip() == raw_patch.strip()
                    for section in ("relationships", "metrics", "concepts")
                    for entry in normalized[section].values()
                )
            )
            if structured_for_document:
                structured_target = _derive_override_target(normalized) or ""
                structured_for_document = run_l1_gate(
                    target=structured_target,
                    patch=dump_overrides_yaml(normalized),
                    reason=reason,
                    structured_patch=normalized,
                    target_kind="override",
                    project_id=project_id,
                ).passed

    if structured_for_document and proj_type != "document":
        route = "override"
        raw_target = _derive_override_target(normalized) or ""
        raw_patch = ""
    elif route_by_category and document:
        route = "existing_document"
        raw_target = str(document["ref"])
    elif new_document_target:
        route = "new_document"
        raw_target = new_document_target
        new_doc_path = new_document_target
    elif explicit_target and explicit_generated:
        route = "override"
        raw_target = explicit_target
    elif (
        explicit_target
        and explicit_target.startswith("document:")
        and not explicit_generated
    ):
        route = (
            "existing_document"
            if explicit_doc is not None
            else (
                "new_document"
                if route == "new_document" or new_doc_path
                else "existing_document"
            )
        )
        raw_target = explicit_target
    elif explicit_target and explicit_target.startswith(_OVERRIDE_TARGET_PREFIXES):
        route = "override"
        raw_target = explicit_target

    if not route:
        if isinstance(raw_structured, Mapping) and raw_structured:
            route = "override"
        elif new_doc_path:
            route = "new_document"
        elif raw_patch.strip():
            matched = _match_existing_doc(raw_target, all_docs)
            route = "existing_document" if matched else "new_document"
        else:
            raise LLMUnavailableError(
                "大模型未返回有效的知识变更方案，请重试或切换为手工编辑"
            )

    if proj_type == "document" and route == "override":
        if raw_patch.strip():
            route = "new_document" if new_doc_path else "existing_document"
        else:
            raise LLMUnavailableError(
                "文档型项目不支持语义覆盖补丁，请切换为手工编辑文档"
            )

    target_kind: TargetKind
    resolved_path: str
    is_new_file = False
    original = ""
    structured_patch: dict[str, Any] | None = None
    patch_text = ""
    diff = ""
    schema_error: str | None = None

    if route == "override":
        if not isinstance(raw_structured, Mapping) or not raw_structured:
            raise LLMUnavailableError(
                "大模型未生成有效的结构化语义覆盖补丁，请重试或切换为手工编辑"
            )
        target_kind = "override"
        resolved_path = OVERRIDE_RELATIVE_PATH
        try:
            structured_patch = normalize_structured_patch(dict(raw_structured))
        except ValueError as exc:
            schema_error = str(exc)
            structured_patch = dict(raw_structured)
        if not raw_target or (
            raw_target.startswith("document:") and not explicit_generated
        ):
            derived = _derive_override_target(structured_patch)
            if derived:
                raw_target = derived
        if not raw_target:
            raise LLMUnavailableError(
                "大模型未能定位有效的语义覆盖目标，请指定目标或切换为手工编辑"
            )

        if src_dir and src_dir.is_dir():
            original = override_snapshot(src_dir)
        if schema_error is None and structured_patch is not None:
            merged_yaml = dump_overrides_yaml(
                merge_overrides_doc(dict(existing_overrides), structured_patch)
            )
            patch_text = (
                raw_patch
                if raw_patch.strip()
                else dump_overrides_yaml(structured_patch)
            )
            diff = unified_diff_text(OVERRIDE_RELATIVE_PATH, original, merged_yaml)
        else:
            patch_text = raw_patch or json.dumps(
                raw_structured, ensure_ascii=False, indent=2
            )
            diff = unified_diff_text(OVERRIDE_RELATIVE_PATH, original, patch_text)
    else:
        if not raw_patch.strip():
            raise LLMUnavailableError(
                "大模型未生成有效的 Markdown 文档内容，请重试或切换为手工编辑"
            )
        target_kind = "document"
        matched_doc = document or _match_existing_doc(raw_target, all_docs)
        if (
            route == "existing_document"
            and matched_doc is None
            and raw_target.startswith("document:")
        ):
            matched_doc = _fetch_editable_document(values, generation, raw_target)
        if route == "existing_document" and matched_doc is not None:
            raw_target = str(matched_doc["ref"])
            resolved_path = str(matched_doc.get("source_file") or raw_target)
            original = str(matched_doc.get("content") or "")
            if src_dir and matched_doc.get("source_file"):
                cand_file = src_dir / str(matched_doc["source_file"])
                if cand_file.is_file():
                    original = cand_file.read_text(encoding="utf-8")
            is_new_file = False
        else:
            path_candidate = new_doc_path or raw_target
            try:
                rel_doc = _normalize_new_doc_target(path_candidate, md_root)
            except ValueError as exc:
                rel_doc = ""
                schema_error = str(exc)
                resolved_path = path_candidate.removeprefix("document:")
                raw_target = (
                    path_candidate
                    if path_candidate.startswith("document:")
                    else f"document:{resolved_path}"
                )
                is_new_file = True
            else:
                resolved_path = rel_doc
                raw_target = f"document:{rel_doc}"
                if src_dir and (src_dir / rel_doc).is_file():
                    original = (src_dir / rel_doc).read_text(encoding="utf-8")
                    is_new_file = False
                else:
                    matched_by_path = _match_existing_doc(rel_doc, all_docs)
                    if matched_by_path is not None:
                        raw_target = str(matched_by_path["ref"])
                        original = str(matched_by_path.get("content") or "")
                        is_new_file = False
                    else:
                        original = ""
                        is_new_file = True
        patch_text = raw_patch
        diff = unified_diff_text(
            resolved_path, original, patch_text, is_new_file=is_new_file
        )

    gate_report = run_l1_gate(
        target=raw_target,
        patch=patch_text,
        reason=reason,
        structured_patch=structured_patch,
        target_kind=target_kind,
        project_id=project_id,
        resolved_path=resolved_path,
        is_new_file=is_new_file,
    )
    gate_dict = gate_report.to_dict()
    if schema_error and schema_error not in gate_dict.get("errors", []):
        gate_dict["passed"] = False
        gate_dict.setdefault("errors", []).append(schema_error)

    dup = check_duplicate_candidate(
        project_id,
        target=raw_target,
        target_kind=target_kind,
        resolved_path=resolved_path,
        patch=patch_text,
        structured_patch=structured_patch,
        reason=reason,
        original=original,
        is_new_file=is_new_file,
        existing_overrides=existing_overrides,
        existing_docs=all_docs,
        raw_evidence=raw_evidence,
    )
    if (
        source_type == "discovery"
        and gate_dict["passed"]
        and structured_patch is not None
        and dup.new_keys
        and dup.merge_proposal_id is None
    ):
        # Applying proposals are immutable. Only submit the uncovered entries.
        structured_patch = normalize_structured_patch(
            select_override_entries(structured_patch, dup.new_keys)
        )
        raw_target = _derive_override_target(structured_patch) or raw_target
        patch_text, diff = _render_override(
            structured_patch, existing_overrides, original
        )
        gate_dict = run_l1_gate(
            target=raw_target,
            patch=patch_text,
            reason=reason,
            structured_patch=structured_patch,
            target_kind="override",
            project_id=project_id,
        ).to_dict()

    gate_dict.setdefault("checks", []).append(
        {
            "name": "anti_duplication",
            "passed": not dup.is_duplicate,
            "details": [dup.reason] if dup.is_duplicate and dup.reason else [],
        }
    )

    routing = route_decision(
        source_type,
        model_route or route,
        "ontology" if target_kind == "override" else "md",
        reason,
    )
    gate_dict["routing"] = routing
    if not routing["allowed"]:
        gate_dict["passed"] = False
        gate_dict.setdefault("errors", []).append("入口不允许写入选定目的地")
    evidence = {
        "source_type": source_type,
        "summary_reason": reason,
        "trigger_evidence": dict(dup.concept_retry_evidence or raw_evidence),
    }
    return SynthesizedProposal(
        target=raw_target,
        target_kind=target_kind,
        resolved_path=resolved_path,
        is_new_file=is_new_file,
        patch=patch_text,
        structured_patch=structured_patch,
        diff=diff,
        reason=reason,
        gate_report=gate_dict,
        used_llm=True,
        source_generated=explicit_generated,
        caliber=description_hint.strip() if target_kind == "document" else None,
        reference_sql=reference_sql,
        is_duplicate=dup.is_duplicate,
        duplicate_of=dup.duplicate_of,
        duplicate_reason=dup.reason,
        evidence=evidence,
        merge_proposal_id=dup.merge_proposal_id,
        new_keys=dup.new_keys if dup.merge_proposal_id else None,
    )


def _render_override(
    structured_patch: dict[str, Any],
    existing_overrides: Mapping[str, Any],
    original: str,
) -> tuple[str, str]:
    patch = dump_overrides_yaml(structured_patch)
    merged = dump_overrides_yaml(
        merge_overrides_doc(dict(existing_overrides), structured_patch)
    )
    return patch, unified_diff_text(OVERRIDE_RELATIVE_PATH, original, merged)


def _merge_synthesized_overrides(
    previous: SynthesizedProposal,
    candidate: SynthesizedProposal,
    keys: frozenset[OverrideKey],
    *,
    project_id: str,
    existing_overrides: Mapping[str, Any],
    original: str,
) -> SynthesizedProposal:
    assert previous.structured_patch is not None
    assert candidate.structured_patch is not None
    try:
        structured = merge_override_entries(
            previous.structured_patch, candidate.structured_patch, keys
        )
        patch, diff = _render_override(structured, existing_overrides, original)
    except ValueError as exc:
        return replace(candidate, gate_report={"passed": False, "errors": [str(exc)]})
    reason = append_override_merge_reason(previous.reason, candidate.reason, keys)
    gate = run_l1_gate(
        target=previous.target,
        patch=patch,
        reason=reason,
        structured_patch=structured,
        target_kind="override",
        project_id=project_id,
    ).to_dict()
    gate["routing"] = previous.gate_report["routing"]
    if not gate["passed"]:
        return replace(candidate, gate_report=gate)

    dup = check_duplicate_candidate(
        project_id,
        target=previous.target,
        target_kind="override",
        resolved_path=previous.resolved_path,
        patch=patch,
        structured_patch=structured,
        reason=reason,
        existing_overrides=existing_overrides,
        raw_evidence=candidate.evidence.get("trigger_evidence"),
    )
    if dup.is_duplicate:
        return replace(
            candidate,
            is_duplicate=True,
            duplicate_of=dup.duplicate_of,
            duplicate_reason=dup.reason,
        )
    gate["checks"].append({"name": "anti_duplication", "passed": True, "details": []})
    return replace(
        previous,
        structured_patch=structured,
        patch=patch,
        diff=diff,
        reason=reason,
        gate_report=gate,
        merge_proposal_id=dup.merge_proposal_id,
        new_keys=dup.new_keys if dup.merge_proposal_id else None,
    )


def scrub_evidence(
    value: Any, scrub_text: Callable[[str], str] = scrub_untrusted_text
) -> Any:
    """Recursively scrub secrets and prompt-injection patterns across JSON-like values."""
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, Mapping):
        return {str(k): scrub_evidence(v, scrub_text) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_evidence(item, scrub_text) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return scrub_text(str(value))


def _check_intra_batch_duplicate(
    candidate: SynthesizedProposal,
    accepted: Sequence[SynthesizedProposal],
    schema_index: semantic_overrides._SchemaIndex | None = None,
) -> DuplicateCheckResult:
    norm_patch = _normalize_text_for_dup(candidate.patch)
    norm_reason = _normalize_text_for_dup(candidate.reason)
    patch_fp = hashlib.sha256(norm_patch.encode("utf-8")).hexdigest()
    if candidate.target_kind == "override" and candidate.structured_patch is not None:
        covered_keys: frozenset[OverrideKey] = frozenset()
        candidate_keys: frozenset[OverrideKey] = frozenset()
        merge_index = None
        for index, prev in enumerate(accepted):
            if (
                prev.target_kind != "override"
                or not prev.structured_patch
                or prev.is_duplicate
                or prev.gate_report.get("passed") is False
            ):
                continue
            covered, new = override_coverage(
                candidate.structured_patch, prev.structured_patch, schema_index
            )
            if covered:
                covered_keys |= covered
                candidate_keys = covered | new
                merge_index = index if merge_index is None else merge_index
                if covered_keys == candidate_keys:
                    target = accepted[merge_index].target
                    return DuplicateCheckResult(
                        True,
                        duplicate_of=f"batch_proposal:{target}",
                        reason=f"覆盖键已由同轮前序提案 {target} 等覆盖",
                    )
        if merge_index is not None:
            return DuplicateCheckResult(
                False,
                new_keys=candidate_keys - covered_keys,
                merge_batch_index=merge_index,
            )

    for prev in accepted:
        if candidate.target_kind == "document" and prev.target_kind == "document":
            prev_norm_patch = _normalize_text_for_dup(prev.patch)
            prev_fp = hashlib.sha256(prev_norm_patch.encode("utf-8")).hexdigest()
            same_target = (
                candidate.target == prev.target
                or candidate.resolved_path == prev.resolved_path
            )
            if same_target and (
                prev_fp == patch_fp
                or (
                    norm_reason
                    and _jaccard_overlap(
                        norm_reason, _normalize_text_for_dup(prev.reason)
                    )
                    >= 0.8
                )
                or SequenceMatcher(None, norm_patch, prev_norm_patch).ratio() >= 0.9
            ):
                return DuplicateCheckResult(
                    True,
                    duplicate_of=f"batch_proposal:{prev.target}",
                    reason=f"与同批次前序文档提案 {prev.target} 重复",
                )
            if not same_target and (
                prev_fp == patch_fp
                or (
                    _jaccard_overlap(candidate.patch, prev.patch) >= 0.85
                    and _jaccard_overlap(candidate.reason, prev.reason) >= 0.8
                )
            ):
                return DuplicateCheckResult(
                    True,
                    duplicate_of=f"batch_proposal:{prev.target}",
                    reason=f"与同批次前序文档提案 {prev.target} 语义高度重复",
                )
    return DuplicateCheckResult(False)


class SynthesisBatchReport(TypedDict):
    batch_index: int
    template_count: int
    elapsed_seconds: float
    status: Literal["completed", "failed"]
    reason: str | None


@dataclass(frozen=True)
class _SynthesisBatch:
    description: str
    evidence: Mapping[str, Any]
    sql_blocks: Sequence[Mapping[str, Any]]
    template_count: int


class _BatchSynthesisError(LLMUnavailableError):
    """LLM failure with a fixed message safe to include in diagnostics."""


def describe_discovery_evidence(
    evidence: Mapping[str, Any], *, batch: bool = False
) -> str:
    """Render the ordered template list and instructions from discovery evidence."""
    cluster_summaries = evidence["sql_clusters"]
    fk_probe_summaries = evidence["fk_probe_evidence"]
    heading = (
        f"冷启动数仓查询历史发现（共聚类 {evidence['templates_clustered']} 类高频脱敏 SQL 模板，"
        f"{'本批' if batch else '取前'} {len(cluster_summaries)} 类进行语义归纳）："
    )
    lines = [heading]
    for idx, cl in enumerate(cluster_summaries, start=1):
        tbls = ", ".join(cl["tables"]) or "未知表"
        sample = cl["query_history_sample"]
        lines.append(
            f"{idx}. [样本 {sample['matches']}/{sample['size']}，去重调用方 {cl['distinct_callers']} 人，表: {tbls}] "
            f"SQL: {cl['template_sql']}"
        )
        if cl["filters"]:
            flt_txt = "；".join(
                f"{f['table']}.{f['column']}: {f['predicate']}"
                for f in cl["filters"][:5]
            )
            lines.append(f"   高频过滤: {flt_txt}")
        if cl["metrics"]:
            met_txt = "；".join(
                f"{m['key']}={m['expression']}" for m in cl["metrics"][:5]
            )
            lines.append(f"   聚合指标: {met_txt}")

    if fk_probe_summaries:
        lines.append(
            f"\n数据探活已核验通过的外键候选（共 {len(fk_probe_summaries)} 对）："
        )
        for idx, fk in enumerate(fk_probe_summaries, start=1):
            rate = fk["inclusion_rate"]
            rate_str = f"{rate:.2%}" if isinstance(rate, (int, float)) else "N/A"
            lines.append(
                f"{idx}. {fk['from_table']}({', '.join(fk['from_columns'])}) -> "
                f"{fk['to_table']}({', '.join(fk['to_columns'])}), "
                f"inclusion_rate={rate_str}, join_hit={fk['join_hit']}, "
                f"probed_partition={json.dumps(fk['probed_partition'], ensure_ascii=False)}"
            )

    lines.append(
        "\n请结合现有表字段元数据与知识文档归纳高质量知识提案："
        "单表/字段说明、默认过滤约束、外键关系与单一指标口径请路由至 model/overrides；"
        "跨表业务口径与查询指南请优先合并进已有最匹配 Markdown 文档，无匹配时建议新建 Markdown 文档。"
        "同时从高频 SQL 归纳可复用的业务概念草稿：给出概念名、同义词候选和 maps_to 候选；"
        "maps_to 的 ref 使用 table:<database>.<table> 或 field:<database>.<table>.<column>，"
        "references 只能引用 document:<path>。只提出 SQL 明确支持且与查询相关的概念，"
        "已有 concepts 中的 slug 必须沿用，不要重复创建同义概念。"
    )
    return "\n".join(lines)


def _synthesis_batch_size() -> int:
    try:
        return max(1, int(os.getenv("DATAAGENT_SYNTH_BATCH_SIZE", "1")))
    except ValueError:
        return 1


def _discovery_template_batches(
    description: str,
    evidence: Mapping[str, Any],
    sql_blocks: Sequence[Mapping[str, Any]],
    *,
    allow_multi: bool,
) -> list[_SynthesisBatch]:
    clusters = evidence.get("sql_clusters")
    # Only discovery supplies one SQL block per cluster in the same order.
    if not isinstance(clusters, list) or len(clusters) != len(sql_blocks):
        return [_SynthesisBatch(description, evidence, sql_blocks, 0)]
    size = _synthesis_batch_size()
    if not allow_multi or len(clusters) <= size:
        return [_SynthesisBatch(description, evidence, sql_blocks, len(clusters))]

    batches = []
    for start in range(0, len(clusters), size):
        selected = clusters[start : start + size]
        fingerprints = {cluster["fingerprint"] for cluster in selected}
        batch_evidence = {
            **evidence,
            "sql_clusters": selected,
            "templates_synthesized": len(selected),
            # Run-wide probe evidence goes to the first batch. Discovery also
            # has a deterministic path for verified FKs the LLM leaves uncovered.
            "fk_probe_evidence": evidence.get("fk_probe_evidence", [])
            if start == 0
            else [],
        }
        for key in ("metrics_signals", "filter_rule_signals"):
            signals = []
            for signal in evidence.get(key, ()):
                sources = [
                    fp for fp in signal["source_fingerprints"] if fp in fingerprints
                ]
                if sources:
                    signals.append({**signal, "source_fingerprints": sources})
            batch_evidence[key] = signals
        batches.append(
            _SynthesisBatch(
                describe_discovery_evidence(batch_evidence, batch=True),
                batch_evidence,
                sql_blocks[start : start + size],
                len(selected),
            )
        )
    return batches


def synthesize_proposals(
    *,
    project_id: str,
    source_type: ProposalSource,
    description: str,
    raw_evidence: Mapping[str, Any] | None = None,
    target: str | None = None,
    category: str | None = None,
    sql_blocks: Sequence[Mapping[str, Any]] = (),
    provider_id: str | None = None,
    model: str | None = None,
    allow_multi: bool = False,
    skip_duplicates: bool = False,
    llm_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    on_batch_report: Callable[[SynthesisBatchReport], None] | None = None,
) -> list[SynthesizedProposal]:
    """Synthesize one or more validated, deduplicated knowledge proposals using the configured LLM."""
    provider = resolve_llm_provider(
        project_id,
        source_type=source_type,
        provider_id=provider_id,
        model=model,
    )
    caller = llm_fn or generate_with_llm
    if provider is None and caller is generate_with_llm:
        raise LLMUnavailableError(
            "未配置可用的大模型提供方或模型，请先配置模型或切换为手工编辑"
        )

    evidence = raw_evidence or {}
    batches = (
        _discovery_template_batches(
            description, evidence, sql_blocks, allow_multi=allow_multi
        )
        if source_type == "discovery"
        else [_SynthesisBatch(description, evidence, sql_blocks, 0)]
    )
    split = len(batches) > 1
    results: list[SynthesizedProposal] = []
    completed = False

    @cache
    def get_schema_index() -> semantic_overrides._SchemaIndex | None:
        index, _ = _current_schema_index(project_id)
        return index

    for batch_index, batch in enumerate(batches, start=1):
        started = time.monotonic()
        reason: str | None = "知识合成发生内部错误"
        try:
            _synthesize_batch(
                batch,
                project_id=project_id,
                source_type=source_type,
                target=target,
                category=category,
                provider=provider,
                allow_multi=allow_multi,
                skip_duplicates=skip_duplicates,
                caller=caller,
                results=results,
                get_schema_index=get_schema_index,
            )
        except LLMUnavailableError as exc:
            reason = (
                exc.message
                if isinstance(exc, _BatchSynthesisError)
                else "大模型未返回有效的知识候选"
            )
            if not split:
                raise
        else:
            reason = None
            completed = True
        finally:
            report: SynthesisBatchReport = {
                "batch_index": batch_index,
                "template_count": batch.template_count,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "status": "failed" if reason else "completed",
                "reason": reason,
            }
            if reason:
                logger.warning(
                    "Knowledge synthesis batch %d (%d templates) failed after %.3fs: %s",
                    batch_index,
                    batch.template_count,
                    report["elapsed_seconds"],
                    reason,
                )
            else:
                logger.info(
                    "Knowledge synthesis batch %d (%d templates) completed in %.3fs",
                    batch_index,
                    batch.template_count,
                    report["elapsed_seconds"],
                )
            if on_batch_report is not None:
                on_batch_report(report)

    if split and not completed:
        raise LLMUnavailableError(
            f"{len(batches)} 批知识合成均失败，请重试或切换为手工编辑"
        )
    return results


def _synthesize_batch(
    batch: _SynthesisBatch,
    *,
    project_id: str,
    source_type: ProposalSource,
    target: str | None,
    category: str | None,
    provider: dict[str, Any] | None,
    allow_multi: bool,
    skip_duplicates: bool,
    caller: Callable[[dict[str, Any]], dict[str, Any] | None],
    results: list[SynthesizedProposal],
    get_schema_index: Callable[[], semantic_overrides._SchemaIndex | None],
) -> None:
    description, raw_evidence, sql_blocks = (
        batch.description,
        batch.evidence,
        batch.sql_blocks,
    )
    clean_target = (
        target.strip() if isinstance(target, str) and target.strip() else None
    )
    ctx_bundle = collect_project_context(
        project_id,
        query_text=description,
        target=clean_target,
        sql_blocks=sql_blocks,
    )
    values = ctx_bundle["values"]
    generation = ctx_bundle["generation"]
    all_docs = ctx_bundle["all_documents"]
    src_dir: Path | None = ctx_bundle["source_dir"]

    explicit_node = (
        fetch_node(values, generation, clean_target) if clean_target else None
    )
    explicit_doc = _match_existing_doc(clean_target, all_docs) if clean_target else None
    is_doc_ref = bool(clean_target and clean_target.startswith("document:"))
    explicit_generated = bool(
        is_doc_ref
        and explicit_node is not None
        and (
            bool(explicit_node.get("generated"))
            or not explicit_node.get("source_file")
            or str(explicit_node.get("source_file") or "").startswith("ossie/")
        )
    )
    if explicit_doc is None and is_doc_ref and not explicit_generated and explicit_node:
        explicit_doc = {
            "ref": clean_target,
            "category": str(explicit_node.get("category") or ""),
            "path": str(explicit_node.get("path") or ""),
            "source_file": str(explicit_node.get("source_file") or ""),
            "title": str(explicit_node.get("title") or ""),
            "content": str(explicit_node.get("content") or ""),
        }

    scrubbed_evidence = scrub_evidence(raw_evidence)
    llm_context: dict[str, Any] = {
        "project_id": project_id,
        "project_type": ctx_bundle["project_type"],
        "source_type": source_type,
        "markdown_root": ctx_bundle["markdown_root"],
        "allow_multi": allow_multi,
        "target": clean_target,
        "target_kind": (
            "override"
            if (clean_target and explicit_generated)
            or (clean_target and clean_target.startswith(_OVERRIDE_TARGET_PREFIXES))
            else ("document" if clean_target and is_doc_ref else None)
        ),
        "source_generated": explicit_generated,
        "category": category or "",
        "description": scrub_untrusted_text(description),
        "evidence": scrubbed_evidence,
        "sql": [
            scrub_untrusted_text(str(item.get("sql") or ""))
            for item in sql_blocks
            if isinstance(item, Mapping) and item.get("sql")
        ],
        "categories": ctx_bundle["categories"],
        "tables": ctx_bundle["tables"],
        "documents": ctx_bundle["documents"],
        "existing_overrides": ctx_bundle["existing_overrides"],
        "node_summary": (
            scrub_untrusted_text(str((explicit_node or {}).get("content") or "")[:2000])
            if explicit_node
            else ""
        ),
        "provider": provider,
    }

    raw_output = caller(llm_context)
    if not isinstance(raw_output, Mapping):
        raise _BatchSynthesisError(
            "大模型调用失败或未返回有效结构化结果，请重试或切换为手工编辑"
        )

    raw_items: list[Mapping[str, Any]]
    if isinstance(raw_output.get("proposals"), list):
        raw_items = [
            item for item in raw_output["proposals"] if isinstance(item, Mapping)
        ]
    else:
        raw_items = [raw_output]

    if not raw_items:
        raise _BatchSynthesisError("大模型未返回可用的知识提案，请重试或切换为手工编辑")

    default_ref_sql: str | None = None
    if sql_blocks and isinstance(sql_blocks[-1], Mapping):
        default_ref_sql = str(sql_blocks[-1].get("sql") or "").strip() or None

    valid_count = 0
    first_error: Exception | None = None
    for item in raw_items:
        try:
            candidate = _build_single_candidate(
                item,
                project_id=project_id,
                proj_type=ctx_bundle["project_type"],
                md_root=ctx_bundle["markdown_root"],
                src_dir=src_dir,
                values=values,
                generation=generation,
                explicit_target=clean_target,
                explicit_node=explicit_node,
                explicit_doc=explicit_doc,
                explicit_generated=explicit_generated,
                all_docs=all_docs,
                existing_overrides=ctx_bundle["existing_overrides"],
                default_reference_sql=default_ref_sql,
                source_type=source_type,
                raw_evidence=raw_evidence,
                description_hint=description,
            )
        except (LLMUnavailableError, ValueError, KeyError, TypeError) as exc:
            if not allow_multi:
                raise
            logger.warning(
                "Skipping malformed knowledge synthesis item: %s", type(exc).__name__
            )
            if first_error is None:
                first_error = exc
            continue

        if not candidate.is_duplicate and results:
            schema_index = (
                get_schema_index()
                if candidate.target_kind == "override"
                and candidate.structured_patch is not None
                else None
            )
            batch_dup = _check_intra_batch_duplicate(candidate, results, schema_index)
            if (
                batch_dup.merge_batch_index is not None
                and batch_dup.new_keys
                and candidate.gate_report.get("passed")
            ):
                index = batch_dup.merge_batch_index
                original = override_snapshot(src_dir) if src_dir else ""
                merged = _merge_synthesized_overrides(
                    results[index],
                    candidate,
                    batch_dup.new_keys,
                    project_id=project_id,
                    existing_overrides=ctx_bundle["existing_overrides"],
                    original=original,
                )
                if merged.gate_report.get("passed") and not merged.is_duplicate:
                    results[index] = merged
                    valid_count += 1
                    continue
                candidate = merged
            if batch_dup.is_duplicate:
                updated_gate = dict(candidate.gate_report)
                updated_checks = [
                    c
                    for c in (updated_gate.get("checks") or [])
                    if not (
                        isinstance(c, Mapping) and c.get("name") == "anti_duplication"
                    )
                ]
                updated_checks.append(
                    {
                        "name": "anti_duplication",
                        "passed": False,
                        "details": [batch_dup.reason] if batch_dup.reason else [],
                    }
                )
                updated_gate["checks"] = updated_checks
                candidate = replace(
                    candidate,
                    gate_report=updated_gate,
                    is_duplicate=True,
                    duplicate_of=batch_dup.duplicate_of,
                    duplicate_reason=batch_dup.reason,
                )

        valid_count += 1
        if skip_duplicates and candidate.is_duplicate:
            continue
        results.append(candidate)
        if not allow_multi:
            break
    if valid_count == 0 and first_error is not None:
        if isinstance(first_error, LLMUnavailableError):
            raise first_error
        raise LLMUnavailableError(str(first_error))


def synthesize_knowledge(
    *,
    project_id: str,
    source_type: ProposalSource = "manual",
    description: str,
    raw_evidence: Mapping[str, Any] | None = None,
    target: str | None = None,
    category: str | None = None,
    sql_blocks: Sequence[Mapping[str, Any]] = (),
    provider_id: str | None = None,
    model: str | None = None,
    llm_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> SynthesizedProposal:
    """Synthesize a single knowledge proposal for interactive drafting or single-topic induction."""
    proposals = synthesize_proposals(
        project_id=project_id,
        source_type=source_type,
        description=description,
        raw_evidence=raw_evidence,
        target=target,
        category=category,
        sql_blocks=sql_blocks,
        provider_id=provider_id,
        model=model,
        allow_multi=False,
        skip_duplicates=False,
        llm_fn=llm_fn,
    )
    if not proposals:
        raise LLMUnavailableError("大模型未返回可用的知识提案，请重试或切换为手工编辑")
    return proposals[0]
