"""Turn lifecycle over real HTTP and SQLite with a scripted runner."""

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from uuid import uuid4

import httpx
import pytest
import uvicorn
from cryptography.fernet import Fernet
from semantica_dataagent.agent_runner import DONE, ERROR, TEXT_DELTA, AgentEvent


class ScriptedRunner:
    agent_id = "pi"

    def __init__(self, agent_id):
        self.agent_id = agent_id
        self.started = Future()
        self.release = Future()
        self.closed = threading.Event()
        self.calls = 0

    def available(self):
        return True

    async def run(self, request):
        self.calls += 1
        if request.prompt == "fail":
            yield AgentEvent(ERROR, {"message": "scripted failure"})
            return
        if request.prompt == "await confirmation":
            yield AgentEvent("query_plan", {"id": "fixture-plan", "sql": "SELECT 1"})
            return
        if request.prompt == "hold" or request.prompt.startswith("查询已执行"):
            try:
                yield AgentEvent(TEXT_DELTA, {"text": "处理中"})
                self.started.set_result(request.turn_id)
                await asyncio.wrap_future(self.release)
            finally:
                await asyncio.sleep(0)
                self.closed.set()
        yield AgentEvent(DONE, {"text": "完整回答", "sql": [], "citations": []})


@contextmanager
def running_service(app, token):
    config = uvicorn.Config(app, host="127.0.0.1", port=0, timeout_graceful_shutdown=2)
    with config.bind_socket() as listener:
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        try:
            with httpx.Client(
                base_url=f"http://127.0.0.1:{listener.getsockname()[1]}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=5,
            ) as client:
                deadline = time.monotonic() + 10
                while (
                    not server.started
                    and thread.is_alive()
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.01)
                assert server.started
                yield client
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()


@pytest.fixture
def service(tmp_path, monkeypatch, request):
    from semantica_dataagent import agent_runner
    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_AGENT_ROOT", str(tmp_path / "agents"))
    monkeypatch.setenv("DATAAGENT_AGENT_MODE", "local")
    token = initialize()
    agent_id = getattr(request, "param", "pi")
    runner = ScriptedRunner(agent_id)
    monkeypatch.setitem(agent_runner.RUNNERS, agent_id, runner)

    with running_service(app, token) as client:
        provider = client.post(
            "/api/v1/providers",
            json={
                "name": "Scripted",
                "base_url": "http://127.0.0.1:1",
                "models": ["fixture"],
            },
        )
        provider.raise_for_status()
        yield (
            client,
            runner,
            {
                "agent": agent_id,
                "provider_id": provider.json()["id"],
                "model": "fixture",
            },
        )


def start_and_disconnect(client, runner, payload):
    with client.stream(
        "POST", "/api/v1/conversations/ask", json={**payload, "question": "hold"}
    ) as response:
        response.raise_for_status()
        data = next(
            line.removeprefix("data: ")
            for line in response.iter_lines()
            if line.startswith("data: ")
        )
        ids = json.loads(data)
        assert runner.started.result(timeout=3) == ids["turn_id"]
    return f"/api/v1/conversations/{ids['conversation_id']}", ids["turn_id"]


def test_disconnect_and_resume(service):
    client, runner, payload = service
    conversation, turn = start_and_disconnect(client, runner, payload)
    before = client.get(conversation).json()["turns"][0]
    assert before["status"] == "running"
    assert before["events"][-1]["type"] == TEXT_DELTA
    duplicate = client.post(
        "/api/v1/conversations/ask",
        json={
            **payload,
            "question": "hold",
            "conversation_id": conversation.rsplit("/", 1)[-1],
        },
    )
    assert duplicate.status_code == 409
    runner.release.set_result(None)
    replay = client.get(
        f"{conversation}/turns/{turn}/events",
        params={"after_seq": before["events"][-1]["seq"]},
    )
    assert replay.status_code == 200
    assert "完整回答" in replay.text
    assert TEXT_DELTA not in replay.text
    detail = client.get(conversation).json()
    assert [(item["status"], item["answer"]) for item in detail["turns"]] == [
        ("completed", "完整回答")
    ]
    assert runner.calls == 1


@pytest.mark.parametrize("service", ["pi", "claude", "codex"], indirect=True)
def test_cancel_waits_for_cleanup_and_allows_follow_up(service):
    client, runner, payload = service
    conversation, turn = start_and_disconnect(client, runner, payload)
    cancel_url = f"{conversation}/turns/{turn}/cancel"
    for _ in range(2):
        reply = client.post(cancel_url)
        assert reply.status_code == 200, reply.text
        assert reply.json() == {"status": "cancelled"}
        assert runner.closed.is_set()
    saved = client.get(conversation).json()["turns"][0]
    assert saved["finished_at"].endswith("Z")
    cancellations = [
        event["data"] for event in saved["events"] if event["type"] == "cancelled"
    ]
    assert len(cancellations) == 1
    assert cancellations[0]["reason"] == "user_cancelled"
    assert cancellations[0]["cancelled_by"]

    reply = client.post(
        "/api/v1/conversations/ask",
        json={
            **payload,
            "question": "follow up",
            "conversation_id": conversation.rsplit("/", 1)[-1],
        },
    )
    reply.raise_for_status()
    assert "完整回答" in reply.text
    saved = client.get(conversation).json()["turns"]
    assert [turn["status"] for turn in saved] == ["cancelled", "completed"]
    assert runner.calls == 2
    terminal_id = saved[-1]["id"]
    assert client.post(f"{conversation}/turns/{terminal_id}/cancel").json() == {
        "status": "completed"
    }


@pytest.mark.parametrize("agent_id", ["pi", "claude", "codex"])
def test_cancel_reaps_local_runner_process(service, tmp_path, monkeypatch, agent_id):
    from semantica_dataagent.agent_runner import RUNNERS
    from semantica_dataagent.claude_runner import ClaudeRunner
    from semantica_dataagent.codex_runner import CodexRunner
    from semantica_dataagent.pi_runner import PiRunner

    pid_file = tmp_path / "fixture.pid"
    binary = tmp_path / agent_id
    binary.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, subprocess, sys\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import signal; signal.pause()'])\n"
        "def stop(*args):\n"
        "    child.wait()\n"
        "    raise SystemExit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        f"Path({str(pid_file)!r}).write_text(f'{{os.getpid()}} {{child.pid}}')\n"
        "signal.pause()\n"
    )
    binary.chmod(0o700)
    runner_type = {"pi": PiRunner, "claude": ClaudeRunner, "codex": CodexRunner}[
        agent_id
    ]
    monkeypatch.setitem(RUNNERS, agent_id, runner_type(binary=str(binary)))

    client, _, payload = service
    with client.stream(
        "POST",
        "/api/v1/conversations/ask",
        json={**payload, "agent": agent_id, "question": "hold"},
    ) as response:
        response.raise_for_status()
        ids = json.loads(
            next(
                line[6:] for line in response.iter_lines() if line.startswith("data: ")
            )
        )
    deadline = time.monotonic() + 5
    while not (pid_file.exists() and pid_file.read_text()):
        assert time.monotonic() < deadline, client.get(
            f"/api/v1/conversations/{ids['conversation_id']}"
        ).json()
        time.sleep(0.01)
    pid, child_pid = map(int, pid_file.read_text().split())
    try:
        reply = client.post(
            f"/api/v1/conversations/{ids['conversation_id']}/turns/{ids['turn_id']}/cancel"
        )
        assert reply.json() == {"status": "cancelled"}
        for process in (pid, child_pid):
            with pytest.raises(ProcessLookupError):
                os.kill(process, 0)
    finally:
        # Release the fixture even when testing a broken cleanup path.
        try:
            os.kill(child_pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def test_preparation_failure_releases_conversation(service, monkeypatch):
    from semantica_dataagent import conversation_api

    client, runner, payload = service
    with monkeypatch.context() as fault:

        def fail(*args, **kwargs):
            raise OSError("fixture credential store unavailable")

        fault.setattr(conversation_api, "issue_agent_credential", fail)
        assert (
            client.post(
                "/api/v1/conversations/ask", json={**payload, "question": "prepare"}
            ).status_code
            == 500
        )
    (item,) = client.get("/api/v1/conversations").json()
    path = f"/api/v1/conversations/{item['id']}"
    assert client.get(path).json()["turns"][0]["status"] == "failed"
    assert runner.calls == 0
    client.post(
        "/api/v1/conversations/ask",
        json={**payload, "question": "finish", "conversation_id": item["id"]},
    ).raise_for_status()
    assert [turn["status"] for turn in client.get(path).json()["turns"]] == [
        "failed",
        "completed",
    ]


def test_history_and_share_keep_distinct_outcomes(service):
    client, runner, payload = service
    conversation, turn = start_and_disconnect(client, runner, payload)
    turn_url = f"{conversation}/turns/{turn}"
    assert (
        client.get(f"{turn_url}/events", headers={"Authorization": ""}).status_code
        == 401
    )
    assert (
        client.post(f"{turn_url}/cancel", headers={"Authorization": ""}).status_code
        == 401
    )
    assert client.post(f"{conversation}/turns/{turn + 1}/cancel").status_code == 404
    client.post(f"{turn_url}/cancel").raise_for_status()
    conversation_id = conversation.rsplit("/", 1)[-1]
    for question in ("fail", "finish"):
        client.post(
            "/api/v1/conversations/ask",
            json={**payload, "question": question, "conversation_id": conversation_id},
        ).raise_for_status()
    share = client.post(f"{conversation}/share")
    share.raise_for_status()
    public = client.get(f"/api/v1/shared/{share.json()['share_id']}")
    public.raise_for_status()
    for view in (client.get(conversation), public):
        assert [(item["status"], item["error"]) for item in view.json()["turns"]] == [
            ("cancelled", "user_cancelled"),
            ("failed", "scripted failure"),
            ("completed", None),
        ]


def test_disconnect_during_confirmation_wait(service):
    client, runner, payload = service
    with client.stream(
        "POST",
        "/api/v1/conversations/ask",
        json={**payload, "question": "await confirmation"},
    ) as reply:
        reply.raise_for_status()
        ids = json.loads(
            next(line[6:] for line in reply.iter_lines() if line.startswith("data: "))
        )
    conversation = f"/api/v1/conversations/{ids['conversation_id']}"
    turn_url = f"{conversation}/turns/{ids['turn_id']}"
    response = client.get(f"{turn_url}/events")
    response.raise_for_status()
    assert "awaiting_confirmation" in response.text
    assert "event: query_plan" in response.text
    assert client.post(f"{turn_url}/cancel").json() == {"status": "cancelled"}
    assert runner.calls == 1


def test_confirmation_interpretation_survives_disconnect(service, monkeypatch):
    from semantica_dataagent import query_api
    from semantica_dataagent.db import QueryExecution, sessions

    async def execute(query_id, requester, conversation_id, turn_id):
        with sessions().begin() as db:
            db.add(
                QueryExecution(
                    id=query_id,
                    owner_id=requester.id,
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    status="succeeded",
                    sql="SELECT 1",
                    rows=json.dumps({"data": [[1]]}),
                )
            )
        return {"id": query_id, "rows": [[1]], "row_count": 1, "columns": ["value"]}

    monkeypatch.setattr(query_api, "execute_for_turn", execute)
    monkeypatch.setattr(query_api, "_call_config", lambda _: (None, {}))
    client, runner, payload = service
    asked = client.post(
        "/api/v1/conversations/ask", json={**payload, "question": "await confirmation"}
    )
    asked.raise_for_status()
    ids = json.loads(
        next(line[6:] for line in asked.iter_lines() if line.startswith("data: "))
    )
    conversation = f"/api/v1/conversations/{ids['conversation_id']}"
    turn_id = ids["turn_id"]
    url = f"{conversation}/turns/{turn_id}"
    with client.stream("POST", f"{url}/queries/fixture-plan/execute") as response:
        response.raise_for_status()
        assert next(iter(response.iter_lines())) == "event: query_result"
        assert runner.started.result(timeout=3) == turn_id

    duplicate = client.post(f"{url}/queries/fixture-plan/execute")
    assert duplicate.status_code == 409
    runner.release.set_result(None)
    assert "完整回答" in client.get(f"{url}/events").text
    assert [turn["status"] for turn in client.get(conversation).json()["turns"]] == [
        "completed"
    ]
    assert runner.calls == 2


def test_eval_three_turns_without_sse_subscriber(service):
    from semantica_dataagent.mcp_context import (
        EVAL_HEADER,
        register_eval_token,
        unregister_eval_token,
    )

    client, runner, payload = service
    marker = uuid4().hex
    register_eval_token(marker, "default")
    conversation_id = None
    try:
        for number in range(3):
            with client.stream(
                "POST",
                "/api/v1/conversations/ask",
                headers={EVAL_HEADER: marker},
                json={
                    **payload,
                    "question": f"eval {number}",
                    "conversation_id": conversation_id,
                },
            ) as response:
                response.raise_for_status()
                ids = json.loads(
                    next(
                        line[6:]
                        for line in response.iter_lines()
                        if line.startswith("data: ")
                    )
                )
            conversation_id = ids["conversation_id"]
            path = f"/api/v1/conversations/{conversation_id}"
            deadline = time.monotonic() + 3
            while True:
                turns = client.get(path).json()["turns"]
                if turns[-1]["status"] != "running":
                    break
                assert time.monotonic() < deadline
                time.sleep(0.01)
            assert len(turns) == number + 1
            assert turns[-1]["status"] == "completed"
            assert turns[-1]["answer"] == "完整回答"
    finally:
        unregister_eval_token(marker)
    assert runner.calls == 3


def test_startup_marks_abandoned_turn_cancelled(tmp_path, monkeypatch):
    from pathlib import Path

    from semantica_dataagent.app import app
    from semantica_dataagent.cli import initialize
    from semantica_dataagent.db import Turn, sessions

    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "restart.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATAAGENT_AGENT_ROOT", str(tmp_path / "agents"))
    monkeypatch.setenv("DATAAGENT_AGENT_MODE", "local")
    token = initialize()
    script = """
import runpy, socket, sys, uvicorn
from semantica_dataagent.agent_runner import RUNNERS
from semantica_dataagent.app import app
RUNNERS["pi"] = runpy.run_path(sys.argv[1])["ScriptedRunner"]("pi")
with socket.socket(fileno=int(sys.argv[2])) as listener:
    uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[listener])
"""
    with socket.socket() as listener, (tmp_path / "server.log").open("w") as log:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        fd = listener.fileno()
        with subprocess.Popen(
            [sys.executable, "-c", script, str(Path(__file__).resolve()), str(fd)],
            pass_fds=(fd,),
            stdout=log,
            stderr=subprocess.STDOUT,
        ) as server:
            try:
                with httpx.Client(
                    base_url=f"http://127.0.0.1:{listener.getsockname()[1]}",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=4,
                ) as client:
                    deadline = time.monotonic() + 15
                    while True:
                        try:
                            client.get(
                                "/api/v1/conversations", timeout=0.2
                            ).raise_for_status()
                            break
                        except httpx.TransportError:
                            assert server.poll() is None and time.monotonic() < deadline
                    provider = client.post(
                        "/api/v1/providers",
                        json={
                            "name": "Scripted",
                            "base_url": "http://127.0.0.1:1",
                            "models": ["fixture"],
                        },
                    )
                    provider.raise_for_status()
                    with client.stream(
                        "POST",
                        "/api/v1/conversations/ask",
                        json={
                            "agent": "pi",
                            "provider_id": provider.json()["id"],
                            "model": "fixture",
                            "question": "hold",
                        },
                    ) as response:
                        response.raise_for_status()
                        lines = response.iter_lines()
                        ids = json.loads(
                            next(
                                line[6:] for line in lines if line.startswith("data: ")
                            )
                        )
                        path = f"/api/v1/conversations/{ids['conversation_id']}"
                        turn_id = ids["turn_id"]
                        assert "event: text_delta" in lines
            finally:
                server.kill()
                assert server.wait(timeout=5) == -signal.SIGKILL

    with sessions()() as db:
        assert db.get(Turn, turn_id).status == "running"
    with running_service(app, token) as client:
        turn = client.get(path).json()["turns"][0]
        assert turn["status"] == "cancelled"
        assert turn["error"] == "app_restarted"
        assert turn["events"][-1]["data"]["cancelled_by"] is None
