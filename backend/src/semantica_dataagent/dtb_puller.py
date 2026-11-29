"""DTB metadata puller using the legacy direct endpoints."""

import re
import time
from urllib.parse import quote

import httpx
import sqlglot
from sqlglot import exp

from .dtb_ai_gateway import (
    MAX_ROW_LIMIT,
    DtbAiGatewayFetcher,
    _downloaded_row_count,
    _result_count,
)
from .dtb_ai_gateway import (
    DtbPullAuthenticationError as DtbAuthenticationError,
)
from .dtb_auth import authentication_failed


def checked_request(client, method, base_url, token, path, **kwargs):
    allowed_get = (
        re.fullmatch(r"/api/data-query/(?:result|download)/[A-Za-z0-9_-]+", path)
        or path == "/api/data-query/download"
    )
    if method == "POST" and path == "/api/data-query/async-execute":
        body = kwargs.get("json")
        if (
            not isinstance(body, dict)
            or body.get("dataSource") != "doris_ai"
            or not isinstance(body.get("defaultLimit"), int)
            or isinstance(body.get("defaultLimit"), bool)
            or not 0 <= body["defaultLimit"] <= MAX_ROW_LIMIT
        ):
            raise ValueError("DTB query is not permitted")
        try:
            statements = sqlglot.parse(body.get("sql", ""), read="presto")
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
    elif method != "GET" or not allowed_get:
        raise ValueError("DTB endpoint is not permitted")
    headers = {
        "token": token,
        "x-requested-with": "XMLHttpRequest",
        "cookie": f"satoken={token}",
    }
    return client.request(
        method, base_url.rstrip("/") + path, headers=headers, **kwargs
    )


class DtbPuller(DtbAiGatewayFetcher):
    """Compatibility client for the legacy DTB direct endpoints."""

    @staticmethod
    def _get(client, base_url, token, endpoint, params=None):
        try:
            response = checked_request(
                client, "GET", base_url, token, endpoint, params=params
            )
            if authentication_failed(response.status_code, None):
                raise DtbAuthenticationError(
                    f"DTB authentication failed ({response.status_code})"
                )
            response.raise_for_status()
            payload = response.json()
            if authentication_failed(response.status_code, payload):
                raise DtbAuthenticationError(
                    f"DTB authentication failed ({payload.get('status')})"
                )
            if str(payload.get("status")) != "200" or not isinstance(
                payload.get("data"), dict
            ):
                raise ValueError("DTB request was rejected")
            return payload["data"]
        except httpx.TimeoutException as exc:
            raise ValueError("DTB request timeout") from exc
        except (httpx.HTTPError, TypeError, AttributeError) as exc:
            raise ValueError("DTB request failed") from exc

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
        if format not in {"json", "xlsx", "csv"}:
            raise ValueError("Invalid DTB query format")
        if (
            isinstance(row_limit, bool)
            or not isinstance(row_limit, int)
            or not 0 <= row_limit <= MAX_ROW_LIMIT
        ):
            raise ValueError("Invalid DTB query row limit")
        try:
            response = checked_request(
                client,
                "POST",
                base_url,
                token,
                "/api/data-query/async-execute",
                json={
                    "env": 2,
                    "dataSource": "doris_ai",
                    "sql": sql,
                    "defaultLimit": row_limit,
                },
            )
            if authentication_failed(response.status_code, None):
                raise DtbAuthenticationError(
                    f"DTB authentication failed ({response.status_code})"
                )
            response.raise_for_status()
            payload = response.json()
            if authentication_failed(response.status_code, payload):
                raise DtbAuthenticationError(
                    f"DTB authentication failed ({payload.get('status')})"
                )
            if str(payload.get("status")) != "200":
                raise ValueError("DTB query submission failed")
            data = payload["data"]
            key = data.get("queryKey") or data.get("queryId")
            if not isinstance(key, str) or not key:
                raise ValueError("DTB query missing key")
            key = quote(key, safe="")
            total = None
            for attempt in range(max_polls):
                result = self._get(
                    client, base_url, token, "/api/data-query/result/" + key
                )
                if result.get("errorMessage"):
                    raise ValueError("DTB query failed")
                if result.get("progress") == 1.0:
                    total = _result_count(result, "totalCount")
                    break
                if attempt + 1 < max_polls:
                    time.sleep(poll_interval)
            else:
                raise ValueError("DTB query timed out")
            if (
                row_limit
                and not allow_truncation
                and total is not None
                and total >= row_limit
            ):
                raise ValueError("DTB result truncated")
            response = checked_request(
                client,
                "GET",
                base_url,
                token,
                "/api/data-query/download/" + key,
                params={"format": format},
            )
            if authentication_failed(response.status_code, None):
                raise DtbAuthenticationError(
                    f"DTB authentication failed ({response.status_code})"
                )
            response.raise_for_status()
            if "json" in response.headers.get("content-type", "").lower():
                try:
                    payload = response.json()
                except ValueError:
                    pass
                else:
                    if authentication_failed(response.status_code, payload):
                        raise DtbAuthenticationError(
                            f"DTB authentication failed ({payload.get('status')})"
                        )
            if row_limit and not allow_truncation and total is None:
                total = _downloaded_row_count(response.content, format)
                if total >= row_limit:
                    raise ValueError("DTB result truncated")
            return response.content
        except httpx.TimeoutException as exc:
            raise ValueError("DTB query timeout") from exc
        except (httpx.HTTPError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError("DTB query request failed") from exc
