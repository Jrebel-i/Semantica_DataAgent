"""AI Gov gateway plugins for DTB query execution and metadata pulling."""

import asyncio
import csv
import io
import json
import logging
import re
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import quote

import httpx
import sqlglot
from jsonschema import Draft202012Validator, ValidationError
from sqlglot import exp

from . import telemetry
from .dtb_ossie import DTB_PULLER_PARAMETERS_SCHEMA, DtbPluginPuller
from .dtb_snapshot import DtbSnapshotReader
from .failure_diagnostics import safe_dtb_category, safe_dtb_stage
from .plugins import (
    ExecutorAuthenticationError,
    ExecutorError,
    PullArtifact,
    PullContext,
    QueryExecutor,
)

DEFAULT_AI_GOV_DTB_URL = "https://ai-gov.pkfare-inc.com/api/v1/gateway/call/ai-dtb"
AUTH_BUSINESS_STATUSES = frozenset({"401", "403", "503"})

logger = logging.getLogger(__name__)


TASK_SQL = "select version_id,\nversion_code,message,committer,task_id,task_name,\n(case when task_type_id=1 then 'shell'\nwhen task_type_id=2 then 'merge onself'\nwhen task_type_id=3 then 'spark sql'\nelse '' end) as task_type\n,task_conf,task_src,project_name,upstream_tasks,output_table_name,a.create_time,a.modify_time\n from(\n    select *,rank() over(partition by task_id order by modify_time desc) rk  from mysql.data_tool_box_emr.task_version\n    where status!=1 and task_type_id!=4\n) a\nleft join  mysql.data_tool_box_emr.project b\non a.project_id=b.project_id\nwhere rk=1 and status=2"
TABLE_SQL = "select a.*,b.column_name,b.seq_no,b.column_type,b.column_comment,b.column_business_comment from\n(\n    select table_id,table_name,database_name,create_time,modify_time,\n    comment,output_task_id,output_task_name,use_direction\n    from mysql.data_tool_box_emr.metadata_table where catalog_type='HIVE' and status='在用'\n) a\n left join mysql.data_tool_box_emr.metadata_column b on a.table_id=b.table_id"
DIMENSIONS_METADATA_SQL = (
    "SELECT a.table_id, a.table_name, a.database_name, a.create_time, a.modify_time, "
    "a.comment, a.output_task_id, a.output_task_name, a.use_direction, "
    "b.column_name, b.seq_no, b.column_type, b.column_comment, b.column_business_comment "
    "FROM ("
    "SELECT table_id, table_name, database_name, create_time, modify_time, comment, "
    "output_task_id, output_task_name, use_direction "
    "FROM mysql.data_tool_box_emr.metadata_table "
    "WHERE catalog_type='HIVE' AND status='在用' AND database_name='dimensions'"
    ") a LEFT JOIN mysql.data_tool_box_emr.metadata_column b ON a.table_id=b.table_id "
    "ORDER BY a.table_id, b.seq_no, b.column_name"
)
PARTITION_SEQ_NO = 10001
MAX_ROW_LIMIT = 500000


def column_names(columns):
    """Return result column names, or None when the structure is invalid.

    The DTB result endpoint returns ``{"name": ..., "type": ...}`` objects;
    plain strings are accepted for compatibility with other executors and
    older fixtures.
    """
    if not isinstance(columns, list):
        return None
    names = []
    for column in columns:
        if isinstance(column, str):
            names.append(column)
        elif isinstance(column, dict) and isinstance(column.get("name"), str):
            names.append(column["name"])
        else:
            return None
    return names


class DtbError(ExecutorError):
    """An executor failure whose public message never includes raw platform text."""

    def __init__(self, message, *, stage="unknown", category="unknown"):
        super().__init__(message)
        self.failure_stage = safe_dtb_stage(stage)
        self.failure_category = safe_dtb_category(category)


class DtbAuthenticationError(DtbError, ExecutorAuthenticationError):
    def __init__(self, message, *, stage="unknown"):
        super().__init__(message, stage=stage, category="authentication")


def _exception_category(exc):
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.TransportError):
        return "data_source"
    return "unknown"


_MISSING_TABLE = re.compile(
    r"(?:errCode\s*=\s*2\s*,\s*detailMessage\s*=\s*)?"
    r"Table\s*\[[A-Za-z0-9_.@#$-]{1,128}\]"
    r"\s*does\s+not\s+exist\s*in\s*database\s*\[[A-Za-z0-9_.@#$-]{1,128}\]\.?"
)


_SELECT_DENIED = re.compile(
    r"SELECT command denied to user '[A-Za-z0-9_.@#$%-]{1,128}'"
    r"(?:@'[A-Za-z0-9_.:%-]{1,128}')? for table '[A-Za-z0-9_.-]{1,128}'"
)


def _poll_error_category(message):
    """Classify complete, bounded error shapes without exposing upstream text."""
    if not isinstance(message, str) or len(message) > 512:
        return "unknown"
    message = message.strip()
    if _MISSING_TABLE.fullmatch(message):
        return "table_or_catalog"
    if _SELECT_DENIED.fullmatch(message):
        return "permission_denied"
    return "unknown"


class _borrow:
    def __init__(self, client):
        self.client = client

    async def __aenter__(self):
        return self.client

    async def __aexit__(self, *args):
        pass


def _request_stage(path: str) -> str:
    if path == "/async-execute":
        return "submit"
    if path.startswith("/result/"):
        return "poll"
    if path.startswith("/download/"):
        return "download"
    return "unknown"


def _check_gateway_path(method: str, path: str) -> None:
    allowed = (method == "POST" and path == "/async-execute") or (
        method == "GET"
        and re.fullmatch(r"/(?:result|download)/[A-Za-z0-9_-]+", path) is not None
    )
    if not allowed:
        raise ValueError("AI Gov DTB 请求不在允许的接口白名单中")


def _validate_agent_key(
    token: Any, *, stage: str = "unknown", for_puller: bool = False
) -> str:
    if (
        not isinstance(token, str)
        or not token.strip()
        or not token.isascii()
        or any(char.isspace() for char in token)
    ):
        if for_puller:
            raise DtbPullAuthenticationError("AI Gov Agent Key 格式无效")
        raise DtbAuthenticationError(
            "AI Gov Agent Key 未配置或格式无效，请在个人设置中更新",
            stage=stage,
        )
    return token


def _unwrap_outer_data(payload: Any, *, stage: str) -> dict[str, Any]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise DtbError("AI Gov DTB 响应格式错误", stage=stage, category="unknown")
    return payload["data"]


def _extract_submit_key(payload: Any) -> str:
    outer = _unwrap_outer_data(payload, stage="submit")
    if "status" in outer:
        status = str(outer.get("status", ""))
        if status in AUTH_BUSINESS_STATUSES:
            raise DtbAuthenticationError(
                "AI Gov 网关认证或托管 SK 授权失败，请检查个人 Dev Key 及托管 SK",
                stage="submit",
            )
        if status != "200":
            raise DtbError("AI Gov DTB 提交失败", stage="submit", category="unknown")
        data = outer.get("data") if isinstance(outer.get("data"), dict) else outer
    else:
        data = outer
    key = data.get("queryKey") or data.get("queryId")
    if not isinstance(key, str) or not key:
        raise DtbError("AI Gov DTB 未返回查询标识", stage="submit", category="result")
    return key


def _extract_poll_data(payload: Any) -> dict[str, Any]:
    outer = _unwrap_outer_data(payload, stage="poll")
    if "status" not in outer:
        raise DtbError("AI Gov DTB 响应格式错误", stage="poll", category="unknown")
    status = str(outer.get("status", ""))
    if status in AUTH_BUSINESS_STATUSES:
        raise DtbAuthenticationError(
            "AI Gov 网关认证或托管 SK 授权失败，请检查个人 Dev Key 及托管 SK",
            stage="poll",
        )
    if status != "200" or not isinstance(outer.get("data"), dict):
        raise DtbError("AI Gov DTB 响应失败", stage="poll", category="unknown")
    inner = outer["data"]
    if inner.get("errorMessage"):
        raise DtbError(
            "DTB 查询执行失败",
            stage="poll",
            category=_poll_error_category(inner.get("errorMessage")),
        )
    return inner


def _inspect_error_json(obj: Any, *, stage: str) -> None:
    if not isinstance(obj, dict):
        return
    candidate = None
    if "status" in obj:
        candidate = obj
    elif isinstance(obj.get("data"), dict) and "status" in obj["data"]:
        candidate = obj["data"]
    if candidate is not None:
        status = str(candidate.get("status", ""))
        if status in AUTH_BUSINESS_STATUSES:
            raise DtbAuthenticationError(
                "AI Gov 网关认证或托管 SK 授权失败，请检查个人 Dev Key 及托管 SK",
                stage=stage,
            )
        if status != "200":
            raise DtbError("AI Gov DTB 下载失败", stage=stage, category="result")


def _validate_download_response(response: httpx.Response) -> tuple[bytes, str | None]:
    if response.status_code in (401, 403, 503):
        raise DtbAuthenticationError(
            "AI Gov 网关认证或托管 SK 授权失败，请检查个人 Dev Key 及托管 SK",
            stage="download",
        )
    response.raise_for_status()
    content = response.content
    if not response.headers.get("content-disposition"):
        try:
            parsed = json.loads(content)
        except (ValueError, UnicodeError):
            parsed = None
        _inspect_error_json(parsed, stage="download")
        raise DtbError("AI Gov DTB 下载失败", stage="download", category="result")
    if not content:
        raise DtbError("DTB 下载结果为空", stage="download", category="result")
    if len(content) <= 8192:
        try:
            parsed = json.loads(content)
        except (ValueError, UnicodeError):
            parsed = None
        _inspect_error_json(parsed, stage="download")
    return content, response.headers.get("content-type")


class DtbAiGatewayExecutor:
    """Query executor talking to AI Gov's DTB gateway via per-user X-Agent-Key."""

    id = "dtb_ai_gateway"
    version = "1.0"
    display_name = "DTB (AI Gov 网关)"
    parameters_schema: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "base_url": {
                "type": "string",
                "format": "uri",
                "default": DEFAULT_AI_GOV_DTB_URL,
                "title": "AI Gov DTB 网关地址",
            },
            "env": {
                "type": "integer",
                "minimum": 1,
                "default": 2,
                "title": "环境 ID",
            },
            "data_source": {
                "type": "string",
                "enum": ["doris_ai", "presto"],
                "default": "doris_ai",
                "title": "查询引擎",
            },
            "row_limit": {
                "type": "integer",
                "minimum": 1,
                "default": 1000,
                "title": "返回行数上限",
            },
            "download_limit": {
                "type": "integer",
                "minimum": 1,
                "default": 100000,
                "title": "下载行数上限",
            },
            "timeout_seconds": {
                "type": "integer",
                "minimum": 1,
                "default": 300,
                "title": "超时秒数",
            },
            "confirmation_ttl_seconds": {
                "type": "integer",
                "minimum": 1,
                "default": 1800,
                "title": "查询确认有效期（秒）",
            },
            "interpret_results": {
                "type": "boolean",
                "default": True,
                "title": "允许 agent 解读查询结果",
            },
        },
        "required": ["base_url"],
        "additionalProperties": False,
    }

    def __init__(
        self,
        base_url: str = DEFAULT_AI_GOV_DTB_URL,
        token: str = "",
        *,
        env: int = 2,
        data_source: str = "doris_ai",
        client=None,
        retry_delays=(5, 15, 45),
        poll_interval: float = 2,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.env = env
        self.data_source = data_source
        self.client = client
        self.retry_delays = retry_delays
        self.poll_interval = poll_interval

    def bind(self, parameters: dict, token: str):
        return DtbAiGatewayExecutor(
            parameters["base_url"],
            token,
            env=int(parameters.get("env", 2)),
            data_source=str(parameters.get("data_source", "doris_ai")),
        )

    async def _request(self, method: str, path: str, *, raw: bool = False, **kwargs):
        _check_gateway_path(method, path)
        stage = _request_stage(path)
        key = _validate_agent_key(self.token, stage=stage)
        headers = {"X-Agent-Key": key}
        for attempt in range(len(self.retry_delays) + 1):
            try:
                async with (
                    httpx.AsyncClient(timeout=httpx.Timeout(30, connect=10))
                    if self.client is None
                    else _borrow(self.client) as client
                ):
                    response = await client.request(
                        method, self.base_url + path, headers=headers, **kwargs
                    )
                if response.status_code in (401, 403, 503):
                    raise DtbAuthenticationError(
                        "AI Gov 网关认证或托管 SK 授权失败，请检查个人 Dev Key 及托管 SK",
                        stage=stage,
                    )
                if raw:
                    return _validate_download_response(response)
                response.raise_for_status()
                return response.json()
            except DtbAuthenticationError:
                raise
            except DtbError:
                if attempt == len(self.retry_delays):
                    raise
                await asyncio.sleep(self.retry_delays[attempt])
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                if attempt == len(self.retry_delays):
                    category = _exception_category(exc)
                    raise DtbError(
                        "AI Gov DTB 请求失败", stage=stage, category=category
                    ) from None
                await asyncio.sleep(self.retry_delays[attempt])
        raise AssertionError("unreachable")

    async def submit(self, sql: str, limit: int) -> str:
        return await self._submit(sql, limit, self.data_source)

    async def _submit(self, sql: str, limit: int, data_source: str) -> str:
        payload = await self._request(
            "POST",
            "/async-execute",
            json={
                "env": self.env,
                "dataSource": data_source,
                "sql": sql,
                "defaultLimit": limit,
            },
        )
        return _extract_submit_key(payload)

    async def poll(self, key: str) -> dict:
        payload = await self._request("GET", "/result/" + quote(key, safe=""))
        return _extract_poll_data(payload)

    async def wait(self, key: str) -> dict:
        while True:
            data = await self.poll(key)
            if float(data.get("progress") or 0) >= 1.0:
                return data
            await asyncio.sleep(self.poll_interval)

    async def wait_with_fallback(
        self,
        key: str,
        sql: str,
        limit: int,
        *,
        fallback_sql: Callable[[], str] | None = None,
    ) -> tuple[str, dict]:
        try:
            result = await self.wait(key)
        except DtbError as exc:
            if (
                self.data_source != "doris_ai"
                or exc.failure_stage != "poll"
                or exc.failure_category != "table_or_catalog"
            ):
                raise
        else:
            return key, {
                **result,
                "data_source": self.data_source,
                "fallback_occurred": False,
                "executed_sql": sql,
            }

        logger.warning("dtb_engine_fallback doris_ai -> presto")
        telemetry.record_dtb_engine_fallback()
        if fallback_sql is not None:
            sql = fallback_sql()
        key = await self._submit(sql, limit, "presto")
        result = await self.wait(key)
        return key, {
            **result,
            "data_source": "presto",
            "fallback_occurred": True,
            "executed_sql": sql,
        }

    async def download(self, key: str, format: str) -> tuple[bytes, str | None]:
        return await self._request(
            "GET",
            "/download/" + quote(key, safe=""),
            params={"format": format},
            raw=True,
        )

    async def estimate(self, sql: str) -> dict:
        return {"partitions": None, "rows": None}


async def wait_for_query_result(
    executor: QueryExecutor,
    key: str,
    sql: str,
    limit: int,
    *,
    fallback_sql: Callable[[], str] | None = None,
) -> tuple[str, dict]:
    """Return the result together with the key that produced it."""
    if isinstance(executor, DtbAiGatewayExecutor):
        return await executor.wait_with_fallback(
            key, sql, limit, fallback_sql=fallback_sql
        )
    return key, await executor.wait(key)


def query_engine_details(result: dict | None) -> dict:
    if result is None:
        return {}
    data_source = result.get("data_source")
    fallback_occurred = result.get("fallback_occurred")
    if data_source in ("doris_ai", "presto") and isinstance(fallback_occurred, bool):
        return {"data_source": data_source, "fallback_occurred": fallback_occurred}
    return {}


def _partition_stats_sql(names=None):
    selected = f" AND table_name IN ({names})" if names is not None else ""
    return (
        "select * from ("
        "select *,rank() over(partition by database_name,table_name "
        "order by split_part(partition_name, '=', 2) DESC) as rk from("
        "select a.*,b.partition_id,b.partition_name,b.records,"
        "b.create_time as partition_create_time from ("
        "select table_id,table_name,database_name,create_time,modify_time,comment "
        "from mysql.data_tool_box_emr.metadata_table "
        "where catalog_type='HIVE' and status='在用' and database_name='dimensions'"
        f"{selected}"
        ") a left join mysql.data_tool_box_emr.metadata_partition b on a.table_id=b.table_id"
        ") tt) kk where rk=1 "
        "ORDER BY database_name, table_name, partition_name, partition_id"
    )


def _result_count(data, key):
    """Read an optional non-negative integer result count."""
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Invalid DTB query result")  # noqa: TRY004
    try:
        count = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid DTB query result") from exc
    if count < 0:
        raise ValueError("Invalid DTB query result")
    return count


def _downloaded_row_count(content, format):
    """Count rows in a downloaded query result when no total was reported."""
    if format == "json":
        try:
            payload = json.loads(content)
            if not isinstance(payload, dict):
                raise ValueError  # noqa: TRY004 - response contents
            total = _result_count(payload, "totalCount")
            if total is not None:
                return total
            rows = payload.get("data")
            if not isinstance(rows, list):
                raise ValueError  # noqa: TRY004 - response contents
            return len(rows)
        except (UnicodeError, TypeError, ValueError) as exc:
            raise ValueError("Invalid DTB query result") from exc
    if format == "csv":
        try:
            reader = csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""))
            rows = list(reader)
        except (UnicodeError, csv.Error) as exc:
            raise ValueError("Invalid DTB query result") from exc
        return max(len(rows) - 1, 0)
    from openpyxl import load_workbook

    try:
        book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        try:
            return max((book.active.max_row or 0) - 1, 0)
        finally:
            book.close()
    except Exception as exc:
        raise ValueError("Invalid DTB query result") from exc


def _optional_text(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Invalid DTB metadata value")  # noqa: TRY004
    return str(value)


def _integer(value):
    if isinstance(value, bool) or value is None:
        raise ValueError("Invalid DTB metadata value")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"-?[0-9]+", text):
            return int(text)
    raise ValueError("Invalid DTB metadata value")


class DtbPullAuthenticationError(ValueError):
    """The DTB gateway rejected the token."""


class TableFailure(ValueError):
    """One dimension table cannot be pulled without blocking the others."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class DtbAiGatewayFetcher:
    """DTB puller fetcher talking to AI Gov's DTB gateway endpoints."""

    def __init__(
        self,
        *,
        env: int = 2,
        data_source: str = "doris_ai",
        metadata_row_limit: int = 0,
    ) -> None:
        self.env = env
        self.data_source = data_source
        self.metadata_row_limit = metadata_row_limit

    @staticmethod
    def _validate_readonly_sql(sql: Any) -> None:
        try:
            statements = sqlglot.parse(sql, read="presto")
        except (sqlglot.errors.ParseError, TypeError) as exc:
            raise ValueError("DTB query is not permitted") from exc
        if (
            len(statements) != 1
            or not isinstance(statements[0], exp.Query)
            or any(
                isinstance(
                    node,
                    (
                        exp.Insert,
                        exp.Update,
                        exp.Delete,
                        exp.Command,
                        exp.Create,
                        exp.Drop,
                    ),
                )
                for node in statements[0].walk()
            )
        ):
            raise ValueError("DTB query is not permitted")

    def query_download(
        self,
        client,
        base_url,
        token,
        sql,
        format,
        poll_interval=2,
        max_polls=30,
        data_source="presto-emr",
        row_limit=0,
        allow_truncation=False,
    ):
        del (
            data_source
        )  # AI Gov gateway always uses the configured gateway data_source.
        if format not in {"json", "xlsx", "csv"}:
            raise ValueError("Invalid DTB query format")
        if (
            isinstance(row_limit, bool)
            or not isinstance(row_limit, int)
            or not 0 <= row_limit <= MAX_ROW_LIMIT
        ):
            raise ValueError("Invalid DTB query row limit")
        self._validate_readonly_sql(sql)
        key_header = _validate_agent_key(token, stage="submit", for_puller=True)
        headers = {"X-Agent-Key": key_header}
        effective_limit = self.metadata_row_limit if row_limit == 0 else row_limit
        root = base_url.rstrip("/")

        try:
            _check_gateway_path("POST", "/async-execute")
            response = client.request(
                "POST",
                root + "/async-execute",
                headers=headers,
                json={
                    "env": self.env,
                    "dataSource": self.data_source,
                    "sql": sql,
                    "defaultLimit": effective_limit,
                },
            )
            if response.status_code in (401, 403, 503):
                raise DtbPullAuthenticationError(
                    f"AI Gov DTB authentication failed ({response.status_code})"
                )
            response.raise_for_status()
            key = quote(_extract_submit_key(response.json()), safe="")

            total = None
            result_path = "/result/" + key
            _check_gateway_path("GET", result_path)
            for attempt in range(max_polls):
                poll_resp = client.request("GET", root + result_path, headers=headers)
                if poll_resp.status_code in (401, 403, 503):
                    raise DtbPullAuthenticationError(
                        f"AI Gov DTB authentication failed ({poll_resp.status_code})"
                    )
                poll_resp.raise_for_status()
                result = _extract_poll_data(poll_resp.json())
                if float(result.get("progress") or 0) >= 1.0:
                    total = _result_count(result, "totalCount")
                    break
                if attempt + 1 < max_polls:
                    time.sleep(poll_interval)
            else:
                raise ValueError("AI Gov DTB query timed out")

            if (
                row_limit
                and not allow_truncation
                and total is not None
                and total >= row_limit
            ):
                raise ValueError("DTB result truncated")

            download_path = "/download/" + key
            _check_gateway_path("GET", download_path)
            dl_resp = client.request(
                "GET",
                root + download_path,
                headers=headers,
                params={"format": format},
            )
            content, _ = _validate_download_response(dl_resp)
            if row_limit and not allow_truncation and total is None:
                total = _downloaded_row_count(content, format)
                if total >= row_limit:
                    raise ValueError("DTB result truncated")
            return content
        except DtbAuthenticationError as exc:
            raise DtbPullAuthenticationError(str(exc)) from exc
        except DtbError as exc:
            raise ValueError(str(exc)) from exc
        except DtbPullAuthenticationError:
            raise
        except httpx.TimeoutException as exc:
            raise ValueError("AI Gov DTB query timeout") from exc
        except (httpx.HTTPError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError("AI Gov DTB query request failed") from exc

    @staticmethod
    def _dimension_name(table):
        value = table.get("tableName") if isinstance(table, dict) else table
        if not isinstance(value, str):
            raise ValueError(  # noqa: TRY004 - response contents, not an argument
                "Invalid DTB dimension table name"
            )
        name = value.removeprefix("dimensions.")
        if "." in name or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError("Invalid DTB dimension table name")
        return name

    def fetch_dimensions_metadata(self, client, base_url, token):
        """Read every dimensions table and column from the fixed metadata query."""
        raw = self.query_download(
            client, base_url, token, DIMENSIONS_METADATA_SQL, "json", row_limit=0
        )
        try:
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError  # noqa: TRY004 - response contents
            columns, rows = payload.get("columns"), payload.get("data")
            if not isinstance(columns, list) or not isinstance(rows, list):
                raise ValueError  # noqa: TRY004 - response contents
            names = []
            for column in columns:
                if not isinstance(column, dict) or not isinstance(
                    column.get("name"), str
                ):
                    raise ValueError  # noqa: TRY004 - response contents
                names.append(column["name"])
            required = {
                "table_id",
                "table_name",
                "database_name",
                "column_name",
                "seq_no",
                "column_type",
                "column_comment",
                "column_business_comment",
            }
            if not required.issubset(names):
                raise ValueError("Invalid DTB dimensions metadata")
            grouped = {}
            for row in rows:
                if not isinstance(row, list) or len(row) < len(names):
                    raise ValueError("Invalid DTB dimensions metadata")
                values = dict(zip(names, row))
                identity = values.get("table_id")
                if (
                    isinstance(identity, bool)
                    or not isinstance(identity, (str, int))
                    or not str(identity)
                ):
                    raise ValueError("Invalid DTB dimensions metadata")
                name = self._dimension_name(values.get("table_name"))
                key = str(identity)
                table = grouped.get(key)
                if table is None:
                    table = {
                        "tableId": key,
                        "tableName": name,
                        "database": _optional_text(values.get("database_name")),
                        "columns": [],
                        "error": None,
                        "_seen": set(),
                    }
                    grouped[key] = table
                elif table["tableName"] != name:
                    table["error"] = "invalid_table_metadata"
                if table["database"] != "dimensions" and table["error"] is None:
                    table["error"] = "invalid_table_metadata"
                if table["error"] is not None:
                    continue
                column_name = values.get("column_name")
                seq_no = values.get("seq_no")
                column_type = values.get("column_type")
                if column_name is None and seq_no is None and column_type is None:
                    continue
                if (
                    not isinstance(column_name, str)
                    or not column_name
                    or not isinstance(column_type, str)
                    or not column_type
                ):
                    table["error"] = "invalid_column_metadata"
                    continue
                try:
                    ordinal = _integer(seq_no)
                    comment = _optional_text(values.get("column_comment"))
                    business = _optional_text(values.get("column_business_comment"))
                except ValueError:
                    table["error"] = "invalid_column_metadata"
                    continue
                if column_name in table["_seen"]:
                    table["error"] = "duplicate_column_metadata"
                    continue
                table["_seen"].add(column_name)
                table["columns"].append(
                    {
                        "name": column_name,
                        "seq_no": ordinal,
                        "data_type": column_type,
                        "comment": comment,
                        "business_comment": business,
                    }
                )
            result = []
            for table in grouped.values():
                table["columns"].sort(
                    key=lambda column: (column["seq_no"], column["name"])
                )
                if not table["columns"] and table["error"] is None:
                    table["error"] = "missing_columns_metadata"
                table.pop("_seen")
                result.append(table)
            return result
        except (UnicodeError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Invalid DTB dimensions metadata") from exc

    @staticmethod
    def _partition_stats(raw):
        try:
            reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
            required = {
                "table_name",
                "database_name",
                "partition_name",
                "records",
                "rk",
            }
            if not reader.fieldnames or not required.issubset(reader.fieldnames):
                raise ValueError("Invalid DTB partition statistics")
            stats, errors = {}, {}
            for stat in reader:
                name = DtbAiGatewayFetcher._dimension_name(stat["table_name"])
                if name in stats or name in errors:
                    stats.pop(name, None)
                    errors[name] = "invalid_partition_statistics"
                    continue
                if stat["database_name"] != "dimensions":
                    errors[name] = "invalid_partition_statistics"
                    continue
                if not stat["partition_name"]:
                    stats[name] = None
                    continue
                field, sep, value = stat["partition_name"].partition("=")
                if (
                    not sep
                    or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", field)
                    or not value
                    or stat["rk"] != "1"
                ):
                    errors[name] = "invalid_partition_statistics"
                    continue
                try:
                    count = int(stat["records"])
                except (TypeError, ValueError):
                    errors[name] = "invalid_partition_statistics"
                    continue
                if count < 0:
                    errors[name] = "invalid_partition_statistics"
                    continue
                stats[name] = {"field": field, "value": value, "records": count}
            return stats, errors
        except (UnicodeError, csv.Error, KeyError, TypeError) as exc:
            raise ValueError("Invalid DTB partition statistics") from exc

    def _fetch_dimension_table(
        self,
        client,
        base_url,
        token,
        table,
        stats,
        maximum,
        *,
        dimension_limit=None,
    ):
        name = table["tableName"]
        columns = table["columns"]
        partition_columns = [
            column for column in columns if column["seq_no"] >= PARTITION_SEQ_NO
        ]
        if len(partition_columns) > 1:
            raise TableFailure("multiple_partition_fields")
        stat = stats.get(name)
        where = ""
        estimated = None
        if partition_columns:
            field = partition_columns[0]["name"]
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", field):
                raise TableFailure("invalid_partition_field")
            if stat is None:
                raw = self.query_download(
                    client,
                    base_url,
                    token,
                    f"SELECT MAX({field}) AS __partition FROM hive.dimensions.{name}",
                    "json",
                    data_source="doris_query",
                    row_limit=1,
                    allow_truncation=True,
                )
                try:
                    payload = json.loads(raw)
                    value = payload["data"][0][0]
                    if not isinstance(value, str) or not value:
                        raise ValueError("Empty partition")
                except (ValueError, TypeError, KeyError, IndexError) as exc:
                    raise TableFailure("missing_latest_partition") from exc
            else:
                if stat["field"] != field:
                    raise TableFailure("partition_stats_field_mismatch")
                value = stat["value"]
                estimated = stat["records"]
            escaped = value.replace("'", "''")
            where = f" WHERE {field} = '{escaped}'"
        elif stat is not None:
            raise TableFailure("partition_stats_field_mismatch")
        if dimension_limit is None:
            dimension_limit = 100 if maximum is not None else 50000
        # A lookahead row distinguishes a full sample from an exact-limit result.
        query_limit = min(dimension_limit + 1, MAX_ROW_LIMIT)
        # Positional ordering covers all projected columns without interpolating
        # remote column names. Ties across every column have identical values.
        order = ", ".join(str(index) for index in range(1, len(columns) + 1))
        content = self.query_download(
            client,
            base_url,
            token,
            f"SELECT * FROM hive.dimensions.{name}{where} ORDER BY {order} LIMIT {query_limit}",
            "json",
            data_source="doris_query",
            row_limit=query_limit,
            allow_truncation=True,
        )
        try:
            payload = json.loads(content)
            descriptors = payload["columns"]
            data = payload["data"]
            if (
                not isinstance(descriptors, list)
                or not descriptors
                or not isinstance(data, list)
            ):
                raise ValueError("Invalid dimension result")
            names = [column["name"] for column in descriptors]
            if any(not isinstance(name, str) or not name for name in names) or len(
                set(names)
            ) != len(names):
                raise ValueError("Invalid dimension columns")
            if any(
                not isinstance(row, list)
                or len(row) != len(names)
                or any(
                    value is not None and not isinstance(value, str) for value in row
                )
                for row in data
            ):
                raise ValueError("Invalid dimension rows")
            if set(names) != {column["name"] for column in columns}:
                raise ValueError("Dimension result does not match metadata")
            names_and_positions = sorted((name, i) for i, name in enumerate(names))
            rows = sorted(
                json.dumps(
                    {name: row[i] for name, i in names_and_positions},
                    ensure_ascii=False,
                )
                for row in data[:dimension_limit]
            )
        except (ValueError, TypeError, KeyError, UnicodeError) as exc:
            raise TableFailure("invalid_dimension_rows") from exc
        meta = {
            "database": "dimensions",
            "table": name,
            "qualified_table": f"dimensions.{name}",
            "columns": [
                {
                    "name": column["name"],
                    "data_type": column["data_type"],
                    "comment": column["comment"],
                    "seq_no": column["seq_no"],
                    "business_comment": column["business_comment"],
                }
                for column in columns
            ],
            "record_count": len(rows),
            "partition_field": field if partition_columns else None,
            "latest_partition": value if partition_columns else None,
            "estimated_rows": estimated,
            "row_limit": dimension_limit,
            "row_limit_reached": len(rows) == dimension_limit,
            "row_limit_uncertain": (
                query_limit == dimension_limit and len(data) == dimension_limit
            ),
            "truncated": len(data) > dimension_limit,
        }
        if estimated is not None and len(rows) != estimated:
            meta["row_count_differs"] = True
        return {
            f"dimensions/{name}/meta.json": json.dumps(
                meta, ensure_ascii=False
            ).encode(),
            f"dimensions/{name}/current/rows.jsonl": b"".join(
                (row + "\n").encode() for row in rows
            ),
        }

    def pull(self, context):
        """Execute a unified PullerPlugin pull returning a PullArtifact."""
        return DtbPluginPuller(fetcher=self).pull(context)

    def fetch(self, client, base_url, token, parameters=None):

        parameters = parameters or {}
        layer = parameters.get("layer", "dimensions")
        maximum = parameters.get("max_tables")
        if layer != "dimensions" or (
            maximum is not None
            and (
                isinstance(maximum, bool)
                or not isinstance(maximum, int)
                or not 1 <= maximum <= 100
            )
        ):
            raise ValueError("Invalid pull scope")
        raw_row_limit = parameters.get("dimension_row_limit")
        if raw_row_limit is not None:
            if (
                isinstance(raw_row_limit, bool)
                or not isinstance(raw_row_limit, int)
                or not 1 <= raw_row_limit <= MAX_ROW_LIMIT
            ):
                raise ValueError("Invalid dimension_row_limit")
            effective_row_limit = raw_row_limit
        else:
            effective_row_limit = 100 if maximum is not None else 50000
        raw_low_card = parameters.get("low_cardinality_limit")
        if raw_low_card is not None and (
            isinstance(raw_low_card, bool)
            or not isinstance(raw_low_card, int)
            or not 1 <= raw_low_card <= 500
        ):
            raise ValueError("Invalid low_cardinality_limit")
        raw_sample = parameters.get("sample_limit")
        if raw_sample is not None and (
            isinstance(raw_sample, bool)
            or not isinstance(raw_sample, int)
            or not 1 <= raw_sample <= 50
        ):
            raise ValueError("Invalid sample_limit")
        tables = self.fetch_dimensions_metadata(client, base_url, token)
        tables.sort(key=lambda table: (table["tableName"], table["tableId"]))
        available_tables = len(tables)
        if maximum is not None:
            tables = tables[:maximum]
        names = ",".join("'" + table["tableName"] + "'" for table in tables)
        names = names or "''"
        task_sql = TASK_SQL
        table_sql = TABLE_SQL
        if maximum is not None:
            task_sql += f" AND output_table_name IN ({names})"
            table_sql += (
                f" WHERE a.database_name='dimensions' AND a.table_name IN ({names})"
            )
        task_sql += (
            " ORDER BY a.task_id, a.modify_time DESC, a.version_id, a.project_id"
        )
        table_sql += " ORDER BY a.database_name, a.table_name, a.table_id, b.seq_no, b.column_name"
        files = {
            "任务信息.json": self.query_download(
                client, base_url, token, task_sql, "json", row_limit=0
            ),
            "表信息.xlsx": self.query_download(
                client, base_url, token, table_sql, "xlsx", row_limit=0
            ),
        }
        stats, stats_errors = {}, {}
        if tables:
            raw = self.query_download(
                client,
                base_url,
                token,
                _partition_stats_sql(names if maximum is not None else None),
                "csv",
                row_limit=0,
            )
            stats, stats_errors = self._partition_stats(raw)
        failures = []
        succeeded = 0
        for table in tables:
            name = table["tableName"]
            reason = table["error"] or stats_errors.get(name)
            if reason is not None:
                failures.append({"table": name, "reason": reason})
                continue
            try:
                files.update(
                    self._fetch_dimension_table(
                        client,
                        base_url,
                        token,
                        table,
                        stats,
                        maximum,
                        dimension_limit=effective_row_limit,
                    )
                )
            except DtbPullAuthenticationError:
                raise
            except TableFailure as exc:
                failures.append({"table": name, "reason": exc.reason})
            except Exception:  # noqa: BLE001 - one table must not stop the pull
                failures.append({"table": name, "reason": "dimension_fetch_failed"})
            else:
                succeeded += 1
        if tables and not succeeded:
            detail = "; ".join(
                f"{failure['table']} ({failure['reason']})" for failure in failures
            )
            raise ValueError(f"All DTB dimension tables failed: {detail}")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, content in files.items():
                dest = root / "dtb" / "snapshot" / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
            result = DtbSnapshotReader().read(root, include_dimensions=False)
            counts = {
                "tables": sum(r.kind == "table" for r in result.records),
                "tasks": sum(r.kind == "task" for r in result.records),
                "failures": failures,
                "dimension_tables_available": available_tables,
                "dimension_tables_selected": len(tables),
                "metadata_query_row_limit": self.metadata_row_limit,
            }
            if result.stats.get("table_rows_skipped") or result.stats.get(
                "task_rows_unreadable"
            ):
                raise ValueError("Invalid DTB metadata rows")
        return files, counts


_GATEWAY_PULL_ONLY_KEYS = ("env", "data_source", "metadata_row_limit")


class DtbAiGatewayPuller:
    """PullerPlugin using AI Gov's DTB gateway endpoints with a service Dev Key."""

    id = "dtb_ai_gateway"
    version = "1"
    display_name = "DTB (AI Gov 网关)"
    parameters_schema: ClassVar[dict] = {
        "type": "object",
        "properties": {
            **DTB_PULLER_PARAMETERS_SCHEMA["properties"],
            "url": {
                "type": "string",
                "format": "uri",
                "default": DEFAULT_AI_GOV_DTB_URL,
                "title": "AI Gov DTB 网关地址",
            },
            "token": {
                "type": "string",
                "format": "password",
                "title": "AI Gov Agent Key (Dev Key)",
            },
            "env": {
                "type": "integer",
                "minimum": 1,
                "default": 2,
                "title": "环境 ID",
            },
            "data_source": {
                "type": "string",
                "enum": ["doris_ai", "presto"],
                "default": "doris_ai",
                "title": "查询引擎",
            },
            "metadata_row_limit": {
                "type": "integer",
                "minimum": 0,
                "maximum": MAX_ROW_LIMIT,
                "default": 0,
                "title": "元数据查询行数上限（0 表示不限）",
            },
        },
        "additionalProperties": False,
    }

    def __init__(self, fetcher: Any | None = None) -> None:
        self._fetcher = fetcher

    def pull(self, context: PullContext) -> PullArtifact:
        params = dict(context.parameters or {})
        try:
            Draft202012Validator(self.parameters_schema).validate(params)
        except ValidationError as exc:
            raise ValueError(exc.message) from exc

        fetcher = self._fetcher or DtbAiGatewayFetcher(
            env=int(params.get("env", 2)),
            data_source=str(params.get("data_source", "doris_ai")),
            metadata_row_limit=int(params.get("metadata_row_limit", 0)),
        )
        base_params = {
            key: value
            for key, value in params.items()
            if key not in _GATEWAY_PULL_ONLY_KEYS
        }
        base_context = PullContext(
            project_id=context.project_id,
            instance_id=context.instance_id,
            parameters=base_params,
            secrets=dict(context.secrets),
            catalog_prefix=context.catalog_prefix,
            task_namespace=context.task_namespace,
        )
        return DtbPluginPuller(fetcher=fetcher).pull(base_context)
