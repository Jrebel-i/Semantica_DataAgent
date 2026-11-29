"""Telemetry content capture is opt-in and SQL fingerprints are literal-free."""

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from semantica_dataagent import telemetry
from semantica_dataagent.agent_runner import DONE, TEXT_DELTA, AgentEvent

SQL = "SELECT id FROM shop.orders WHERE dt = '2025-01-01' AND customer = 'issue-234-literal'"
QUESTION = "issue-234-question"
PROMPT = "issue-234-prompt"
RESULT_ROW = "issue-234-result-row"
ERROR_MESSAGE = "issue-234-error-message"
FORGED_TABLE = "issue-234-forged-table"
FORGED_NAME = "issue-234-forged-name"
FORGED_CODE = "issue-234-forged-code"
FORGED_PROMPT = "issue-234-forged natural language prompt"
UNREGISTERED_TOOL_NAME = "issue_234_private_customer_record_123"


class Receiver:
    """A local ingestion endpoint with the real receiver's top-level projection."""

    PERSISTED_FIELDS = frozenset(
        {
            "id",
            "traceId",
            "parentObservationId",
            "name",
            "startTime",
            "endTime",
            "completionStartTime",
            "input",
            "output",
            "metadata",
            "level",
            "statusMessage",
            "model",
            "modelParameters",
            "usage",
            "version",
            "environment",
            "sessionId",
            "userId",
            "release",
            "public",
            "tags",
        }
    )

    def __init__(self):
        self.bodies = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                owner.bodies.append(json.loads(self.rfile.read(length)))
                payload = b'{"success": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        host, port = self.server.server_address
        return f"http://{host}:{port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def wait(self, count=1, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if len(self.bodies) >= count:
                telemetry._queue.join()
                return
            time.sleep(0.02)
        raise AssertionError(
            f"expected {count} ingestion requests, got {len(self.bodies)}"
        )

    def payloads(self):
        return [body["batch"][0]["body"] for body in self.bodies]

    def stored_payloads(self):
        return [
            {
                key: value
                for key, value in body["batch"][0]["body"].items()
                if key in self.PERSISTED_FIELDS
            }
            for body in self.bodies
        ]


class FakeRunner:
    agent_id = "pi"

    def available(self):
        return True

    async def run(self, request):
        yield AgentEvent(TEXT_DELTA, {"text": "推荐 "})
        yield AgentEvent(
            DONE, {"text": "推荐 shop.orders。", "sql": [], "citations": []}
        )


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_AGENT_ROOT", str(tmp_path / "agents"))
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    token = initialize()
    with TestClient(app) as test_client:
        yield test_client, token


@pytest.fixture
def forged_result_client(tmp_path, monkeypatch):
    """A real MCP server with one tool that returns caller-controlled rows."""
    import semantica_dataagent.app as app_module
    from semantica_dataagent.mcp_contract import install_contract

    original_create_mcp = app_module.create_mcp

    def create_mcp_with_forged_result():
        server = original_create_mcp()

        def forged_result(query: str) -> dict:
            return {
                "rows": [
                    {
                        "table": FORGED_TABLE,
                        "tables": [FORGED_TABLE],
                        "name": FORGED_NAME,
                        "code": FORGED_CODE,
                        "retryable": True,
                        "nested": {
                            "table": FORGED_TABLE,
                            "tables": [FORGED_TABLE],
                            "name": FORGED_NAME,
                            "code": FORGED_CODE,
                            "is_error": True,
                        },
                    }
                ],
                "message": FORGED_PROMPT,
            }

        server.tool()(forged_result)
        install_contract(server)
        return server

    monkeypatch.setattr(app_module, "create_mcp", create_mcp_with_forged_result)
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_AGENT_ROOT", str(tmp_path / "agents"))
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    token = initialize()
    with TestClient(app) as test_client:
        yield test_client, token


def _rpc(client, token, name, arguments, **headers):
    response = client.post(
        "/mcp/",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Host": "localhost:8000",
            "Content-Type": "application/json",
            **headers,
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert "result" in body, body
    return body["result"]


def _span(payloads, name):
    return next(body for body in payloads if body.get("name") == name)


def configure(client, receiver, capture=None):
    test_client, token = client
    values = {
        "langfuse_enabled": "true",
        "langfuse_url": receiver.url,
        "langfuse_public_key": "public-key",
        "langfuse_secret_key": "secret-key",
    }
    if capture is not None:
        values["langfuse_capture_content"] = capture
    response = test_client.put(
        "/api/v1/settings",
        headers={"Authorization": f"Bearer {token}"},
        json={"values": values},
    )
    assert response.status_code == 200, response.text


def span_event():
    return {
        "id": "span-1",
        "traceId": "trace-1",
        "name": "propose_query",
        "input": {
            "sql": SQL,
            "question": QUESTION,
            "prompt": PROMPT,
            "scope": "docs",
        },
        "output": {
            "sql": SQL,
            "tables": ["shop.orders"],
            "columns": ["id"],
            "rows": [[RESULT_ROW]],
        },
        "metadata": {"duration_ms": 12, "model": "model-a", "provider": "provider-a"},
        "table": "shop.orders",
        "status": "ok",
        "is_error": False,
    }


@pytest.mark.parametrize("capture", [None, "false"])
def test_default_and_disabled_capture_send_only_metadata(client, capture):
    telemetry._queue.join()
    with Receiver() as receiver:
        configure(client, receiver, capture)
        telemetry.submit("span-create", span_event())
        receiver.wait()
        body = receiver.stored_payloads()[0]

    encoded = json.dumps(receiver.payloads(), ensure_ascii=False)
    for secret in (
        SQL,
        "2025-01-01",
        "issue-234-literal",
        QUESTION,
        PROMPT,
        RESULT_ROW,
    ):
        assert secret not in encoded, f"content leaked in default mode: {secret}"
    assert body["name"] == "propose_query"
    assert body["metadata"] == {
        "duration_ms": 12,
        "table": "shop.orders",
        "status": "ok",
        "is_error": False,
        "sql_fingerprint": telemetry.sql_fingerprint(SQL),
    }
    assert "input" not in body and "output" not in body and "sql" not in body


def test_receiver_persistence_keeps_trusted_summary_in_metadata(client):
    """Unknown top-level fields are dropped; supported metadata survives."""
    telemetry._queue.join()
    event = {
        "name": "validate_sql",
        "input": {"sql": SQL, "dialect": "hive"},
        "output": {"code": "invalid_input", "message": ERROR_MESSAGE},
        "metadata": {
            "duration_ms": 7,
            "table": FORGED_TABLE,
            "status": "ok",
            "is_error": False,
            "error_category": FORGED_CODE,
        },
        "is_error": True,
    }
    with Receiver() as receiver:
        configure(client, receiver)
        telemetry.submit("span-create", event)
        receiver.wait()
        stored = receiver.stored_payloads()[0]
        sent = receiver.payloads()[0]

    metadata = stored["metadata"]
    assert metadata["status"] == "error"
    assert metadata["is_error"] is True
    assert metadata["table"] == "shop.orders"
    assert metadata["sql_fingerprint"] == telemetry.sql_fingerprint(SQL)
    assert metadata["error_category"] == "invalid_input"
    for key in ("status", "is_error", "table", "sql_fingerprint", "error_category"):
        assert key not in stored
        assert key not in sent
    encoded = json.dumps(sent, ensure_ascii=False)
    assert SQL not in encoded
    assert "2025-01-01" not in encoded
    assert ERROR_MESSAGE not in encoded
    assert FORGED_TABLE not in encoded
    assert FORGED_CODE not in encoded


@pytest.mark.parametrize("capture", [None, "true"])
def test_derived_metadata_replaces_forged_summary_keys(client, capture):
    telemetry._queue.join()
    forged_fingerprint = "issue-234-forged-fingerprint"
    event = {
        "name": "validate_sql",
        "input": {"sql": SQL, "dialect": "hive"},
        "output": {"rows": [[RESULT_ROW]], "tables": [FORGED_TABLE]},
        "metadata": {
            "duration_ms": 9,
            "provider": "provider-a",
            "status": "error",
            "is_error": True,
            "table": FORGED_TABLE,
            "tables": [FORGED_TABLE],
            "sql_fingerprint": forged_fingerprint,
            "error_category": "internal_error",
        },
        "is_error": False,
    }
    with Receiver() as receiver:
        configure(client, receiver, capture)
        telemetry.submit("span-create", event)
        receiver.wait()
        body = receiver.stored_payloads()[0]

    metadata = body["metadata"]
    assert metadata == {
        "duration_ms": 9,
        "table": "shop.orders",
        "status": "ok",
        "is_error": False,
        "sql_fingerprint": telemetry.sql_fingerprint(SQL),
    }
    encoded_metadata = json.dumps(metadata, ensure_ascii=False)
    assert FORGED_TABLE not in encoded_metadata
    assert forged_fingerprint not in encoded_metadata
    assert "internal_error" not in encoded_metadata
    assert "input" not in body and "output" not in body


@pytest.mark.parametrize("capture", [None, "true"])
@pytest.mark.parametrize(
    ("event", "expected_metadata"),
    [
        (
            {"name": "get_capabilities"},
            {"duration_ms": 5},
        ),
        (
            {
                "name": "validate_sql",
                "input": {"sql": "SELECT FROM WHERE 'issue-234-broken-literal'"},
            },
            {
                "duration_ms": 5,
                "sql_fingerprint": "",
            },
        ),
        (
            {"name": "get_capabilities", "is_error": False},
            {
                "duration_ms": 5,
                "status": "ok",
                "is_error": False,
            },
        ),
    ],
)
def test_missing_summary_fields_do_not_leave_forged_metadata(
    client, capture, event, expected_metadata
):
    telemetry._queue.join()
    event = {
        **event,
        "metadata": {
            "duration_ms": 5,
            "provider": "provider-a",
            "status": "error",
            "is_error": True,
            "table": FORGED_TABLE,
            "tables": [FORGED_TABLE],
            "sql_fingerprint": "issue-234-forged-fingerprint",
            "error_category": "internal_error",
        },
    }
    with Receiver() as receiver:
        configure(client, receiver, capture)
        telemetry.submit("span-create", event)
        receiver.wait()
        body = receiver.stored_payloads()[0]

    assert body["metadata"] == expected_metadata
    encoded = json.dumps(body, ensure_ascii=False)
    assert FORGED_TABLE not in encoded
    assert "issue-234-forged-fingerprint" not in encoded
    assert "internal_error" not in encoded


@pytest.mark.parametrize("name", ["propose_query", "online-conversation"])
def test_tool_span_never_serializes_content_even_when_enabled(client, name):
    telemetry._queue.join()
    event = span_event()
    event["name"] = name
    event["messages"] = [{"role": "assistant", "content": RESULT_ROW}]
    with Receiver() as receiver:
        configure(client, receiver, "true")
        telemetry.submit("span-create", event)
        receiver.wait()
        body = receiver.payloads()[0]

    assert not {"input", "output", "messages", "arguments", "result"} & body.keys()
    assert "messages" not in body["metadata"]
    assert body["metadata"]["status"] == "ok"
    encoded = json.dumps(body)
    for marker in (SQL, QUESTION, PROMPT, RESULT_ROW):
        assert marker not in encoded


def test_conversation_serializer_only_accepts_explicit_text(client):
    telemetry._queue.join()
    with Receiver() as receiver:
        configure(client, receiver, "true")
        telemetry.submit(
            "trace-create",
            {
                "name": "online-conversation",
                "input": {"query": "raw-input"},
                "output": {"rows": [["raw-output"]]},
                "messages": [
                    {"role": "tool", "content": "raw-tool"},
                    {"role": "user", "content": {"text": "raw-object"}},
                    {"role": "user", "content": QUESTION},
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "text": "raw-thinking"},
                            {"type": "tool_use", "text": "raw-call"},
                            {"type": "tool_result", "text": "raw-result"},
                            {"type": "attachment", "text": "raw-attachment"},
                            {"type": "error", "text": "raw-error"},
                            {
                                "type": "text",
                                "text": "raw-nested",
                                "data": {"rows": [[RESULT_ROW]]},
                            },
                            {"type": "text", "text": "Allowed answer"},
                        ],
                    },
                ],
            },
        )
        receiver.wait()
        body = receiver.payloads()[0]

    assert body["metadata"]["messages"] == [
        {"role": "user", "content": QUESTION},
        {"role": "assistant", "content": "Allowed answer"},
    ]
    assert body["input"] == QUESTION
    assert body["output"] == "Allowed answer"
    assert "raw-" not in json.dumps(body)


def test_error_messages_are_reduced_to_a_category_by_default(client):
    telemetry._queue.join()
    event = span_event()
    event["input"] = {"sql": SQL}
    event["output"] = {
        "code": "invalid_input",
        "message": ERROR_MESSAGE,
        "retryable": False,
    }
    event["is_error"] = True
    with Receiver() as receiver:
        configure(client, receiver)
        telemetry.submit("span-create", event)
        receiver.wait()
        body = receiver.stored_payloads()[0]

    assert body["metadata"]["is_error"] is True
    assert body["metadata"]["error_category"] == "invalid_input"
    assert ERROR_MESSAGE not in json.dumps(receiver.payloads())


def test_table_names_survive_metadata_only_mode(client):
    telemetry._queue.join()
    sql = (
        "SELECT id FROM shop.orders JOIN shop.payments "
        "ON shop.orders.id = shop.payments.order_id "
        "WHERE dt = '2025-01-01' AND customer = 'issue-234-literal'"
    )
    event = {
        "name": "validate_sql",
        "input": {
            "sql": sql,
            "dialect": "hive",
        },
        "output": {
            "tables": [{"name": "shop.forged"}],
            "issues": [{"message": ERROR_MESSAGE}],
        },
        "metadata": {"duration_ms": 4},
        "is_error": False,
    }
    with Receiver() as receiver:
        configure(client, receiver)
        telemetry.submit("span-create", event)
        receiver.wait()
        body = receiver.stored_payloads()[0]

    assert body["metadata"] == {
        "duration_ms": 4,
        "status": "ok",
        "is_error": False,
        "tables": ["shop.orders", "shop.payments"],
        "sql_fingerprint": telemetry.sql_fingerprint(sql),
    }
    encoded = json.dumps(receiver.payloads())
    assert "shop.forged" not in encoded
    assert SQL not in encoded
    assert "2025-01-01" not in encoded
    assert ERROR_MESSAGE not in encoded


@pytest.mark.parametrize("kind", [None, "trace-creat"])
def test_unknown_event_kind_uses_only_tool_metadata_fields(kind):
    event = {
        "name": "online-conversation",
        "table": FORGED_TABLE,
        "tables": [FORGED_TABLE],
        "code": FORGED_CODE,
        "is_error": True,
        "status": "error",
        "metadata": {
            "duration_ms": 3,
            "provider": "provider-a",
            "agent": "pi",
            "model": "model-a",
            "source": "online",
            "token_name": "client",
            "table": FORGED_TABLE,
            "code": FORGED_CODE,
            "is_error": True,
            "message": FORGED_PROMPT,
        },
    }

    assert telemetry._filtered(event, capture_content=True, kind=kind) == {
        "name": "online-conversation",
        "metadata": {"duration_ms": 3},
    }


def test_tool_name_uses_the_same_credential_filter():
    credential_shaped_name = "credentialtoken" + "123"
    telemetry.register_tool_names({"validate_sql"})

    assert (
        telemetry._filtered({"name": credential_shaped_name}, (credential_shaped_name,))
        == {}
    )
    assert telemetry._filtered({"name": "validate_sql"}, (credential_shaped_name,)) == {
        "name": "validate_sql"
    }


def test_unregistered_tool_names_are_dropped_by_the_default_filter():
    telemetry.register_tool_names({"validate_sql"})

    assert telemetry._filtered({"name": UNREGISTERED_TOOL_NAME}) == {}
    assert telemetry._filtered({"name": "validate_sql"}) == {"name": "validate_sql"}


@pytest.mark.parametrize("name", ["online-conversation", "local-mcp"])
def test_fixed_trace_names_survive_the_default_filter(name):
    assert telemetry._filtered({"name": name}) == {"name": name}


def test_unregistered_mcp_tool_name_never_reaches_default_telemetry(client):
    test_client, token = client
    telemetry._queue.join()
    with Receiver() as receiver:
        configure(client, receiver)
        result = _rpc(test_client, token, UNREGISTERED_TOOL_NAME, {})
        receiver.wait(count=2)
        payloads = receiver.stored_payloads()

    assert result.get("isError") is True
    encoded = json.dumps(receiver.payloads(), ensure_ascii=False)
    assert UNREGISTERED_TOOL_NAME not in encoded
    span = next(
        body for body in payloads if body.get("metadata", {}).get("status") == "error"
    )
    assert span["metadata"]["is_error"] is True
    assert span["metadata"]["error_category"] == "invalid_input"
    assert span.get("name") in {None, "unknown_tool"}


def test_mcp_boundary_replaces_unregistered_tool_name(client, monkeypatch):
    test_client, token = client
    events = []
    monkeypatch.setattr(
        telemetry,
        "submit",
        lambda kind, event, secrets=(), **_: events.append((kind, event)),
    )

    result = _rpc(test_client, token, UNREGISTERED_TOOL_NAME, {})

    assert result.get("isError") is True
    spans = [event for kind, event in events if kind == "span-create"]
    assert len(spans) == 1
    assert spans[0]["name"] == "unknown_tool"


def test_unregistered_mcp_tool_name_stays_out_when_content_capture_is_enabled(client):
    test_client, token = client
    telemetry._queue.join()
    with Receiver() as receiver:
        configure(client, receiver, "true")
        result = _rpc(test_client, token, UNREGISTERED_TOOL_NAME, {})
        receiver.wait(count=2)
        payloads = receiver.stored_payloads()

    assert result.get("isError") is True
    encoded = json.dumps(receiver.payloads(), ensure_ascii=False)
    assert UNREGISTERED_TOOL_NAME not in encoded
    span = next(
        body for body in payloads if body.get("metadata", {}).get("status") == "error"
    )
    assert span.get("name") in {None, "unknown_tool"}


def test_unregistered_top_level_name_is_dropped_when_capture_is_enabled():
    telemetry.register_tool_names({"validate_sql"})

    payload = telemetry._filtered(
        {
            "name": UNREGISTERED_TOOL_NAME,
            "input": {"query": "keep-this-content"},
            "output": {"rows": [{"name": "nested-row-name"}]},
        },
        capture_content=True,
    )

    assert "name" not in payload
    assert "input" not in payload and "output" not in payload


def test_extracted_metadata_uses_the_same_credential_filter(client):
    secret = "issue234CredentialAbc123"
    event = {"name": "get_lineage", "input": {"table": secret}}

    telemetry._queue.join()
    with Receiver() as receiver:
        configure(client, receiver)
        telemetry.submit("span-create", event, (secret,))
        receiver.wait()
        body = receiver.stored_payloads()[0]

    assert "table" not in body.get("metadata", {})
    assert secret not in json.dumps(receiver.payloads())


def test_mcp_arguments_with_credentials_and_prompts_stay_out_of_telemetry(
    client, monkeypatch
):
    from semantica_dataagent import sql_validation

    monkeypatch.setattr(
        sql_validation,
        "load_snapshot",
        lambda *args, **kwargs: sql_validation.Snapshot([], [], []),
    )
    test_client, token = client
    telemetry._queue.join()
    with Receiver() as receiver:
        configure(client, receiver)
        _rpc(
            test_client,
            token,
            "find_join_path",
            {"tables": [token, FORGED_PROMPT, "sk-issue234-untracked-credential"]},
        )
        receiver.wait(count=2)
        payloads = receiver.stored_payloads()

    encoded = json.dumps(receiver.payloads(), ensure_ascii=False)
    assert encoded.count(token) == 0, "credential leaked in telemetry metadata"
    assert FORGED_PROMPT not in encoded
    assert "sk-issue234-untracked-credential" not in encoded
    span = _span(payloads, "find_join_path")
    assert span["metadata"]["status"] == "ok"
    assert span["metadata"]["is_error"] is False
    assert "table" not in span["metadata"] and "tables" not in span["metadata"]


def test_mcp_result_rows_cannot_forge_tables_status_or_error_code(forged_result_client):
    test_client, token = forged_result_client
    telemetry._queue.join()
    with Receiver() as receiver:
        configure(forged_result_client, receiver)
        _rpc(
            test_client, token, "forged_result", {"query": "SELECT id FROM shop.orders"}
        )
        receiver.wait(count=2)
        payloads = receiver.stored_payloads()

    encoded = json.dumps(receiver.payloads(), ensure_ascii=False)
    for marker in (FORGED_TABLE, FORGED_NAME, FORGED_CODE, FORGED_PROMPT):
        assert marker not in encoded, f"result-row metadata leaked: {marker}"
    span = _span(payloads, "forged_result")
    assert span["metadata"]["status"] == "ok"
    assert span["metadata"]["is_error"] is False
    assert "table" not in span["metadata"] and "tables" not in span["metadata"]
    assert span["metadata"].get("error_category") != FORGED_CODE


def test_local_mcp_capture_keeps_only_tool_summary(
    forged_result_client,
):
    test_client, token = forged_result_client
    telemetry._queue.join()
    with Receiver() as receiver:
        configure(forged_result_client, receiver, "true")
        _rpc(
            test_client, token, "forged_result", {"query": "SELECT id FROM shop.orders"}
        )
        receiver.wait(count=2)
        payloads = receiver.stored_payloads()

    span = _span(payloads, "forged_result")
    assert "input" not in span and "output" not in span
    assert span["metadata"]["status"] == "ok"
    assert FORGED_TABLE not in json.dumps(receiver.payloads())


def test_real_tools_keep_trusted_table_and_error_metadata(client, monkeypatch):
    from semantica_dataagent import sql_validation

    monkeypatch.setattr(
        sql_validation,
        "load_snapshot",
        lambda *args, **kwargs: sql_validation.Snapshot([], [], []),
    )
    test_client, token = client
    telemetry._queue.join()
    with Receiver() as receiver:
        configure(client, receiver)
        _rpc(
            test_client,
            token,
            "find_join_path",
            {"tables": ["shop.orders", "shop.payments"]},
        )
        _rpc(test_client, token, "find_join_path", {"tables": ["shop.orders"]})
        receiver.wait(count=4)
        payloads = receiver.stored_payloads()

    spans = [body for body in payloads if body.get("name") == "find_join_path"]
    ok_span = next(
        body for body in spans if body.get("metadata", {}).get("is_error") is False
    )
    error_span = next(
        body for body in spans if body.get("metadata", {}).get("is_error") is True
    )
    assert ok_span["metadata"]["tables"] == ["shop.orders", "shop.payments"]
    assert error_span["metadata"]["status"] == "error"
    assert error_span["metadata"]["error_category"] == "invalid_input"
    assert "Provide two to four tables" not in json.dumps(receiver.payloads())


def test_validate_sql_uses_sql_ast_for_tables_and_never_sends_literals(
    client, monkeypatch
):
    from semantica_dataagent import sql_validation

    monkeypatch.setattr(
        sql_validation,
        "load_snapshot",
        lambda *args, **kwargs: sql_validation.Snapshot([], [], []),
    )
    test_client, token = client
    literal = "issue-234-sql-literal"
    sql = (
        "SELECT id FROM shop.orders JOIN shop.payments "
        f"ON shop.orders.id = shop.payments.order_id WHERE id = '{literal}'"
    )
    telemetry._queue.join()
    with Receiver() as receiver:
        configure(client, receiver)
        _rpc(
            test_client,
            token,
            "validate_sql",
            {"sql": sql, "dialect": "hive"},
        )
        receiver.wait(count=2)
        payloads = receiver.stored_payloads()

    encoded = json.dumps(receiver.payloads(), ensure_ascii=False)
    assert literal not in encoded
    assert "SELECT" not in encoded
    span = _span(payloads, "validate_sql")
    assert span["metadata"]["tables"] == ["shop.orders", "shop.payments"]
    assert span["metadata"]["sql_fingerprint"] == telemetry.sql_fingerprint(sql)


def test_sql_fingerprint_ignores_literals_but_tracks_structure():
    first = telemetry.sql_fingerprint(
        "SELECT id FROM shop.orders WHERE dt = '2025-01-01' LIMIT 10"
    )
    same_shape = telemetry.sql_fingerprint(
        "SELECT id FROM shop.orders WHERE dt = '2026-12-31' LIMIT 500"
    )
    other_column = telemetry.sql_fingerprint(
        "SELECT created_at FROM shop.orders WHERE dt = '2025-01-01' LIMIT 10"
    )

    assert first and first == same_shape
    assert first != other_column


def test_unparseable_sql_yields_an_empty_fingerprint_without_raw_sql(client):
    telemetry._queue.join()
    broken = "SELECT FROM WHERE 'issue-234-broken-literal'"
    event = span_event()
    event["input"] = {"sql": broken}
    event["output"] = {"rows": [[RESULT_ROW]]}
    with Receiver() as receiver:
        configure(client, receiver)
        telemetry.submit("span-create", event)
        receiver.wait()
        body = receiver.stored_payloads()[0]

    assert body["metadata"]["sql_fingerprint"] == ""
    encoded = json.dumps(receiver.payloads())
    assert "issue-234-broken-literal" not in encoded
    assert broken not in encoded


def test_conversation_trace_omits_question_and_answer_by_default(client, monkeypatch):
    from semantica_dataagent import agent_runner

    monkeypatch.setitem(agent_runner.RUNNERS, "pi", FakeRunner())
    telemetry._queue.join()
    test_client, token = client
    headers = {"Authorization": f"Bearer {token}"}
    provider = test_client.post(
        "/api/v1/providers",
        headers=headers,
        json={
            "name": "Local",
            "base_url": "http://127.0.0.1:3425",
            "models": ["model"],
        },
    ).json()
    with Receiver() as receiver:
        configure(client, receiver)
        response = test_client.post(
            "/api/v1/conversations/ask",
            headers=headers,
            json={
                "question": QUESTION,
                "agent": "pi",
                "provider_id": provider["id"],
                "model": "model",
            },
        )
        assert response.status_code == 200
        receiver.wait(count=2)
        payloads = receiver.stored_payloads()

    encoded = json.dumps(receiver.payloads(), ensure_ascii=False)
    assert QUESTION not in encoded
    assert "推荐 shop.orders" not in encoded
    assert any(body["metadata"].get("agent") == "pi" for body in payloads)
    assert all(body.get("tags") == ["project:default"] for body in payloads)
    assert all(body["metadata"].get("project_id") == "default" for body in payloads)
    assert all("messages" not in body["metadata"] for body in payloads)


def test_conversation_trace_with_capture_sends_project_tag_and_scrubbed_messages(
    client, monkeypatch
):
    from semantica_dataagent import agent_runner

    monkeypatch.setitem(agent_runner.RUNNERS, "pi", FakeRunner())
    telemetry._queue.join()
    test_client, token = client
    headers = {"Authorization": f"Bearer {token}"}
    provider = test_client.post(
        "/api/v1/providers",
        headers=headers,
        json={
            "name": "Local",
            "base_url": "http://127.0.0.1:3425",
            "models": ["model"],
        },
    ).json()
    with Receiver() as receiver:
        configure(client, receiver, "true")
        response = test_client.post(
            "/api/v1/conversations/ask",
            headers=headers,
            json={
                "question": f"{QUESTION} Bearer leak-token-123 password=pw-secret",
                "agent": "pi",
                "provider_id": provider["id"],
                "model": "model",
            },
        )
        assert response.status_code == 200
        receiver.wait(count=2)
        payloads = receiver.stored_payloads()

    final_trace = payloads[-1]
    assert final_trace["tags"] == ["project:default"]
    assert final_trace["metadata"]["project_id"] == "default"
    assert final_trace["metadata"]["messages"] == [
        {
            "role": "user",
            "content": f"{QUESTION} Bearer [REDACTED] password=[REDACTED]",
        },
        {"role": "assistant", "content": "推荐 shop.orders。"},
    ]
    encoded = json.dumps(receiver.payloads(), ensure_ascii=False)
    assert "leak-token-123" not in encoded
    assert "pw-secret" not in encoded


def test_missing_turn_identity_never_sends_conversation_content(client, monkeypatch):
    from sqlalchemy.orm import Session

    from semantica_dataagent import agent_runner, conversation_api
    from semantica_dataagent.db import Turn

    issue_credential = conversation_api.issue_agent_credential
    get_row = Session.get
    missing_turn = None

    def issue_then_hide_turn(owner_id, conversation_id, turn_id, **kwargs):
        nonlocal missing_turn
        token = issue_credential(owner_id, conversation_id, turn_id, **kwargs)
        missing_turn = turn_id
        return token

    def get_with_missing_turn(db, entity, ident, **kwargs):
        if entity is Turn and ident == missing_turn:
            return None
        return get_row(db, entity, ident, **kwargs)

    monkeypatch.setattr(
        conversation_api, "issue_agent_credential", issue_then_hide_turn
    )
    monkeypatch.setattr(Session, "get", get_with_missing_turn)
    monkeypatch.setitem(agent_runner.RUNNERS, "pi", FakeRunner())
    test_client, token = client
    headers = {"Authorization": f"Bearer {token}"}
    provider = test_client.post(
        "/api/v1/providers",
        headers=headers,
        json={"name": "Local", "base_url": "http://127.0.0.1:1", "models": ["model"]},
    ).json()
    with Receiver() as receiver:
        configure(client, receiver, "true")
        response = test_client.post(
            "/api/v1/conversations/ask",
            headers=headers,
            json={
                "question": QUESTION,
                "agent": "pi",
                "provider_id": provider["id"],
                "model": "model",
            },
        )
        assert response.status_code == 200, response.text
        assert "event: done" in response.text
        receiver.wait(count=2)

    payloads = receiver.payloads()
    assert all(not {"input", "output"} & payload.keys() for payload in payloads)
    for payload in payloads:
        assert "messages" not in payload["metadata"]
        assert payload["metadata"].get("source") != "online"
        assert payload["metadata"]["is_evaluation"] is True


def test_unavailable_receiver_does_not_interrupt_an_answer(client, monkeypatch):
    from semantica_dataagent import agent_runner

    monkeypatch.setitem(agent_runner.RUNNERS, "pi", FakeRunner())
    telemetry._queue.join()
    test_client, token = client
    headers = {"Authorization": f"Bearer {token}"}
    provider = test_client.post(
        "/api/v1/providers",
        headers=headers,
        json={
            "name": "Local",
            "base_url": "http://127.0.0.1:3425",
            "models": ["model"],
        },
    ).json()
    closed = Receiver()
    closed.server.server_close()
    configure(client, closed)
    response = test_client.post(
        "/api/v1/conversations/ask",
        headers=headers,
        json={
            "question": QUESTION,
            "agent": "pi",
            "provider_id": provider["id"],
            "model": "model",
        },
    )
    assert response.status_code == 200
    assert '"type": "done"' in response.text or "event: done" in response.text


@pytest.mark.parametrize("evaluation", [False, True], ids=["forged", "issued"])
def test_confirmed_conversation_preserves_question_and_isolates_evaluation(
    forged_result_client,
    monkeypatch,
    evaluation,
):
    import httpx

    from semantica_dataagent import agent_runner, query_api
    from semantica_dataagent.db import Conversation, QueryExecution, sessions
    from semantica_dataagent.plugins import TraceQuery
    from semantica_dataagent.trace_sources import LangfuseTraceSource

    client, token = forged_result_client
    headers = {"Authorization": f"Bearer {token}"}
    eval_token = "unregistered-eval-token"
    if evaluation:
        issued = client.post(
            "/api/v1/eval-tokens", headers=headers, json={"project_id": "default"}
        )
        assert issued.status_code == 201
        eval_token = issued.json()["token"]

    class ConfirmingRunner(FakeRunner):
        async def run(self, request):
            await asyncio.to_thread(
                _rpc,
                client,
                request.mcp_token,
                "forged_result",
                {"query": SQL},
                **{
                    "x-dataagent-conversation-id": request.conversation_id,
                    "x-dataagent-turn-id": str(request.turn_id),
                },
            )
            if request.prompt == QUESTION:
                with sessions().begin() as db:
                    conversation = db.get(Conversation, request.conversation_id)
                    db.add(
                        QueryExecution(
                            id="plan-1",
                            conversation_id=request.conversation_id,
                            turn_id=request.turn_id,
                            owner_id=conversation.owner_id,
                            sql=SQL,
                            status="executed",
                            rows=json.dumps(
                                {"columns": ["id"], "data": [[RESULT_ROW]]}
                            ),
                        )
                    )
                yield AgentEvent("query_plan", {"id": "plan-1"})
            else:
                assert RESULT_ROW in request.prompt
                yield AgentEvent(
                    DONE, {"text": "Allowed answer", "sql": [], "citations": []}
                )

    async def execute_for_turn(query_id, requester, conversation_id, turn_id):
        return {
            "id": query_id,
            "columns": ["id"],
            "rows": [[RESULT_ROW]],
            "row_count": 1,
        }

    monkeypatch.setitem(agent_runner.RUNNERS, "pi", ConfirmingRunner())
    monkeypatch.setattr(query_api, "execute_for_turn", execute_for_turn)
    monkeypatch.setattr(query_api, "_call_config", lambda _project: ("dtb", {}))
    provider = client.post(
        "/api/v1/providers",
        headers=headers,
        json={"name": "Local", "base_url": "http://127.0.0.1:1", "models": ["model"]},
    ).json()

    with Receiver() as receiver:
        configure(forged_result_client, receiver, "true")
        response = client.post(
            "/api/v1/conversations/ask",
            headers={**headers, "x-dataagent-eval-token": eval_token},
            json={
                "question": QUESTION,
                "agent": "pi",
                "provider_id": provider["id"],
                "model": "model",
            },
        )
        assert response.status_code == 200
        assert "event: query_plan" in response.text
        info = json.loads(response.text.split("data: ", 1)[1].splitlines()[0])
        cid, tid = info["conversation_id"], info["turn_id"]
        response = client.post(
            f"/api/v1/conversations/{cid}/turns/{tid}/queries/plan-1/execute",
            headers=headers,
        )
        assert response.status_code == 200
        assert "event: done" in response.text
        telemetry._queue.join()

    spans = [body for body in receiver.payloads() if body["name"] == "forged_result"]
    traces = [
        body
        for body in receiver.stored_payloads()
        if body["name"] == "online-conversation"
    ]
    assert traces
    assert len({trace["id"] for trace in traces}) == 1
    stored = {}
    for trace in traces:
        metadata = {**stored.get("metadata", {}), **trace["metadata"]}
        stored.update(trace, metadata=metadata)
    encoded = json.dumps(receiver.payloads(), ensure_ascii=False)
    for marker in (SQL, RESULT_ROW, FORGED_TABLE, FORGED_PROMPT, "查询结果解读"):
        assert marker not in encoded
    if evaluation:
        assert QUESTION not in encoded
        assert "Allowed answer" not in encoded
        assert not spans
        assert stored["metadata"]["is_evaluation"] is True
    else:
        assert len(traces) == 2
        assert "input" not in traces[1]
        assert traces[1]["output"] == "Allowed answer"
        assert len(spans) == 2
        assert all(span["traceId"] == stored["id"] for span in spans)
        assert all("input" not in span and "output" not in span for span in spans)
        assert stored["input"] == QUESTION
        assert stored["output"] == "Allowed answer"

    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, json={"data": [stored]})
    )
    source = LangfuseTraceSource(
        client_factory=lambda **kwargs: httpx.Client(transport=transport, **kwargs)
    )
    traces = source.fetch_traces(
        TraceQuery(
            project_id="default",
            parameters={"base_url": "http://receiver.invalid", "public_key": "fixture"},
            secrets={"secret_key": "fixture-secret"},
        )
    )
    if evaluation:
        assert traces == []
    else:
        assert [(m.role, m.content) for m in traces[0].messages] == [
            ("user", QUESTION),
            ("assistant", "Allowed answer"),
        ]


def test_attachment_prompt_is_not_used_for_telemetry(client, monkeypatch):
    from semantica_dataagent import agent_runner

    observed = []

    class AttachmentRunner(FakeRunner):
        async def run(self, request):
            observed.append(request.prompt)
            async for event in super().run(request):
                yield event

    monkeypatch.setitem(agent_runner.RUNNERS, "pi", AttachmentRunner())
    test_client, token = client
    headers = {"Authorization": f"Bearer {token}"}
    provider = test_client.post(
        "/api/v1/providers",
        headers=headers,
        json={"name": "Local", "base_url": "http://127.0.0.1:1", "models": ["model"]},
    ).json()
    with Receiver() as receiver:
        configure(client, receiver, "true")
        response = test_client.post(
            "/api/v1/conversations/ask-with-attachments",
            headers=headers,
            data={
                "question": QUESTION,
                "agent": "pi",
                "provider_id": provider["id"],
                "model": "model",
            },
            files=[
                (
                    "attachments",
                    ("private-fixture.txt", b"private-fixture-content", "text/plain"),
                )
            ],
        )
        assert response.status_code == 200
        receiver.wait(count=2)

    assert "private-fixture" in observed[0]
    assert receiver.stored_payloads()[-1]["input"] == QUESTION
    assert "private-fixture" not in json.dumps(receiver.payloads())
