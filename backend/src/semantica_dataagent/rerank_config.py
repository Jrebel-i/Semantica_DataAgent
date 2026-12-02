"""Platform rerank service configuration, validation, and protocol probe."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

LOGGER = logging.getLogger(__name__)

RERANK_API_KEY_ENV = "DATAAGENT_RERANK_API_KEY"

RERANK_URL_KEY = "rerank_url"
RERANK_MODEL_KEY = "rerank_model"
RERANK_TIMEOUT_SECONDS_KEY = "rerank_timeout_seconds"
RERANK_CONCURRENCY_KEY = "rerank_concurrency"
RERANK_MAX_CANDIDATES_KEY = "rerank_max_candidates"
RERANK_QUERY_MAX_TOKENS_KEY = "rerank_query_max_tokens"
RERANK_PASSAGE_MAX_TOKENS_KEY = "rerank_passage_max_tokens"
RERANK_BATCH_MAX_TOKENS_KEY = "rerank_batch_max_tokens"

RERANK_SETTING_KEYS = frozenset(
    {
        RERANK_URL_KEY,
        RERANK_MODEL_KEY,
        RERANK_TIMEOUT_SECONDS_KEY,
        RERANK_CONCURRENCY_KEY,
        RERANK_MAX_CANDIDATES_KEY,
        RERANK_QUERY_MAX_TOKENS_KEY,
        RERANK_PASSAGE_MAX_TOKENS_KEY,
        RERANK_BATCH_MAX_TOKENS_KEY,
    }
)

DEFAULTS = {
    "timeout_seconds": 10.0,
    "concurrency": 2,
    "max_candidates": 30,
    "query_max_tokens": 256,
    "passage_max_tokens": 512,
    "batch_max_tokens": 8192,
}

INT_SETTING_SPECS: dict[str, tuple[str, int, int]] = {
    "concurrency": (RERANK_CONCURRENCY_KEY, 1, 64),
    "max_candidates": (RERANK_MAX_CANDIDATES_KEY, 1, 30),
    "query_max_tokens": (RERANK_QUERY_MAX_TOKENS_KEY, 1, 8192),
    "passage_max_tokens": (RERANK_PASSAGE_MAX_TOKENS_KEY, 1, 32768),
    "batch_max_tokens": (RERANK_BATCH_MAX_TOKENS_KEY, 1, 131072),
}

MAX_TIMEOUT_SECONDS = 3600.0
MAX_MODEL_LENGTH = 500
PROBE_QUERY = "支付销售额是否扣除当日退款"
PROBE_DOCUMENTS = (
    "支付销售额口径：扣除当日已成功退款订单金额。",
    "订单支付时间说明：按自然日统计。",
)

_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")
_BEARER_TOKEN_RE = re.compile(r"(?i)\bBearer\s+\S+")
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9._-]{4,}")

_rerank_transport: httpx.BaseTransport | None = None


class RerankProbeError(RuntimeError):
    """Raised when the rerank service protocol probe cannot verify an endpoint."""

    def __init__(self, detail: str, *, status_code: int = 502):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


@dataclass(frozen=True)
class RerankConfig:
    """Validated platform rerank endpoint and call budget configuration."""

    url: str | None
    model: str | None
    timeout_seconds: float
    concurrency: int
    max_candidates: int
    query_max_tokens: int
    passage_max_tokens: int
    batch_max_tokens: int


def resolve_rerank_api_key() -> str | None:
    """Read the rerank API credential exclusively from the fixed server env var."""
    raw = os.environ.get(RERANK_API_KEY_ENV)
    if raw is None:
        return None
    cleaned = raw.strip()
    return cleaned or None


def sanitize_error(message: str, secret: str = "") -> str:
    """Remove credentials and bearer-like tokens before exposing or logging errors."""
    cleaned = " ".join(str(message).split())
    if secret:
        cleaned = cleaned.replace(secret, "***")
    cleaned = _BEARER_TOKEN_RE.sub("Bearer ***", cleaned)
    cleaned = _SK_TOKEN_RE.sub("***", cleaned)
    return cleaned[:200]


def validate_rerank_url(raw: object) -> str:
    """Validate an allowed HTTP(S) rerank endpoint URL without echoing secrets."""
    if not isinstance(raw, str) or not raw:
        raise ValueError("Invalid connection address")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("Invalid connection address")
    if "?" in raw or "#" in raw:
        raise ValueError("Invalid connection address")
    try:
        address = urlsplit(raw)
        _ = address.port
    except ValueError:
        raise ValueError("Invalid connection address") from None
    if (
        address.scheme not in {"http", "https"}
        or not address.hostname
        or address.username is not None
        or address.password is not None
        or address.query
        or address.fragment
    ):
        raise ValueError("Invalid connection address")
    return raw


def validate_rerank_model(raw: object) -> str:
    """Validate the configured rerank model identifier."""
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"Invalid {RERANK_MODEL_KEY}")
    if (
        raw != raw.strip()
        or not raw.strip()
        or len(raw) > MAX_MODEL_LENGTH
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)
    ):
        raise ValueError(f"Invalid {RERANK_MODEL_KEY}")
    return raw


def _parse_positive_int(raw: object, *, key: str, minimum: int, maximum: int) -> int:
    text = (
        raw
        if isinstance(raw, str)
        else (str(raw) if isinstance(raw, int) and not isinstance(raw, bool) else "")
    )
    if not _ASCII_DIGITS_RE.fullmatch(text):
        raise ValueError(f"Invalid {key}")
    parsed = int(text)
    if not minimum <= parsed <= maximum:
        raise ValueError(f"Invalid {key}")
    return parsed


def _parse_positive_timeout(raw: object) -> float:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        number = float(raw)
    else:
        text = raw if isinstance(raw, str) else ""
        if text != text.strip() or not text or "_" in text:
            raise ValueError(f"Invalid {RERANK_TIMEOUT_SECONDS_KEY}")
        try:
            number = float(text)
        except ValueError:
            raise ValueError(f"Invalid {RERANK_TIMEOUT_SECONDS_KEY}") from None
    if not math.isfinite(number) or not (0.0 < number <= MAX_TIMEOUT_SECONDS):
        raise ValueError(f"Invalid {RERANK_TIMEOUT_SECONDS_KEY}")
    return number


def _unset(raw: object) -> bool:
    return raw is None or raw == ""


def rerank_config_from_values(
    values: Mapping[str, object], *, require_configured: bool = False
) -> RerankConfig:
    """Parse platform rerank settings, applying strictly positive defaults on unset budgets."""
    raw_url = values.get(RERANK_URL_KEY)
    url = None if _unset(raw_url) else validate_rerank_url(raw_url)

    raw_model = values.get(RERANK_MODEL_KEY)
    model = None if _unset(raw_model) else validate_rerank_model(raw_model)

    if require_configured:
        if url is None:
            raise ValueError("平台尚未配置重排服务端点地址")
        if model is None:
            raise ValueError("平台尚未配置重排模型版本")

    raw_timeout = values.get(RERANK_TIMEOUT_SECONDS_KEY)
    timeout_seconds = (
        float(DEFAULTS["timeout_seconds"])
        if _unset(raw_timeout)
        else _parse_positive_timeout(raw_timeout)
    )

    parsed_ints: dict[str, int] = {}
    for field, (setting_key, minimum, maximum) in INT_SETTING_SPECS.items():
        raw_value = values.get(setting_key)
        parsed_ints[field] = (
            int(DEFAULTS[field])
            if _unset(raw_value)
            else _parse_positive_int(
                raw_value, key=setting_key, minimum=minimum, maximum=maximum
            )
        )

    return RerankConfig(
        url=url,
        model=model,
        timeout_seconds=timeout_seconds,
        concurrency=parsed_ints["concurrency"],
        max_candidates=parsed_ints["max_candidates"],
        query_max_tokens=parsed_ints["query_max_tokens"],
        passage_max_tokens=parsed_ints["passage_max_tokens"],
        batch_max_tokens=parsed_ints["batch_max_tokens"],
    )


def validate_settings(values: Mapping[str, object]) -> None:
    """Raise ValueError when any rerank platform setting in ``values`` is invalid."""
    rerank_config_from_values(values, require_configured=False)


def rerank_endpoint_url(url: str) -> str:
    """Normalize a configured base or full rerank URL into the POST target URL."""
    cleaned = url.strip().rstrip("/")
    if cleaned.endswith("/rerank"):
        return cleaned
    return f"{cleaned}/rerank"


def _reject_non_finite(token: str) -> object:
    raise ValueError(f"Non-finite JSON constant: {token}")


def validate_rerank_response_payload(
    payload: object, expected_count: int
) -> list[tuple[int, float]]:
    """Validate standard JSON ``results`` shape with unique indices and finite scores."""
    if not isinstance(payload, dict):
        raise TypeError("Rerank response must be a JSON object")
    results = payload.get("results")
    if not isinstance(results, list) or len(results) != expected_count:
        raise ValueError("Rerank response results length mismatch")
    parsed: list[tuple[int, float]] = []
    seen_indices: set[int] = set()
    for item in results:
        if not isinstance(item, dict):
            raise TypeError("Rerank result item must be an object")
        index = item.get("index")
        if (
            isinstance(index, bool)
            or not isinstance(index, int)
            or not 0 <= index < expected_count
        ):
            raise ValueError("Rerank result index out of range")
        if index in seen_indices:
            raise ValueError("Rerank result contains duplicate index")
        score = item.get("relevance_score")
        if (
            isinstance(score, bool)
            or not isinstance(score, (int, float))
            or not math.isfinite(float(score))
        ):
            raise ValueError("Rerank result relevance_score must be finite")
        seen_indices.add(index)
        parsed.append((index, float(score)))
    if len(seen_indices) != expected_count:
        raise ValueError("Rerank response missing expected indices")
    return parsed


def _extract_error_reason(payload: object, secret: str) -> str:
    reason = ""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            reason = error["message"]
        elif isinstance(error, str):
            reason = error
        elif isinstance(payload.get("detail"), str):
            reason = payload["detail"]
        elif isinstance(payload.get("message"), str):
            reason = payload["message"]
    return sanitize_error(reason, secret)


def probe_rerank_endpoint(
    config: RerankConfig,
    *,
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
    project_id: str | None = None,
) -> None:
    """Verify the configured rerank endpoint responds with the expected JSON protocol."""
    if not config.url or not config.model:
        raise ValueError("Rerank endpoint URL and model must be configured")

    validated_url = validate_rerank_url(config.url)
    validated_model = validate_rerank_model(config.model)
    target_url = rerank_endpoint_url(validated_url)
    secret = api_key if api_key is not None else (resolve_rerank_api_key() or "")
    headers = {
        "accept": "application/json",
        "content-type": "application/json",
        "user-agent": "semantica-dataagent-rerank-probe",
    }
    if secret:
        headers["authorization"] = f"Bearer {secret}"

    body = {
        "model": validated_model,
        "query": PROBE_QUERY,
        "documents": list(PROBE_DOCUMENTS),
    }

    started = time.monotonic()
    active_transport = transport if transport is not None else _rerank_transport
    try:
        with httpx.Client(
            timeout=config.timeout_seconds,
            trust_env=False,
            follow_redirects=False,
            transport=active_transport,
        ) as client:
            response = client.post(target_url, headers=headers, json=body)
    except httpx.TimeoutException:
        elapsed_ms = (time.monotonic() - started) * 1000
        LOGGER.warning(
            "Rerank probe timed out project=%s model=%s elapsed_ms=%.1f",
            project_id or "-",
            config.model,
            elapsed_ms,
        )
        raise RerankProbeError("重排服务探测超时", status_code=503) from None
    except httpx.HTTPError as exc:
        elapsed_ms = (time.monotonic() - started) * 1000
        detail = sanitize_error(str(exc) or type(exc).__name__, secret)
        LOGGER.warning(
            "Rerank probe transport failed project=%s model=%s elapsed_ms=%.1f error=%s",
            project_id or "-",
            config.model,
            elapsed_ms,
            detail,
        )
        message = f"重排服务连接失败: {detail}" if detail else "重排服务连接失败"
        raise RerankProbeError(message, status_code=503) from None

    elapsed_ms = (time.monotonic() - started) * 1000
    status = response.status_code
    if 300 <= status < 400:
        LOGGER.warning(
            "Rerank probe rejected redirect project=%s model=%s status=%d elapsed_ms=%.1f",
            project_id or "-",
            config.model,
            status,
            elapsed_ms,
        )
        raise RerankProbeError("重排服务探测拒绝重定向响应", status_code=502)

    payload: object
    try:
        payload = json.loads(response.content, parse_constant=_reject_non_finite)
    except (ValueError, UnicodeDecodeError, TypeError):
        payload = None

    if not 200 <= status < 300:
        reason = _extract_error_reason(payload, secret)
        detail = (
            f"重排服务返回 HTTP {status}: {reason}"
            if reason
            else f"重排服务返回 HTTP {status}"
        )
        detail = sanitize_error(detail, secret)
        LOGGER.warning(
            "Rerank probe failed project=%s model=%s status=%d elapsed_ms=%.1f reason=%s",
            project_id or "-",
            config.model,
            status,
            elapsed_ms,
            reason or "-",
        )
        raise RerankProbeError(detail, status_code=502)

    if payload is None:
        LOGGER.warning(
            "Rerank probe returned non-JSON body project=%s model=%s status=%d elapsed_ms=%.1f",
            project_id or "-",
            config.model,
            status,
            elapsed_ms,
        )
        raise RerankProbeError("重排服务返回非 JSON 响应", status_code=502)

    try:
        validate_rerank_response_payload(payload, len(PROBE_DOCUMENTS))
    except (TypeError, ValueError):
        LOGGER.warning(
            "Rerank probe invalid protocol shape project=%s model=%s status=%d elapsed_ms=%.1f",
            project_id or "-",
            config.model,
            status,
            elapsed_ms,
        )
        raise RerankProbeError("重排服务返回协议格式无效", status_code=502) from None

    LOGGER.info(
        "Rerank probe succeeded project=%s model=%s status=%d elapsed_ms=%.1f",
        project_id or "-",
        config.model,
        status,
        elapsed_ms,
    )
