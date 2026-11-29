import asyncio

import httpx
import pytest
from semantica_dataagent.dtb_ai_gateway import DtbAiGatewayExecutor
from semantica_dataagent.dtb_executor import (
    DtbAuthenticationError,
    DtbError,
    column_names,
)


def test_gateway_executor_preserves_sql_page_and_caller_key():
    calls = []
    sql = "SELECT n FROM numbers ORDER BY n LIMIT 2 OFFSET 2"

    def handler(request):
        calls.append(request)
        if request.url.path.endswith("async-execute"):
            return httpx.Response(200, json={"data": {"queryKey": "q1"}})
        if "/result/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "status": 200,
                        "data": {
                            "progress": 1.0,
                            "columns": [{"name": "n", "type": "long"}],
                            "data": [[3], [4]],
                        },
                    }
                },
            )
        assert request.url.path == "/download/q1"
        assert request.url.params["format"] == "csv"
        return httpx.Response(
            200,
            content=b"n\n3\n4\n",
            headers={"Content-Disposition": 'attachment; filename="q1.csv"'},
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            executor = DtbAiGatewayExecutor(
                "https://gateway.test", "my-token", client=client
            )
            key = await executor.submit(sql, 2)
            result = await executor.poll(key)
            content, _ = await executor.download(key, "csv")
            assert result["data"] == [[3], [4]]
            assert content == b"n\n3\n4\n"

    asyncio.run(run())
    import json

    assert json.loads(calls[0].content) == {
        "env": 2,
        "dataSource": "doris_ai",
        "sql": sql,
        "defaultLimit": 2,
    }
    assert [(call.method, call.url.path) for call in calls] == [
        ("POST", "/async-execute"),
        ("GET", "/result/q1"),
        ("GET", "/download/q1"),
    ]
    for call in calls:
        assert call.headers["X-Agent-Key"] == "my-token"
        assert {"token", "cookie", "x-requested-with"}.isdisjoint(call.headers)


def test_column_names_accepts_strings_and_named_objects():
    assert column_names(["a", "b"]) == ["a", "b"]
    assert column_names([{"name": "a", "type": "long"}, {"name": "b"}]) == ["a", "b"]
    assert column_names([{"type": "long"}]) is None
    assert column_names(["a", {"type": "long"}]) is None
    assert column_names("a") is None


def test_dtb_recognizes_auth_and_query_errors():
    async def run():
        for response, expected in [
            (httpx.Response(401), DtbAuthenticationError),
            (httpx.Response(403), DtbAuthenticationError),
            (httpx.Response(503), DtbAuthenticationError),
            (
                httpx.Response(
                    200,
                    json={
                        "data": {"status": "503", "message": "未登录或token过期"},
                    },
                ),
                DtbAuthenticationError,
            ),
            (
                httpx.Response(
                    200,
                    json={
                        "data": {
                            "status": 200,
                            "data": {"progress": 1, "errorMessage": "bad sql"},
                        },
                    },
                ),
                DtbError,
            ),
        ]:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _, response=response: response)
            ) as client:
                executor = DtbAiGatewayExecutor(
                    "https://gateway.test", "token", client=client, retry_delays=()
                )
                with pytest.raises(expected) as error:
                    await executor.poll("q")
                assert type(error.value) is expected
                assert error.value.failure_stage == "poll"

    asyncio.run(run())


def test_disallowed_dtb_requests_never_reach_transport():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"status": 200, "data": {}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            executor = DtbAiGatewayExecutor(
                "https://gateway.test", "token", client=client, retry_delays=()
            )
            for method, path in [
                ("DELETE", "/result/q"),
                ("GET", "/async-execute"),
                ("POST", "/api/data-map/table"),
                ("GET", "/result/q/extra"),
                ("GET", "/download-evil"),
                ("GET", "/result/../admin"),
                ("GET", "/result/%2e%2e"),
                ("GET", "//evil.test/result/q"),
                ("GET", "/result/q?x=y"),
            ]:
                with pytest.raises(ValueError):
                    await executor._request(method, path)
            assert calls == []

    asyncio.run(run())
