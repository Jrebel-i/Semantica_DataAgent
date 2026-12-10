"""Public behavior of the common MCP registration boundary."""

import asyncio
import json
import socket

import httpx
import jsonschema
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolRequest, CallToolRequestParams
from neo4j.exceptions import ServiceUnavailable
from pymilvus.exceptions import (
    CollectionNotExistException,
    ConnectError,
    MilvusException,
    MilvusUnavailableException,
)
from semantica.utils.exceptions import ProcessingError
from semantica_dataagent.mcp_contract import install_contract


def test_execute_query_is_available_to_mcp_clients():
    from semantica_dataagent.app import create_mcp

    async def run():
        async with create_connected_server_and_client_session(create_mcp()) as client:
            tools = (await client.list_tools()).tools
        assert "execute_query" in {tool.name for tool in tools}

    asyncio.run(run())


def test_all_mcp_tool_input_schemas_are_self_contained():
    from semantica_dataagent.app import create_mcp

    def forbidden_paths(value, path):
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = f"{path}.{key}"
                if key in {"$ref", "$defs"}:
                    yield child_path
                yield from forbidden_paths(child, child_path)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                yield from forbidden_paths(child, f"{path}[{index}]")

    async def run():
        async with create_connected_server_and_client_session(create_mcp()) as client:
            tools = (await client.list_tools()).tools
        assert tools, "MCP client returned no tools"
        violations = [
            f"{tool.name}: {path}"
            for tool in tools
            for path in forbidden_paths(tool.inputSchema, "inputSchema")
        ]
        assert not violations, "MCP schemas contain $ref or $defs:\n" + "\n".join(
            violations
        )

    asyncio.run(run())


def call_registered(server, name, arguments):
    async def run():
        server.get_context = lambda: None
        handler = server._mcp_server.request_handlers[CallToolRequest]
        return (
            await handler(
                CallToolRequest(
                    method="tools/call",
                    params=CallToolRequestParams(name=name, arguments=arguments),
                )
            )
        ).root

    return asyncio.run(run())


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("describe_tables", {"names": ["shop.orders"]}),
        ("search_knowledge", {"query": "load_orders", "scope": "all"}),
        ("lookup_dim_values", {"table": "shop.orders", "keyword": "paid"}),
        ("list_categories", {}),
        ("list_documents", {}),
        ("get_lineage", {"table": "shop.orders"}),
    ],
)
@pytest.mark.parametrize("oversized", [False, True], ids=["items", "chars"])
def test_registered_list_output_schema_accepts_pages(
    monkeypatch, tool_name, arguments, oversized
):
    from semantica_dataagent import app
    from semantica_dataagent.mcp_contract import PAGE_CHARS

    sql = "SELECT * FROM shop.orders -- 订单"
    if oversized:
        sql += "x" * PAGE_CHARS
    rows = [{"ref": "task:load_orders", "sql": sql}]
    monkeypatch.setattr(app, f"_{tool_name}", lambda *args, **kwargs: rows)
    if tool_name == "describe_tables":
        monkeypatch.setattr(
            app.project_context, "read_generation", lambda *_: "default"
        )
    server = app.create_mcp()

    async def registered_schema():
        async with create_connected_server_and_client_session(server) as client:
            tools = (await client.list_tools()).tools
        return next(tool.outputSchema for tool in tools if tool.name == tool_name)

    schema = asyncio.run(registered_schema())
    assert schema is not None
    first = call_registered(server, tool_name, arguments)
    assert not first.isError
    body = first.structuredContent
    jsonschema.validate(body, schema)

    if not oversized:
        assert body == {"result": rows}
        assert [part.text.encode() for part in first.content] == [
            (
                '{"result": [{"ref": "task:load_orders", "sql": '
                '"SELECT * FROM shop.orders -- 订单"}]}'
            ).encode()
        ]
        return

    raw = json.dumps(rows, ensure_ascii=False)
    cursor = body["next_cursor"]
    assert body == {
        "result_fragment": raw[:PAGE_CHARS],
        "truncated": True,
        "next_cursor": cursor,
    }
    last = call_registered(server, tool_name, {**arguments, "cursor": cursor})
    assert not last.isError
    jsonschema.validate(last.structuredContent, schema)
    assert last.structuredContent == {"result_fragment": raw[PAGE_CHARS:]}


@pytest.fixture
def unavailable_port():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    try:
        yield listener.getsockname()[1]
    finally:
        listener.close()


def storage_values(port):
    return {
        "neo4j_uri": f"bolt://127.0.0.1:{port}",
        "neo4j_user": "neo4j",
        "neo4j_password": "private-password",
        "milvus_uri": f"http://127.0.0.1:{port}",
        "embedding_url": f"http://127.0.0.1:{port}",
        "embedding_model": "test/model",
        "knowledge_generation": "default",
    }


@pytest.mark.parametrize(
    ("failure", "code", "retryable"),
    [
        (ValueError("private invalid data"), "invalid_input", False),
        (httpx.ConnectError("private host"), "unavailable", True),
        (httpx.ReadTimeout("private host"), "unavailable", True),
        (ServiceUnavailable("private host"), "unavailable", True),
        (ConnectError(message="private host"), "unavailable", True),
        (MilvusUnavailableException(message="private host"), "unavailable", True),
        (RuntimeError("private stack"), "internal_error", False),
    ],
)
def test_registered_tool_errors_are_classified_and_sanitized(failure, code, retryable):
    async def run():
        server = FastMCP("test")

        @server.tool()
        def added_tool(value: str) -> list[str]:
            raise failure

        install_contract(server)
        server.get_context = lambda: None
        handler = server._mcp_server.request_handlers[CallToolRequest]
        result = (
            await handler(
                CallToolRequest(
                    method="tools/call",
                    params=CallToolRequestParams(
                        name="added_tool", arguments={"value": "x"}
                    ),
                )
            )
        ).root
        assert result.isError
        assert result.structuredContent["code"] == code
        assert result.structuredContent["retryable"] is retryable
        assert result.structuredContent["next_action"]
        assert "private" not in json.dumps(result.model_dump())

    asyncio.run(run())


def test_newly_registered_tool_gets_validation_pagination_and_error_contract():
    async def run():
        server = FastMCP("test")

        @server.tool()
        def added_tool(value: str) -> list[str]:
            if value == "invalid":
                raise ValueError("private detail")
            return [str(i) for i in range(30)]

        install_contract(server)
        server.get_context = lambda: None
        handler = server._mcp_server.request_handlers[CallToolRequest]

        async def call(arguments):
            return (
                await handler(
                    CallToolRequest(
                        method="tools/call",
                        params=CallToolRequestParams(
                            name="added_tool", arguments=arguments
                        ),
                    )
                )
            ).root

        invalid = await call({"value": "x", "extra": 1})
        assert invalid.isError and invalid.structuredContent["code"] == "invalid_input"
        first = await call({"value": "x"})
        assert len(first.structuredContent["result"]) == 25
        second = await call(
            {"value": "x", "cursor": first.structuredContent["next_cursor"]}
        )
        assert second.structuredContent["result"] == [str(i) for i in range(25, 30)]
        error = await call({"value": "invalid"})
        assert error.isError and error.structuredContent["code"] == "invalid_input"
        assert error.structuredContent["retryable"] is False
        assert "private" not in json.dumps(error.model_dump())

    asyncio.run(run())


def test_existing_lineage_validation_and_registration_order():
    from semantica_dataagent.app import create_mcp

    async def run():
        server = create_mcp()
        server.get_context = lambda: None
        for tool in server._tool_manager.list_tools():
            assert tool.parameters["additionalProperties"] is False
            assert "cursor" in tool.parameters["properties"]
        handler = server._mcp_server.request_handlers[CallToolRequest]
        result = (
            await handler(
                CallToolRequest(
                    method="tools/call",
                    params=CallToolRequestParams(
                        name="get_lineage",
                        arguments={"table": "shop.orders", "depth": 4},
                    ),
                )
            )
        ).root
        assert result.isError
        assert result.structuredContent["code"] == "invalid_input"
        assert result.structuredContent["retryable"] is False

    asyncio.run(run())


def test_sql_tools_follow_the_uniform_registration_contract(monkeypatch):
    from semantica_dataagent import sql_validation
    from semantica_dataagent.app import create_mcp

    monkeypatch.setattr(
        sql_validation, "load_snapshot", lambda: sql_validation.Snapshot([], [], [])
    )
    server = create_mcp()
    names = {tool.name for tool in server._tool_manager.list_tools()}
    assert {"validate_sql", "find_join_path"} <= names

    valid = call_registered(server, "validate_sql", {"sql": "SELECT 1"})
    assert not valid.isError

    undeclared = call_registered(
        server,
        "validate_sql",
        {"sql": "SELECT 1", "database": "shop"},
    )
    assert undeclared.isError
    assert undeclared.structuredContent["code"] == "invalid_input"
    assert undeclared.structuredContent["retryable"] is False

    too_few = call_registered(server, "find_join_path", {"tables": ["shop.orders"]})
    assert too_few.isError
    assert too_few.structuredContent["code"] == "invalid_input"
    assert too_few.structuredContent["retryable"] is False


def _initialized_mcp_requester(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from fastapi.security import HTTPAuthorizationCredentials
    from semantica_dataagent.auth import current_requester
    from semantica_dataagent.cli import initialize

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    return current_requester(
        HTTPAuthorizationCredentials(scheme="bearer", credentials=initialize())
    )


def test_validate_sql_returns_partition_issues_and_propose_explains_invalid_sql(
    monkeypatch,
    tmp_path,
):
    from semantica_dataagent import sql_validation
    from semantica_dataagent.app import create_mcp
    from semantica_dataagent.mcp_context import bind_mcp_context

    requester = _initialized_mcp_requester(tmp_path, monkeypatch)

    snapshot = sql_validation.Snapshot(
        [
            {
                "database": "shop",
                "name": "orders",
                "ref": "table:shop.orders",
                "fields": [
                    {"name": "id", "partition": False},
                    {"name": "dt", "partition": True},
                ],
            }
        ],
        [],
        [],
    )
    monkeypatch.setattr(sql_validation, "load_snapshot", lambda: snapshot)
    server = create_mcp()
    sql = "SELECT id FROM shop.orders"

    validation = call_registered(server, "validate_sql", {"sql": sql})
    assert not validation.isError
    body = validation.structuredContent
    assert body["status"] == "issues"
    partition = next(item for item in body["issues"] if item["kind"] == "partition")
    assert partition["table"] == "shop.orders"
    assert partition["field"] == "dt"
    assert "缺少分区条件" in partition["message"]
    assert "MAX(dt)" in partition["suggestion"]

    with bind_mcp_context(requester, project_id="default"):
        proposed = call_registered(server, "propose_query", {"sql": sql})
    assert proposed.isError
    assert proposed.structuredContent["code"] == "invalid_input"
    assert "缺少分区条件" in proposed.structuredContent["message"]

    missing = call_registered(server, "propose_query", {})
    assert missing.isError
    assert missing.structuredContent["code"] == "invalid_input"
    assert "sql" in missing.structuredContent["message"]


def test_find_join_path_rejects_table_count_without_loading_snapshot(monkeypatch):
    from semantica_dataagent import sql_validation
    from semantica_dataagent.app import create_mcp

    def fail():
        raise AssertionError("snapshot should not be loaded for invalid arguments")

    monkeypatch.setattr(sql_validation, "load_snapshot", fail)
    result = call_registered(
        create_mcp(), "find_join_path", {"tables": ["shop.orders"]}
    )

    assert result.isError
    assert result.structuredContent["code"] == "invalid_input"
    assert result.structuredContent["retryable"] is False


def test_get_capabilities_lists_sql_tools(tmp_path, monkeypatch):
    from semantica_dataagent import knowledge
    from semantica_dataagent.app import create_mcp

    monkeypatch.setattr(
        knowledge, "settings", lambda: {"knowledge_generation": "default"}
    )
    from semantica_dataagent.mcp_context import bind_mcp_context

    requester = _initialized_mcp_requester(tmp_path, monkeypatch)
    with bind_mcp_context(requester, project_id="default"):
        result = call_registered(create_mcp(), "get_capabilities", {})

    assert not result.isError
    assert {"validate_sql", "find_join_path"} <= set(result.structuredContent["tools"])
    assert result.structuredContent["project"]["id"] == "default"
    assert {row["id"] for row in result.structuredContent["projects"]} == {"default"}


def test_project_selection_does_not_add_tool_arguments():
    from semantica_dataagent.app import create_mcp

    for tool in create_mcp()._tool_manager.list_tools():
        properties = (tool.parameters or {}).get("properties", {})
        assert "project" not in properties, tool.name
        assert "project_id" not in properties, tool.name


@pytest.fixture
def readable_search(register_readable_generation):
    register_readable_generation("default")


@pytest.mark.usefixtures("readable_search")
def test_embedding_retry_exhaustion_is_unavailable_through_registered_tool(
    unavailable_port, monkeypatch
):
    from semantica_dataagent import knowledge
    from semantica_dataagent.app import create_mcp

    values = storage_values(unavailable_port)
    values["embedding_url"] = f"http://127.0.0.1:{unavailable_port}"
    values.update(
        {
            "embedding_retries": "0",
            "embedding_backoff_seconds": "0",
            "embedding_timeout_seconds": "0.2",
        }
    )
    monkeypatch.setattr(knowledge, "settings", lambda: values)
    result = call_registered(
        create_mcp(),
        "search_knowledge",
        {"query": "orders", "scope": "tables", "top_k": 1},
    )

    assert result.isError
    assert result.structuredContent["code"] == "unavailable"
    assert result.structuredContent["retryable"] is True
    assert "private" not in json.dumps(result.model_dump())


@pytest.mark.usefixtures("readable_search")
def test_embedding_4xx_is_internal_error_through_registered_tool(monkeypatch):
    from semantica_dataagent import knowledge
    from semantica_dataagent.app import create_mcp
    from test_embedding_client import FakeEmbedding

    embedding = FakeEmbedding(actions=[{"status": 400}]).start()
    try:
        values = storage_values(1)
        values["embedding_url"] = embedding.url
        values.update(
            {
                "embedding_retries": "3",
                "embedding_backoff_seconds": "0",
                "embedding_timeout_seconds": "0.2",
            }
        )
        monkeypatch.setattr(knowledge, "settings", lambda: values)
        result = call_registered(
            create_mcp(),
            "search_knowledge",
            {"query": "orders", "scope": "tables", "top_k": 1},
        )
    finally:
        embedding.stop()

    assert result.isError
    assert result.structuredContent["code"] == "internal_error"
    assert result.structuredContent["retryable"] is False
    assert embedding.requests == 1
    assert "private" not in json.dumps(result.model_dump())


def test_semantica_wrapped_connection_failure_is_unavailable():
    async def run():
        server = FastMCP("test")

        @server.tool()
        def wrapped() -> str:
            try:
                raise ServiceUnavailable("private host")
            except ServiceUnavailable:
                raise ProcessingError("private query") from None

        install_contract(server)
        server.get_context = lambda: None
        handler = server._mcp_server.request_handlers[CallToolRequest]
        result = (
            await handler(
                CallToolRequest(
                    method="tools/call",
                    params=CallToolRequestParams(name="wrapped", arguments={}),
                )
            )
        ).root
        assert result.structuredContent["code"] == "unavailable"
        assert result.structuredContent["retryable"] is True
        assert "private" not in json.dumps(result.model_dump())

    asyncio.run(run())


def test_storage_constructors_wrap_unreachable_services(unavailable_port):
    from semantica_dataagent import knowledge
    from semantica_dataagent.storage_errors import StorageUnavailable

    values = storage_values(unavailable_port)
    with pytest.raises(StorageUnavailable) as graph_failure:
        knowledge.graph(values)
    assert graph_failure.value.__cause__ is not None

    with pytest.raises(StorageUnavailable) as milvus_failure:
        knowledge.milvus(values)
    assert milvus_failure.value.__cause__ is not None


@pytest.fixture
def readable_describe(monkeypatch):
    from semantica_dataagent import migration_category_state as lifecycle
    from semantica_dataagent import project_context

    monkeypatch.setattr(project_context, "read_generation", lambda *_: "default")
    monkeypatch.setattr(
        lifecycle,
        "read_policy",
        lambda project, category, **_: lifecycle.ReadDecision(
            project.generation, "hybrid", True, "non_exclusive", None
        ),
    )


@pytest.mark.usefixtures("readable_describe")
def test_neo4j_connect_failure_is_unavailable_through_registered_tool(
    unavailable_port, monkeypatch
):
    from semantica_dataagent import knowledge
    from semantica_dataagent.app import create_mcp

    monkeypatch.setattr(
        knowledge.project_context, "generation_is_readable", lambda *_: True
    )

    monkeypatch.setattr(knowledge, "settings", lambda: storage_values(unavailable_port))
    result = call_registered(create_mcp(), "describe_tables", {"names": []})

    assert result.isError
    assert result.structuredContent["code"] == "unavailable"
    assert result.structuredContent["retryable"] is True
    assert "private" not in json.dumps(result.model_dump())


@pytest.mark.usefixtures("readable_describe")
def test_neo4j_query_disconnect_is_unavailable_through_registered_tool(monkeypatch):
    from semantica_dataagent import knowledge
    from semantica_dataagent.app import create_mcp
    from semantica_dataagent.storage_errors import StorageUnavailable

    class DisconnectedDriver:
        def verify_connectivity(self):
            return False

    class DisconnectedGraph:
        _store_backend = type("Backend", (), {"_driver": DisconnectedDriver()})()

        def execute_query(self, query, parameters):
            raise ProcessingError("Query execution failed: connection lost")

    values = storage_values(1)
    monkeypatch.setattr(knowledge, "settings", lambda: values)
    monkeypatch.setattr(knowledge, "read_graph", lambda _: DisconnectedGraph())
    result = call_registered(create_mcp(), "describe_tables", {"names": []})

    assert result.isError
    assert result.structuredContent["code"] == "unavailable"
    assert result.structuredContent["retryable"] is True
    assert "private" not in json.dumps(result.model_dump())

    with pytest.raises(StorageUnavailable) as caught:
        knowledge.execute(DisconnectedGraph(), "RETURN 1", {})
    assert caught.value.__cause__ is not None


@pytest.mark.usefixtures("readable_describe")
def test_neo4j_query_error_with_live_connection_is_internal_error(monkeypatch):
    from semantica_dataagent import knowledge
    from semantica_dataagent.app import create_mcp

    class LiveDriver:
        def verify_connectivity(self):
            return True

    class InvalidQueryGraph:
        _store_backend = type("Backend", (), {"_driver": LiveDriver()})()

        def execute_query(self, query, parameters):
            raise ProcessingError("Query execution failed: invalid parameter")

    values = storage_values(1)
    monkeypatch.setattr(knowledge, "settings", lambda: values)
    monkeypatch.setattr(knowledge, "read_graph", lambda _: InvalidQueryGraph())
    result = call_registered(create_mcp(), "describe_tables", {"names": []})

    assert result.isError
    assert result.structuredContent["code"] == "internal_error"
    assert result.structuredContent["retryable"] is False
    assert "private" not in json.dumps(result.model_dump())

    with pytest.raises(ProcessingError):
        knowledge.execute(InvalidQueryGraph(), "RETURN 1", {})


@pytest.mark.usefixtures("readable_search")
def test_milvus_connect_failure_is_unavailable_through_registered_tool(
    unavailable_port, monkeypatch
):
    from semantica_dataagent import knowledge
    from semantica_dataagent.app import create_mcp
    from semantica_dataagent.storage_errors import StorageUnavailable

    values = storage_values(unavailable_port)
    monkeypatch.setattr(knowledge, "settings", lambda: values)
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(knowledge, "execute", lambda *_: [])
    monkeypatch.setattr(
        knowledge, "embed", lambda _values, texts: [[0.0, 1.0] for _ in texts]
    )

    with pytest.raises(StorageUnavailable) as caught:
        knowledge.read_vectors(values)
    assert caught.value.__cause__ is not None

    result = call_registered(
        create_mcp(),
        "search_knowledge",
        {"query": "orders", "scope": "all", "top_k": 1},
    )
    assert result.isError
    assert result.structuredContent["code"] == "unavailable"
    assert result.structuredContent["retryable"] is True
    assert "private" not in json.dumps(result.model_dump())


@pytest.mark.usefixtures("readable_search")
def test_milvus_timeout_is_unavailable_through_registered_tool(monkeypatch):
    from semantica_dataagent import knowledge
    from semantica_dataagent.app import create_mcp

    class TimedOutVectors:
        def search(self, **kwargs):
            try:
                raise TimeoutError("private timeout")
            except TimeoutError as exc:
                raise MilvusException(message="deadline exceeded") from exc

    monkeypatch.setattr(knowledge, "settings", lambda: storage_values(1))
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(knowledge, "execute", lambda *_: [])
    monkeypatch.setattr(
        knowledge, "embed", lambda _values, texts: [[0.0, 1.0] for _ in texts]
    )
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: TimedOutVectors())
    result = call_registered(
        create_mcp(),
        "search_knowledge",
        {"query": "orders", "scope": "all", "top_k": 1},
    )

    assert result.isError
    assert result.structuredContent["code"] == "unavailable"
    assert result.structuredContent["retryable"] is True
    assert "private" not in json.dumps(result.model_dump())


@pytest.mark.usefixtures("readable_search")
def test_milvus_non_connectivity_failure_is_internal_error(monkeypatch):
    from semantica_dataagent import knowledge
    from semantica_dataagent.app import create_mcp

    class InvalidQueryVectors:
        def search(self, **kwargs):
            raise MilvusException(message="private invalid query")

    monkeypatch.setattr(knowledge, "settings", lambda: storage_values(1))
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())
    monkeypatch.setattr(knowledge, "execute", lambda *_: [])
    monkeypatch.setattr(
        knowledge, "embed", lambda _values, texts: [[0.0, 1.0] for _ in texts]
    )
    monkeypatch.setattr(knowledge, "read_vectors", lambda _: InvalidQueryVectors())
    result = call_registered(
        create_mcp(),
        "search_knowledge",
        {"query": "orders", "scope": "all", "top_k": 1},
    )

    assert result.isError
    assert result.structuredContent["code"] == "internal_error"
    assert result.structuredContent["retryable"] is False
    assert "private" not in json.dumps(result.model_dump())


def test_read_vectors_collection_error_is_not_unavailable(monkeypatch):
    from semantica_dataagent import knowledge

    class MissingCollectionClient:
        def __init__(self, uri):
            self.uri = uri

        def load_collection(self, name):
            raise CollectionNotExistException(message="private collection")

        def close(self):
            pass

    monkeypatch.setattr(knowledge, "MilvusClient", MissingCollectionClient)
    values = storage_values(7)
    values["knowledge_generation"] = "regression"

    with pytest.raises(CollectionNotExistException):
        knowledge.read_vectors(values)


def test_search_argument_errors_remain_invalid_input():
    from semantica_dataagent.app import create_mcp

    result = call_registered(
        create_mcp(),
        "search_knowledge",
        {"query": "orders", "scope": "all", "top_k": 0},
    )

    assert result.isError
    assert result.structuredContent["code"] == "invalid_input"
    assert result.structuredContent["retryable"] is False


def test_unclassified_tools_are_listed_and_callable_on_generic_servers():
    async def run():
        server = FastMCP("test")

        @server.tool()
        def dynamic_probe() -> str:
            return "ok"

        install_contract(server)
        async with create_connected_server_and_client_session(server) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            result = await client.call_tool("dynamic_probe", {})
        assert "dynamic_probe" in names
        assert not result.isError

    asyncio.run(run())


def test_sync_tools_offload_to_worker_thread_without_blocking_event_loop(
    initialized_app_db,
):
    import threading

    from fastapi.security import HTTPAuthorizationCredentials
    from semantica_dataagent.auth import current_requester
    from semantica_dataagent.db import Project, sessions
    from semantica_dataagent.mcp_context import (
        bind_mcp_context,
        current_conversation_id,
        current_project_id,
    )
    from semantica_dataagent.permissions import sync_preset_roles

    requester = current_requester(
        HTTPAuthorizationCredentials(scheme="bearer", credentials=initialized_app_db)
    )
    with sessions().begin() as db:
        sync_preset_roles(db)
        db.add(Project(id="worker", name="Worker", type="warehouse", status="active"))

    async def run():
        main_thread_id = threading.get_ident()
        loop = asyncio.get_running_loop()
        worker_started = asyncio.Event()
        release_worker = threading.Event()
        observed: dict[str, object] = {}
        finish_order: list[str] = []

        server = FastMCP("test")

        @server.tool()
        def blocking_tool(label: str) -> dict:
            observed["thread_id"] = threading.get_ident()
            observed["project_id"] = current_project_id()
            observed["conversation_id"] = current_conversation_id()
            loop.call_soon_threadsafe(worker_started.set)
            assert release_worker.wait(timeout=2.0), "timed out waiting for release"
            finish_order.append("tool")
            return {"label": label}

        install_contract(server)
        server.get_context = lambda: None
        handler = server._mcp_server.request_handlers[CallToolRequest]

        async def call_blocking():
            try:
                with bind_mcp_context(
                    requester,
                    conversation_id="conv-ctx",
                    project_id="worker",
                ):
                    return (
                        await handler(
                            CallToolRequest(
                                method="tools/call",
                                params=CallToolRequestParams(
                                    name="blocking_tool", arguments={"label": "ok"}
                                ),
                            )
                        )
                    ).root
            finally:
                release_worker.set()

        async def unrelated_coroutine():
            try:
                await asyncio.wait_for(worker_started.wait(), timeout=2.0)
                finish_order.append("concurrent")
            finally:
                release_worker.set()

        result, _ = await asyncio.gather(call_blocking(), unrelated_coroutine())
        assert not result.isError, result.structuredContent
        assert result.structuredContent == {"label": "ok"}
        assert observed["thread_id"] != main_thread_id
        assert observed["project_id"] == "worker"
        assert observed["conversation_id"] == "conv-ctx"
        assert finish_order == ["concurrent", "tool"]

    asyncio.run(run())


def test_describe_tables_cursor_explains_parameter_mismatch():
    server = FastMCP("test")

    @server.tool()
    def describe_tables(names: list[str]) -> list[str]:
        return [f"{names[0]}_{index}" for index in range(30)]

    install_contract(server)
    args = {"names": ["orders"]}
    first = call_registered(server, "describe_tables", args)
    cursor = first.structuredContent["next_cursor"]
    second = call_registered(server, "describe_tables", {**args, "cursor": cursor})
    assert second.structuredContent["result"] == [f"orders_{i}" for i in range(25, 30)]

    changed = {"names": ["customers"]}
    error = call_registered(server, "describe_tables", {**changed, "cursor": cursor})
    assert error.isError
    assert error.structuredContent["code"] == "invalid_input"
    assert (
        error.structuredContent["message"]
        == "cursor 与当前参数不一致，请去掉 cursor 重新调用"
    )
    assert error.structuredContent["retryable"] is False
    assert not call_registered(server, "describe_tables", changed).isError
    invalid = call_registered(server, "describe_tables", {**args, "cursor": "invalid"})
    assert invalid.structuredContent["message"] == "Invalid tool arguments or cursor"
